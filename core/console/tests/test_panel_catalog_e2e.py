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
                          (_WEB / "vite-panel-catalog.mjs").as_uri(), str(_WEB / "src" / "components" / "layout.tsx")],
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
    reg.register_panel("p1", {"id": "plugin-p1", "label": "P1", "route": "/app/p1", "icon": "X", "group": "g", "ide": False, "sensitive": True,
                              "frame_origins": ["http://127.0.0.1:8790"]})
    p = reg.get_panel("plugin-p1")
    assert p["ide"] is False and p["sensitive"] is True and p["frame_origins"] == ["http://127.0.0.1:8790"]


def test_frame_origins_are_loopback_only_and_the_trading_page_is_pinned():
    """T-0669: what a console window may frame comes from the catalog - declared loopback origins, an iframe panel's src origin, and the
    core's entry for a bundled page; anything else is dropped. The core entry is pinned to the page's own constant."""
    from corvin_console.routes import capabilities as cap  # noqa: PLC0415
    assert cap.frame_origins_of({"frame_origins": ["http://127.0.0.1:8790/", "https://evil.example", "http://10.0.0.5:80", "file:///etc"]}) \
        == ["http://127.0.0.1:8790"]
    assert cap.frame_origins_of({"element_kind": "iframe", "src": "http://localhost:9100/app/x"}) == ["http://localhost:9100"]
    assert cap.frame_origins_of({"element_kind": "react-component", "component": "TradingAgentPage"}) == ["http://127.0.0.1:8780"]
    page_file = _WEB / "src" / "pages" / "trading-agent.tsx"
    if not page_file.exists():
        pytest.skip("this checkout does not ship the trading agent's page (it lives on the branch that serves the console)")
    page = page_file.read_text(encoding="utf-8")
    import re  # noqa: PLC0415
    base = re.search(r'TRADING_AGENT_PANEL_BASE\s*=\s*"([^"]+)"', page).group(1)
    assert base.rstrip("/") in cap.COMPONENT_FRAME_ORIGINS["TradingAgentPage"], "the core's entry must name the page's own server"


def test_the_catalog_carries_frame_origins(tmp_path, monkeypatch):
    f = tmp_path / "panel-catalog.json"
    f.write_text(json.dumps({"panels": []}), encoding="utf-8")
    with _client(tmp_path) as tc:
        from corvin_console.routes import capabilities as cap
        monkeypatch.setattr(cap, "_CATALOG_FILE", f)
        monkeypatch.setattr(cap, "_get_plugin_panels", lambda tid: [
            {"id": "plugin-trading_agent", "title": "Trading Agent", "route": "trading-agent", "icon": "Package", "kind": "plugin",
             "requiredFlag": None, "requiredCapability": None, "element": {"kind": "react-component"}, "ide": True, "sensitive": False,
             "frame_origins": cap.frame_origins_of({"element_kind": "react-component", "component": "TradingAgentPage"})}])
        pc = tc.get("/v1/console/capabilities/manifest").json()["panels_catalog"]
    assert pc["panels"][0]["frame_origins"] == ["http://127.0.0.1:8780"] and pc["panels"][0]["route"] == "/app/trading-agent"


# ---- ADR-2370 (T-0676): declared elements -------------------------------------------------------------------------------------------

def test_the_generator_reads_the_declared_elements_of_the_real_pages():
    by = {p["id"]: p for p in _real_catalog()["panels"]}
    wf = {e["id"]: e for e in by["workflows"]["elements"]}
    assert set(wf) == {"workflows.new", "workflows.new-title", "workflows.new-id", "workflows.new-cancel", "workflows.new-create"}, wf
    assert wf["workflows.new"]["safe"] is True and wf["workflows.new-create"]["safe"] is False and wf["workflows.new-title"]["kind"] == "field"
    assert [e["id"] for e in by["models"]["elements"]] == ["models.catalog-filter"]
    assert all(not p["elements"] for p in by.values() if p["id"] not in ("workflows", "models"))


