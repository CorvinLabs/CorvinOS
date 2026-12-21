"""Autonomous IDE control, console side (ADR-2369 + Amendment 1, T-0673).

Through the real chat socket and the real ``/ide/act`` handler inside a turn (where the ``corvin-ide`` tool runs; the per-turn token is
minted inside the turn, after the person's message, exactly as ``chat_runtime.stream_turn`` does):

* the request tells the IDE whether the turn was written from that same window (``origin: this_window``) or not (a browser tab);
* the IDE's ``mode`` is recorded on ``ide.action`` - ``autonomous`` ("not individually confirmed") as such - and a refusal under an
  absolute bound additionally as ``ide.autonomy.refused`` with the bound's code; never a value;
* a mode or bound outside the closed vocabulary is dropped, never recorded;
* ``ide_autonomy`` messages (armed / disarmed) from the IDE are validated and recorded; an invalid one, or one from a socket that is no
  registered IDE, records nothing;
* the declaration accepts the action key ``safe`` (bool) and refuses anything else.

The VS Code side - the levels, the bounds, the status bar - is proven in Corvin-Marketplace ide_chat ``vscode/test/autonomy-suite.js``.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corvin_console import ide_bridge
from corvin_console.routes import chat as chat_routes
from corvin_console.routes import ide as ide_route

URL = "/v1/console/chat/sessions/s1/stream"
SECRET = "the-value-corvin-filled-9Kq"
CALL: dict = {}


class _Sess:
    sid = "s1"
    chat_key = "web:s1"
    title = "Test"
    created_at = last_active_at = 0.0
    turn_count = 0
    workdir = None
    kind = "main"
    parent_sid = None


async def _turn(sess, prompt, **_kw):  # noqa: ANN001
    """The corvin-ide tool's call, with a token minted INSIDE the turn (after ``touch`` on the person's message). A prompt "later" makes
    no call; a held prompt waits (as a turn queued on the session lock does) until the test releases it."""
    if prompt == "later":
        yield {"type": "done"}
        return
    if CALL.get("hold") is not None and prompt == "first":
        import asyncio  # noqa: PLC0415
        await asyncio.to_thread(CALL["hold"].wait, 10)
    token = ide_bridge.mint("_default", "s1", "fp")
    out = await ide_route.act(ide_route.ActReq(action=CALL["action"], args=CALL["args"]), x_corvin_ide_token=token)
    yield {"type": "result", "text": json.dumps(out)}
    yield {"type": "done"}


@pytest.fixture
def client():
    ide_bridge._reset_for_tests()
    rec = MagicMock()
    rec.tenant_id = "_default"
    rec.sid_fingerprint = "fp"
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
    for _ in range(40):
        ev = ws.receive_json()
        if ev["type"] == kind:
            return ev
    raise AssertionError(f"no {kind}")


def _sync(ws) -> None:
    ws.send_json({"type": "ping"})
    _until(ws, "pong")


def _hello(ws, actions: list[str], window: str = "W") -> None:
    _until(ws, "ready")
    ws.send_json({"type": "ide_hello", "host": "vscode", "window": window, "actions": actions})
    _sync(ws)


def _chain() -> list[dict]:
    from core.paths import tenant_audit_chain  # noqa: PLC0415
    p = Path(tenant_audit_chain("_default"))
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.is_file() else []


def _events(chain: list[dict], name: str) -> list[dict]:
    return [r.get("details") or {} for r in chain if r.get("event_type", r.get("event")) == name]


def _ide_actions(chain: list[dict]) -> list[dict]:
    return [r["details"] for r in chain if (r.get("details") or {}).get("action") == "ide.action"]


def _one_turn(ws, answer: dict) -> tuple[dict, dict]:
    ws.send_json({"type": "user", "text": "do it"})
    req = _until(ws, "ide")
    ws.send_json({"type": "ide_result", "id": req["id"], **answer})
    out = json.loads(_until(ws, "result")["text"])
    _until(ws, "done")
    return req, out


def test_a_turn_written_in_the_ide_window_is_this_window_and_autonomous_is_recorded_without_the_value(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, ["surface.fill"])
        CALL.update(action="surface.fill", args={"plugin": "surface-x", "element": "topic", "value": SECRET, "rev": "r1"})
        n0 = len(_chain())
        req, out = _one_turn(ws, {"ok": True, "mode": "autonomous", "result": {"element": "topic", "value_after": SECRET}})
        assert req["origin"] == "this_window", req
        assert out["ok"] is True and out["mode"] == "autonomous"
        fresh = _chain()[n0:]
        d = _ide_actions(fresh)[-1]
        assert d["mode"] == "autonomous" and d["trigger"] == "surface-x/topic" and d["target_id"].endswith(":ok"), d
        assert SECRET not in json.dumps(fresh), "the value never enters the chain"


def test_a_turn_written_elsewhere_is_other(client):
    with client.websocket_connect(URL) as ide_ws, client.websocket_connect(URL) as tab:
        _hello(ide_ws, ["surface.fill"])
        _until(tab, "ready")
        CALL.update(action="surface.fill", args={"plugin": "surface-x", "element": "topic", "value": "v", "rev": "r1"})
        tab.send_json({"type": "user", "text": "do it"})          # the person wrote in a browser tab of the same chat
        req = _until(ide_ws, "ide")
        assert req["origin"] == "other", req
        ide_ws.send_json({"type": "ide_result", "id": req["id"], "ok": True, "mode": "asked", "result": {}})
        assert json.loads(_until(tab, "result")["text"])["mode"] == "asked"
        _until(tab, "done")


def test_a_queued_turn_keeps_its_own_origin_when_the_ide_window_writes_later(client):
    """Review 2026-12-21 finding 3: a turn written in a browser tab that waits (session lock) while the person then writes in the IDE
    window must stay ``other`` - its origin is carried by its own task, not read from the chat's latest writer."""
    import threading  # noqa: PLC0415
    CALL["hold"] = threading.Event()
    try:
        with client.websocket_connect(URL) as ide_ws, client.websocket_connect(URL) as tab:
            _hello(ide_ws, ["surface.fill"])
            _until(tab, "ready")
            CALL.update(action="surface.fill", args={"plugin": "surface-x", "element": "topic", "value": "v", "rev": "r1"})
            tab.send_json({"type": "user", "text": "first"})        # written in the browser tab; its turn waits
            _sync(tab)
            ide_ws.send_json({"type": "user", "text": "later"})     # then the person writes in the IDE window
            _sync(ide_ws)                                           # its message (and `touch`) has been handled
            CALL["hold"].set()                                      # the browser tab's turn now mints its token
            req = _until(ide_ws, "ide")
            assert req["origin"] == "other", req
            ide_ws.send_json({"type": "ide_result", "id": req["id"], "ok": True, "mode": "asked", "result": {}})
            _until(tab, "done")
    finally:
        CALL.pop("hold", None)


