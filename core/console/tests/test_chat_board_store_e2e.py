"""The idea board of a chat (ADR-2364, T-0652, CONCEPT-0150) over the real console routes.

The board is a dot-file in the session workdir behind GET/PUT /v1/console/chat/sessions/{sid}/board: a round trip,
every limit refused without touching the stored board, gone with the chat, a planted symlink never followed, never
reported as an artifact, and audited without content.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BOARD = {"version": 1, "cards": [
    {"id": "c1", "kind": "note", "text": "cache the parsed rows?", "order": 0},
    {"id": "c2", "kind": "drawing", "ref": "attachments/sketch-1.png", "order": 1},
    {"id": "c3", "kind": "message", "ref": "turn:4", "text": "the answer about retries", "order": 2},
]}


class BoardStoreE2E(unittest.TestCase):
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
        self.sid = self.c.post("/v1/console/chat/sessions", json={"title": "ideas"}).json()["session"]["sid"]
        self.url = f"/v1/console/chat/sessions/{self.sid}/board"
        self.file = self.cr._workdir(tid, self.sid) / ".corvin-board.json"

    def _put(self, body):
        return self.c.put(self.url, content=body if isinstance(body, (bytes, str)) else json.dumps(body),
                          headers={"Content-Type": "application/json"})

    def test_1_round_trip_and_the_file_in_the_workdir(self):
        self.assertEqual(self.c.get(self.url).json()["board"], {"version": 1, "cards": []}, "no board yet: an empty one")
        r = self._put(BOARD)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["cards"], 3)
        self.assertEqual(self.c.get(self.url).json()["board"], BOARD)
        self.assertTrue(self.file.is_file())
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), BOARD)
        self.assertEqual(oct(self.file.stat().st_mode & 0o777), oct(0o600), "written with mkstemp's private mode")
        self.assertEqual([p.name for p in self.file.parent.glob(".corvin-board.*.tmp")], [], "no temp file left")
        # audited without content
        recs = [l for p in self.home.rglob("audit.jsonl") for l in p.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any("chat.board.write" in l for l in recs), "the write is audited")
        self.assertFalse(any("cache the parsed rows" in l or "sketch-1.png" in l for l in recs), "no card text or file name in the audit")

    def test_2_limits_and_bad_boards_are_refused_and_change_nothing(self):
        self.assertEqual(self._put(BOARD).status_code, 200)
        before = self.file.read_bytes()
        big = {"version": 1, "cards": [{"id": f"n{i}", "kind": "note", "text": "x" * 2000, "order": i} for i in range(150)]}
        bad = [
            big,                                                                          # over 256 KB
            {"version": 1, "cards": [], "extra": 1},                                       # unknown field
            {"version": 2, "cards": []},
            {"version": 1, "cards": [{"id": "a", "kind": "poster", "order": 0}]},          # card kind outside the list
            {"version": 1, "cards": [{"id": "a", "kind": "note", "order": 0, "secret": 1}]},
            {"version": 1, "cards": [{"id": "a", "kind": "note", "order": 0}, {"id": "a", "kind": "note", "order": 1}]},
            {"version": 1, "cards": [{"id": "a", "kind": "note", "order": 0, "ref": "../../etc/passwd"}]},
            {"version": 1, "cards": [{"id": "a", "kind": "note", "order": 0, "text": "y" * 2001}]},
        ]
        for b in bad:
            r = self._put(b)
            self.assertEqual(r.status_code, 422, (r.status_code, r.text[:200]))
        self.assertEqual(self._put(b"{not json").status_code, 422)
        errs = self._put({"version": 3, "cards": [{"id": "a", "kind": "x", "order": "1"}]}).json()["detail"]
        for want in ("version must be 1", "kind must be one of", "order must be an integer"):
            self.assertIn(want, errs, "every error is named at once")
        self.assertEqual(self.file.read_bytes(), before, "the stored board is unchanged")

    def test_3_the_board_goes_with_the_chat(self):
        self.assertEqual(self._put(BOARD).status_code, 200)
        self.assertEqual(self.c.delete(f"/v1/console/chat/sessions/{self.sid}").status_code, 200)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.c.get(self.url).status_code, 404)
        self.assertEqual(self._put(BOARD).status_code, 404)

    def test_4_a_planted_symlink_is_never_followed(self):
        secret = self.home / "outside.json"
        secret.write_text(json.dumps(BOARD), encoding="utf-8")
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.symlink_to(secret)
        self.assertEqual(self.c.get(self.url).json()["board"], {"version": 1, "cards": []}, "read: the link is not followed")
        self.assertEqual(self._put({"version": 1, "cards": []}).status_code, 200)
        self.assertFalse(self.file.is_symlink(), "write: the link itself is replaced")
        self.assertEqual(json.loads(secret.read_text(encoding="utf-8")), BOARD, "the link's target is untouched")

    def test_5_an_invalid_file_reads_as_an_empty_board(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text('{"version": 1, "cards": [{"id": "a", "kind": "rocket", "order": 0}]}', encoding="utf-8")
        self.assertEqual(self.c.get(self.url).json()["board"], {"version": 1, "cards": []})

    def test_6_the_board_is_never_reported_as_a_turn_artifact(self):
        wd = self.cr._workdir(self.tid, self.sid)
        before = set(wd.rglob("*"))
        self.assertEqual(self._put(BOARD).status_code, 200)
        (wd / "outputs").mkdir(exist_ok=True)
        (wd / "outputs" / "real.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        parts, _ = self.cr._scan_turn_artifacts(wd, before)        # the OS turn's own artifact scan
        names = [p["name"] for p in parts]
        self.assertIn("real.png", names, "positive control: the scan sees new files")
        self.assertNotIn(".corvin-board.json", names)


if __name__ == "__main__":
    unittest.main()
