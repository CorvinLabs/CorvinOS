"""Side chats (ADR-2363, T-0649, CONCEPT-0150) over the real console routes.

A main chat owns at most one side chat (its idea board). Side chats are outside the 50-chat cap: creating
one never evicts anything, the cap counts and evicts main chats only, and a side chat is deleted together
with its main chat - on an explicit delete and on an eviction. Recorded in the audit trail as the existing
``chat.session.create`` / ``chat.session.delete`` actions (``trigger`` "side" / "cascade"), never content.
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


class SideSessionsE2E(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        tid = "_default"
        th = self.home / "tenants" / tid
        for d in ("global/auth", "global/forge", "global/console/sessions"):
            (th / d).mkdir(parents=True, exist_ok=True)
        env = patch.dict(os.environ, {"CORVIN_HOME": str(self.home), "CORVIN_TENANT_ID": tid,
                                      "VOICE_AUDIT_PATH": str(self.home / "audit.jsonl")})
        env.start()
        self.addCleanup(env.stop)
        from corvin_console import auth as _auth, chat_runtime as cr
        import corvin_console.routes.chat as chat_routes
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.cr, self.tid = cr, tid
        rec = _auth.create_session(tenant_id=tid, token_fingerprint="fp")
        csrf = _auth.derive_csrf_token(rec.csrf_secret, rec.sid)
        app = FastAPI()
        app.include_router(chat_routes.router, prefix="/v1/console")
        self.c = TestClient(app)
        self.c.cookies.set("corvin_console_sid", rec.sid)
        self.c.headers.update({"X-CSRF-Token": csrf})

    # ---- helpers -------------------------------------------------------------------------------------
    def _new(self, **body):
        r = self.c.post("/v1/console/chat/sessions", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["session"]

    def _list(self):
        return self.c.get("/v1/console/chat/sessions").json()["sessions"]

    def _mains(self, n):
        out = []
        for i in range(n):
            out.append(self._new(title=f"main {i}")["sid"])
            time.sleep(0.002)                    # distinct last_active_at: the oldest is well defined
        return out

    def _audit(self):
        recs = []
        for p in self.home.rglob("audit.jsonl"):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
        return recs

    # ---- the cases -----------------------------------------------------------------------------------
    def test_1_a_side_chat_at_the_cap_evicts_nothing(self):
        mains = self._mains(50)
        side = self._new(kind="side", parent_sid=mains[0])
        listed = self._list()
        self.assertEqual(len(listed), 51)
        self.assertEqual({s["sid"] for s in listed if s["kind"] == "main"}, set(mains))
        self.assertEqual(side["kind"], "side")
        self.assertEqual(side["parent_sid"], mains[0])
        self.assertTrue(self.cr._workdir(self.tid, side["sid"]).is_dir())
        # recorded as a create with trigger "side", no title or other content
        creates = [r for r in self._audit() if json.dumps(r).find(side["sid"]) >= 0 and "chat.session.create" in json.dumps(r)]
        self.assertTrue(creates, "the side chat's creation is audited")
        self.assertIn('"side"', json.dumps(creates[-1]))

    def test_2_one_side_chat_per_main_chat(self):
        main = self._new(title="m")["sid"]
        a = self._new(kind="side", parent_sid=main)
        r = self.c.post("/v1/console/chat/sessions", json={"kind": "side", "parent_sid": main})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["session"]["sid"], a["sid"])
        self.assertTrue(r.json().get("existing"))
        self.assertEqual(sum(1 for s in self._list() if s["kind"] == "side"), 1)
        # and at the function, past the route's shortcut
        self.assertEqual(self.cr.create_session(self.tid, kind="side", parent_sid=main).sid, a["sid"])

    def test_3_eviction_at_the_cap_takes_the_oldest_main_chat_with_its_side_chat_only(self):
        mains = self._mains(50)
        oldest_side = self._new(kind="side", parent_sid=mains[0])["sid"]
        other_side = self._new(kind="side", parent_sid=mains[5])["sid"]
        # the side chats are newer than every main chat: a cap that counted them, or chose by age among all
        # chats, would pick a different victim
        newcomer = self._new(title="51st main")["sid"]
        sids = {s["sid"] for s in self._list()}
        self.assertNotIn(mains[0], sids, "the oldest idle main chat was evicted")
        self.assertNotIn(oldest_side, sids, "and its side chat with it")
        self.assertIn(other_side, sids, "no other side chat was touched")
        self.assertIn(newcomer, sids)
        self.assertEqual(sum(1 for s in self._list() if s["kind"] == "main"), 50)
        self.assertFalse(self.cr._workdir(self.tid, oldest_side).exists())

    def test_4_deleting_a_main_chat_deletes_its_side_chat(self):
        main = self._new(title="m")["sid"]
        side = self._new(kind="side", parent_sid=main)["sid"]
        self.cr._append_turn(self.cr.get_session(self.tid, side), "user", [{"kind": "text", "text": "an idea"}])
        self.assertTrue(self.cr._turns_path(self.tid, side).exists())
        r = self.c.delete(f"/v1/console/chat/sessions/{main}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["cascaded"], [side])
        self.assertEqual(self._list(), [])
        self.assertFalse(self.cr._turns_path(self.tid, side).exists())
        self.assertFalse(self.cr._meta_path(self.tid, side).exists())
        self.assertFalse(self.cr._workdir(self.tid, side).exists())
        deletes = [r for r in self._audit() if "chat.session.delete" in json.dumps(r)]
        self.assertTrue(any(side in json.dumps(r) and "cascade" in json.dumps(r) for r in deletes), "the cascaded delete is audited")
        self.assertFalse(any("an idea" in json.dumps(r) for r in self._audit()), "no content in the audit trail")

    def test_4b_deleting_the_side_chat_leaves_the_main_chat(self):
        main = self._new(title="m")["sid"]
        side = self._new(kind="side", parent_sid=main)["sid"]
        self.assertEqual(self.c.delete(f"/v1/console/chat/sessions/{side}").json()["cascaded"], [])
        self.assertEqual([s["sid"] for s in self._list()], [main])

    def test_5_old_meta_files_load_as_main_and_bad_parents_are_refused(self):
        main = self._new(title="m")["sid"]
        meta = json.loads(self.cr._meta_path(self.tid, main).read_text(encoding="utf-8"))
        self.assertNotIn("kind", meta, "a main chat's meta keeps its old shape")
        self.assertEqual(self.cr.get_session(self.tid, main).kind, "main")
        side = self._new(kind="side", parent_sid=main)["sid"]
        side_meta = json.loads(self.cr._meta_path(self.tid, side).read_text(encoding="utf-8"))
        self.assertEqual((side_meta["kind"], side_meta["parent_sid"]), ("side", main))
        # a half-written side marker (no parent) is a main chat, never an orphan side chat
        side_meta.pop("parent_sid")
        self.cr._write_meta(self.cr._meta_path(self.tid, side), side_meta)
        self.assertEqual(self.cr.get_session(self.tid, side).kind, "main")
        # refused: unknown parent, a side chat as parent, parent_sid on a main chat, an unknown kind
        self.assertEqual(self.c.post("/v1/console/chat/sessions", json={"kind": "side", "parent_sid": "nosuchchat123"}).status_code, 404)
        other = self._new(title="o")["sid"]
        side2 = self._new(kind="side", parent_sid=other)["sid"]
        self.assertEqual(self.c.post("/v1/console/chat/sessions", json={"kind": "side", "parent_sid": side2}).status_code, 404)
        self.assertEqual(self.c.post("/v1/console/chat/sessions", json={"parent_sid": other}).status_code, 422)
        self.assertEqual(self.c.post("/v1/console/chat/sessions", json={"kind": "board"}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