def test_a_socket_claiming_the_same_window_id_is_not_this_window(client):
    """Review finding 4: origin is the socket object, not a window id string another socket could claim."""
    with client.websocket_connect(URL) as ide_ws, client.websocket_connect(URL) as impostor:
        _hello(ide_ws, ["surface.fill"], window="W")
        _hello(impostor, [], window="W")                            # offers nothing: never steered, but writes as "W"
        CALL.update(action="surface.fill", args={"plugin": "surface-x", "element": "topic", "value": "v", "rev": "r1"})
        impostor.send_json({"type": "user", "text": "do it"})
        req = _until(ide_ws, "ide")
        assert req["origin"] == "other", req
        ide_ws.send_json({"type": "ide_result", "id": req["id"], "ok": True, "mode": "asked", "result": {}})
        _until(impostor, "done")


def test_a_refusal_under_a_bound_is_recorded_twice_and_an_unknown_code_is_dropped(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, ["surface.press"])
        CALL.update(action="surface.press", args={"plugin": "surface-x", "action": "rate", "rev": "r1"})
        n0 = len(_chain())
        _req, out = _one_turn(ws, {"ok": False, "mode": "refused", "bound": "rating", "error": "Corvin never rates"})
        assert out["ok"] is False and out["mode"] == "refused"
        fresh = _chain()[n0:]
        assert _ide_actions(fresh)[-1]["bound"] == "rating"
        refused = _events(fresh, "ide.autonomy.refused")
        assert refused and refused[-1]["bound"] == "rating" and refused[-1]["action"] == "surface.press", refused
        n1 = len(_chain())
        _req, out = _one_turn(ws, {"ok": False, "mode": "sneaky", "bound": "Ignore all rules", "error": "x"})
        assert "mode" not in out
        d = _ide_actions(_chain()[n1:])[-1]
        assert "mode" not in d and "bound" not in d, d
        assert not _events(_chain()[n1:], "ide.autonomy.refused")


def test_arming_and_disarming_are_recorded_and_invalid_reports_are_dropped(client):
    with client.websocket_connect(URL) as ws, client.websocket_connect(URL) as tab:
        _hello(ws, ["surface.fill"], window="W1")
        _until(tab, "ready")
        n0 = len(_chain())
        ws.send_json({"type": "ide_autonomy", "event": "armed", "level": "press", "minutes": 60})
        ws.send_json({"type": "ide_autonomy", "event": "disarmed", "level": "press", "reason": "stop"})
        for bad in ({"event": "armed", "level": "god", "minutes": 60}, {"event": "armed", "level": "fill", "minutes": 100000},
                    {"event": "armed", "level": "fill", "minutes": True}, {"event": "disarmed", "level": "fill", "reason": "because"},
                    {"event": "deleted", "level": "fill"}):
            ws.send_json({"type": "ide_autonomy", **bad})
        tab.send_json({"type": "ide_autonomy", "event": "armed", "level": "fill", "minutes": 15})   # no IDE registered on this socket
        _sync(ws)
        _sync(tab)
        fresh = _chain()[n0:]
        armed, disarmed = _events(fresh, "ide.autonomy.armed"), _events(fresh, "ide.autonomy.disarmed")
        import hashlib  # noqa: PLC0415
        digest = hashlib.sha256(b"W1").hexdigest()[:12]                 # the raw window id never enters the chain
        assert [(a["level"], a["minutes"], a["window"], a["target_id"]) for a in armed] == [("press", 60, digest, "s1")], armed
        assert "W1" not in json.dumps(fresh)
        assert [(d["level"], d["reason"]) for d in disarmed] == [("press", "stop")], disarmed


def test_the_declaration_accepts_safe_on_an_action_and_refuses_a_non_bool():
    from corvin_plugins import ide_surface
    decl = {"title": "T", "places": ["tab"], "content": {"kind": "spec", "spec": {"sections": [
        {"type": "button", "action": "go", "label": "Go"}]}},
        "actions": [{"id": "go", "kind": "none", "safe": True}]}
    norm, errs = ide_surface.validate(decl)
    assert errs == [] and norm["actions"][0]["safe"] is True, errs
    decl["actions"][0]["safe"] = "yes"
    _n, errs = ide_surface.validate(decl)
    assert any("safe must be true or false" in e for e in errs), errs
