"""Canvas scene persistence (ADR-2371 / CONCEPT-0154, NOTE-0028 §5-6).

Single-writer discipline per canvas: every mutation holds an flock on the canvas directory's own
``.lock`` file for the read-modify-write. The person's REST calls and the agent's inbox drain use the
same functions; there is no second write path.

``rebase`` (every caller but a strict test uses it): an op names the layers it touches, so it is
applied to the CURRENT document instead of being refused because somebody else drew meanwhile. The
person's op always applies (a deliberate act on named layers). An agent's op applies when it only adds
or touches the agent's own layers; anything touching the person's layer stays version-checked.

Audit first: the record is written to the chain before the scene changes, inside the lock. No record,
no change. The scene and the log are UTF-8 on every platform.
"""

from __future__ import annotations

import fcntl
import json
import logging
import time
import uuid
from dataclasses import replace
from pathlib import Path

from core.canvas import audit
from core.canvas.models import (
    MAX_LAYERS, MAX_STROKES_PER_LAYER, MAX_TITLE, Canvas, Layer, check_layer_input,
)
from core.canvas.paths import tenant_canvas_dir, tenant_canvas_set_dir

logger = logging.getLogger(__name__)

SCENE_FILE = "scene.json"
OPS_LOG_FILE = "ops.log.jsonl"
LOCK_FILE = ".lock"
ASSETS_DIR = "assets"

# Mirrors the webview's fixed virtual document size (shared/webview/canvas-panel.js: CW/CH) - the
# backend has no other notion of "how big is the canvas", so an image placed at its own real size
# is measured against the SAME numbers the page scales its stage to fit.
CANVAS_WIDTH = 960
CANVAS_HEIGHT = 600
_IMAGE_FIT_RATIO = 0.9  # a visible margin, never flush against the document edge


def _asset_real_size(canvas_dir: Path, asset_ref: str) -> tuple[int, int] | None:
    """The real pixel size of an already-saved asset, or ``None`` if it cannot be read (missing
    file, corrupt image, Pillow unavailable). A sizing nicety must never fail the whole op -
    every caller falls back to whatever w/h it already had."""
    if not asset_ref or not asset_ref.isalnum():
        return None
    assets_dir = canvas_dir / ASSETS_DIR
    matches = sorted(assets_dir.glob(f"{asset_ref}.*")) if assets_dir.exists() else []
    if not matches:
        return None
    try:
        from PIL import Image  # noqa: PLC0415 - optional at import time, required only here
        with Image.open(matches[0]) as im:
            return im.size
    except Exception:
        return None


def _fit_image_layer(layer: Layer, canvas_dir: Path) -> Layer:
    """Always the asset's OWN size (operator 2026-12-24: "es soll immer die Groesse des Bildes
    verwendet werden" - a cat image came out smaller than its reference because the submitted
    w/h was a guess, the webview's old fixed 240x180 default for a human upload, or whatever an
    agent happened to pick for its own import) - scaled down, aspect ratio kept, only when the
    real image would not otherwise fit the canvas document at all. Runs inside :func:`append_op`,
    the one function BOTH the REST route and the agent-ops-inbox drain call, so neither write
    path can drift from the other again."""
    if layer.type != "image" or not layer.asset_ref:
        return layer
    size = _asset_real_size(canvas_dir, layer.asset_ref)
    if not size or not size[0] or not size[1]:
        return layer
    natural_w, natural_h = size
    scale = min(1.0, (CANVAS_WIDTH * _IMAGE_FIT_RATIO) / natural_w, (CANVAS_HEIGHT * _IMAGE_FIT_RATIO) / natural_h)
    return replace(layer, w=round(natural_w * scale), h=round(natural_h * scale))


class CanvasNotFound(LookupError):
    pass


class StaleVersion(RuntimeError):
    def __init__(self, base_version: int, current_version: int):
        self.base_version = base_version
        self.current_version = current_version
        super().__init__(f"stale version: submitted base={base_version}, current={current_version}")


class DuplicateLayer(RuntimeError):
    """A rebasing append named a layer id that is already on the canvas (a repeated delivery)."""


def _new_id() -> str:
    return uuid.uuid4().hex


