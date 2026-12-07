"""A torn turn-log line that is still valid JSON must not break the ledger render.

Field report 2026-11-29..12-06 (Windows host): six ``session_ledger.append_failed``
with ``record_kind: render, reason: AttributeError`` on channel web. A line such as
``null`` or ``42`` (a torn write after an unclean exit) passed ``read_turns`` --
it only skipped undecodable lines -- and ``records_from_turn_log`` called ``.get``
on it, so the WHOLE history render failed and nothing was re-supplied. The test
goes through the console's real reader and the shared renderer.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"))

import session_ledger as sl  # noqa: E402
from corvin_console import chat_runtime  # noqa: E402

_LINES = [
    '{"role": "user", "ts": 1, "parts": [{"kind": "text", "text": "first question"}]}',
    '{"role": "assistant", "ts": 2, "parts": [{"kind": "text", "text": "first answer"}]}',
    "null",
    "42",
    '["role", "user"]',
    '{"role": "user", "ts": 3, "parts": [{"kind": "text", "text": "second question"}]}',
    '{"role": "assistant", "ts": 4, "parts": [{"kind": "text", "text": "second answer"}]}',
]


def test_read_turns_drops_non_object_lines(tmp_path, monkeypatch):
    path = tmp_path / "s.turns.jsonl"
    path.write_text("\n".join(_LINES) + "\n", encoding="utf-8")
    monkeypatch.setattr(chat_runtime, "_turns_path", lambda tenant_id, sid: path)
    turns = chat_runtime.read_turns("_default", "s")
    assert len(turns) == 4 and all(isinstance(t, dict) for t in turns)


def test_render_survives_a_torn_line(tmp_path, monkeypatch):
    failures: list[dict] = []
    monkeypatch.setattr(sl, "_audit", lambda event, **kw: failures.append({"event": event, **kw})
                        if event == "session_ledger.append_failed" else None)
    import json
    turns = [json.loads(line) for line in _LINES]   # the renderer's own guard, no reader filter
    workdir = tmp_path / "wd"
    workdir.mkdir()
    block = sl.render_turn_log_context(turns, workdir, resumed=False, channel="web",
                                       chat_key="c", tenant_id="_default")
    assert not failures, failures
    assert "first question" in block and "second answer" in block
