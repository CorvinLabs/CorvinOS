"""T-0002: Child Safety is never "on" where its hooks cannot run.

Each engine without native hooks (Codex, OpenCode, Copilot) is covered twice: enabling is
refused with a reason the parent sees, and - when protection was switched on under Claude Code
and the engine changed later - a real bridge turn through ``adapter.process_one`` is refused
before any engine runs.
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
for _p in (REPO, REPO / "corvin_operator" / "forge", REPO / "corvin_operator" / "bridges" / "shared"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

HOOKLESS = ["codex_cli", "opencode", "copilot_cli"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "tenants" / "_default" / "global" / "forge").mkdir(parents=True)
    monkeypatch.setenv("CORVIN_HOME", str(h))
    monkeypatch.setenv("CORVIN_TENANT_ID", "_default")
    monkeypatch.setenv("VOICE_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("CORVIN_OS_ENGINE", raising=False)
    from core.child_safety import service
    service._tokens.clear()
    return h


def _set_engine(home: Path, engine: str) -> None:
    (home / "tenants" / "_default" / "tenant.corvin.yaml").write_text(
        f"spec:\n  default_engine: {engine}\n", encoding="utf-8")


@pytest.mark.parametrize("engine", HOOKLESS)
def test_setup_is_refused_with_a_visible_reason(home, engine):
    from core.child_safety import service, state
    _set_engine(home, engine)
    with pytest.raises(state.StateError) as e:
        service.setup("_default", "Sommer-2026!", "novice")
    assert engine in str(e.value) and "Claude Code" in str(e.value)
    assert state.load("_default")["configured"] is False       # nothing half-set-up


def test_setup_works_on_claude_code(home):
    from core.child_safety import service
    _set_engine(home, "claude_code")
    assert service.setup("_default", "Sommer-2026!", "novice")["recovery_code"]


@pytest.mark.parametrize("engine", HOOKLESS)
def test_turning_protection_back_on_is_refused(home, engine):
    from core.child_safety import service, state
    service.setup("_default", "Sommer-2026!", "novice")
    service.set_config("_default", enabled=False)
    _set_engine(home, engine)
    with pytest.raises(state.StateError):
        service.set_config("_default", enabled=True)
    assert state.load("_default")["enabled"] is False
    service.set_config("_default", profile="teen_10_15")      # other changes still allowed


def test_unknown_engine_counts_as_hookless():
    from core.child_safety import engines
    assert engines.engine_has_hooks("claude_code") and engines.engine_has_hooks("")
    assert not engines.engine_has_hooks("some_future_engine")


@pytest.mark.parametrize("engine", HOOKLESS)
def test_bridge_turn_on_a_hookless_engine_is_refused(home, tmp_path, monkeypatch, engine):
    from core.child_safety import service
    service.setup("_default", "Sommer-2026!", "novice")       # set up under Claude Code ...
    monkeypatch.setenv("CORVIN_OS_ENGINE", engine)            # ... engine switched afterwards
    dirs = {k: tmp_path / k for k in ("inbox", "outbox", "processed", "bridges")}
    for d in dirs.values():
        d.mkdir()
    for k, v in {"ADAPTER_INBOX": dirs["inbox"], "ADAPTER_OUTBOX": dirs["outbox"],
                 "ADAPTER_PROCESSED": dirs["processed"], "ADAPTER_BRIDGES_DIR": dirs["bridges"]}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setenv("ADAPTER_ROUTING_MODE", "off")
    monkeypatch.setenv("ADAPTER_DISABLE_VOICE", "1")
    monkeypatch.delenv("ADAPTER_FAKE_CLAUDE", raising=False)   # the real dispatch, no fake engine
    sys.modules.pop("adapter", None)
    adapter = importlib.import_module("adapter")
    try:
        f = dirs["inbox"] / "e1.json"
        f.write_text(json.dumps({"id": "e1", "channel": "discord", "from": "kid", "chat_id": "c1",
                                 "text": "hello", "ts": time.time()}), encoding="utf-8")
        adapter.process_one(f, settings={"whitelist": ["kid"]})
    finally:
        sys.modules.pop("adapter", None)
    sent = " ".join(json.loads(p.read_text(encoding="utf-8")).get("text", "")
                    for p in sorted(dirs["outbox"].glob("*.json")))
    assert "Child Safety is on" in sent and engine in sent
