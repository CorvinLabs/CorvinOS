"""Ops applied on top of the current document, and what may never get in (reviews of 2026-12-27)."""

from __future__ import annotations

import json
import uuid

import pytest

from core.canvas import audit, storage
from core.canvas.models import Layer, Shadow, Stroke, check_layer_input


@pytest.fixture
def cv(monkeypatch):
    tid = f"canvreb{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "c", title="R", added_by="user")
    return tid, "chat", "c", canvas.canvas_id


def _layer(layer_id: str, by: str = "agent", **kw) -> Layer:
    return Layer(layer_id=layer_id, type="stroke_group", added_by=by, created_at=1.0,
                 strokes=(Stroke(points=((0.0, 0.0), (5.0, 5.0)), color="#000000", width=2.0),), **kw)


def _add(cv, layer, base=0):
    return storage.append_op(*cv, op="add_stroke_layer", layer=layer, added_by=layer.added_by,
                             base_version=base, rebase=True)


def _mutate(cv, op, payload, by="agent", base=0):
    return storage.apply_mutation(*cv, op=op, payload=payload, added_by=by, base_version=base, rebase=True)


def _ids(canvas):
    return [layer.layer_id for layer in canvas.layers]


def test_person_and_agent_draw_at_once_and_nothing_is_lost(cv):
    for i in range(5):
        _add(cv, _layer(f"u{i}", by="user"))
        canvas = _add(cv, _layer(f"a{i}"))
    assert len(canvas.layers) == 10


def test_a_layer_id_already_there_is_refused(cv):
    _add(cv, _layer("a1"))
    with pytest.raises(storage.DuplicateLayer):
        _add(cv, _layer("a1"))


def test_merge_keeps_the_look_and_the_stacking_whatever_the_selection_order(cv):
    _add(cv, _layer("a1", shadow=Shadow(color="#111111"), opacity=0.5))
    _add(cv, _layer("a2"))
    canvas = _mutate(cv, "merge_layers", {"layer_id": "m", "source_ids": ["a2", "a1"]})
    assert _ids(canvas) == ["m"]
    first, second = canvas.layers[0].strokes
    assert (first.opacity, first.shadow) == (0.5, Shadow(color="#111111"))
    assert (second.opacity, second.shadow) == (1.0, None)


def test_the_agent_never_changes_the_persons_layer_on_an_old_version(cv):
    _add(cv, _layer("u1", by="user"))
    _add(cv, _layer("a1"))
    for op, payload in (("remove_layers", {"source_ids": ["a1", "u1"]}),
                        ("update_layer", {"layer_id": "u1", "opacity": 0.1})):
        with pytest.raises(storage.StaleVersion):
            _mutate(cv, op, payload)
    assert len(storage.load_canvas(*cv).layers) == 2


def test_the_person_may_change_any_layer_while_the_agent_draws(cv):
    _add(cv, _layer("a1"))
    _add(cv, _layer("a2"))
    assert _mutate(cv, "update_layer", {"layer_id": "a1", "opacity": 0.1}, by="user").layers[0].opacity == 0.1
    assert _ids(_mutate(cv, "remove_layers", {"source_ids": ["a1", "gone"]}, by="user")) == ["a2"]


def test_undo_puts_layers_back_in_place_with_their_author(cv):
    for i, by in enumerate(("user", "agent", "user")):
        _add(cv, _layer(f"l{i}", by=by))
    before = storage.load_canvas(*cv)
    _mutate(cv, "merge_layers", {"layer_id": "m", "source_ids": ["l0", "l1"]}, by="user")
    canvas = _mutate(cv, "restore_layers", {"remove_ids": ["m"], "layers": [
        {"index": i, "layer": before.layers[i].to_dict()} for i in (0, 1)]}, by="user")
    assert canvas.layers == before.layers


@pytest.mark.parametrize("changes", [
    {"x": None}, {"x": "left"}, {"x": float("nan")}, {"text": 42}, {"shadow": "red"}, {"style": {"size": "big"}},
    {"opacity": "half"}, {"font": 7}, {"group": ["g"]}, {},
])
def test_a_bad_change_is_refused_and_the_drawing_stays_readable(cv, changes):
    storage.append_op(*cv, op="add_text_layer", base_version=0, added_by="agent", rebase=True,
                      layer=Layer.from_input({"layer_id": "t", "type": "text", "text": "hi"}, added_by="agent"))
    with pytest.raises(ValueError):
        _mutate(cv, "update_layer", {"layer_id": "t", **changes})
    assert storage.list_canvas_set(*cv[:3])[0].layers[0].text == "hi"


