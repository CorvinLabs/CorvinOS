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
