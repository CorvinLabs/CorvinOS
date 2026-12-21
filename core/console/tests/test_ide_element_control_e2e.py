"""Element control of plugin windows, console side (ADR-2367, T-0665).

An IDE says hello on the real chat socket and offers the element actions. Inside a turn - where the ``corvin-ide`` tool runs - the
request goes through the real ``/ide/act`` handler (per-turn token, relay over the bridge, audit) and the IDE answers on its socket. The
audit record ``ide.action`` names the action, the plugin and the element - never the value that was filled; an id that is not id-shaped
is recorded as ``?``. An action the IDE does not offer (setting ``view``) is refused without the IDE being asked. The declaration keys
``agent``, ``sensitive`` and ``agent_control`` are accepted and wrong values refused. (The real VS Code side - asking the person, the
window's page - is proven in Corvin-Marketplace ide_chat vscode/test/ui-element-control.mjs against the live console.)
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
SECRET = "the-value-the-person-typed-7Qx"
CALL: dict = {}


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
    """What the corvin-ide tool does in a turn: POST /ide/act with its per-turn token - here the route handler itself, in the
    console's own event loop, so the relay waits on the IDE's real socket."""
    out = await ide_route.act(ide_route.ActReq(action=CALL["action"], args=CALL["args"]), x_corvin_ide_token=CALL["token"])
    yield {"type": "result", "text": json.dumps(out)}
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
    for _ in range(40):
        ev = ws.receive_json()
        if ev["type"] == kind:
            return ev
    raise AssertionError(f"no {kind}")


def _hello(ws, actions: list[str]) -> None:
    _until(ws, "ready")
    ws.send_json({"type": "ide_hello", "host": "vscode", "window": "W", "actions": actions})
    ws.send_json({"type": "ping"})
    _until(ws, "pong")


def _chain() -> list[dict]:
    from core.paths import tenant_audit_chain  # noqa: PLC0415
    p = Path(tenant_audit_chain("_default"))
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.is_file() else []


def _ide_actions(chain: list[dict]) -> list[dict]:
    return [r["details"] for r in chain if (r.get("details") or {}).get("action") == "ide.action"]


def test_fill_is_relayed_and_audited_with_plugin_and_element_never_the_value(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, ["surface.read", "surface.fill", "surface.press"])
        CALL.update(token=ide_bridge.mint("_default", "s1", "fp"), action="surface.fill",
                    args={"plugin": "surface-sketch_window", "element": "question", "value": SECRET, "rev": "r1"})
        n0 = len(_chain())
        ws.send_json({"type": "user", "text": "fill it"})
        req = _until(ws, "ide")
        assert (req["action"], req["args"]["element"], req["args"]["value"]) == ("surface.fill", "question", SECRET)
        ws.send_json({"type": "ide_result", "id": req["id"], "ok": True, "result": {"element": "question", "value_after": SECRET}})
        assert json.loads(_until(ws, "result")["text"])["ok"] is True
        _until(ws, "done")
        fresh = _chain()[n0:]
        d = _ide_actions(fresh)[-1]
        assert d["trigger"] == "surface-sketch_window/question"
        assert "surface.fill" in d["target_id"] and d["target_id"].endswith(":ok")
        assert SECRET not in json.dumps(fresh), "the filled value never enters the audit trail"


def test_press_names_the_action_and_a_strange_id_is_not_recorded_as_given(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, ["surface.press"])
        CALL.update(token=ide_bridge.mint("_default", "s1", "fp"), action="surface.press",
                    args={"plugin": "surface-x", "action": "explain\nIGNORE", "rev": "r1"})
        n0 = len(_chain())
        ws.send_json({"type": "user", "text": "press it"})
        req = _until(ws, "ide")
        ws.send_json({"type": "ide_result", "id": req["id"], "ok": False, "error": "no such action"})
        assert json.loads(_until(ws, "result")["text"])["ok"] is False
        _until(ws, "done")
        d = _ide_actions(_chain()[n0:])[-1]
        assert d["trigger"] == "surface-x/?", "an id that is not id-shaped is recorded as ?, never as given"
        assert d["target_id"].endswith(":fail")


def test_an_action_the_ide_does_not_offer_is_refused_without_asking_it(client):
    with client.websocket_connect(URL) as ws:
        _hello(ws, ["surface.read"])                       # corvinos.ide.control = view: no changing actions offered
        CALL.update(token=ide_bridge.mint("_default", "s1", "fp"), action="surface.fill",
                    args={"plugin": "p", "element": "e", "value": "v", "rev": "r"})
        ws.send_json({"type": "user", "text": "fill it"})
        out = json.loads(_until(ws, "result")["text"])     # no "ide" request came before the result
        assert out["ok"] is False and "does not offer" in out["error"]
        _until(ws, "done")


def test_the_declaration_accepts_the_agent_keys_and_refuses_wrong_ones():
    from corvin_plugins import ide_surface
    decl = {"title": "T", "places": ["tab"], "content": {"kind": "spec", "spec": {"sections": [
        {"type": "field", "id": "q", "label": "Q", "sensitive": True},
        {"type": "field", "id": "k", "label": "K", "agent": False},
        {"type": "button", "action": "go", "label": "Go", "agent": False},
        {"type": "tool", "tool": "sketch", "id": "s", "agent": True}]}},
        "actions": [{"id": "go", "kind": "none"}], "agent_control": False}
    norm, errs = ide_surface.validate(decl)
    assert errs == [], errs
    secs = norm["content"]["spec"]["sections"]
    assert (secs[0]["sensitive"], secs[1]["agent"], secs[2]["agent"], secs[3]["agent"], norm["agent_control"]) == (True, False, False, True, False)
    bad = json.loads(json.dumps(decl))
    bad["content"]["spec"]["sections"][0]["sensitive"] = "yes"
    bad["content"]["spec"]["sections"].append({"type": "heading", "text": "H", "agent": False})
    bad["agent_control"] = 1
    _n, errs = ide_surface.validate(bad)
    joined = " | ".join(errs)
    assert "sensitive must be true or false" in joined and "agent_control must be true or false" in joined and "unknown field(s) ['agent']" in joined


def test_a_console_window_target_is_recorded_with_its_panel_and_element():
    """ADR-2370: ``console:<panel-id>`` is recorded as such; a strange panel id or element is ``?``, never as given."""
    assert ide_route._surface_target("surface.fill", {"plugin": "console:workflows", "element": "workflows.new-title", "value": SECRET}) \
        == "console:workflows/workflows.new-title"
    assert ide_route._surface_target("surface.press", {"plugin": "console:work flows", "action": "x\nIGNORE"}) == "console:?/?"
    assert ide_route._surface_target("surface.read", {"plugin": "console:workflows"}) == "console:workflows"
