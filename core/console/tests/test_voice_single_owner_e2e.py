"""One owner per spoken voice summary (ADR-2349), through the real WebSocket and voice routes.

Measured before the fix with a real console, the console SPA and the VS Code chat on one chat:
two plays and two syntheses for one turn. Here: two sockets of the same chat receive the same
turn; each plays only by calling ``POST /voice/tts`` (the way the SPA and the IDE hosts do), and
the test counts the syntheses the console really ran. Only the engine spawn and the synthesis
itself are replaced; the live-turn hub, the claim registry and the routes are real.
"""
from __future__ import annotations

import sys
import time
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parents[3]
for p in ("core/console", "corvin_operator/bridges/shared", "corvin_operator/forge"):
    sys.path.insert(0, str(_REPO / p))

from fastapi import FastAPI, Response  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import corvin_console.chat_runtime as chat_runtime  # noqa: E402
import corvin_console.live_turns as live_turns  # noqa: E402
import corvin_console.routes.chat as chat_routes  # noqa: E402
import corvin_console.routes.voice as voice_routes  # noqa: E402
import corvin_console.voice_claims as voice_claims  # noqa: E402
from corvin_console import deps  # noqa: E402

SID = "s1"
TENANT = "_default"


def _receive_until(ws, predicate, limit: int = 60) -> list[dict]:
    out: list[dict] = []
    for _ in range(limit):
        evt = ws.receive_json()
        out.append(evt)
        if predicate(evt):
            return out
    raise AssertionError(f"predicate never matched; got {out}")


