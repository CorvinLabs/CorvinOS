"""The chat-spoken model pin reaches ``--model`` on both surfaces.

Bridge: the real ``adapter.py`` process reads real inbox envelopes (fake claude, argv dumped).
Console: the real ``stream_turn`` spawns a claude-shaped subprocess; its argv is recorded.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SHARED = _REPO / "corvin_operator" / "bridges" / "shared"
for _p in (_REPO, _REPO / "core" / "console", _SHARED, _SHARED / "tests", _REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_chat_turn_usage_stream_e2e import _replay, _sandbox  # noqa: E402


def _model_of(argv: list) -> "str | None":
    return argv[argv.index("--model") + 1] if "--model" in argv else None


def test_bridge_pin_once_then_session_then_auto(tmp_path, monkeypatch):
    _sandbox(tmp_path, monkeypatch)
    channel = f"pintest{uuid.uuid4().hex[:6]}"
    channel_dir = _SHARED.parent / channel
    inbox, outbox, done = (tmp_path / n for n in ("inbox", "outbox", "processed"))
    for d in (inbox, outbox, done, channel_dir):
        d.mkdir()
    (channel_dir / "settings.json").write_text("{}", encoding="utf-8")
    dump = tmp_path / "args.jsonl"
    env = dict(os.environ, ADAPTER_INBOX=str(inbox), ADAPTER_OUTBOX=str(outbox),
               ADAPTER_PROCESSED=str(done), ADAPTER_FAKE_CLAUDE="1", ADAPTER_FAKE_DELAY="0.05",
               ADAPTER_FAKE_ARGS_DUMP=str(dump), ADAPTER_POLL_INTERVAL="0.1",
               ADAPTER_DISABLE_VOICE="1", BRIDGE_PROGRESS_UPDATES="0")
    log = (tmp_path / "adapter.log").open("w")
    proc = subprocess.Popen([sys.executable, str(_SHARED / "adapter.py")], env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    sent = 0

    def send(text: str) -> None:
        nonlocal sent
        sent += 1
        (inbox / f"{sent:02d}.json").write_text(json.dumps(
            {"id": f"{sent:02d}", "channel": channel, "chat_id": "c1", "from": "c1",
             "text": text}), encoding="utf-8")
        deadline = time.monotonic() + 60
        while len(list(done.glob("*.json"))) < sent:
            assert time.monotonic() < deadline, (tmp_path / "adapter.log").read_text()[-3000:]
            time.sleep(0.05)

    def models() -> list:
        return [_model_of(json.loads(x)["args"]) for x in dump.read_text().splitlines()]

    try:
        send("nutze opus für diese Aufgabe")
        send("Hallo, wie geht es dir?")
        send("Hallo, wie geht es dir?")
        send("nutze haiku: prüfe das ADR")
        send("nutze sonnet")
        send("prüfe das ADR 0001 gründlich")
        send("prüfe das ADR 0001 gründlich")
        send("automatisch")
        send("prüfe das ADR 0001 gründlich")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        log.close()
        shutil.rmtree(channel_dir)

    once, routed, with_task, s1, s2, auto = models()
    assert "opus" in once
    assert "opus" not in (routed or ""), "a once pin must not outlive its turn"
    assert "haiku" in with_task
    assert "sonnet" in s1 and "sonnet" in s2, "a session pin beats the complexity routing"
    assert "opus" in auto, "after 'automatisch' the classifier routes ADR work again"


def test_console_pin_reaches_the_cli(tmp_path, monkeypatch):
    _sandbox(tmp_path, monkeypatch)
    _replay(tmp_path, monkeypatch, [json.dumps(x) for x in (
        {"type": "system", "subtype": "init", "session_id": "pin", "model": "claude-opus-5-5"},
        {"type": "assistant", "session_id": "pin",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "pin"})])
    spawned: list[list] = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        if "stream-json" in argv:
            spawned.append(list(argv))
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    from corvin_console import chat_runtime as cr
    sess = cr.create_session("_default")

    def turn(text: str) -> list[dict]:
        async def run():
            return [ev async for ev in cr.stream_turn(sess, text)]
        return asyncio.run(run())

    events = turn("nutze haiku für diese Session")
    assert "haiku" in next(e["text"] for e in events if e["type"] == "result")
    assert not spawned, "the directive itself spends no model turn"
    turn("prüfe das ADR 0001 gründlich")
    turn("automatisch")
    turn("prüfe das ADR 0001 gründlich")
    assert "haiku" in _model_of(spawned[0])
    assert "opus" in _model_of(spawned[-1])

    # The pin's own replies name /model: the dispatcher in front of the turn must let it through.
    from corvin_console import slash_commands
    for text in ("/model haiku", "/model auto"):
        assert slash_commands.handle(text, tier=None, tenant_id="_default", fingerprint="t",
                                     session_key=sess.sid, configured_engine="claude_code") is None
    before = len(spawned)
    assert "haiku" in next(e["text"] for e in turn("/model haiku") if e["type"] == "result")
    assert len(spawned) == before
