"""IDE control broker: tokens, per-chat routing, only-the-asked-socket-answers, disconnect frees waiters."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corvin_console import ide_bridge
from corvin_console.routes import ide as ide_route


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, m: dict) -> None:
        self.sent.append(m)


@pytest.fixture(autouse=True)
def _clean():
    ide_bridge._reset_for_tests()
    yield
    ide_bridge._reset_for_tests()


def test_token_roundtrip_and_expiry():
    t = ide_bridge.mint("t", "s1", "fp")
    assert ide_bridge.verify(t) == ("t", "s1", "fp")
    assert ide_bridge.verify("nope") is None and ide_bridge.verify("") is None
    assert ide_bridge.verify(ide_bridge.mint("t", "s1", "fp", ttl_s=-1)) is None


def test_request_without_ide_or_unoffered_action():
    assert not asyncio.run(ide_bridge.request("t", "s1", "file.read"))["ok"]
    ide_bridge.register("t", "s1", FakeWs(), ["file.read"], "vscode")
    out = asyncio.run(ide_bridge.request("t", "s1", "terminal.run", {"command": "ls"}))
    assert not out["ok"] and "file.read" in out["error"]


def test_answer_only_from_the_asked_socket():
    async def go():
        ws, other = FakeWs(), FakeWs()
        ide_bridge.register("t", "s1", ws, ["file.read"], "vscode")
        task = asyncio.create_task(ide_bridge.request("t", "s1", "file.read", {"path": "a"}, timeout_s=5))
        await asyncio.sleep(0.05)
        req = ws.sent[0]
        assert req["type"] == "ide" and req["action"] == "file.read"
        assert not ide_bridge.resolve("t", "s1", other, {"id": req["id"], "ok": True, "result": "evil"})
        assert not ide_bridge.resolve("t", "s2", ws, {"id": req["id"], "ok": True, "result": "evil"})
        assert ide_bridge.resolve("t", "s1", ws, {"id": req["id"], "ok": True, "result": "text"})
        return await task
    assert asyncio.run(go()) == {"ok": True, "result": "text"}


def test_disconnect_fails_waiter():
    async def go():
        ws = FakeWs()
        ide_bridge.register("t", "s1", ws, ["file.read"], "vscode")
        task = asyncio.create_task(ide_bridge.request("t", "s1", "file.read", {}, timeout_s=5))
        await asyncio.sleep(0.05)
        ide_bridge.unregister("t", "s1", ws)
        return await task
    out = asyncio.run(go())
    assert not out["ok"] and "disconnected" in out["error"]
    assert not ide_bridge.connected("t", "s1")


def test_timeout():
    ide_bridge.register("t", "s1", FakeWs(), ["file.read"], "vscode")
    out = asyncio.run(ide_bridge.request("t", "s1", "file.read", {}, timeout_s=0.1))
    assert not out["ok"] and "in time" in out["error"]


def test_route_requires_token_and_stays_in_its_chat():
    app = FastAPI()
    app.include_router(ide_route.router, prefix="/v1/console")
    c = TestClient(app)
    assert c.get("/v1/console/ide/status").status_code == 401
    assert c.post("/v1/console/ide/act", json={"action": "file.read"}, headers={"X-Corvin-Ide-Token": "bad"}).status_code == 401
    ide_bridge.register("t", "s1", FakeWs(), ["file.read"], "vscode")
    h = {"X-Corvin-Ide-Token": ide_bridge.mint("t", "s1", "fp")}
    assert c.get("/v1/console/ide/status", headers=h).json() == {"connected": True, "actions": ["file.read"]}
    h2 = {"X-Corvin-Ide-Token": ide_bridge.mint("t", "s2", "fp")}   # another chat: no IDE there
    assert c.get("/v1/console/ide/status", headers=h2).json()["connected"] is False
    out = c.post("/v1/console/ide/act", json={"action": "terminal.run"}, headers=h2).json()
    assert out["ok"] is False


def test_hello_again_mid_request_keeps_the_request_and_a_disconnect_still_frees_it():
    async def go(then):
        ws = FakeWs()
        ide_bridge.register("t", "s1", ws, ["file.read"], "vscode")
        task = asyncio.create_task(ide_bridge.request("t", "s1", "file.read", {}, timeout_s=2))
        await asyncio.sleep(0.05)
        ide_bridge.register("t", "s1", ws, ["file.read", "ide.info"], "vscode")
        then(ws)
        return await task
    out = asyncio.run(go(lambda ws: ide_bridge.unregister("t", "s1", ws)))
    assert "disconnected" in out["error"], "not a timeout: the waiter is freed at once"
    out = asyncio.run(go(lambda ws: ide_bridge.resolve("t", "s1", ws, {"id": ws.sent[0]["id"], "ok": True, "result": 1})))
    assert out == {"ok": True, "result": 1}


def test_two_windows_on_one_chat():
    async def asked(*windows):
        before = [len(w.sent) for w in windows]
        await ide_bridge.request("t", "s1", "ide.info", {}, timeout_s=0.05)
        return [len(w.sent) - b for w, b in zip(windows, before)]
    a, b = FakeWs(), FakeWs()
    ide_bridge.register("t", "s1", a, ["ide.info"], "vscode")
    ide_bridge.register("t", "s1", b, ["ide.info"], "vscode")
    assert asyncio.run(asked(a, b)) == [0, 1], "the newest window"
    ide_bridge.touch("t", "s1", a)
    assert asyncio.run(asked(a, b)) == [1, 0], "the window the person wrote from"
    ide_bridge.unregister("t", "s1", a)
    assert asyncio.run(asked(a, b)) == [0, 0], "never the other project's window in its place"
    ide_bridge.touch("t", "s1", FakeWs())      # written from a browser tab: whichever IDE is there
    assert asyncio.run(asked(a, b)) == [0, 1]


def test_the_window_written_from_stays_the_target_across_reconnects():
    async def target():
        for w in (a, b, a2, b2):
            w.sent.clear()
        await ide_bridge.request("t", "s1", "ide.info", {}, timeout_s=0.05)
        return [n for n, w in (("a", a), ("b", b), ("a2", a2), ("b2", b2)) if w.sent]
    a, b, a2, b2 = FakeWs(), FakeWs(), FakeWs(), FakeWs()
    ide_bridge.register("t", "s1", a, ["ide.info"], "vscode", "A")
    ide_bridge.register("t", "s1", b, ["ide.info"], "vscode", "B")
    ide_bridge.touch("t", "s1", a)
    ide_bridge.unregister("t", "s1", b)
    ide_bridge.register("t", "s1", b2, ["ide.info"], "vscode", "B")
    assert asyncio.run(target()) == ["a"], "B reconnecting does not take over"
    ide_bridge.unregister("t", "s1", a)
    ide_bridge.register("t", "s1", a2, ["ide.info"], "vscode", "A")
    assert asyncio.run(target()) == ["a2"]


def test_control_switched_off_is_not_connected():
    ws = FakeWs()
    ide_bridge.register("t", "s1", ws, ["ide.info"], "vscode")
    ide_bridge.register("t", "s1", ws, [], "vscode")
    assert not ide_bridge.connected("t", "s1") and ide_bridge.actions_of("t", "s1") == []
