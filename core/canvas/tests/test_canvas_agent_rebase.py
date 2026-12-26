"""Agent ops that are applied on top of the current document (2026-12-26).

An agent cannot know the canvas version after its own queued ops, so its appends - and changes
to layers it added itself - are rebased. These tests pin the two safety properties: a user's
layer is never changed that way, and replaying the inbox never applies an op twice.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from core.canvas import storage
from core.canvas.models import Layer, Shadow, Stroke

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "corvin_operator" / "forge"))
from forge import canvas_write_back  # noqa: E402


@pytest.fixture
def cv(monkeypatch):
    tid = f"canvreb{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "c", title="R", added_by="user")
    return tid, canvas.canvas_id


def _layer(layer_id: str, by: str = "agent", **kw) -> Layer:
    return Layer(layer_id=layer_id, type="stroke_group", added_by=by, created_at=1.0,
                 strokes=(Stroke(points=((0.0, 0.0), (5.0, 5.0)), color="#000000", width=2.0),), **kw)


def _add(tid, cid, layer, base=0, rebase=True):
    return storage.append_op(tid, "chat", "c", cid, op="add_stroke_layer", layer=layer,
                             added_by=layer.added_by, base_version=base, rebase=rebase)


def _mutate(tid, cid, op, payload, base=0):
    return storage.apply_mutation(tid, "chat", "c", cid, op=op, payload=payload,
                                  added_by="agent", base_version=base, rebase=True)


def test_agent_appends_land_although_the_person_drew_in_between(cv):
    tid, cid = cv
    _add(tid, cid, _layer("u1", by="user"), rebase=False)
    canvas = _add(tid, cid, _layer("a1"), base=0)
    assert [layer.layer_id for layer in canvas.layers] == ["u1", "a1"]


def test_replayed_append_is_not_added_again_even_after_removal(cv):
    tid, cid = cv
    _add(tid, cid, _layer("a1"))
    with pytest.raises(storage.DuplicateLayer):
        _add(tid, cid, _layer("a1"))
    _mutate(tid, cid, "remove_layers", {"source_ids": ["a1"]})
    with pytest.raises(storage.DuplicateLayer):
        _add(tid, cid, _layer("a1"))


def test_agent_merges_its_own_layers_with_an_old_version_and_keeps_their_look(cv):
    tid, cid = cv
    _add(tid, cid, _layer("a1", shadow=Shadow(color="#111111"), opacity=0.5))
    _add(tid, cid, _layer("a2"))
    canvas = _mutate(tid, cid, "merge_layers", {"layer_id": "m", "source_ids": ["a1", "a2"]}, base=0)
    assert [layer.layer_id for layer in canvas.layers] == ["m"]
    first, second = canvas.layers[0].strokes
    assert (first.opacity, first.shadow) == (0.5, Shadow(color="#111111"))
    assert (second.opacity, second.shadow) == (1.0, None)


def test_a_users_layer_is_never_changed_with_a_stale_version(cv):
    tid, cid = cv
    _add(tid, cid, _layer("u1", by="user"), rebase=False)
    _add(tid, cid, _layer("a1"))
    for op, payload in (("remove_layers", {"source_ids": ["a1", "u1"]}),
                        ("update_layer", {"layer_id": "u1", "opacity": 0.1})):
        with pytest.raises(storage.StaleVersion):
            _mutate(tid, cid, op, payload, base=0)
    assert len(storage.load_canvas(tid, "chat", "c", cid).layers) == 2


def test_replayed_update_does_not_undo_a_later_change(cv):
    tid, cid = cv
    _add(tid, cid, _layer("a1"))
    _mutate(tid, cid, "update_layer", {"layer_id": "a1", "opacity": 0.2})
    _mutate(tid, cid, "update_layer", {"layer_id": "a1", "opacity": 0.9})
    with pytest.raises(storage.DuplicateLayer):
        _mutate(tid, cid, "update_layer", {"layer_id": "a1", "opacity": 0.2})
    assert storage.load_canvas(tid, "chat", "c", cid).layers[0].opacity == pytest.approx(0.9)


@pytest.mark.parametrize("op,layer", [
    ("add_stroke_layer", {"layer_id": "x", "type": "stroke_group", "strokes": []}),
    ("add_stroke_layer", {"layer_id": "x", "type": "stroke_group", "strokes": [{"points": [[0, 0]]}]}),
    ("add_text_layer", {"layer_id": "x", "type": "stroke_group"}),
    ("merge_layers", {"layer_id": "m"}),
    ("update_layer", {"opacity": 0.5}),
    ("paint_it", {}),
])
def test_the_tool_write_back_refuses_what_the_drain_would_silently_drop(op, layer):
    with pytest.raises(canvas_write_back.PrivilegedWriteError):
        canvas_write_back._check_canvas_record({"op": op, "base_version": 0, "layer": layer})


def test_the_tool_write_back_accepts_a_valid_shape():
    canvas_write_back._check_canvas_record({"op": "add_stroke_layer", "base_version": 0, "layer": {
        "layer_id": "x", "type": "stroke_group",
        "strokes": [{"points": [[0, 0], [9, 9]], "color": "#000", "width": 1, "shape": "star"}]}})
