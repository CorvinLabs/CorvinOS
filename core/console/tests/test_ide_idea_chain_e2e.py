"""The whole idea chain in ONE run, through the real console routes and the real MCP transport (CONCEPT-0150/0151/0152).

Two installs (two sandboxed homes - the audit writer is bound to its process tenant, so a second person is a second
install). On install A, a person:

  1. opens a main chat and its side chat (ADR-2363, T-0649);
  2. lets the side chat draw an explanatory picture: the built-in explain-visual server is started as a real MCP stdio
     subprocess from the exact --mcp-config a console turn gets, with the SIDE chat's workdir as cwd (T-0650) - the PNG
     lands in that chat's outputs/;
  3. pins that picture and a note on the side chat's idea board (ADR-2364, T-0652);
  4. imports the sketch window from the Marketplace, sketches, invokes it (audit first, then the learning run) and
     shares it as a corvin.surface file on disk (ADR-2365/2366, T-0657/T-0659);
  5. sends the result as a /btw note to the RUNNING main-chat answer (ADR-2220): first with no answer running
     (``no_active_stream``, said honestly), then while one runs - the subprocess's stdin is the one stand-in, a recording
     pipe at the very bottom, exactly as in test_chat_btw_inject_live_e2e.py.

Install B imports THAT file from disk, invokes it, and rates the run (T-0660/T-0661). Every step leaves its audit
record, none carries content. The VS Code side-chat view and board UI (T-0654..T-0656) are not built; this chain is
their backend. Needs the CorvinTV source and a headless Chromium for step 2; skipped otherwise, with the reason.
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

MP = Path.home() / "projects" / "Corvin-Marketplace" / "plugins" / "buildin"
SKETCH_FILE = Path(os.environ.get("CORVIN_SKETCH_SURFACE") or MP / "integration" / "sketch_window" / "sketch_window.corvin-surface.json")
CORVINTV_SRC = Path(os.environ.get("CORVIN_CORVINTV_SRC") or MP / "media" / "corvintv" / "src")

try:
    import playwright  # noqa: F401
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    _DEPS = ""
except ImportError as e:  # pragma: no cover - reported as the skip reason
    _DEPS = f"missing dependency: {e.name}"

SPEC = {"title": "Where the cache sits", "elements": [
    {"type": "box", "id": "api", "text": "API", "at": {"col": 0, "row": 2, "w": 3, "h": 2}},
    {"type": "box", "id": "cache", "text": "Cache", "at": {"col": 5, "row": 2, "w": 2, "h": 2}},
    {"type": "cylinder", "id": "db", "text": "Database", "at": {"col": 9, "row": 2, "w": 3, "h": 2}},
    {"type": "arrow", "from": "api", "to": "cache", "text": "read"},
    {"type": "arrow", "from": "cache", "to": "db", "text": "miss"},
]}
DRAWING = {"format": "corvin.drawing", "version": 1, "width": 960, "height": 600, "background": "#ffffff",
           "strokes": [{"id": "s1", "tool": "rect", "color": "#1f6feb", "width": 2, "points": [[100, 100], [300, 220]]},
                       {"id": "s2", "tool": "arrow", "color": "#d1242f", "width": 2, "points": [[300, 160], [600, 160]]},
                       {"id": "s3", "tool": "text", "color": "#24292f", "width": 6, "points": [[620, 150]], "text": "cache"}]}
QUESTION = "Should the cache sit before the database?"
NOTE = "idea: cache the parsed rows"


class _RecordingStdin:
    """The running answer's subprocess stdin - the one stand-in, at the very bottom (what /btw writes TO)."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None


@unittest.skipUnless(SKETCH_FILE.is_file(), f"the sketch window file is not at {SKETCH_FILE} (set CORVIN_SKETCH_SURFACE)")
@unittest.skipIf(_DEPS or not (CORVINTV_SRC / "explain_visual.py").is_file(),
                 _DEPS or f"the CorvinTV source with explain_visual.py is not at {CORVINTV_SRC} (set CORVIN_CORVINTV_SRC)")
