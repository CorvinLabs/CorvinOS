"""One connected E2E for plugins' own IDE windows (ADR-2365, ADR-2366; T-0657/T-0659/T-0660), with the sketch window.

Through the real console routes, two installs (two sandboxed homes - the audit writer is bound to its process tenant,
so a second person is a second install, not a second tenant in one process):

  install A  imports the sketch window shipped in Corvin-Marketplace (preview -> confirm bound to the hash), lists it,
             exports it as a corvin.surface v1 file that is WRITTEN TO DISK;
  install B  previews and confirms THAT file from disk (real hash check), gets an enabled plugin of type `surface`,
             invokes the window's action with a real corvin.drawing document -> the audit record `ide.surface.invoke`
             is in the chain BEFORE the learning run (`skill_executed`) of the window's loop; the run is then rated
             through the existing skill rating route (ADR-0534 gate) and counted.

Plus the refusals that make sharing safe: a different hash at confirm, an edited file, a `frame` window with a
change-tier IDE action. Nothing is mocked below the HTTP boundary.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SKETCH_FILE = Path(os.environ.get("CORVIN_SKETCH_SURFACE") or
                   Path.home() / "projects" / "Corvin-Marketplace" / "plugins" / "buildin" / "integration"
                   / "sketch_window" / "sketch_window.corvin-surface.json")

DRAWING = {"format": "corvin.drawing", "version": 1, "width": 960, "height": 600, "background": "#ffffff",
           "strokes": [{"id": "s1", "tool": "rect", "color": "#1f6feb", "width": 2, "points": [[100, 100], [300, 220]]},
                       {"id": "s2", "tool": "arrow", "color": "#d1242f", "width": 2, "points": [[300, 160], [600, 160]]},
                       {"id": "s3", "tool": "text", "color": "#24292f", "width": 6, "points": [[620, 150]], "text": "cache"}]}
QUESTION = "Is the cache in the right place?"


@unittest.skipUnless(SKETCH_FILE.is_file(), f"the sketch window file is not at {SKETCH_FILE} (set CORVIN_SKETCH_SURFACE)")
class SketchWindowSharingE2E(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.homes = {}
        for name in ("a", "b"):
            home = self.root / name
            for d in ("global/auth", "global/forge", "global/console/sessions"):
                (home / "tenants" / "_default" / d).mkdir(parents=True, exist_ok=True)
            self.homes[name] = home
        env = patch.dict(os.environ, {"CORVIN_HOME": str(self.homes["a"]), "CORVIN_TENANT_ID": "_default"})
        env.start()
        self.addCleanup(env.stop)
        # every writer must land in the install's own chain (tenant_audit_chain), so no file redirect
        os.environ.pop("VOICE_AUDIT_PATH", None)
        os.environ.pop("FORGE_ROOT", None)
        from corvin_console import auth as _auth
        import corvin_console.routes.ide_surfaces as ide_surfaces
        import corvin_console.routes.learning as learning
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.include_router(ide_surfaces.router, prefix="/v1/console")
        app.include_router(learning.router, prefix="/v1/console")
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

    # ---- helpers -------------------------------------------------------------------------------------------------
    def _on(self, name: str):
        """Act as install `name`: its home is the one every route of this process resolves."""
        os.environ["CORVIN_HOME"] = str(self.homes[name])
        return self.clients.get(name)

    def _import(self, name: str, file_obj, *, sha=None):
        c = self._on(name)
        prev = c.post("/v1/console/ide/surfaces/import", json={"file": file_obj, "mode": "preview"})
        self.assertEqual(prev.status_code, 200, prev.text)
        p = prev.json()["preview"]
        conf = c.post("/v1/console/ide/surfaces/import",
                      json={"file": file_obj, "mode": "confirm", "sha256": sha or p["sha256"]})
        return p, conf

    def _chain(self, name: str) -> list:
        """The install's chain, located by the canonical resolver (never a hand-composed path)."""
        self._on(name)
        from core.paths import tenant_audit_chain  # noqa: PLC0415
        path = Path(tenant_audit_chain("_default"))
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ---- the connected flow ----------------------------------------------------------------------------------------
    def test_sketch_window_export_file_import_invoke_audit_and_learning(self):
        shipped = json.loads(SKETCH_FILE.read_text(encoding="utf-8"))

        # 1. install A imports the window shipped in the Marketplace; the preview shows everything it does
        prev, conf = self._import("a", shipped)
        self.assertEqual(conf.status_code, 200, conf.text)
        self.assertIn("tool", prev["elements"], "the preview shows the sketch tool element")
        self.assertEqual(prev["actions"][0]["kind"], "chat_prompt")
        self.assertIn("{{drawing}}", prev["actions"][0]["template"], "the preview shows the exact prompt template")
        pid = conf.json()["plugin_id"]
        self.assertEqual(pid, "surface-sketch_window")
        a = self._on("a")
        listed = a.get("/v1/console/ide/surfaces").json()["surfaces"]
        self.assertEqual([s["plugin_id"] for s in listed], [pid])
        self.assertEqual(listed[0]["plugin_type"], "surface")
        self.assertNotIn("template", json.dumps(listed[0]["actions"]), "the template stays on the server")

        # 2. A exports it; the file goes to disk as a person would save it
        exp = a.get(f"/v1/console/ide/surfaces/{pid}/export")
        self.assertEqual(exp.status_code, 200, exp.text)
        self.assertIn("sketch_window.corvin-surface.json", exp.headers["content-disposition"])
        out = self.root / "shared" / "sketch_window.corvin-surface.json"
        out.parent.mkdir()
        out.write_bytes(exp.content)
        text = out.read_text(encoding="utf-8")
        exported = json.loads(text)
        for private in ("fp-a", "grades", "settings", "tenant", str(self.homes["a"])):
            self.assertNotIn(private, text, f"the shared file carries no {private!r}")
        self.assertEqual(exported["requires"]["tools"], [{"name": "sketch", "version": ">=2"}])

        # 3. install B imports THAT file from disk (real hash check); nothing of A is visible to B before
        b = self._on("b")
        self.assertEqual(b.get("/v1/console/ide/surfaces").json()["surfaces"], [])
        prev_b, conf_b = self._import("b", out.read_text(encoding="utf-8"))
        self.assertEqual(conf_b.status_code, 200, conf_b.text)
        self.assertEqual(prev_b["sha256"], exported["integrity"]["sha256"])
        b = self._on("b")
        listed_b = b.get("/v1/console/ide/surfaces").json()["surfaces"]
        self.assertEqual([(s["plugin_id"], s["plugin_type"], s["origin"]) for s in listed_b],
                         [(pid, "surface", "community")])

        # 4. B invokes the window with a real drawing: audit record first, then the learning run, then the prompt
        before = len(self._chain("b"))
        inv = b.post(f"/v1/console/ide/surfaces/{pid}/invoke",
                     json={"action": "explain", "values": {"drawing": DRAWING, "question": QUESTION}})
        self.assertEqual(inv.status_code, 200, inv.text)
        r = inv.json()
        self.assertTrue(r["run_id"])
        self.assertEqual(r["learning_skill"], f"surface.{pid}")
        self.assertIn("a sketch (1 arrow, 1 rect, 1 text; labels: cache)", r["prompt"])
        self.assertIn(QUESTION, r["prompt"])
        new = self._chain("b")[before:]
        i_invoke = next(i for i, x in enumerate(new) if "ide.surface.invoke" in json.dumps(x))
        i_run = next(i for i, x in enumerate(new) if x.get("event_type") == "learning.skill_executed"
                     and x["details"].get("skill_id") == f"surface.{pid}" and x["details"].get("audit_ref") == r["audit_ref"])
        self.assertLess(i_invoke, i_run, "the audit record is written BEFORE the learning run")
        self.assertNotIn(QUESTION, json.dumps(new), "no input text in the audit chain")
        self.assertNotIn("cache", json.dumps(new[i_invoke]), "no drawing label in the invoke record")

        # 5. the run is rated through the existing skill rating route (ADR-0534 gate) and counted
        time.sleep(0.01)
        rate = b.post(f"/v1/console/skills/surface.{pid}/rating", json={"rating": 5, "task_id": r["run_id"]})
        self.assertEqual(rate.status_code, 200, rate.text)
        self.assertEqual(rate.json()["feedback_stats"]["sample_count"], 1)

        # 6. A still lists only its own window; A's chain holds the lifecycle and sharing records, never content
        a = self._on("a")
        self.assertEqual([x["plugin_id"] for x in a.get("/v1/console/ide/surfaces").json()["surfaces"]], [pid])
        a_chain = json.dumps(self._chain("a"))
        for ev in ("plugin.ide_surface.registered", "plugin.ide_surface.enabled", "plugin.ide_surface.imported",
                   "plugin.ide_surface.exported"):
            self.assertIn(ev, a_chain)
        self.assertNotIn("Draw what you mean", a_chain, "no window text in the audit chain")

    def test_importing_a_newer_file_replaces_the_installed_window(self):
        """An update (same surface.id, new hash) is shown as one in the preview and replaces the enabled window."""
        shipped = json.loads(SKETCH_FILE.read_text(encoding="utf-8"))
        _p, conf = self._import("a", shipped)
        self.assertEqual(conf.status_code, 200, conf.text)
        from corvin_plugins import surface_pack
        newer = json.loads(json.dumps(shipped))
        newer["surface"]["title"] = "Sketch an idea (v2)"
        newer.pop("integrity")
        newer["integrity"] = {"sha256": surface_pack.digest(newer)}
        prev, conf2 = self._import("a", newer)
        self.assertEqual(prev["update_of"], "1.0.0", "the preview says it replaces the installed version")
        self.assertEqual(conf2.status_code, 200, conf2.text)
        self.assertTrue(conf2.json()["updated"])
        a = self._on("a")
        listed = a.get("/v1/console/ide/surfaces").json()["surfaces"]
        self.assertEqual([(s["plugin_id"], s["title"]) for s in listed], [("surface-sketch_window", "Sketch an idea (v2)")])

    def test_sharing_refusals(self):
        shipped = json.loads(SKETCH_FILE.read_text(encoding="utf-8"))
        # a confirm with another hash than the preview installs nothing
        _p, conf = self._import("b", shipped, sha="0" * 64)
        self.assertEqual(conf.status_code, 409)
        b = self._on("b")
        self.assertEqual(b.get("/v1/console/ide/surfaces").json()["surfaces"], [])
        # an edited file fails its own integrity hash
        edited = json.loads(json.dumps(shipped))
        edited["surface"]["title"] = "Edited after sealing"
        res = b.post("/v1/console/ide/surfaces/import", json={"file": edited, "mode": "preview"})
        self.assertEqual(res.status_code, 422)
        self.assertIn("integrity.sha256 does not match", json.dumps(res.json()))
        # a frame window with a change-tier IDE action is refused, every error named
        from corvin_plugins import surface_pack
        bad = json.loads(json.dumps(shipped))
        bad["surface"]["content"] = {"kind": "frame", "src": "https://example.invalid"}
        bad["surface"]["ide_actions"] = ["edit.replace"]
        bad.pop("integrity")
        bad["integrity"] = {"sha256": surface_pack.digest(bad)}
        res = b.post("/v1/console/ide/surfaces/import", json={"file": bad, "mode": "preview"})
        self.assertEqual(res.status_code, 422)
        errs = json.dumps(res.json())
        self.assertIn("frame", errs)
        self.assertIn("edit.replace", errs)
        self.assertIn("plugin.ide_surface.import_refused", json.dumps(self._chain("b")))


if __name__ == "__main__":
    unittest.main()
