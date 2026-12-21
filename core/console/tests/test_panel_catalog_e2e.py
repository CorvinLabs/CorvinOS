"""ADR-2368 (T-0668): the console's panel catalog for derived IDE windows, over the real HTTP route.

The catalog is the served build's ``dist/panel-catalog.json`` - produced from NAV_GROUPS by ``web-next/vite-panel-catalog.mjs`` (run here
through node on the real ``layout.tsx``, so the parser and the route are tested together) - merged with the manifest's plugin panels and
gated for the session: a flag that is off and a tier that does not match hide an entry; sensitive panels (by the frontend's flag or the
backend's fixed list) carry ``sensitive: true``; a plugin panel carries its author's ``ide``/``sensitive``. A build without a catalog
yields an empty list plus a reason, never invented entries.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_console_manifest_route import _client

_WEB = Path(__file__).resolve().parents[1] / "corvin_console" / "web-next"


def _node() -> str | None:
    for c in (shutil.which("node"), "/home/shumway/.nvm/versions/node/v22.23.1/bin/node"):
        if c and Path(c).exists():
            return c
    return None


def _real_catalog() -> dict:
    node = _node()
    if node is None or not (_WEB / "node_modules" / "typescript").exists():
        pytest.skip("node + the console's node_modules are needed to run the real catalog generator")
    out = subprocess.run([node, "--input-type=module", "-e",
                          "const m = await import(process.argv[1]); process.stdout.write(JSON.stringify(m.readCatalog(process.argv[2])))",
                          str(_WEB / "vite-panel-catalog.mjs"), str(_WEB / "src" / "components" / "layout.tsx")],
                         capture_output=True, text=True, timeout=120, check=True)
    return json.loads(out.stdout)


def test_the_generator_reads_every_nav_entry_with_its_gates():
    cat = _real_catalog()
    by = {p["id"]: p for p in cat["panels"]}
    assert cat["format"] == "corvin.panel-catalog" and len(by) >= 20, list(by)
    assert {"dashboard", "workflows", "forge", "settings", "projects"} <= set(by)
    assert by["skill-manager"]["requiredTier"] == ["owner", "admin"]
    assert by["api-keys"]["sensitive"] is True and by["workflows"]["sensitive"] is False


def test_the_route_serves_the_catalog_gated_with_sensitive_and_plugin_panels(tmp_path, monkeypatch):
    cat = _real_catalog()
    cat["panels"].append({"id": "flagged", "route": "/app/flagged", "title": "Flagged", "group": "x", "requiredFlag": "no_such_flag_on"})
    f = tmp_path / "panel-catalog.json"
    f.write_text(json.dumps(cat), encoding="utf-8")
    with _client(tmp_path) as tc:
        from corvin_console.routes import capabilities as cap
        monkeypatch.setattr(cap, "_CATALOG_FILE", f)
        monkeypatch.setattr(cap, "_get_plugin_panels", lambda tid: [
            {"id": "plugin-trading", "title": "Trading", "route": "/app/plugin/trading", "icon": "Package", "kind": "plugin",
             "requiredFlag": None, "requiredCapability": None, "element": {"kind": "iframe", "src": "http://127.0.0.1:8780/"},
             "ide": True, "sensitive": False},
            {"id": "plugin-secret", "title": "Hidden", "route": "/app/plugin/secret", "icon": "Package", "kind": "plugin",
             "requiredFlag": None, "requiredCapability": None, "element": {"kind": "plugin-inspector"}, "ide": False, "sensitive": True}])
        r = tc.get("/v1/console/capabilities/manifest")
        assert r.status_code == 200, r.text
        pc = r.json()["panels_catalog"]
    assert pc["reason"] is None
    by = {p["id"]: p for p in pc["panels"]}
    assert "chat" not in by, "the IDE has its own chat"
    assert "flagged" not in by, "a flag that is off hides the entry, as in the sidebar"
    assert "skill-manager" not in by, "the session's tier (a MagicMock, not owner/admin) does not see it"
    assert by["workflows"]["route"] == "/app/workflows" and by["workflows"]["sensitive"] is False and by["workflows"]["source"] == "core"
    assert by["api-keys"]["sensitive"] is True and by["compliance"]["sensitive"] is True
    assert by["plugin-trading"]["element_kind"] == "iframe" and by["plugin-trading"]["source"] == "plugin"
    assert by["plugin-secret"]["ide"] is False and by["plugin-secret"]["sensitive"] is True


def test_a_build_without_a_catalog_lists_nothing_and_says_why(tmp_path, monkeypatch):
    with _client(tmp_path) as tc:
        from corvin_console.routes import capabilities as cap
        monkeypatch.setattr(cap, "_CATALOG_FILE", tmp_path / "missing.json")
        monkeypatch.setattr(cap, "_get_plugin_panels", lambda tid: [])
        pc = tc.get("/v1/console/capabilities/manifest").json()["panels_catalog"]
    assert pc["panels"] == [] and "no panel catalog" in pc["reason"]


def test_the_registry_keeps_ide_and_sensitive(tmp_path):
    import sys  # noqa: PLC0415
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins"))
    from plugin_panel_registry import PluginPanelRegistry  # noqa: PLC0415
    reg = PluginPanelRegistry(str(tmp_path / "panels.json"))
    reg.register_panel("p1", {"id": "plugin-p1", "label": "P1", "route": "/app/p1", "icon": "X", "group": "g", "ide": False, "sensitive": True})
    p = reg.get_panel("plugin-p1")
    assert p["ide"] is False and p["sensitive"] is True
