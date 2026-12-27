"""Round-trip and mutation tests for the full paint program (2026-12-26).

Covers: shape/fill/dash/opacity/shadow survive a save (they were silently dropped before),
layer groups, text style, and the three mutation ops (remove / merge / update) through the
same version check and audit trail as an append. Runs under the repo's autouse CORVIN_HOME
sandbox, like test_canvas_storage.py.
"""

from __future__ import annotations

import uuid

import pytest

from core.canvas import storage
from core.canvas.models import Canvas, Layer, Shadow, Stroke


def _tid() -> str:
    return f"canvmut{uuid.uuid4().hex[:8]}"


def _stroke_layer(layer_id: str, *, shape: str | None = None, color: str = "#000000") -> Layer:
    return Layer(
        layer_id=layer_id, type="stroke_group", added_by="user", created_at=1.0,
        strokes=(Stroke(points=((0.0, 0.0), (10.0, 10.0)), color=color, width=2.0, shape=shape),),
    )


def test_shape_fill_dash_opacity_and_shadow_round_trip():
    stroke = Stroke(
        points=((1.0, 2.0), (30.0, 40.0)), color="#ff0000", width=4.0, shape="star",
        fill=True, fill_color="#ffe066", dash="dashed", opacity=0.5,
        shadow=Shadow(color="#000000", blur=6.0, dx=2.0, dy=3.0),
    )
    layer = Layer(layer_id="s1", type="stroke_group", added_by="agent", created_at=1.0,
                  strokes=(stroke,), group="turn-7", opacity=0.8, shadow=Shadow(color="#111111"))
    back = Layer.from_dict(layer.to_dict())
    assert back.group == "turn-7"
    assert back.opacity == pytest.approx(0.8)
    assert back.shadow == Shadow(color="#111111")
    s = back.strokes[0]
    assert (s.shape, s.fill, s.fill_color, s.dash, s.opacity) == ("star", True, "#ffe066", "dashed", 0.5)
    assert s.shadow == Shadow(color="#000000", blur=6.0, dx=2.0, dy=3.0)


def test_plain_pen_stroke_keeps_its_old_shape_on_disk():
    layer = _stroke_layer("p1")
    stroke_dict = layer.to_dict()["strokes"][0]
    assert set(stroke_dict) == {"points", "color", "width"}


def test_camel_case_fill_color_from_the_page_is_accepted():
    s = Stroke.from_dict({"points": [[0, 0], [1, 1]], "color": "#000", "width": 1, "shape": "rect",
                          "fill": True, "fillColor": "#abc"})
    assert s.fill_color == "#abc"


def test_unknown_shape_and_dash_are_dropped_not_stored():
    s = Stroke.from_dict({"points": [[0, 0]], "color": "#000", "width": 1, "shape": "blob", "dash": "zigzag"})
    assert s.shape is None and s.dash == "solid"


def test_text_style_and_multiline_text_round_trip():
    layer = Layer(layer_id="t1", type="text", added_by="user", created_at=1.0, text="Hallo\nWelt",
                  x=5.0, y=6.0, font="Georgia", style={"size": 48, "bold": True, "italic": False, "align": "center", "color": "#e5484d"})
    back = Layer.from_dict(layer.to_dict())
    assert back.text == "Hallo\nWelt"
    assert back.font == "Georgia"
    assert back.style == {"size": 48, "bold": True, "italic": False, "align": "center", "color": "#e5484d"}


