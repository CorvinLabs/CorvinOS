"""explain-visual (CONCEPT-0151, T-0650): the built-in MCP tool draws an explanatory PNG into ./outputs/ of a chat turn.

End to end through the real seams, in a sandboxed CORVIN_HOME:
  1. ``seed_builtin.ensure_explain_visual`` (what both hosts call at boot) installs and tenant-activates the entry;
  2. ``chat_runtime._persona_mcp_config`` - the exact ``--mcp-config`` a console turn's ``claude`` is started with -
     names the server (reachability);
  3. that server is started as a real MCP stdio subprocess FROM THAT CONFIG (command, args, env), with the chat's
     working directory as cwd, and its tool is called over MCP;
  4. the PNG lands in ``outputs/`` and the console's own artifact scan (``_scan_turn_artifacts``) reports it - what
     the chat shows, and what the bridges attach (T-0653) from the same folder.
An invalid spec draws nothing and names every error. Needs the CorvinTV source (Corvin-Marketplace) and a headless
Chromium (Python playwright); skipped otherwise, with the reason.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CORVINTV_SRC = Path(os.environ.get("CORVIN_CORVINTV_SRC")
                    or Path(__file__).resolve().parents[4] / "projects" / "Corvin-Marketplace" / "plugins" / "buildin" / "media" / "corvintv" / "src")
if not (CORVINTV_SRC / "explain_visual.py").is_file():
    CORVINTV_SRC = Path.home() / "projects" / "Corvin-Marketplace" / "plugins" / "buildin" / "media" / "corvintv" / "src"

try:
    import playwright  # noqa: F401
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    _DEPS = ""
except ImportError as e:  # pragma: no cover - reported as the skip reason
    _DEPS = f"missing dependency: {e.name}"

SPEC = {"title": "How a request flows", "elements": [
    {"type": "box", "id": "client", "text": "Client", "at": {"col": 0, "row": 2, "w": 3, "h": 2}},
    {"type": "box", "id": "api", "text": "API", "at": {"col": 5, "row": 2, "w": 2, "h": 2}},
    {"type": "cylinder", "id": "db", "text": "Database", "at": {"col": 9, "row": 2, "w": 3, "h": 2}},
    {"type": "arrow", "from": "client", "to": "api", "text": "HTTP"},
    {"type": "arrow", "from": "api", "to": "db", "text": "SQL"},
]}


@unittest.skipIf(_DEPS or not (CORVINTV_SRC / "explain_visual.py").is_file(),
                 _DEPS or f"the CorvinTV source with explain_visual.py is not at {CORVINTV_SRC} (set CORVIN_CORVINTV_SRC)")
class ExplainVisualE2E(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.tid = "_default"
        for d in ("global/auth", "global/forge", "global/console/sessions"):
            (self.home / "tenants" / self.tid / d).mkdir(parents=True, exist_ok=True)
        env = patch.dict(os.environ, {"CORVIN_HOME": str(self.home), "CORVIN_TENANT_ID": self.tid,
                                      "CORVIN_CORVINTV_SRC": str(CORVINTV_SRC)})
        env.start()
        self.addCleanup(env.stop)
        from corvin_console import chat_runtime as cr
        import mcp_manager.seed_builtin as seed
        self.cr, self.seed = cr, seed
        self.sess = cr.create_session(self.tid, "explain")

    def _server_params(self):
        res = self.seed.ensure_explain_visual(self.tid)
        self.assertTrue(res["installed"], res)
        self.assertTrue(res["activated"], res)
        cfg_path = self.cr._persona_mcp_config(self.tid, self.sess.workdir)
        self.assertTrue(cfg_path, "a console turn gets an --mcp-config")
        servers = json.loads(Path(cfg_path).read_text(encoding="utf-8"))["mcpServers"]
        self.assertIn("explain-visual", servers, f"the console turn's claude is started with the tool ({sorted(servers)})")
        s = servers["explain-visual"]
        env = {**os.environ, **(s.get("env") or {})}
        return StdioServerParameters(command=s["command"], args=s.get("args") or [], env=env, cwd=str(self.sess.workdir))

    def _call(self, params, args):
        async def go():
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as cs:
                    await cs.initialize()
                    tools = [t.name for t in (await cs.list_tools()).tools]
                    self.assertEqual(tools, ["explain_visual"])
                    out = await cs.call_tool("explain_visual", args)
                    return json.loads(out.content[0].text)
        return asyncio.run(asyncio.wait_for(go(), 120))

    def test_a_turn_gets_a_png_in_outputs_and_the_chat_reports_it(self):
        params = self._server_params()
        before = set(self.sess.workdir.rglob("*"))
        res = self._call(params, {"spec": SPEC, "name": "request-flow"})
        if res.get("unavailable"):
            self.skipTest(f"no renderer on this host: {res['unavailable']}")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["path"], "outputs/request-flow.png")
        png = self.sess.workdir / "outputs" / "request-flow.png"
        data = png.read_bytes()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(data), 20_000, "a real rendered picture, not a stub")
        parts, _ = self.cr._scan_turn_artifacts(self.sess.workdir, before)
        self.assertEqual([(p["name"], p["mime"], p["path"]) for p in parts],
                         [("request-flow.png", "image/png", "outputs/request-flow.png")])

    def test_an_invalid_spec_draws_nothing_and_names_every_error(self):
        params = self._server_params()
        res = self._call(params, {"spec": {"elements": [{"type": "rocket"}, {"type": "box", "id": "a"}]}})
        self.assertFalse(res["ok"])
        joined = " | ".join(res["errors"])
        self.assertIn("title is required", joined)
        self.assertIn("unknown type 'rocket'", joined)
        self.assertFalse((self.sess.workdir / "outputs").exists() and any((self.sess.workdir / "outputs").iterdir()))


def test_the_server_looks_where_the_console_looks(tmp_path, monkeypatch):
    """The server finds the CorvinTV source in every place the console's video route does (no drift between the two lists)."""
    import importlib.util
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.setenv("CORVIN_MARKETPLACE_ROOT", str(tmp_path / "mp"))
    monkeypatch.delenv("CORVIN_CORVINTV_SRC", raising=False)
    main_py = Path(__file__).resolve().parents[3] / "corvin_operator" / "mcp_manager" / "servers" / "explain-visual" / "main.py"
    if not _DEPS:
        spec = importlib.util.spec_from_file_location("explain_visual_server", main_py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from corvin_console.routes import video_producer_api as vp
        console = {str(p) for p, _kind in vp._plugin_locations()}
        server = {str(p) for p in mod.candidate_dirs()}
        assert console <= server, sorted(console - server)


if __name__ == "__main__":
    unittest.main()
