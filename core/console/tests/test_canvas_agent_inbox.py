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


def _inbox(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "c", title="S", added_by="user")
    ref = canvas_live.CanvasRef(tid, "chat", "c", canvas.canvas_id)
    path = Path(canvas_agent_inbox.inbox_path_for(ref))

    def send(*entries):
        with open(path, "a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps({"base_version": 0, "rebase": True, "op_id": uuid.uuid4().hex, **e}) + "\n")

    def layers():
        return storage.load_canvas(tid, "chat", "c", canvas.canvas_id).layers

    return ref, send, layers


def _text(layer_id, **kw):
    return {"op": "add_text_layer", "layer": {"layer_id": layer_id, "type": "text", "text": "hi", **kw}}


def _move(layer_id, x):
    return {"op": "update_layer", "layer": {"layer_id": layer_id, "x": x}}


def _restart():
    canvas_agent_inbox._progress.clear()


def test_one_bad_op_costs_only_itself(monkeypatch):
    ref, send, layers = _inbox(monkeypatch)
    send(_text("a"), {"op": "update_layer", "layer": {"layer_id": "a", "shadow": "red"}}, {"op": "update_layer", "layer": 5},
         {"op": "restore_layers", "layer": {"remove_ids": ["a"]}}, _text("b"))
    canvas_agent_inbox._drain_one(ref)
    assert [layer.layer_id for layer in layers()] == ["a", "b"]


def test_moving_back_to_an_earlier_place_works(monkeypatch):
    ref, send, layers = _inbox(monkeypatch)
    send(_text("a"), _move("a", 100), _move("a", 200), _move("a", 100))
    canvas_agent_inbox._drain_one(ref)
    assert layers()[0].x == 100


def test_after_a_restart_nothing_is_applied_twice(monkeypatch):
    ref, send, layers = _inbox(monkeypatch)
    send(_text("a"), _move("a", 100), {"op": "remove_layers", "layer": {"source_ids": ["a"]}}, _text("b"), _move("b", 7))
    canvas_agent_inbox._drain_one(ref)
    storage.apply_mutation(ref.tenant_id, "chat", "c", ref.canvas_id, op="update_layer", added_by="user", base_version=0,
                           rebase=True, payload={"layer_id": "b", "x": 50})
    for lose_position in (False, True):     # True: killed between applying and noting the position
        _restart()
        if lose_position:
            canvas_agent_inbox._offset_path(ref).unlink()
        canvas_agent_inbox._drain_one(ref)
        assert [(layer.layer_id, layer.x) for layer in layers()] == [("b", 50.0)]
    send(_text("c"))
    canvas_agent_inbox._drain_one(ref)
    assert [layer.layer_id for layer in layers()] == ["b", "c"]


def test_a_long_inbox_is_replayed_in_linear_time(monkeypatch):
    import time

    ref, send, layers = _inbox(monkeypatch)
    points = [[i, i] for i in range(100)]
    send(*({"op": "add_stroke_layer", "layer": {"layer_id": f"s{i}", "type": "stroke_group", "strokes": [
        {"points": points, "color": "#000", "width": 1}]}} for i in range(150)))
    canvas_agent_inbox._drain_one(ref)
    assert len(layers()) == 150
    _restart()
    canvas_agent_inbox._offset_path(ref).unlink()
    started = time.time()
    canvas_agent_inbox._drain_one(ref)
    assert time.time() - started < 2 and len(layers()) == 150


def test_an_op_committed_on_a_worker_thread_wakes_the_viewer(monkeypatch):
    import asyncio

    async def run():
        queue, unsubscribe = canvas_live.subscribe_canvas_live("t", "chat", "c", "cv")
        try:
            await asyncio.to_thread(canvas_live.publish_canvas_op, "t", "cv", {"version": 1})
            return await asyncio.wait_for(queue.get(), 1)
        finally:
            unsubscribe()

    assert asyncio.run(run()) == {"version": 1}


def test_an_op_is_kept_while_the_audit_chain_cannot_be_written(monkeypatch):
    ref, send, layers = _inbox(monkeypatch)
    send(_text("a"), _text("b"))

    def away(*_a, **_k):
        raise RuntimeError("audit away")

    with monkeypatch.context() as m:
        m.setattr(storage.audit, "emit", away)
        canvas_agent_inbox._drain_one(ref)
        assert layers() == ()
    _restart()
    canvas_agent_inbox._drain_one(ref)
    assert [layer.layer_id for layer in layers()] == ["a", "b"]
