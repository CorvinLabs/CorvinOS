"""Canvas scene persistence (ADR-2371 / CONCEPT-0154, NOTE-0028 §5-6).

Single-writer discipline per canvas: every mutation goes through
:func:`append_op`, which holds an flock on the canvas directory's own
``.lock`` file for the read-modify-write — the same per-resource-flock
pattern CLAUDE.md documents for ``cel_anchors/.store.lock``. This is the ONE
function both the WS handler (user strokes) and the agent-ops-inbox drain
(see NOTE-0028 §13, not yet built) call — there is no separate "agent write
path" that bypasses the version check or the audit emission.
"""

from __future__ import annotations

import fcntl
import json
import time
import uuid
from dataclasses import replace
from pathlib import Path

from core.canvas import audit
from core.canvas.models import Canvas, Layer
from core.canvas.paths import tenant_canvas_dir, tenant_canvas_set_dir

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


def _new_id() -> str:
    return uuid.uuid4().hex


def _locked(canvas_dir: Path):
    canvas_dir.mkdir(parents=True, exist_ok=True)
    lock_path = canvas_dir / LOCK_FILE
    fh = open(lock_path, "a+")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _unlock(fh) -> None:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _write_scene_atomic(canvas_dir: Path, canvas: Canvas) -> None:
    tmp = canvas_dir / f".{SCENE_FILE}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(canvas.to_dict(), ensure_ascii=False))
    tmp.replace(canvas_dir / SCENE_FILE)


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
        title=title, order=order, version=0, layers=(), created_at=now, updated_at=now,
    )
    fh = _locked(canvas_dir)
    try:
        _write_scene_atomic(canvas_dir, canvas)
        (canvas_dir / ASSETS_DIR).mkdir(exist_ok=True)
    finally:
        _unlock(fh)
    audit.emit(
        "canvas.created", tenant_id=tenant_id, canvas_id=canvas_id,
        owner_scope=owner_scope, owner_ref=owner_ref, added_by=added_by,
    )
    return canvas


def load_canvas(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str) -> Canvas:
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    scene_path = canvas_dir / SCENE_FILE
    if not scene_path.exists():
        raise CanvasNotFound(canvas_id)
    return Canvas.from_dict(json.loads(scene_path.read_text()))


def list_canvas_set(tenant_id: str, owner_scope: str, owner_ref: str) -> list[Canvas]:
    set_dir = tenant_canvas_set_dir(tenant_id, owner_scope, owner_ref)
    if not set_dir.exists():
        return []
    canvases = []
    for child in set_dir.iterdir():
        scene_path = child / SCENE_FILE
        if scene_path.exists():
            canvases.append(Canvas.from_dict(json.loads(scene_path.read_text())))
    return sorted(canvases, key=lambda c: c.order)


def rename_canvas(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, title: str) -> Canvas:
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    fh = _locked(canvas_dir)
    try:
        canvas = load_canvas(tenant_id, owner_scope, owner_ref, canvas_id)
        renamed = Canvas(
            canvas_id=canvas.canvas_id, tenant_id=canvas.tenant_id,
            owner_scope=canvas.owner_scope, owner_ref=canvas.owner_ref,
            title=title, order=canvas.order, version=canvas.version,
            layers=canvas.layers, created_at=canvas.created_at, updated_at=time.time(),
        )
        _write_scene_atomic(canvas_dir, renamed)
        return renamed
    finally:
        _unlock(fh)


def delete_canvas(tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, added_by: str) -> None:
    import shutil

    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    if not (canvas_dir / SCENE_FILE).exists():
        raise CanvasNotFound(canvas_id)
    shutil.rmtree(canvas_dir)
    audit.emit(
        "canvas.deleted", tenant_id=tenant_id, canvas_id=canvas_id,
        owner_scope=owner_scope, owner_ref=owner_ref, added_by=added_by,
    )


def save_asset(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *, data: bytes, ext: str,
) -> str:
    """Write an image asset under the canvas's ``assets/`` dir; return its id.

    Caller is responsible for running this through the L34 Data Flow Guard
    BEFORE calling this function — this function only persists bytes already
    cleared, it performs no classification itself.
    """
    asset_id = _new_id()
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    assets_dir = canvas_dir / ASSETS_DIR
    assets_dir.mkdir(parents=True, exist_ok=True)
    safe_ext = "".join(c for c in ext if c.isalnum())[:8] or "bin"
    (assets_dir / f"{asset_id}.{safe_ext}").write_bytes(data)
    return asset_id


def append_op(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str, *,
    op: str, layer: Layer, added_by: str, base_version: int,
) -> Canvas:
    """Apply one layer-adding op if ``base_version`` matches the current version.

    Raises :class:`StaleVersion` (after emitting ``canvas.op_rejected_stale_version``)
    when the caller's view of the document is out of date — the caller must
    reload and resubmit, never silently overwrite (NOTE-0028 §6).
    """
    canvas_dir = tenant_canvas_dir(tenant_id, owner_scope, owner_ref, canvas_id)
    layer = _fit_image_layer(layer, canvas_dir)
    fh = _locked(canvas_dir)
    try:
        canvas = load_canvas(tenant_id, owner_scope, owner_ref, canvas_id)
        if canvas.version != base_version:
            audit.emit(
                "canvas.op_rejected_stale_version", tenant_id=tenant_id, canvas_id=canvas_id,
                added_by=added_by, base_version=base_version, current_version=canvas.version,
            )
            raise StaleVersion(base_version, canvas.version)

        updated = canvas.new_version(canvas.layers + (layer,))
        _write_scene_atomic(canvas_dir, updated)

        ops_log = canvas_dir / OPS_LOG_FILE
        record = {
            "op": op, "layer": layer.to_dict(), "added_by": added_by,
            "base_version": base_version, "resulting_version": updated.version, "at": time.time(),
        }
        with open(ops_log, "a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    finally:
        _unlock(fh)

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
    return updated
