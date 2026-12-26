"""Canvas scene data model (ADR-2371 / CONCEPT-0154).

Frozen dataclasses only (ADR-0314 convention: no untyped payloads). A
``Canvas`` is a versioned document made of ``Layer``s; a mutation is always
expressed as an ``Op`` that the storage layer appends and applies.

Every optional visual property (shape, fill, dash, opacity, shadow, text
style, layer group) round-trips through ``to_dict``/``from_dict``. Before
2026-12-26 a stroke's ``shape``/``fill`` were silently dropped on save, so
every shape reopened as a plain pen stroke.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

Actor = Literal["user", "agent"]
LayerType = Literal["image", "stroke_group", "text"]

#: Shapes the page can draw. "pen"/"eraser" are freehand and carry no shape.
SHAPES = (
    "rect", "round-rect", "diamond", "ellipse", "line", "arrow",
    "triangle", "star", "hexagon",
)
DASHES = ("solid", "dashed", "dotted")
TEXT_ALIGNS = ("left", "center", "right")


def _clamp_opacity(value: Any) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(1.0, v))


@dataclass(frozen=True, slots=True)
class Shadow:
    color: str
    blur: float = 8.0
    dx: float = 4.0
    dy: float = 4.0

    def to_dict(self) -> dict:
        return {"color": self.color, "blur": self.blur, "dx": self.dx, "dy": self.dy}

    @staticmethod
    def from_dict(d: dict | None) -> "Shadow | None":
        if not d:
            return None
        return Shadow(
            color=str(d.get("color", "#000000")),
            blur=float(d.get("blur", 8.0)),
            dx=float(d.get("dx", 4.0)),
            dy=float(d.get("dy", 4.0)),
        )


@dataclass(frozen=True, slots=True)
class Stroke:
    points: tuple[tuple[float, float], ...]
    color: str
    width: float
    shape: str | None = None
    fill: bool = False
    fill_color: str | None = None
    dash: str = "solid"
    opacity: float = 1.0
    shadow: Shadow | None = None

    def to_dict(self) -> dict:
        d: dict[str, Any] = {
            "points": [list(p) for p in self.points],
            "color": self.color,
            "width": self.width,
        }
        # Optional properties are written only when they differ from the default, so a plain
        # pen stroke keeps exactly the shape it always had on disk.
        if self.shape is not None:
            d["shape"] = self.shape
        if self.fill:
            d["fill"] = True
            d["fill_color"] = self.fill_color or self.color
        if self.dash != "solid":
            d["dash"] = self.dash
        if self.opacity != 1.0:
            d["opacity"] = self.opacity
        if self.shadow is not None:
            d["shadow"] = self.shadow.to_dict()
        return d

    @staticmethod
    def from_dict(d: dict) -> "Stroke":
        shape = d.get("shape")
        dash = d.get("dash", "solid")
        return Stroke(
            points=tuple(tuple(p) for p in d["points"]),
            color=d["color"],
            width=float(d["width"]),
            shape=shape if shape in SHAPES else None,
            fill=bool(d.get("fill", False)),
            fill_color=d.get("fill_color", d.get("fillColor")),
            dash=dash if dash in DASHES else "solid",
            opacity=_clamp_opacity(d.get("opacity", 1.0)),
            shadow=Shadow.from_dict(d.get("shadow")),
        )


@dataclass(frozen=True, slots=True)
class Layer:
    """One layer in a :class:`Canvas`. ``type`` discriminates the payload.

    - ``image``: ``asset_ref`` + ``x``/``y``/``w``/``h`` place an imported/
      generated image. ``text``/``strokes`` are unused.
    - ``stroke_group``: ``strokes`` holds one or more freehand strokes or
      shapes. ``asset_ref``/``text`` are unused.
    - ``text``: ``text`` + ``x``/``y`` place a text block; ``style`` holds
      size/bold/italic/align/color. ``asset_ref``/``strokes`` are unused.

    ``group`` ties a layer to the agent turn or task that produced it (or to
    a user-chosen merge group); the page folds all layers of one group into a
    single entry in the layer panel. ``opacity`` and ``shadow`` apply to the
    whole layer.
    """

    layer_id: str
    type: LayerType
    added_by: Actor
    created_at: float
    asset_ref: str | None = None
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    strokes: tuple[Stroke, ...] = ()
    text: str = ""
    font: str = ""
    style: dict = field(default_factory=dict)
    group: str | None = None
    opacity: float = 1.0
    shadow: Shadow | None = None

    def to_dict(self) -> dict:
        d: dict[str, Any] = {
            "layer_id": self.layer_id,
            "type": self.type,
            "added_by": self.added_by,
            "created_at": self.created_at,
            "asset_ref": self.asset_ref,
            "x": self.x, "y": self.y, "w": self.w, "h": self.h,
            "strokes": [s.to_dict() for s in self.strokes],
            "text": self.text,
            "font": self.font,
            "style": dict(self.style),
            "group": self.group,
            "opacity": self.opacity,
            "shadow": self.shadow.to_dict() if self.shadow else None,
        }
        return d

    @staticmethod
    def from_dict(d: dict) -> "Layer":
        return Layer(
            layer_id=d["layer_id"],
            type=d["type"],
            added_by=d["added_by"],
            created_at=d["created_at"],
            asset_ref=d.get("asset_ref"),
            x=float(d.get("x", 0.0)), y=float(d.get("y", 0.0)),
            w=float(d.get("w", 0.0)), h=float(d.get("h", 0.0)),
            strokes=tuple(Stroke.from_dict(s) for s in d.get("strokes", [])),
            text=d.get("text", ""),
            font=d.get("font", ""),
            style=dict(d.get("style") or {}),
            group=(str(d["group"])[:120] if d.get("group") else None),
            opacity=_clamp_opacity(d.get("opacity", 1.0)),
            shadow=Shadow.from_dict(d.get("shadow")),
        )


@dataclass(frozen=True, slots=True)
class Canvas:
    canvas_id: str
    tenant_id: str
    owner_scope: Literal["chat", "project"]
    owner_ref: str
    title: str
    order: int
    version: int
    layers: tuple[Layer, ...]
    created_at: float
    updated_at: float

    def to_dict(self) -> dict:
        return {
            "canvas_id": self.canvas_id,
            "tenant_id": self.tenant_id,
            "owner_scope": self.owner_scope,
            "owner_ref": self.owner_ref,
            "title": self.title,
            "order": self.order,
            "version": self.version,
            "layers": [layer.to_dict() for layer in self.layers],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(d: dict) -> "Canvas":
        return Canvas(
            canvas_id=d["canvas_id"],
            tenant_id=d["tenant_id"],
            owner_scope=d["owner_scope"],
            owner_ref=d["owner_ref"],
            title=d.get("title", ""),
            order=d.get("order", 0),
            version=d["version"],
            layers=tuple(Layer.from_dict(layer) for layer in d.get("layers", [])),
            created_at=d["created_at"],
            updated_at=d["updated_at"],
        )

    def new_version(self, layers: tuple[Layer, ...]) -> "Canvas":
        return Canvas(
            canvas_id=self.canvas_id, tenant_id=self.tenant_id,
            owner_scope=self.owner_scope, owner_ref=self.owner_ref,
            title=self.title, order=self.order,
            version=self.version + 1, layers=layers,
            created_at=self.created_at, updated_at=time.time(),
        )


@dataclass(frozen=True, slots=True)
class Op:
    """One committed mutation, as appended to ``ops.log.jsonl``.

    ``op`` is one of ``add_stroke_layer`` | ``add_image_layer`` | ``add_text_layer``
    | ``remove_layers`` | ``merge_layers`` | ``update_layer``. ``base_version`` is the
    version the client/tool had when it submitted the op; the storage layer rejects
    a stale one (see NOTE-0028 §6).
    """

    op: str
    layer: dict
    added_by: Actor
    base_version: int
    resulting_version: int
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "op": self.op, "layer": self.layer, "added_by": self.added_by,
            "base_version": self.base_version, "resulting_version": self.resulting_version,
            "at": self.at,
        }