def test_remove_merge_and_update_apply_with_version_and_audit(monkeypatch):
    tid = _tid()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-m", title="M", added_by="user")
    v = canvas.version
    for lid in ("a", "b", "c"):
        canvas = storage.append_op(tid, "chat", "chat-m", canvas.canvas_id, op="add_stroke_layer",
                                   layer=_stroke_layer(lid), added_by="user", base_version=v)
        v = canvas.version

    # merge a+b into one layer that takes the topmost source's position; c keeps its place above it
    canvas = storage.apply_mutation(tid, "chat", "chat-m", canvas.canvas_id, op="merge_layers",
                                    payload={"layer_id": "ab", "source_ids": ["a", "b"], "group": "turn-1"},
                                    added_by="agent", base_version=v)
    v = canvas.version
    ids = [layer.layer_id for layer in canvas.layers]
    assert ids == ["ab", "c"]
    merged = canvas.layers[0]
    assert len(merged.strokes) == 2
    assert merged.group == "turn-1"
    assert merged.added_by == "agent"

    # update: group + opacity + shadow on c, identity and strokes untouched
    canvas = storage.apply_mutation(tid, "chat", "chat-m", canvas.canvas_id, op="update_layer",
                                    payload={"layer_id": "c", "group": "turn-2", "opacity": 0.4,
                                             "shadow": {"color": "#000000", "blur": 4, "dx": 1, "dy": 1}},
                                    added_by="user", base_version=v)
    v = canvas.version
    c = canvas.layers[1]
    assert (c.group, c.opacity, c.shadow.blur) == ("turn-2", 0.4, 4.0)
    assert c.strokes[0].color == "#000000" and c.type == "stroke_group"

    # remove
    canvas = storage.apply_mutation(tid, "chat", "chat-m", canvas.canvas_id, op="remove_layers",
                                    payload={"source_ids": ["c"]}, added_by="user", base_version=v)
    assert [layer.layer_id for layer in canvas.layers] == ["ab"]

    # the three mutations are audited like appends
    from core.paths import tenant_audit_chain
    chain_text = tenant_audit_chain(tid).read_text()
    assert "canvas.layers_merged" in chain_text
    assert "canvas.layer_updated" in chain_text
    assert "canvas.layers_removed" in chain_text


def test_stale_version_is_refused_for_a_mutation(monkeypatch):
    tid = _tid()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-s", title="S", added_by="user")
    canvas = storage.append_op(tid, "chat", "chat-s", canvas.canvas_id, op="add_stroke_layer",
                               layer=_stroke_layer("x"), added_by="user", base_version=0)
    with pytest.raises(storage.StaleVersion):
        storage.apply_mutation(tid, "chat", "chat-s", canvas.canvas_id, op="remove_layers",
                               payload={"source_ids": ["x"]}, added_by="user", base_version=0)
    assert [layer.layer_id for layer in storage.load_canvas(tid, "chat", "chat-s", canvas.canvas_id).layers] == ["x"]


def test_merge_refuses_text_layers_and_unknown_ids_writing_nothing(monkeypatch):
    tid = _tid()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-r", title="R", added_by="user")
    canvas = storage.append_op(tid, "chat", "chat-r", canvas.canvas_id, op="add_stroke_layer",
                               layer=_stroke_layer("s"), added_by="user", base_version=0)
    text = Layer(layer_id="t", type="text", added_by="user", created_at=1.0, text="hi")
    canvas = storage.append_op(tid, "chat", "chat-r", canvas.canvas_id, op="add_text_layer",
                               layer=text, added_by="user", base_version=1)
    with pytest.raises(ValueError):
        storage.apply_mutation(tid, "chat", "chat-r", canvas.canvas_id, op="merge_layers",
                               payload={"layer_id": "m", "source_ids": ["s", "t"]}, added_by="user", base_version=2)
    with pytest.raises(storage.StaleVersion):
        storage.apply_mutation(tid, "chat", "chat-r", canvas.canvas_id, op="remove_layers",
                               payload={"source_ids": ["nope"]}, added_by="user", base_version=1)
    after = storage.load_canvas(tid, "chat", "chat-r", canvas.canvas_id)
    assert after.version == 2
    assert [layer.layer_id for layer in after.layers] == ["s", "t"]


def test_update_cannot_change_layer_identity_or_strokes(monkeypatch):
    tid = _tid()
    monkeypatch.setenv("CORVIN_TENANT_ID", tid)
    canvas = storage.create_canvas(tid, "chat", "chat-u", title="U", added_by="user")
    canvas = storage.append_op(tid, "chat", "chat-u", canvas.canvas_id, op="add_stroke_layer",
                               layer=_stroke_layer("k"), added_by="user", base_version=0)
    with pytest.raises(ValueError):
        storage.apply_mutation(tid, "chat", "chat-u", canvas.canvas_id, op="update_layer",
                               payload={"layer_id": "k"}, added_by="user", base_version=1)
    # `strokes` and `type` are not in UPDATABLE_FIELDS, so they are ignored rather than applied.
    after = storage.apply_mutation(tid, "chat", "chat-u", canvas.canvas_id, op="update_layer",
                                   payload={"layer_id": "k", "strokes": [], "type": "text", "opacity": 0.3},
                                   added_by="user", base_version=1)
    layer = after.layers[0]
    assert layer.type == "stroke_group" and len(layer.strokes) == 1 and layer.opacity == pytest.approx(0.3)
    assert isinstance(after, Canvas)
