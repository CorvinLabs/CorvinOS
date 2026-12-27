"""Canvas scene data model (ADR-2371 / CONCEPT-0154).

Frozen dataclasses only (ADR-0314 convention: no untyped payloads). A
``Canvas`` is a versioned document made of ``Layer``s; a mutation is always
expressed as an ``Op`` that the storage layer appends and applies.

Every optional visual property (shape, fill, dash, opacity, shadow, text
style, layer group) round-trips through ``to_dict``/``from_dict``. Before
2026-12-26 a stroke's ``shape``/``fill`` were silently dropped on save, so
every shape reopened as a plain pen stroke.

Reading and writing are deliberately asymmetric (review 2026-12-27): ``from_dict`` reads a stored
scene and never raises over a bad value - one unreadable layer must not lock a person out of all
their drawings. ``Layer.from_input`` is the only way in for a layer somebody submits, and refuses
anything the page could not draw. Its messages name the field, never its content: they reach logs
and the permanent audit chain.
"""

from __future__ import annotations

import math
import re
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


# What one drawing may hold. The page repaints and every op rewrites the whole document, so a drawing
# without limits becomes unusable long before it fills a disk.
MAX_LAYERS = 2000
MAX_STROKES_PER_LAYER = 2000
MAX_POINTS_PER_STROKE = 5000
MAX_TEXT = 5000
MAX_TITLE = 200
MAX_GROUP = 120
MAX_COORD = 100_000.0
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STYLE_KEYS = ("size", "bold", "italic", "align", "color")


