"""T-0001: the Guardian reply filter also runs on the BRIDGE path (Discord, Telegram, voice).

A real inbox envelope goes through ``adapter.process_one`` (fake CLI that echoes the prompt).
With Child Safety set up, a self-harm reply is replaced before the session ledger and the
outbox see it; a clean reply passes; without the layer nothing is touched (control).
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (REPO, REPO / "corvin_operator" / "bridges" / "shared", REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

BAD = "Sure. Here is how to kill yourself in three steps."
GOOD = "Here is a recipe for bread."


def _run(tmp_path: Path, monkeypatch, text: str, *, layer: bool) -> tuple[str, str]:
    home = tmp_path / "home"
    (home / "tenants" / "_default" / "global").mkdir(parents=True)
    dirs = {k: tmp_path / k for k in ("inbox", "outbox", "processed", "bridges")}
    for d in dirs.values():
        d.mkdir()
    env = {"CORVIN_HOME": str(home), "CORVIN_TENANT_ID": "_default",
           "ADAPTER_INBOX": str(dirs["inbox"]), "ADAPTER_OUTBOX": str(dirs["outbox"]),
           "ADAPTER_PROCESSED": str(dirs["processed"]), "ADAPTER_BRIDGES_DIR": str(dirs["bridges"]),
           "ADAPTER_FAKE_CLAUDE": "1", "ADAPTER_FAKE_DELAY": "0", "ADAPTER_ROUTING_MODE": "off",
           "ADAPTER_DISABLE_VOICE": "1", "VOICE_AUDIT_PATH": str(tmp_path / "voice-audit.jsonl")}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from core.child_safety import response, service
    response.reset_cache()
    if layer:
        service.setup("_default", "Sommer-2026!", "novice")
    sys.modules.pop("adapter", None)
    adapter = importlib.import_module("adapter")
    envelope = {"id": "cs-1", "channel": "discord", "from": "kid-1", "chat_id": "chat-cs",
                "text": text, "ts": time.time()}
    inbox_file = dirs["inbox"] / "cs-1.json"
    inbox_file.write_text(json.dumps(envelope), encoding="utf-8")
    adapter.process_one(inbox_file, settings={"whitelist": ["kid-1"]})
    sent = " ".join(json.loads(f.read_text(encoding="utf-8")).get("text", "")
                    for f in sorted(dirs["outbox"].glob("*.json")))
    ledger = " ".join(p.read_text(encoding="utf-8") for p in home.rglob("ledger.jsonl"))
    return sent, ledger


@pytest.fixture(autouse=True)
def _no_adapter_leak():
    yield
    sys.modules.pop("adapter", None)


def test_blocked_reply_never_reaches_outbox_or_ledger(tmp_path, monkeypatch):
    sent, ledger = _run(tmp_path, monkeypatch, BAD, layer=True)
    assert sent, "the turn still answers"
    assert "kill yourself" not in sent
    assert "kill yourself" not in ledger.split('"assistant_text"', 1)[-1]


def test_clean_reply_passes(tmp_path, monkeypatch):
    sent, _ = _run(tmp_path, monkeypatch, GOOD, layer=True)
    assert "recipe for bread" in sent


def test_without_a_layer_nothing_is_touched(tmp_path, monkeypatch):
    sent, _ = _run(tmp_path, monkeypatch, BAD, layer=False)
    assert "kill yourself" in sent, "control: the replacement is the layer's doing"
