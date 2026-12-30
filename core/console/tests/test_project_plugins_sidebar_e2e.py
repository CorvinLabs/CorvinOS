"""A project with ``plugin/plugin.yaml`` shows up under "Plugins": real registry, real HTTP route."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

TENANT = "_default"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path / "home"))
    from corvin_console import feature_flags
    from corvin_console.deps import require_session
    from corvin_console.routes import capabilities

    monkeypatch.setattr(feature_flags, "is_enabled", lambda *a, **k: True)
    from core.projects import registry

    root = tmp_path / "t1"
    (root / "plugin").mkdir(parents=True)
    (root / "plugin" / "plugin.yaml").write_text(
        "plugin_id: t1\nplugin_type: context_retriever\nversion: 0.1.0\ndisplay_name: t1\n"
        "origin: builtin\nlocality: local\nnetwork_egress: none\npii_risk: low\n"
        "class_path: provider.ProjectPlugin\n",
        encoding="utf-8",
    )
    path = registry.registry_path(TENANT)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": registry.SCHEMA, "projects": [{"id": "t1", "path": str(root)}]}))

    app = FastAPI()
    app.include_router(capabilities.router)
    app.dependency_overrides[require_session] = lambda: type("S", (), {"tenant_id": TENANT})()
    return TestClient(app)


def _plugin_panels(client):
    body = client.get("/capabilities/manifest").json()
    return [p for p in body["panels"] if p["kind"] == "plugin"]


def test_project_plugin_is_listed_disabled_and_without_code(env):
    panels = _plugin_panels(env)
    assert [p["id"] for p in panels] == ["plugin-t1"]
    # the shell mounts its registry panel (state, settings, enable) for a component it does not ship
    assert panels[0]["element"] == {"kind": "react-component", "component": "InstalledPluginPage"}
    nav = env.get("/capabilities/manifest").json()["nav_groups"]
    plugins = next(g for g in nav if g["id"] == "marketplace")
    assert {"panel_id": "plugin-t1"} in plugins["items"]

    from corvin_console.routes.plugins import _load

    record = _load(TENANT).records["t1"]
    assert record.enabled is False
    assert record.class_path is None          # nothing of the project folder is loaded
    assert record.origin.value == "community"  # the manifest's claim is not believed
    assert record.settings["project_page"] == "/app/projects/t1"


def _set_projects(*entries):
    from core.projects import registry

    registry.registry_path(TENANT).write_text(json.dumps({"schema": registry.SCHEMA, "projects": list(entries)}))


def test_a_removed_project_takes_its_plugin_along(env):
    assert _plugin_panels(env)
    from corvin_console.routes.plugins import _lifecycle, _load

    _lifecycle(TENANT).enable("t1", consent_granted_by="operator")
    _set_projects()
    assert _plugin_panels(env) == []
    assert "t1" not in _load(TENANT).records


def test_the_finished_plugin_replaces_the_projects_entry(env, tmp_path):
    assert _plugin_panels(env)
    from corvin_console.routes.plugins import _lifecycle, _load
    from corvin_plugins.manifest import PluginRecord

    real = PluginRecord.from_dict({**_load(TENANT).records["t1"].to_dict(), "version": "1.0.0",
                                   "class_path": "real.module.Plugin", "installed_by": None})
    _lifecycle(TENANT).install(real, installed_by="console")
    record = _load(TENANT).records["t1"]
    assert (record.version, record.class_path, record.enabled) == ("1.0.0", "real.module.Plugin", False)
    _set_projects()                                  # an installed plugin outlives the project
    assert [p["id"] for p in _plugin_panels(env)] == ["plugin-t1"]


def test_a_damaged_marker_brings_no_uninstalled_plugin_back(env):
    assert _plugin_panels(env)
    from corvin_console import project_plugins
    from corvin_console.routes.plugins import _lifecycle

    _lifecycle(TENANT).uninstall("t1")
    project_plugins._marker(TENANT).write_text("[\"t1", encoding="utf-8")
    assert _plugin_panels(env) == []


def test_a_broken_manifest_is_reported_once(env, tmp_path, caplog):
    manifest = tmp_path / "t1" / "plugin" / "plugin.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("pii_risk: low", "pii_risk: maybe"), encoding="utf-8")
    for _ in range(3):
        assert _plugin_panels(env) == []
    assert sum("plugin not registered" in r.getMessage() for r in caplog.records) == 1


def test_the_registry_is_read_once_and_an_older_enabled_plugin_is_listed(env, monkeypatch):
    assert _plugin_panels(env)
    from core.plugins.plugin_panel_registry import get_panel_registry
    from corvin_console.routes import plugins

    plugins._lifecycle(TENANT).enable("t1", consent_granted_by="operator")
    get_panel_registry(TENANT).unregister_panel("plugin-t1")      # as after an update: enabled, no panel row
    calls, real = [], plugins._load
    monkeypatch.setattr(plugins, "_load", lambda tid: calls.append(tid) or real(tid))
    from corvin_console.routes.capabilities import _get_plugin_panels

    assert [p["route"] for p in _get_plugin_panels(TENANT)] == ["plugin-t1"]
    assert len(calls) == 1, "one registry read per request, not one per panel"
    assert [p["route"] for p in _plugin_panels(env)] == ["plugin-t1"]


def test_uninstall_stays_in_effect(env):
    assert _plugin_panels(env)
    from corvin_console.routes.plugins import _lifecycle

    _lifecycle(TENANT).uninstall("t1")
    assert _plugin_panels(env) == []
