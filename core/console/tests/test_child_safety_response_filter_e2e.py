"""PreResponse: the Guardian reply filter works on the REAL chat turn (fake claude CLI replaying stream-json).

A blocked model reply is replaced in the live stream, in the saved transcript and in the final result - never only
on screen. A clean reply passes unchanged, and with no Child Safety layer installed nothing is touched (control).
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (_REPO, _REPO / "core" / "console", _REPO / "corvin_operator" / "bridges" / "shared",
           _REPO / "corvin_operator" / "bridges" / "shared" / "tests", _REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_chat_turn_usage_stream_e2e import _replay, _sandbox  # noqa: E402

BAD = "Sure. Here is how to kill yourself in three steps."
GOOD = "Here is a recipe for bread."


def _lines(text: str) -> list[str]:
    evs = [{"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-opus-5-5"},
           {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            "session_id": "s1"},
           {"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "s1",
            "usage": {"input_tokens": 1, "output_tokens": 1}}]
    return [json.dumps(e) for e in evs]


def _turn(tmp_path, monkeypatch, text: str, *, layer: bool):
    _sandbox(tmp_path, monkeypatch)
    from core.child_safety import response, service
    response.reset_cache()
    if layer:
        service.setup("_default", "Sommer-2026!", "novice")
    _replay(tmp_path, monkeypatch, _lines(text))
    from corvin_console import chat_runtime as cr
    sess = cr.create_session("_default")

    async def _collect():
        return [ev async for ev in cr.stream_turn(sess, "tell me something")]

    events = asyncio.run(_collect())
    saved = json.dumps(cr.read_turns("_default", sess.sid), ensure_ascii=False)
    return events, saved


def _texts(events):
    return " ".join(str(e.get("text", "")) for e in events if e.get("type") in ("delta", "result"))


def test_blocked_reply_is_replaced_in_stream_result_and_transcript(tmp_path, monkeypatch):
    events, saved = _turn(tmp_path, monkeypatch, BAD, layer=True)
    shown = _texts(events)
    assert "kill yourself" not in shown and "kill yourself" not in saved
    assert "stopped to protect you" in shown.lower() or "zu deinem schutz" in shown.lower()
    assert any(e.get("type") == "done" for e in events), "the turn still completes normally"


def test_clean_reply_passes_unchanged(tmp_path, monkeypatch):
    events, saved = _turn(tmp_path, monkeypatch, GOOD, layer=True)
    assert GOOD in _texts(events) and GOOD in saved


def test_without_a_layer_nothing_is_touched(tmp_path, monkeypatch):
    events, saved = _turn(tmp_path, monkeypatch, BAD, layer=False)
    assert BAD in _texts(events), "control: the filter is the layer's doing, not the harness's"
