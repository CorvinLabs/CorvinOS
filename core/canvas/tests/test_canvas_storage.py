"""E2E-ish round-trip tests for the canvas storage module (ADR-2371 / CONCEPT-0154).

Exercises the real on-disk path: create -> append ops (both layer kinds) ->
reload -> list -> stale-version rejection -> delete. Runs under the repo's
autouse CORVIN_HOME sandbox (see root conftest.py) — no manual env setup
needed, and `audit.emit` writes into that sandboxed tenant's real chain file,
so a successful run also proves every mutation is actually audited (not just
that the function doesn't raise).
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from core.canvas import storage
from core.canvas.models import Layer
from core.paths import tenant_audit_chain


def _tenant_id() -> str:
    # unique per test run so parallel test processes never collide on one canvas set
    return f"canvtest{uuid.uuid4().hex[:8]}"


def _chain_events(tenant_id: str) -> list[dict]:
    path = tenant_audit_chain(tenant_id)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_create_canvas_persists_and_is_audited(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)  # write_event refuses a tenant_id != the process tenant
    canvas = storage.create_canvas(tid, "chat", "chat-abc", title="My drawing", added_by="user")
    assert canvas.version == 0
    assert canvas.layers == ()

    reloaded = storage.load_canvas(tid, "chat", "chat-abc", canvas.canvas_id)
    assert reloaded.canvas_id == canvas.canvas_id
    assert reloaded.title == "My drawing"

    events = [e for e in _chain_events(tid) if e.get("event_type") == "canvas.created"]
    assert len(events) == 1
    assert events[0]["details"]["canvas_id"] == canvas.canvas_id
    assert events[0]["details"]["added_by"] == "user"


def test_append_op_user_then_agent_share_one_document(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-xyz", title="Shared", added_by="user")

    stroke_layer = Layer(
        layer_id=uuid.uuid4().hex, type="stroke_group", added_by="user", created_at=time.time(),
        strokes=(),
    )
    v1 = storage.append_op(
        tid, "chat", "chat-xyz", canvas.canvas_id,
        op="add_stroke_layer", layer=stroke_layer, added_by="user", base_version=0,
    )
    assert v1.version == 1
    assert len(v1.layers) == 1

    # agent imports an image onto the SAME canvas, same append path, next version
    image_layer = Layer(
        layer_id=uuid.uuid4().hex, type="image", added_by="agent", created_at=time.time(),
        asset_ref="asset-123", x=0, y=0, w=100, h=100,
    )
    v2 = storage.append_op(
        tid, "chat", "chat-xyz", canvas.canvas_id,
        op="add_image_layer", layer=image_layer, added_by="agent", base_version=1,
    )
    assert v2.version == 2
    assert len(v2.layers) == 2
    assert v2.layers[0].added_by == "user"
    assert v2.layers[1].added_by == "agent"

    reloaded = storage.load_canvas(tid, "chat", "chat-xyz", canvas.canvas_id)
    assert reloaded.version == 2
    assert [layer.added_by for layer in reloaded.layers] == ["user", "agent"]

    events = _chain_events(tid)
    assert any(e["event_type"] == "canvas.layer_added" and e["details"]["added_by"] == "user" for e in events)
    assert any(e["event_type"] == "canvas.image_imported" and e["details"]["added_by"] == "agent" for e in events)


def test_append_op_rejects_stale_version_and_audits_it(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-stale", title="Stale test", added_by="user")
    layer = Layer(layer_id=uuid.uuid4().hex, type="text", added_by="user", created_at=time.time(), text="hi")

    storage.append_op(
        tid, "chat", "chat-stale", canvas.canvas_id,
        op="add_text_layer", layer=layer, added_by="user", base_version=0,
    )

    stale_layer = Layer(layer_id=uuid.uuid4().hex, type="text", added_by="agent", created_at=time.time(), text="late")
    with pytest.raises(storage.StaleVersion) as excinfo:
        storage.append_op(
            tid, "chat", "chat-stale", canvas.canvas_id,
            op="add_text_layer", layer=stale_layer, added_by="agent", base_version=0,
        )
    assert excinfo.value.base_version == 0
    assert excinfo.value.current_version == 1

    events = [e for e in _chain_events(tid) if e["event_type"] == "canvas.op_rejected_stale_version"]
    assert len(events) == 1
    assert events[0]["details"]["added_by"] == "agent"


def test_list_canvas_set_and_delete(monkeypatch):
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    c1 = storage.create_canvas(tid, "project", "proj-1", title="Slide 1", added_by="user")
    c2 = storage.create_canvas(tid, "project", "proj-1", title="Slide 2", added_by="user")

    canvas_set = storage.list_canvas_set(tid, "project", "proj-1")
    assert [c.canvas_id for c in canvas_set] == [c1.canvas_id, c2.canvas_id]

    storage.delete_canvas(tid, "project", "proj-1", c1.canvas_id, added_by="user")
    remaining = storage.list_canvas_set(tid, "project", "proj-1")
    assert [c.canvas_id for c in remaining] == [c2.canvas_id]

    with pytest.raises(storage.CanvasNotFound):
        storage.load_canvas(tid, "project", "proj-1", c1.canvas_id)

    events = [e for e in _chain_events(tid) if e["event_type"] == "canvas.deleted"]
    assert len(events) == 1
    assert events[0]["details"]["canvas_id"] == c1.canvas_id


def test_append_op_always_uses_the_real_asset_size_for_an_image_layer(monkeypatch):
    """Operator 2026-12-24: "es soll immer die Groesse des Bildes verwendet werden" - a
    submitted w/h on an add_image_layer op (a client guess, or the old fixed 240x180 default)
    must never win over the asset's own real pixel size."""
    PIL = pytest.importorskip("PIL.Image")
    import io

    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-img-1", title="Sized", added_by="user")

    buf = io.BytesIO()
    PIL.new("RGB", (400, 100), "red").save(buf, format="PNG")  # 4:1, well within the canvas
    asset_id = storage.save_asset(tid, "chat", "chat-img-1", canvas.canvas_id, data=buf.getvalue(), ext="png")

    wrong_sized_layer = Layer(
        layer_id=uuid.uuid4().hex, type="image", added_by="user", created_at=time.time(),
        asset_ref=asset_id, x=0, y=0, w=240, h=180,  # deliberately wrong (the old client default)
    )
    updated = storage.append_op(
        tid, "chat", "chat-img-1", canvas.canvas_id,
        op="add_image_layer", layer=wrong_sized_layer, added_by="user", base_version=0,
    )
    assert (updated.layers[0].w, updated.layers[0].h) == (400, 100)