def _locked(canvas_dir: Path):
    canvas_dir.mkdir(parents=True, exist_ok=True)
    fh = open(canvas_dir / LOCK_FILE, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _locked_existing(canvas_dir: Path, canvas_id: str):
    """Lock a canvas that must exist - never create a directory for one that does not."""
    if not (canvas_dir / SCENE_FILE).exists():
        raise CanvasNotFound(canvas_id)
    return _locked(canvas_dir)


def _unlock(fh) -> None:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _write_scene_atomic(canvas_dir: Path, canvas: Canvas) -> None:
    tmp = canvas_dir / f".{SCENE_FILE}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(canvas.to_dict(), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(canvas_dir / SCENE_FILE)
    finally:
        tmp.unlink(missing_ok=True)


def _log_op(canvas_dir: Path, record: dict) -> None:
    with open(canvas_dir / OPS_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({**record, "at": time.time()}, ensure_ascii=False, separators=(",", ":")) + "\n")


def _title(title: str) -> str:
    return " ".join(str(title).split())[:MAX_TITLE] or "Untitled"


def create_canvas(
    tenant_id: str, owner_scope: str, owner_ref: str, *, title: str, added_by: str,
) -> Canvas:
    canvas_id = _new_id()
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    set_dir = tenant_canvas_set_dir(tenant_id, owner_scope, owner_ref)
    existing = list(set_dir.glob("*")) if set_dir.exists() else []
    order = len([p for p in existing if (p / SCENE_FILE).exists()])
    now = time.time()
    canvas = Canvas(
        canvas_id=canvas_id, tenant_id=tenant_id, owner_scope=owner_scope, owner_ref=owner_ref,
        title=_title(title), order=order, version=0, layers=(), created_at=now, updated_at=now,
    )
    audit.emit(
        "canvas.created", tenant_id=tenant_id, canvas_id=canvas_id,
        owner_scope=owner_scope, owner_ref=owner_ref, added_by=added_by,
    )
    fh = _locked(canvas_dir)
    try:
        _write_scene_atomic(canvas_dir, canvas)
        (canvas_dir / ASSETS_DIR).mkdir(exist_ok=True)
    finally:
        _unlock(fh)
    return canvas


def load_canvas(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str) -> Canvas:
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    scene_path = canvas_dir / SCENE_FILE
    if not scene_path.exists():
        raise CanvasNotFound(canvas_id)
    return Canvas.from_dict(json.loads(scene_path.read_text(encoding="utf-8")))


def list_canvas_set(tenant_id: str, owner_scope: str, owner_ref: str) -> list[Canvas]:
    set_dir = tenant_canvas_set_dir(tenant_id, owner_scope, owner_ref)
    if not set_dir.exists():
        return []
    canvases = []
    for child in set_dir.iterdir():
        scene_path = child / SCENE_FILE
        if not scene_path.exists():
            continue
        try:
            canvases.append(Canvas.from_dict(json.loads(scene_path.read_text(encoding="utf-8"))))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # One damaged file must not hide every other drawing of the set.
            logger.warning("canvas %s: scene file is unreadable, left out of the list", child.name)
    return sorted(canvases, key=lambda c: c.order)


def rename_canvas(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, title: str, added_by: str = "user",
) -> Canvas:
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    fh = _locked_existing(canvas_dir, canvas_id)
    try:
        canvas = load_canvas(tenant_id, owner_scope, owner_ref, canvas_id)
        audit.emit("canvas.renamed", tenant_id=tenant_id, canvas_id=canvas_id, added_by=added_by)
        renamed = replace(canvas, title=_title(title), updated_at=time.time())
        _write_scene_atomic(canvas_dir, renamed)
        return renamed
    finally:
        _unlock(fh)


def delete_canvas(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, added_by: str) -> None:
    import shutil

    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    if not (canvas_dir / SCENE_FILE).exists():
        raise CanvasNotFound(canvas_id)
    audit.emit(
        "canvas.deleted", tenant_id=tenant_id, canvas_id=canvas_id,
        owner_scope=owner_scope, owner_ref=owner_ref, added_by=added_by,
    )
    shutil.rmtree(canvas_dir)


def save_asset(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, data: bytes, ext: str,
    added_by: str = "user",
) -> str:
    """Write an image asset under the canvas's ``assets/`` dir; return its id. The caller has checked
    that ``data`` is an image."""
    asset_id = _new_id()
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    if not (canvas_dir / SCENE_FILE).exists():
        raise CanvasNotFound(canvas_id)
    audit.emit("canvas.asset_uploaded", tenant_id=tenant_id, canvas_id=canvas_id, asset_id=asset_id, added_by=added_by)
    assets_dir = canvas_dir / ASSETS_DIR
    assets_dir.mkdir(parents=True, exist_ok=True)
    safe_ext = "".join(c for c in ext if c.isalnum())[:8] or "bin"
    (assets_dir / f"{asset_id}.{safe_ext}").write_bytes(data)
    return asset_id


def _refuse_stale(canvas: Canvas, base_version: int, added_by: str) -> None:
    if canvas.version == base_version:
        return
    audit.emit(
        "canvas.op_rejected_stale_version", tenant_id=canvas.tenant_id, canvas_id=canvas.canvas_id,
        added_by=added_by, base_version=base_version, current_version=canvas.version,
    )
    raise StaleVersion(base_version, canvas.version)


def append_op(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *,
    op: str, layer: Layer, added_by: str, base_version: int, rebase: bool = False, op_id: str | None = None,
) -> Canvas:
    """Add one layer on top. See the module docstring for ``rebase``.

    Raises :class:`CanvasNotFound`, :class:`DuplicateLayer` (rebase, id already there),
    :class:`StaleVersion` (no rebase) or ``ValueError`` when the drawing is full.
    """
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    layer = _fit_image_layer(layer, canvas_dir)
    fh = _locked_existing(canvas_dir, canvas_id)
    try:
        canvas = load_canvas(tenant_id, owner_scope, owner_ref, canvas_id)
        if rebase:
            if any(existing.layer_id == layer.layer_id for existing in canvas.layers):
                raise DuplicateLayer(layer.layer_id)
        else:
            _refuse_stale(canvas, base_version, added_by)
        if len(canvas.layers) >= MAX_LAYERS:
            raise ValueError(f"this drawing is full ({MAX_LAYERS} layers): merge layers or start a new one")
        updated = canvas.new_version(canvas.layers + (layer,))
        event = "canvas.image_imported" if layer.type == "image" else "canvas.layer_added"
        details: dict = dict(
            tenant_id=tenant_id, canvas_id=canvas_id, layer_id=layer.layer_id,
            added_by=added_by, version=updated.version,
        )
        if event == "canvas.image_imported":
            details["asset_id"] = layer.asset_ref
        else:
            details["layer_type"] = layer.type
        audit.emit(event, **details)
        _write_scene_atomic(canvas_dir, updated)
        _log_op(canvas_dir, {
            "op": op, "layer": layer.to_dict(), "added_by": added_by, "base_version": canvas.version,
            "resulting_version": updated.version, **({"op_id": op_id} if op_id else {}),
        })
        return updated
    finally:
        _unlock(fh)


#: Ops the agent may send. ``restore_layers`` (undo) is the person's alone.
AGENT_MUTATION_OPS = ("remove_layers", "merge_layers", "update_layer")
MUTATION_OPS = AGENT_MUTATION_OPS + ("restore_layers",)
#: Fields ``update_layer`` may change. Identity (layer_id, type, added_by, created_at, strokes)
#: is never editable - a layer's content is only replaced by a merge, never edited in place.
UPDATABLE_FIELDS = ("group", "opacity", "shadow", "style", "text", "font", "x", "y", "w", "h")


def check_mutation_input(op: str, payload: object) -> None:
    """The shape of a mutation payload, before any canvas is read. Raises ``ValueError``."""
    if op not in MUTATION_OPS:
        raise ValueError("unknown canvas op")
    if not isinstance(payload, dict):
        raise ValueError("layer must be an object")
    if op in ("remove_layers", "merge_layers"):
        ids = payload.get("source_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"{op} needs layer.source_ids (non-empty list of layer ids)")
        if op == "merge_layers" and len(set(ids)) < 2:
            raise ValueError("merge needs at least two layers")
        if op == "merge_layers":
            check_layer_input({"layer_id": payload.get("layer_id") or "new", "type": "text", "group": payload.get("group")})
    elif op == "update_layer":
        if not isinstance(payload.get("layer_id"), str):
            raise ValueError("update_layer needs layer.layer_id")
        changes = {k: payload[k] for k in UPDATABLE_FIELDS if k in payload}
        if not changes:
            raise ValueError(f"update_layer changes one of {', '.join(UPDATABLE_FIELDS)}")
        # None is allowed only where it means "take it away"
        check_layer_input({"layer_id": "new", "type": "text", **changes})
    else:
        layers = payload.get("layers", [])
        remove = payload.get("remove_ids", [])
        if not isinstance(layers, list) or not isinstance(remove, list) or not (layers or remove):
            raise ValueError("restore_layers needs layers and/or remove_ids")
        if not all(isinstance(i, str) for i in remove):
            raise ValueError("restore_layers.remove_ids holds layer ids")
        for entry in layers:
            if not isinstance(entry, dict) or not isinstance(entry.get("index"), int):
                raise ValueError("restore_layers.layers holds {index, layer} entries")
            check_layer_input(entry.get("layer"))
        if len({entry["layer"]["layer_id"] for entry in layers}) < len(layers):
            raise ValueError("restore_layers names a layer twice")


def _merge(canvas: Canvas, payload: dict, added_by: str) -> tuple[Layer, ...]:
    by_id = {layer.layer_id: layer for layer in canvas.layers}
    drop = set(payload["source_ids"])
    if payload.get("layer_id") in by_id and not drop & set(by_id):
        return canvas.layers        # the same request again: already merged
    # In the order they lie on the canvas, whatever order they were selected in: the picture stays the same.
    sources = [layer for layer in canvas.layers if layer.layer_id in drop]
    if len(sources) != len(drop):
        raise ValueError("a layer to merge is no longer on the canvas")
    if any(layer.type != "stroke_group" for layer in sources):
        raise ValueError("only stroke layers can be merged")
    merged_id = payload.get("layer_id") or _new_id()
    if merged_id in by_id and merged_id not in drop:
        raise ValueError("layer.layer_id is already used by another layer")
    merged = Layer(
        layer_id=merged_id, type="stroke_group", added_by=added_by, created_at=time.time(),  # type: ignore[arg-type]
        # A layer's own opacity and shadow move onto its strokes, so the picture looks the same afterwards.
        strokes=tuple(
            replace(stroke, opacity=stroke.opacity * layer.opacity, shadow=stroke.shadow or layer.shadow)
            for layer in sources for stroke in layer.strokes
        ),
        group=payload.get("group") or sources[-1].group,
    )
    if len(merged.strokes) > MAX_STROKES_PER_LAYER:
        raise ValueError(f"the merged layer would hold more than {MAX_STROKES_PER_LAYER} strokes")
    out: list[Layer] = []
    for layer in canvas.layers:
        if layer.layer_id == sources[-1].layer_id:
            out.append(merged)      # takes the place of the topmost source
        elif layer.layer_id not in drop:
            out.append(layer)
    return tuple(out)


def _restore(canvas: Canvas, payload: dict) -> tuple[Layer, ...]:
    """Undo: take layers out and put earlier ones back where they were. Keeps each layer's author. A layer that is
    on the canvas stays as it is now - an older copy never replaces it."""
    remove = set(payload.get("remove_ids", []))
    out = [layer for layer in canvas.layers if layer.layer_id not in remove]
    present = {layer.layer_id for layer in out}
    entries = [entry for entry in payload.get("layers", []) if entry["layer"]["layer_id"] not in present]
    for entry in sorted(entries, key=lambda e: e["index"]):
        raw = entry["layer"]
        author = "agent" if raw.get("added_by") == "agent" else "user"
        out.insert(max(0, min(entry["index"], len(out))), Layer.from_input(raw, added_by=author))
    # Undo may go over the limit (somebody drew meanwhile): refusing it would lose the person's layer for good.
    if len(out) > 2 * MAX_LAYERS:
        raise ValueError(f"this drawing is full ({MAX_LAYERS} layers)")
    return tuple(out)


def apply_mutation(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *,
    op: str, payload: dict, added_by: str, base_version: int, rebase: bool = False, op_id: str | None = None,
) -> Canvas:
    """Remove, merge, update or restore layers. See the module docstring for ``rebase``.

    Raises :class:`CanvasNotFound`, :class:`StaleVersion` or ``ValueError``; nothing is written then.
    """
    check_mutation_input(op, payload)
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    fh = _locked_existing(canvas_dir, canvas_id)
    try:
        canvas = load_canvas(tenant_id, owner_scope, owner_ref, canvas_id)
        by_id = {layer.layer_id: layer for layer in canvas.layers}
        targets = [payload["layer_id"]] if op == "update_layer" else payload.get("source_ids", [])
        own_only = all(by_id[t].added_by == "agent" for t in targets if t in by_id)
        if not (rebase and (added_by == "user" or own_only)):
            _refuse_stale(canvas, base_version, added_by)

        if op == "remove_layers":
            if not any(t in by_id for t in targets):
                return canvas       # already gone: what was asked for is the case
            layers = tuple(layer for layer in canvas.layers if layer.layer_id not in set(targets))
            event, count = "canvas.layers_removed", len(canvas.layers) - len(layers)
        elif op == "merge_layers":
            layers = _merge(canvas, payload, added_by)
            event, count = "canvas.layers_merged", len(targets)
        elif op == "restore_layers":
            layers = _restore(canvas, payload)
            event, count = "canvas.layers_restored", len(payload.get("layers", []))
        else:
            current = by_id.get(payload["layer_id"])
            if current is None:
                raise ValueError("the layer to change is no longer on the canvas")
            raw = {**current.to_dict(), **{k: payload[k] for k in UPDATABLE_FIELDS if k in payload}}
            changed = Layer.from_input(raw, added_by=current.added_by)
            layers = tuple(changed if layer.layer_id == current.layer_id else layer for layer in canvas.layers)
            event, count = "canvas.layer_updated", 1

        if layers == canvas.layers:
            return canvas           # nothing to change: a repeated request, or an undo of what is already so
        updated = canvas.new_version(layers)
        audit.emit(event, tenant_id=tenant_id, canvas_id=canvas_id, added_by=added_by,
                   version=updated.version, layer_count=count)
        _write_scene_atomic(canvas_dir, updated)
        _log_op(canvas_dir, {
            "op": op, "payload": payload, "added_by": added_by, "base_version": canvas.version,
            "resulting_version": updated.version, **({"op_id": op_id} if op_id else {}),
        })
        return updated
    finally:
        _unlock(fh)