class IdeaChainE2E(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.homes = {}
        for name in ("a", "b"):
            home = self.root / name
            for d in ("global/auth", "global/forge", "global/console/sessions"):
                (home / "tenants" / "_default" / d).mkdir(parents=True, exist_ok=True)
            self.homes[name] = home
        env = patch.dict(os.environ, {"CORVIN_HOME": str(self.homes["a"]), "CORVIN_TENANT_ID": "_default",
                                      "CORVIN_CORVINTV_SRC": str(CORVINTV_SRC)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("VOICE_AUDIT_PATH", None)   # every writer lands in the install's own chain (tenant_audit_chain)
        os.environ.pop("FORGE_ROOT", None)
        from corvin_console import auth as _auth, chat_runtime as cr
        import corvin_console.routes.chat as chat_routes
        import corvin_console.routes.ide_surfaces as ide_surfaces
        import corvin_console.routes.learning as learning
        import mcp_manager.seed_builtin as seed
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.cr, self.seed = cr, seed
        app = FastAPI()
        for r in (chat_routes.router, ide_surfaces.router, learning.router):
            app.include_router(r, prefix="/v1/console")
        ide_surfaces._last_invoke.clear()
        self.clients = {}
        for name in ("a", "b"):
            self._on(name)
            rec = _auth.create_session(tenant_id="_default", token_fingerprint=f"fp-{name}")
            c = TestClient(app)
            c.cookies.set("corvin_console_sid", rec.sid)
            c.headers.update({"X-CSRF-Token": _auth.derive_csrf_token(rec.csrf_secret, rec.sid)})
            self.clients[name] = c
        self._on("a")

    def _on(self, name: str):
        os.environ["CORVIN_HOME"] = str(self.homes[name])
        return self.clients.get(name)

    def _chain(self, name: str) -> list:
        self._on(name)
        from core.paths import tenant_audit_chain  # noqa: PLC0415
        path = Path(tenant_audit_chain("_default"))
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.is_file() else []

    def _import(self, name: str, file_obj):
        c = self._on(name)
        prev = c.post("/v1/console/ide/surfaces/import", json={"file": file_obj, "mode": "preview"})
        self.assertEqual(prev.status_code, 200, prev.text)
        p = prev.json()["preview"]
        conf = c.post("/v1/console/ide/surfaces/import", json={"file": file_obj, "mode": "confirm", "sha256": p["sha256"]})
        self.assertEqual(conf.status_code, 200, conf.text)
        return conf.json()["plugin_id"]

    def _draw(self, workdir: Path) -> dict:
        res = self.seed.ensure_explain_visual("_default")
        self.assertTrue(res["installed"] and res["activated"], res)
        cfg = self.cr._persona_mcp_config("_default", workdir)
        s = json.loads(Path(cfg).read_text(encoding="utf-8"))["mcpServers"]["explain-visual"]
        params = StdioServerParameters(command=s["command"], args=s.get("args") or [],
                                       env={**os.environ, **(s.get("env") or {})}, cwd=str(workdir))

        async def go():
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as cs:
                    await cs.initialize()
                    out = await cs.call_tool("explain_visual", {"spec": SPEC, "name": "cache-idea"})
                    return json.loads(out.content[0].text)
        return asyncio.run(asyncio.wait_for(go(), 120))

    def test_side_chat_picture_board_sketch_share_import_invoke_and_btw(self):
        a = self._on("a")
        # 1. a main chat and its side chat
        main = a.post("/v1/console/chat/sessions", json={"title": "cache design"}).json()["session"]
        side = a.post("/v1/console/chat/sessions", json={"kind": "side", "parent_sid": main["sid"]}).json()["session"]
        self.assertEqual((side["kind"], side["parent_sid"]), ("side", main["sid"]))
        side_sess = self.cr.get_session("_default", side["sid"])

        # 2. the side chat draws an explanatory picture over the real MCP transport, into ITS outputs/
        before = set(side_sess.workdir.rglob("*"))
        res = self._draw(side_sess.workdir)
        if res.get("unavailable"):
            self.skipTest(f"no renderer on this host: {res['unavailable']}")
        self.assertTrue(res["ok"], res)
        png = side_sess.workdir / res["path"]
        self.assertTrue(png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        parts, _ = self.cr._scan_turn_artifacts(side_sess.workdir, before)
        self.assertEqual([p["path"] for p in parts], ["outputs/cache-idea.png"], "the side chat reports the picture")
        main_sess = self.cr.get_session("_default", main["sid"])
        self.assertFalse((main_sess.workdir / "outputs" / "cache-idea.png").exists(), "the main chat's folder is untouched")

        # 3. the picture and a note go on the side chat's idea board
        board = {"version": 1, "cards": [
            {"id": "v1", "kind": "visual", "ref": res["path"], "text": "where the cache sits", "order": 0},
            {"id": "n1", "kind": "note", "text": NOTE, "order": 1}]}
        url = f"/v1/console/chat/sessions/{side['sid']}/board"
        put = a.put(url, content=json.dumps(board), headers={"Content-Type": "application/json"})
        self.assertEqual(put.status_code, 200, put.text)
        self.assertEqual(a.get(url).json()["board"], board)

        # 4. the sketch window: import, sketch + invoke (audit first, then learning), share as a file on disk
        pid = self._import("a", json.loads(SKETCH_FILE.read_text(encoding="utf-8")))
        a = self._on("a")
        n0 = len(self._chain("a"))
        inv = a.post(f"/v1/console/ide/surfaces/{pid}/invoke",
                     json={"action": "explain", "values": {"drawing": DRAWING, "question": QUESTION}})
        self.assertEqual(inv.status_code, 200, inv.text)
        prompt = inv.json()["prompt"]
        self.assertIn("a sketch (1 arrow, 1 rect, 1 text; labels: cache)", prompt)
        fresh = self._chain("a")[n0:]
        i_inv = next(i for i, x in enumerate(fresh) if "ide.surface.invoke" in json.dumps(x))
        i_run = next(i for i, x in enumerate(fresh) if x.get("event_type") == "learning.skill_executed")
        self.assertLess(i_inv, i_run, "audit before the learning run")
        exp = a.get(f"/v1/console/ide/surfaces/{pid}/export")
        self.assertEqual(exp.status_code, 200, exp.text)
        shared = self.root / "shared" / "sketch_window.corvin-surface.json"
        shared.parent.mkdir()
        shared.write_bytes(exp.content)

        # 5. the result goes as a /btw note to the main chat's answer: none running -> said so; one running -> injected
        note = f"from the side chat: {prompt[:200]}"
        a = self._on("a")
        r = a.post(f"/v1/console/chat/sessions/{main['sid']}/btw", json={"instruction": note})
        self.assertEqual(r.json(), {"ok": True, "status": "no_active_stream"}, r.text)
        pipe = _RecordingStdin()
        self.cr._register_stdin_web(main_sess.chat_key, pipe)
        try:
            import time as _t
            _t.sleep(2.1)                                   # the 1-per-2 s /btw limit counts the accept above
            r = a.post(f"/v1/console/chat/sessions/{main['sid']}/btw", json={"instruction": note})
        finally:
            self.cr._unregister_stdin_web(main_sess.chat_key)
        self.assertEqual(r.json(), {"ok": True, "status": "injected"}, r.text)
        line = json.loads(pipe.writes[0].decode("utf-8"))
        self.assertEqual((line["type"], line["message"]["role"]), ("user", "user"))
        self.assertIn("1 arrow, 1 rect, 1 text; labels: cache", line["message"]["content"])

        # install B: the shared file from disk -> import -> invoke -> rating
        pid_b = self._import("b", shared.read_text(encoding="utf-8"))
        self.assertEqual(pid_b, pid)
        b = self._on("b")
        inv_b = b.post(f"/v1/console/ide/surfaces/{pid}/invoke",
                       json={"action": "explain", "values": {"drawing": DRAWING, "question": QUESTION}})
        self.assertEqual(inv_b.status_code, 200, inv_b.text)
        rb = inv_b.json()
        rate = b.post(f"/v1/console/skills/{rb['learning_skill']}/rating", json={"rating": 4, "task_id": rb["run_id"]})
        self.assertEqual(rate.status_code, 200, rate.text)
        self.assertEqual(rate.json()["feedback_stats"]["sample_count"], 1)

        # every step is in A's chain, none with content
        a_chain = self._chain("a")
        actions = {(x.get("details") or {}).get("action") for x in a_chain}
        for act in ("chat.session.create", "chat.board.write", "ide.surface.invoke", "chat.btw.sent"):
            self.assertIn(act, actions, f"{act} is audited")
        btw = [x["details"]["trigger"] for x in a_chain if (x.get("details") or {}).get("action") == "chat.btw.sent"]
        self.assertEqual(btw, ["no_active_stream:text", "injected:text"])
        text = json.dumps(a_chain)
        for content in (QUESTION, NOTE, "where the cache sits", "cache-idea.png", "labels: cache"):
            self.assertNotIn(content, text, f"no {content!r} in the audit chain")
        self.assertIn(pid, json.dumps(self._chain("b")), "B's chain records its own import and invoke")


if __name__ == "__main__":
    unittest.main()