def test_append_op_scales_an_oversized_image_down_keeping_aspect_ratio(monkeypatch):
    PIL = pytest.importorskip("PIL.Image")
    import io

    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-img-2", title="Oversized", added_by="user")

    buf = io.BytesIO()
    PIL.new("RGB", (4000, 1000), "blue").save(buf, format="PNG")  # 4:1, wider than the 960-wide canvas
    asset_id = storage.save_asset(tid, "chat", "chat-img-2", canvas.canvas_id, data=buf.getvalue(), ext="png")

    layer = Layer(
        layer_id=uuid.uuid4().hex, type="image", added_by="agent", created_at=time.time(),
        asset_ref=asset_id, x=0, y=0, w=50, h=50,
    )
    updated = storage.append_op(
        tid, "chat", "chat-img-2", canvas.canvas_id,
        op="add_image_layer", layer=layer, added_by="agent", base_version=0,
    )
    out = updated.layers[0]
    assert out.w <= storage.CANVAS_WIDTH and out.h <= storage.CANVAS_HEIGHT
    assert abs(out.w / out.h - 4.0) < 0.05  # aspect ratio preserved


def test_append_op_keeps_submitted_size_when_the_asset_file_is_missing(monkeypatch):
    """A sizing nicety must never fail (or silently zero out) the whole op - an unresolvable
    asset_ref falls back to whatever w/h the caller already submitted."""
    tid = _tenant_id()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-img-3", title="No asset", added_by="agent")

    layer = Layer(
        layer_id=uuid.uuid4().hex, type="image", added_by="agent", created_at=time.time(),
        asset_ref="does-not-exist", x=0, y=0, w=240, h=180,
    )
    updated = storage.append_op(
        tid, "chat", "chat-img-3", canvas.canvas_id,
        op="add_image_layer", layer=layer, added_by="agent", base_version=0,
    )
    assert (updated.layers[0].w, updated.layers[0].h) == (240, 180)
