"""IDE control over the real chat socket: hello -> the turn's tool asks -> the IDE answers, mid-turn; an ended socket frees the chat."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corvin_console import ide_bridge
from corvin_console.routes import chat as chat_routes
from corvin_console.routes import ide as ide_route

URL = "/v1/console/chat/sessions/s1/stream"


class _Sess:
    sid = "s1"
    chat_key = "web:s1"
    title = "Test"
    created_at = last_active_at = 0.0
    turn_count = 0
    workdir = None
    kind = "main"           # ADR-2363: a session is a main or a side chat
    parent_sid = None


async def _turn(sess, prompt, **_kw):  # noqa: ANN001
    """What the corvin-ide MCP tool does inside a turn: ask the bridge, report the answer."""
    out = await ide_bridge.request("_default", "s1", "file.read", {"path": "a.py"}, timeout_s=10)
    yield {"type": "result", "text": str(out)}
    yield {"type": "done"}


@pytest.fixture
def client():
    ide_bridge._reset_for_tests()
    rec = MagicMock()
    rec.tenant_id = "_default"
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/v1/console")
    app.include_router(ide_route.router, prefix="/v1/console")
    with (
        patch("corvin_console.routes._compute_license_gate.enforce_chat_turns", lambda *a, **k: None),
        patch.object(chat_routes.session_auth, "load_session", return_value=rec),
        patch.object(chat_routes.chat_runtime, "get_session", return_value=_Sess()),
        patch.object(chat_routes.chat_runtime, "stream_turn", _turn),
    ):
        c = TestClient(app)
        c.cookies.set("corvin_console_sid", "valid-sid")
        yield c
    ide_bridge._reset_for_tests()


def _until(ws, kind: str) -> dict:
    for _ in range(20):
        ev = ws.receive_json()
        if ev["type"] == kind:
            return ev
    raise AssertionError(f"no {kind}")


def _hello(ws, window: str) -> None:
    _until(ws, "ready")
    ws.send_json({"type": "ide_hello", "host": "vscode", "window": window, "actions": ["file.read"]})
    ws.send_json({"type": "ping"})
    _until(ws, "pong")       # the hello was handled


def test_a_turn_asks_the_ide_and_gets_its_answer_mid_turn(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, "A")
        token = ide_bridge.mint("_default", "s1", "fp")
        assert client.get("/v1/console/ide/status", headers={"X-Corvin-Ide-Token": token}).json() == {"connected": True, "actions": ["file.read"]}
        ws.send_json({"type": "user", "text": "read it"})
        req = _until(ws, "ide")
        assert (req["action"], req["args"]) == ("file.read", {"path": "a.py"})
        ws.send_json({"type": "ide_hello", "host": "vscode", "window": "A", "actions": ["file.read", "ide.info"]})     # setting changed meanwhile
        ws.send_json({"type": "ide_result", "id": req["id"], "ok": True, "result": {"text": "hello"}})
        assert "hello" in _until(ws, "result")["text"]
        _until(ws, "done")
        assert ide_bridge.actions_of("_default", "s1") == ["file.read", "ide.info"]
    assert not ide_bridge.connected("_default", "s1"), "a closed socket leaves nothing behind"


def test_with_two_windows_the_one_written_from_is_asked(client):
    with client.websocket_connect(URL) as a, client.websocket_connect(URL) as b:
        _hello(a, "A")
        _hello(b, "B")
        a.send_json({"type": "user", "text": "read it"})
        req = _until(a, "ide")
        a.send_json({"type": "ide_result", "id": req["id"], "ok": True, "result": "from A"})
        assert "from A" in _until(a, "result")["text"]
