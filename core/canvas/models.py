"""Canvas scene data model (ADR-2371 / CONCEPT-0154).

Frozen dataclasses only (ADR-0314 convention: no untyped payloads). A
``Canvas`` is a versioned document made of ``Layer``s; a mutation is always
expressed as an ``Op`` that the storage layer appends and applies.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Literal

Actor = Literal["user", "agent"]
LayerType = Literal["image", "stroke_group", "text"]


@dataclass(frozen=True, slots=True)
class Stroke:
    points: tuple[tuple[float, float], ...]
    color: str
    width: float


@dataclass(frozen=True, slots=True)
class Layer:
    """One layer in a :class:`Canvas`. ``type`` discriminates the payload.

    - ``image``: ``asset_ref`` + ``x``/``y``/``w``/``h`` place an imported/
      generated image. ``text``/``strokes`` are unused.
    - ``stroke_group``: ``strokes`` holds one or more freehand strokes.
      ``asset_ref``/``text`` are unused.
    - ``text``: ``text`` + ``x``/``y`` place a text annotation.
      ``asset_ref``/``strokes`` are unused.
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

    def to_dict(self) -> dict:
        return {
            "layer_id": self.layer_id,
            "type": self.type,
            "added_by": self.added_by,
            "created_at": self.created_at,
            "asset_ref": self.asset_ref,
            "x": self.x, "y": self.y, "w": self.w, "h": self.h,
            "strokes": [
                {"points": [list(p) for p in s.points], "color": s.color, "width": s.width}
                for s in self.strokes
            ],
            "text": self.text,
            "font": self.font,
        }

    @staticmethod
    def from_dict(d: dict) -> "Layer":
        return Layer(
            layer_id=d["layer_id"],
            type=d["type"],
            added_by=d["added_by"],
            created_at=d["created_at"],
            asset_ref=d.get("asset_ref"),
            x=d.get("x", 0.0), y=d.get("y", 0.0), w=d.get("w", 0.0), h=d.get("h", 0.0),
            strokes=tuple(
                Stroke(points=tuple(tuple(p) for p in s["points"]), color=s["color"], width=s["width"])
                for s in d.get("strokes", [])
            ),
            text=d.get("text", ""),
            font=d.get("font", ""),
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
    | ``remove_layer``. ``base_version`` is the version the client/tool had
    when it submitted the op; the storage layer rejects a stale one (see
    NOTE-0028 §6).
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