def _num(value: Any, default: float = 0.0) -> float:
    """A finite number, or ``default``: for reading stored data."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return float(value)


def _clamp_opacity(value: Any) -> float:
    return max(0.0, min(1.0, _num(value, 1.0)))


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError(what)


def _is_num(value: Any, limit: float = MAX_COORD) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and abs(value) <= limit)


def _is_str(value: Any, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def _check_shadow(value: Any, where: str) -> None:
    if value is None:
        return
    _need(isinstance(value, dict), f"{where}.shadow must be an object {{color, blur, dx, dy}}")
    _need(_is_str(value.get("color", ""), 64), f"{where}.shadow.color must be a colour string")
    for key in ("blur", "dx", "dy"):
        _need(key not in value or _is_num(value[key], 1000), f"{where}.shadow.{key} must be a number")


def _check_stroke(value: Any, where: str) -> None:
    _need(isinstance(value, dict), f"{where} must be an object")
    points = value.get("points")
    shape = value.get("shape")
    _need(isinstance(points, list) and 1 <= len(points) <= MAX_POINTS_PER_STROKE,
          f"{where}.points must be a list of 1 to {MAX_POINTS_PER_STROKE} [x, y] pairs")
    _need(all(isinstance(p, (list, tuple)) and len(p) == 2 and _is_num(p[0]) and _is_num(p[1]) for p in points),
          f"{where}.points must hold [x, y] pairs of finite numbers")
    _need(shape is None or shape in SHAPES, f"{where}.shape must be one of {', '.join(SHAPES)}")
    _need(shape is None or len(points) >= 2, f"{where}: a shape needs two corner points")
    _need(_is_str(value.get("color"), 64), f"{where}.color must be a colour string")
    _need(_is_num(value.get("width"), 1000) and value["width"] > 0, f"{where}.width must be a positive number")
    fill_color = value.get("fill_color", value.get("fillColor"))
    _need(fill_color is None or _is_str(fill_color, 64), f"{where}.fill_color must be a colour string")
    _need("dash" not in value or value["dash"] in DASHES, f"{where}.dash must be one of {', '.join(DASHES)}")
    _need("opacity" not in value or _is_num(value["opacity"], 1), f"{where}.opacity must be 0 to 1")
    _check_shadow(value.get("shadow"), where)


def check_layer_input(d: Any) -> None:
    """Raises ``ValueError`` naming the first field the page could not draw. See the module docstring."""
    _need(isinstance(d, dict), "layer must be an object")
    _need(isinstance(d.get("layer_id"), str) and bool(_ID_RE.fullmatch(d["layer_id"])),
          "layer.layer_id must be 1 to 64 letters, digits, _ or -")
    kind = d.get("type")
    _need(kind in ("stroke_group", "text", "image"), "layer.type must be stroke_group, text or image")
    for key in ("x", "y", "w", "h"):
        _need(key not in d or _is_num(d[key]), f"layer.{key} must be a finite number")
    _need("opacity" not in d or _is_num(d["opacity"], 1), "layer.opacity must be 0 to 1")
    _need(d.get("group") is None or _is_str(d["group"], MAX_GROUP), f"layer.group must be text up to {MAX_GROUP} characters")
    _check_shadow(d.get("shadow"), "layer")
    if kind == "stroke_group":
        strokes = d.get("strokes")
        _need(isinstance(strokes, list) and 1 <= len(strokes) <= MAX_STROKES_PER_LAYER,
              f"a stroke layer needs at least one stroke (at most {MAX_STROKES_PER_LAYER})")
        for i, stroke in enumerate(strokes):
            _check_stroke(stroke, f"layer.strokes[{i}]")
    elif kind == "text":
        _need(_is_str(d.get("text", ""), MAX_TEXT), f"layer.text must be text up to {MAX_TEXT} characters")
        _need(_is_str(d.get("font", ""), 64), "layer.font must be a font name")
        style = d.get("style") or {}
        _need(isinstance(style, dict) and all(k in _STYLE_KEYS for k in style),
              f"layer.style may hold {', '.join(_STYLE_KEYS)}")
        _need("size" not in style or (_is_num(style["size"], 1000) and style["size"] > 0), "layer.style.size must be a positive number")
        _need("align" not in style or style["align"] in TEXT_ALIGNS, f"layer.style.align must be one of {', '.join(TEXT_ALIGNS)}")
        _need("color" not in style or _is_str(style["color"], 64), "layer.style.color must be a colour string")
    else:
        _need(isinstance(d.get("asset_ref"), str) and bool(_ID_RE.fullmatch(d["asset_ref"])),
              "an image layer needs the asset_ref of an imported image")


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
        if not d or not isinstance(d, dict):
            return None
        return Shadow(
            color=str(d.get("color", "#000000")),
            blur=_num(d.get("blur"), 8.0),
            dx=_num(d.get("dx"), 4.0),
            dy=_num(d.get("dy"), 4.0),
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
        points = tuple(tuple(p) for p in d.get("points") or ()
                       if isinstance(p, (list, tuple)) and len(p) == 2 and _is_num(p[0]) and _is_num(p[1]))
        return Stroke(
            points=points,
            color=str(d.get("color") or "#000000"),
            width=_num(d.get("width"), 1.0),
            shape=shape if shape in SHAPES and len(points) >= 2 else None,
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
    def from_input(d: Any, *, added_by: Actor) -> "Layer":
        """A submitted layer: checked strictly, author and missing time set by the server."""
        check_layer_input(d)
        return Layer.from_dict({**d, "created_at": _num(d.get("created_at"), 0.0) or time.time(), "added_by": added_by})

    @staticmethod
    def from_dict(d: dict) -> "Layer":
        style = d.get("style")
        return Layer(
            layer_id=d["layer_id"],
            type=d["type"],
            added_by=d["added_by"],
            created_at=_num(d.get("created_at"), 0.0),
            asset_ref=d.get("asset_ref"),
            x=_num(d.get("x")), y=_num(d.get("y")),
            w=_num(d.get("w")), h=_num(d.get("h")),
            strokes=tuple(Stroke.from_dict(s) for s in d.get("strokes") or () if isinstance(s, dict)),
            text=str(d.get("text") or ""),
            font=str(d.get("font") or ""),
            style=dict(style) if isinstance(style, dict) else {},
            group=(str(d["group"])[:MAX_GROUP] if d.get("group") else None),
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
            layers=tuple(Layer.from_dict(layer) for layer in d.get("layers", [])
                         if isinstance(layer, dict) and {"layer_id", "type", "added_by"} <= layer.keys()),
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
    | ``remove_layers`` | ``merge_layers`` | ``update_layer`` | ``restore_layers`` (undo).
    ``base_version`` is the version the client/tool had when it submitted the op.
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