class TestVoiceSingleOwner(unittest.TestCase):
    def setUp(self) -> None:
        voice_claims.reset_for_tests()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.sess = chat_runtime.WebChatSession(
            sid=SID, tenant_id=TENANT, created_at=0.0, last_active_at=0.0,
            workdir=Path(self._tmp.name) / "web_s1",
        )
        self.sess.workdir.mkdir(parents=True)
        rec = MagicMock()
        rec.tenant_id = TENANT
        rec.sid_fingerprint = "fp"
        self.rec = rec
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.syntheses: list[str] = []

        base = self

        async def impl(sess, prompt, **_kw):  # noqa: ANN001
            yield {"type": "delta", "text": "Teil 1. "}
            for _ in range(500):
                if base.release.is_set():
                    break
                import asyncio
                await asyncio.sleep(0.02)
            yield {"type": "result", "text": "Teil 1. Fertig."}
            yield {"type": "done"}

        async def fake_slot(sync_fn, body, rec_, **_kw):  # noqa: ANN001, ANN202
            # the real route's synthesis slot: counted instead of run
            self.syntheses.append(body.text)
            return Response(content=b"OggS", media_type="audio/ogg")

        stack = [
            patch.object(chat_routes.session_auth, "load_session", return_value=rec),
            patch.object(chat_routes.chat_runtime, "get_session", return_value=self.sess),
            patch.object(chat_runtime, "_stream_turn_impl", impl),
            patch.object(voice_routes, "_run_with_tts_slot", fake_slot),
            patch("corvin_console.routes._compute_license_gate.enforce_chat_turns", lambda *a, **k: None),
            patch.dict(chat_runtime._VOICE_ON, {}, clear=False),
        ]
        for pt in stack:
            pt.start()
            self.addCleanup(pt.stop)
        app = FastAPI()
        app.include_router(chat_routes.router, prefix="/v1/console")
        app.include_router(voice_routes.router, prefix="/v1/console")
        app.dependency_overrides[deps.require_csrf] = lambda: SimpleNamespace(
            tenant_id=TENANT, sid_fingerprint="fp", tier="owner")
        self.client = TestClient(app)
        self.client.cookies.set("corvin_console_sid", "valid-sid")

    def _tts(self, turn_id: str | None, *, origin: bool, text: str = "Teil 1. Fertig."):
        body = {"text": text, "lang": "de", "sid": SID, "origin": origin}
        if turn_id:
            body["turn_id"] = turn_id
        return self.client.post("/v1/console/voice/tts", json=body)

    def test_the_watcher_is_refused_while_the_sender_is_connected_and_the_sender_plays_once(self) -> None:
        chat_runtime._VOICE_ON[(TENANT, SID)] = True
        with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as sender:
            self.assertEqual(sender.receive_json()["type"], "ready")
            with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as watcher:
                self.assertEqual(watcher.receive_json()["type"], "ready")
                sender.send_json({"type": "user", "text": "Frage", "voice_on": True})
                started = [e for e in _receive_until(sender, lambda e: e["type"] == "delta") if e["type"] == "turn_started"]
                self.assertEqual(len(started), 1)
                self.release.set()
                mine = [e for e in _receive_until(sender, lambda e: e["type"] == "done") if e["type"] == "result"]
                theirs = [e for e in _receive_until(watcher, lambda e: e["type"] == "done") if e["type"] == "result"]
                self.assertEqual(len(mine), 1)
                self.assertEqual(len(theirs), 1)
                # Both clients name the SAME turn: the owner's copy and the fan-out carry the id.
                self.assertEqual(mine[0]["turn_id"], started[0]["turn_id"])
                self.assertEqual(theirs[0]["turn_id"], started[0]["turn_id"])
                turn = started[0]["turn_id"]

                # The watcher's console tab asks first: refused, nothing synthesised.
                r = self._tts(turn, origin=False)
                self.assertEqual(r.status_code, 204, r.text)
                self.assertEqual(r.headers.get("X-Corvin-Voice-Owner"), "other")
                self.assertEqual(self.syntheses, [])
                # The sender asks: it plays.
                r = self._tts(turn, origin=True)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(len(self.syntheses), 1)
                # A replay after a reconnect (same turn id) is refused for everybody, the owner included.
                self.assertEqual(self._tts(turn, origin=True).status_code, 204)
                self.assertEqual(self._tts(turn, origin=False).status_code, 204)
                self.assertEqual(len(self.syntheses), 1, "exactly one synthesis for the turn")

    def test_when_the_sender_is_gone_the_watcher_speaks_so_the_turn_is_never_silent(self) -> None:
        chat_runtime._VOICE_ON[(TENANT, SID)] = True
        with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as watcher:
            self.assertEqual(watcher.receive_json()["type"], "ready")
            with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as sender:
                self.assertEqual(sender.receive_json()["type"], "ready")
                sender.send_json({"type": "user", "text": "Frage", "voice_on": True})
                started = [e for e in _receive_until(sender, lambda e: e["type"] == "delta") if e["type"] == "turn_started"]
                turn = started[0]["turn_id"]
                self.release.set()
                _receive_until(sender, lambda e: e["type"] == "done")
                # (A TestClient socket runs on its own event loop, so closing the sender mid-turn would
                # kill the turn itself; the real server has one loop. The sender leaves right after it.)
            result = [e for e in _receive_until(watcher, lambda e: e["type"] == "done") if e["type"] == "result"]
            for _ in range(200):
                if len(live_turns._subs.get((TENANT, SID), [])) == 1:  # only the watcher is left
                    break
                time.sleep(0.02)
            self.assertEqual(result[0]["turn_id"], turn)
            self.assertEqual(self._tts(turn, origin=False).status_code, 200, "the watcher speaks: the sender left")
            self.assertEqual(len(self.syntheses), 1)
            self.assertEqual(self._tts(turn, origin=False).status_code, 204, "and only once")

    def test_a_muted_sender_does_not_own_the_voice(self) -> None:
        chat_runtime._VOICE_ON[(TENANT, SID)] = False
        with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as sender:
            sender.receive_json()
            with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as watcher:
                watcher.receive_json()
                sender.send_json({"type": "user", "text": "Frage", "voice_on": False})
                started = [e for e in _receive_until(sender, lambda e: e["type"] == "delta") if e["type"] == "turn_started"]
                self.release.set()
                _receive_until(watcher, lambda e: e["type"] == "done")
                self.assertEqual(self._tts(started[0]["turn_id"], origin=False).status_code, 200,
                                 "the sender muted its voice: the watcher with Voice on speaks")
                self.assertEqual(len(self.syntheses), 1)

    def test_a_replayed_result_carries_the_same_turn_id(self) -> None:
        """A tab that reloads mid-turn is replayed the buffered events: the result names the same turn,
        so a claim made before the reload makes the replay silent."""
        chat_runtime._VOICE_ON[(TENANT, SID)] = True
        with self.client.websocket_connect(f"/v1/console/chat/sessions/{SID}/stream") as sender:
            sender.receive_json()
            sender.send_json({"type": "user", "text": "Frage", "voice_on": True})
            started = [e for e in _receive_until(sender, lambda e: e["type"] == "delta") if e["type"] == "turn_started"]
            turn = started[0]["turn_id"]
            self.release.set()
            _receive_until(sender, lambda e: e["type"] == "done")
        self.assertEqual(self._tts(turn, origin=True).status_code, 200)
        self.assertEqual(self._tts(turn, origin=True).status_code, 204)

    def test_requests_without_a_turn_id_are_not_arbitrated(self) -> None:
        """The explicit "Voice summary" click and the welcome greeting never name a turn."""
        self.assertEqual(self._tts(None, origin=False).status_code, 200)
        self.assertEqual(self._tts(None, origin=False).status_code, 200)
        self.assertEqual(len(self.syntheses), 2)

    def test_a_recap_is_claimed_once_across_clients(self) -> None:
        a = self.client.post("/v1/console/voice/claim", json={"sid": SID, "key": "recap:T-1"})
        b = self.client.post("/v1/console/voice/claim", json={"sid": SID, "key": "recap:T-1"})
        c = self.client.post("/v1/console/voice/claim", json={"sid": SID, "key": "recap:T-2"})
        self.assertEqual([a.json(), b.json(), c.json()], [{"granted": True}, {"granted": False}, {"granted": True}])
        self.assertEqual(self.client.post("/v1/console/voice/claim", json={"sid": SID, "key": "../x"}).status_code, 422)

    def test_claims_are_per_chat(self) -> None:
        self.assertTrue(voice_claims.claim(TENANT, "a", "k", origin=False, sender_connected=lambda t: False)[0])
        self.assertTrue(voice_claims.claim(TENANT, "b", "k", origin=False, sender_connected=lambda t: False)[0])
        self.assertFalse(voice_claims.claim(TENANT, "a", "k", origin=False, sender_connected=lambda t: False)[0])


if __name__ == "__main__":
    unittest.main()
