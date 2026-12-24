"""Unit tests for the agent-board-inbox drain (CONCEPT-0150 T-0656 extension, ADR-2364).

A Forge-sandboxed tool (``assistant.board_sketch``) has no network access, so it appends a pending
card to ``agent_board_inbox.jsonl`` in the session's workdir instead of calling the board's PUT
route directly. ``drain_agent_board_inbox`` (called from ``GET .../board``) merges those pending
entries into the real board and clears the inbox - proven here directly against
``core.console.corvin_console.chat_runtime``, without needing the sandboxed tool itself (that part
is exercised manually via a real ``forge_exec`` call, same as the canvas agent-draw path).
"""
from __future__ import annotations

import json
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os  # noqa: E402


def _tenant_id() -> str:
    return f"boardtest{uuid.uuid4().hex[:8]}"


def test_drain_merges_pending_drawing_card_and_clears_inbox(monkeypatch, tmp_path):
    os.environ["CORVIN_HOME"] = str(tmp_path / "corvin_home")
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)

    from corvin_console import chat_runtime

    sess = chat_runtime.create_session(tid, title="Main", kind="main")
    side = chat_runtime.create_session(tid, title="Side", kind="side", parent_sid=sess.sid)

    inbox = side.workdir / chat_runtime.AGENT_BOARD_INBOX_FILE
    inbox.parent.mkdir(parents=True, exist_ok=True)
    (side.workdir / "attachments").mkdir(parents=True, exist_ok=True)
    (side.workdir / "attachments" / "drawing-1.png").write_bytes(b"\x89PNG fake bytes")
    with open(inbox, "a") as f:
        f.write(json.dumps({"png": "drawing-1.png", "text": "agent's idea", "kind": "ignored-on-purpose"}) + "\n")

    merged = chat_runtime.drain_agent_board_inbox(side)
    assert len(merged["cards"]) == 1
    card = merged["cards"][0]
    assert card["kind"] == "drawing"
    assert card["ref"] == "attachments/drawing-1.png"
    assert card["text"] == "agent's idea"

    assert inbox.read_text() == ""

    reloaded = chat_runtime.read_board(side)
    assert reloaded == merged

    again = chat_runtime.drain_agent_board_inbox(side)
    assert again == merged


def test_drain_drops_malformed_lines_without_crashing(monkeypatch, tmp_path):
    os.environ["CORVIN_HOME"] = str(tmp_path / "corvin_home")
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)

    from corvin_console import chat_runtime

    sess = chat_runtime.create_session(tid, title="Main", kind="main")
    side = chat_runtime.create_session(tid, title="Side", kind="side", parent_sid=sess.sid)
    inbox = side.workdir / chat_runtime.AGENT_BOARD_INBOX_FILE
    with open(inbox, "a") as f:
        f.write("{not json\n")
        f.write(json.dumps({"text": "no png field at all"}) + "\n")
        f.write(json.dumps({"png": "../../etc/passwd", "text": "path traversal attempt"}) + "\n")

    merged = chat_runtime.drain_agent_board_inbox(side)  # must not raise
    assert merged["cards"] == []
