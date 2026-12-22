"""Unit tests for the agent-ops-inbox drain (ADR-2371 / CONCEPT-0154, NOTE-0028 §13).

Proves the symmetric agent write path end to end at the storage/live-fanout
boundary (no FastAPI/WS needed here — ``test_canvas_routes_e2e.py`` covers
the HTTP/WS transport): a line written to ``agent_ops_inbox.jsonl`` is
drained through the exact same :func:`core.canvas.storage.append_op` the
REST handler uses, tagged ``added_by="agent"`` regardless of what the line
itself claims, and the result is published to every live subscriber of that
canvas — a malformed or stale line is dropped without crashing the drain.
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from corvin_console import canvas_agent_inbox, canvas_live  # noqa: E402

from core.canvas import storage  # noqa: E402


def _tenant_id() -> str:
    return f"canvtest{uuid.uuid4().hex[:8]}"


def test_drain_applies_inbox_line_and_broadcasts_as_agent(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-inbox-1", title="Shared", added_by="user")

    queue, unsubscribe = canvas_live.subscribe_canvas_live(tid, "chat", "chat-inbox-1", canvas.canvas_id)
    try:
        ref = canvas_live.CanvasRef(tid, "chat", "chat-inbox-1", canvas.canvas_id)
        inbox_path = canvas_agent_inbox.inbox_path_for(ref)
        Path(inbox_path).parent.mkdir(parents=True, exist_ok=True)
        with open(inbox_path, "a") as f:
            f.write(json.dumps({
                "op": "add_image_layer", "base_version": 0,
                # a spoofed "added_by": "user" in the line must be ignored —
                # the drain tags everything from THIS file as "agent"
                "layer": {
                    "layer_id": "l1", "type": "image", "created_at": 0.0,
                    "added_by": "user", "asset_ref": "asset-1", "x": 0, "y": 0, "w": 10, "h": 10,
                },
            }) + "\n")

        canvas_agent_inbox._drain_one(ref)

        reloaded = storage.load_canvas(tid, "chat", "chat-inbox-1", canvas.canvas_id)
        assert reloaded.version == 1
        assert reloaded.layers[0].added_by == "agent"

        event = queue.get_nowait()
        assert event["added_by"] == "agent"
        assert event["version"] == 1
        assert event["layer"]["asset_ref"] == "asset-1"
    finally:
        unsubscribe()


def test_drain_skips_malformed_and_stale_lines_without_crashing(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-inbox-2", title="Shared", added_by="user")
    ref = canvas_live.CanvasRef(tid, "chat", "chat-inbox-2", canvas.canvas_id)
    inbox_path = canvas_agent_inbox.inbox_path_for(ref)
    Path(inbox_path).parent.mkdir(parents=True, exist_ok=True)

    with open(inbox_path, "a") as f:
        f.write("{not json\n")
        f.write(json.dumps({
            "op": "add_text_layer", "base_version": 99,  # stale on purpose
            "layer": {"layer_id": "l2", "type": "text", "created_at": 0.0, "text": "late"},
        }) + "\n")

    canvas_agent_inbox._drain_one(ref)  # must not raise

    reloaded = storage.load_canvas(tid, "chat", "chat-inbox-2", canvas.canvas_id)
    assert reloaded.version == 0
    assert reloaded.layers == ()