def test_the_route_never_lists_elements_for_a_sensitive_panel_and_drops_malformed_ones(tmp_path, monkeypatch):
    cat = {"panels": [
        {"id": "workflows", "route": "/app/workflows", "title": "Workflows", "elements": [
            {"id": "workflows.new", "kind": "button", "label": "New", "safe": True},
            {"id": "forge.sneak", "kind": "button", "label": "Another panel's id"},
            {"id": "workflows.x", "kind": "script", "label": "Unknown kind"},
            {"id": "workflows.f", "kind": "field", "label": "A field", "safe": True}]},
        {"id": "api-keys", "route": "/app/api-keys", "title": "API Keys", "sensitive": True,
         "elements": [{"id": "api-keys.reveal", "kind": "button", "label": "Reveal"}]},
        {"id": "tenant-backup", "route": "/app/tenant-backup", "title": "Backup", "elements": [{"id": "tenant-backup.restore", "kind": "button", "label": "Restore"}]}]}
    f = tmp_path / "panel-catalog.json"
    f.write_text(json.dumps(cat), encoding="utf-8")
    with _client(tmp_path) as tc:
        from corvin_console.routes import capabilities as cap
        monkeypatch.setattr(cap, "_CATALOG_FILE", f)
        monkeypatch.setattr(cap, "_get_plugin_panels", lambda tid: [])
        by = {p["id"]: p for p in tc.get("/v1/console/capabilities/manifest").json()["panels_catalog"]["panels"]}
    assert by["workflows"]["elements"] == [{"id": "workflows.new", "kind": "button", "label": "New", "safe": True},
                                           {"id": "workflows.f", "kind": "field", "label": "A field", "safe": False}]
    assert by["api-keys"]["elements"] == [] and by["tenant-backup"]["elements"] == [], "a sensitive panel never has controllable elements"


@pytest.mark.parametrize("bad, message", [
    ('<input data-ide-el={id} data-ide-kind="field" data-ide-label="X" />', "literal string"),
    ('<input data-ide-el="workflows.a" data-ide-kind="field" data-ide-label="X" /><b data-ide-el="workflows.a" data-ide-kind="field" data-ide-label="Y" />', "declared twice"),
    ('<input data-ide-el="nopanel.a" data-ide-kind="field" data-ide-label="X" />', "no console panel"),
    ('<input {...props} data-ide-el="workflows.a" data-ide-kind="field" data-ide-label="X" />', "spread props"),
    ('<button data-ide-el="api-keys.reveal" data-ide-kind="button" data-ide-label="Reveal" />', "sensitive or the chat"),
    ('<button data-ide-el="chat.send" data-ide-kind="button" data-ide-label="Send" />', "sensitive or the chat"),
    ('<input data-ide-el="workflows.a" data-ide-kind="link" data-ide-label="X" />', "field\\\" or \\\"button"),
])
def test_a_bad_marker_fails_the_build(tmp_path, bad, message):
    node = _node()
    if node is None or not (_WEB / "node_modules" / "typescript").exists():
        pytest.skip("node + the console's node_modules are needed")
    (tmp_path / "x.tsx").write_text(f"export const X = () => (<div>{bad}</div>);\n", encoding="utf-8")
    out = subprocess.run([node, "--input-type=module", "-e",
                          "const m = await import(process.argv[1]); try { m.readElements(process.argv[2], new Set(['workflows', 'api-keys', 'chat'])); console.log('NO ERROR'); } catch (e) { console.log(e.message); }",
                          (_WEB / "vite-panel-catalog.mjs").as_uri(), str(tmp_path)], capture_output=True, text=True, timeout=60, check=True)
    assert "NO ERROR" not in out.stdout and message.replace('\\"', '"').replace("\\", "") in out.stdout, out.stdout


def test_the_build_and_the_server_close_the_same_panels():
    """Review round 2, N6: the build's NEVER_CONTROLLED and the server's SENSITIVE_PANEL_IDS (+ the chat) are one list in two places."""
    node = _node()
    if node is None or not (_WEB / "node_modules" / "typescript").exists():
        pytest.skip("node + the console's node_modules are needed")
    out = subprocess.run([node, "--input-type=module", "-e",
                          "const m = await import(process.argv[1]); process.stdout.write(JSON.stringify(m.NEVER_CONTROLLED))",
                          (_WEB / "vite-panel-catalog.mjs").as_uri()], capture_output=True, text=True, timeout=60, check=True)
    from corvin_console.routes import capabilities as cap  # noqa: PLC0415
    assert set(json.loads(out.stdout)) == set(cap.SENSITIVE_PANEL_IDS) | {"chat"}