@pytest.mark.parametrize("stroke", [
    {"points": [[5, 5]], "shape": "ellipse"}, {"points": []}, {"points": [[0]]}, {"points": [[0, float("inf")]]},
    {"points": "0,0"}, {"width": "thick"}, {"width": 0}, {"color": None}, {"shape": "blob"}, {"dash": "zigzag"},
])
def test_a_stroke_the_page_cannot_draw_is_refused(stroke):
    good = {"points": [[0, 0], [5, 5]], "color": "#000", "width": 2}
    check_layer_input({"layer_id": "s", "type": "stroke_group", "strokes": [good]})
    with pytest.raises(ValueError):
        check_layer_input({"layer_id": "s", "type": "stroke_group", "strokes": [{**good, **stroke}]})


def test_a_refusal_never_quotes_what_was_drawn():
    with pytest.raises(ValueError) as exc:
        check_layer_input({"layer_id": "t", "type": "text", "x": "MY-PRIVATE-DIARY"})
    assert "DIARY" not in str(exc.value)


def test_a_damaged_scene_hides_neither_itself_nor_the_others(cv):
    healthy = storage.create_canvas(*cv[:3], title="Healthy", added_by="user")
    scene = storage.tenant_canvas_dir(*cv) / storage.SCENE_FILE
    doc = json.loads(scene.read_text(encoding="utf-8"))
    # what the old update_layer could store
    doc["layers"] = [{"layer_id": "t", "type": "text", "added_by": "agent", "created_at": 1, "x": "left", "text": 42},
                     {"layer_id": "e", "type": "stroke_group", "added_by": "agent", "created_at": 1,
                      "strokes": [{"points": [[5, 5]], "shape": "ellipse", "color": "#000", "width": 1}]}]
    scene.write_text(json.dumps(doc), encoding="utf-8")
    loaded = storage.load_canvas(*cv)
    assert (loaded.layers[0].x, loaded.layers[0].text, loaded.layers[1].strokes[0].shape) == (0.0, "42", None)
    scene.write_text("{broken", encoding="utf-8")
    assert [c.canvas_id for c in storage.list_canvas_set(*cv[:3])] == [healthy.canvas_id]


def test_without_an_audit_record_nothing_changes(cv, monkeypatch):
    def refuse(*_a, **_k):
        raise audit.CanvasAuditError("chain unavailable")

    monkeypatch.setattr(storage.audit, "emit", refuse)
    with pytest.raises(audit.CanvasAuditError):
        _add(cv, _layer("a1"))
    assert storage.load_canvas(*cv).version == 0


def test_an_op_on_an_unknown_canvas_creates_nothing(cv):
    missing = (*cv[:3], "nosuchcanvas")
    with pytest.raises(storage.CanvasNotFound):
        _add(missing, _layer("a1"))
    assert not storage.tenant_canvas_dir(*missing).exists()


def test_text_is_utf8_whatever_the_platform_default_is(cv, monkeypatch):
    """Windows' default encoding cannot hold an emoji; every open names UTF-8."""
    import io

    real = io.text_encoding
    monkeypatch.setattr(io, "text_encoding", lambda enc, *a: "ascii" if enc is None else real(enc, *a))
    layer = Layer.from_input({"layer_id": "t", "type": "text", "text": "Grüße \U0001F3A8"}, added_by="user")
    storage.append_op(*cv, op="add_text_layer", layer=layer, added_by="user", base_version=0, rebase=True)
    assert storage.load_canvas(*cv).layers[0].text == "Grüße \U0001F3A8"


def test_undo_never_replaces_what_is_there_and_may_go_over_the_limit(cv, monkeypatch):
    _add(cv, _layer("a", by="user", opacity=0.5))
    old = storage.load_canvas(*cv).layers[0].to_dict()
    now = _mutate(cv, "update_layer", {"layer_id": "a", "opacity": 0.9}, by="user")
    same = _mutate(cv, "restore_layers", {"layers": [{"index": 0, "layer": old}]}, by="user")
    assert (same.layers[0].opacity, same.version) == (0.9, now.version)
    _mutate(cv, "remove_layers", {"source_ids": ["a"]}, by="user")
    monkeypatch.setattr(storage, "MAX_LAYERS", 1)
    _add(cv, _layer("b"))
    assert _ids(_mutate(cv, "restore_layers", {"layers": [{"index": 0, "layer": old}]}, by="user")) == ["a", "b"]


def test_a_request_sent_twice_changes_nothing_the_second_time(cv):
    for name in ("a", "b"):
        _add(cv, _layer(name, by="user"))
    merge = {"layer_id": "m", "source_ids": ["a", "b"]}
    first = _mutate(cv, "merge_layers", merge, by="user")
    assert _mutate(cv, "merge_layers", merge, by="user") == first


@pytest.mark.parametrize("payload", [
    {"remove_ids": [[1]]},
    {"layers": [{"index": 0, "layer": {"layer_id": "x", "type": "text", "text": "t"}}] * 2},
])
def test_a_malformed_undo_is_refused(cv, payload):
    with pytest.raises(ValueError):
        _mutate(cv, "restore_layers", payload, by="user")
