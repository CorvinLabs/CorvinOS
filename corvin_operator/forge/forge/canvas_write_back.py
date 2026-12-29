"""Privileged write-back for the three canvas/board-sketch Forge tools (ADR pending, see
Corvin-Knowledge; operator report 2026-12-24/25: an agent's drawing never appeared anywhere).

Root cause: ``assistant.canvas_draw`` / ``assistant.canvas_import_image`` / ``assistant.
board_sketch`` used ``x-bind: rw`` on their write-target path (``inbox_path`` /
``dest_asset_path`` / ``dest_png_path`` / ``dest_json_path``). ``runner.py``'s
``_guard_bind_target`` confines EVERY ``x-bind`` path to under ``/tmp`` (FND-21 + R2-11 +
R2-12 - a load-bearing, tool-agnostic guard against an arbitrary host-file write/read
primitive from untrusted sandboxed code) - a REAL canvas's inbox/asset path never is under
``/tmp``, so every such call was silently rejected by the sandbox before the tool's own code
ever ran. Every earlier "E2E proof" of this feature in this session's history used a `/tmp`-
rooted sandbox canvas specifically to avoid touching real tenant data - which, unintentionally,
never exercised this exact failure at all.

Fix, WITHOUT touching ``_guard_bind_target`` (that guard protects every OTHER Forge tool too -
widening it for this one case would widen the arbitrary-host-write surface for anything untrusted
that chooses to call itself `assistant.*` in the future, and the guard applies identically to
``x-bind: ro`` - so ``canvas_import_image``'s SOURCE read was exactly as broken as the two writes):
none of the three tools touch a real tenant path from INSIDE the sandbox any more - the `x-bind`
annotations on every one of those schema fields are removed, so the runner never attempts to
bind-mount them at all; the paths travel through as plain JSON strings. ``canvas_draw`` and
``board_sketch`` still do real, legitimate in-sandbox work (building the op record; rendering the
PNG via Pillow) and return it as plain tool OUTPUT. ``canvas_import_image`` has no legitimate
in-sandbox work left at all once its own source read is also excluded - it is reduced to a
schema/shape check. ``MCPServer`` (this process, UNSANDBOXED, trusted CorvinOS code) performs
every real file read/write itself, from here, strictly after the sandboxed run already succeeded.

This is a NEW privilege boundary and is deliberately narrow and explicit, not a blanket
"trusted code can write anywhere" lever:

  - Exactly three tool names are recognised (``_HANDLERS`` below) - nothing else gets this
    treatment, now or by accident.
  - Each handler validates its OWN target path before writing ANYTHING - confined to this
    run's own tenant's canvases tree (``tenant_home(tid)/canvases/...``) or sessions tree
    (``tenant_home(tid)/sessions/...``), AND to the exact filename the operation is for. A
    forged/confused ``inbox_path`` (e.g. pointing at another tenant, or a file that is not
    ``agent_ops_inbox.jsonl``) is refused here - the sandbox's own confinement is gone for this
    path, so this module is now the ONLY thing standing between a bad argument and an arbitrary
    write inside this tenant's own tree. It does not and cannot verify the file belongs to a
    canvas/session that actually exists (`Layer`/`append_op` and the chat_runtime board-drain
    already do that on the READ/apply side).
  - Every write is audited via :mod:`core.canvas.audit` (the canvas ones) - never silent,
    exactly like the REST route and the agent-ops-inbox drain already are.
  - A failure here is a TOOL failure, not swallowed into a false "success" - the caller
    (``mcp_server.py``) must turn an exception from here into a `tool error:` response.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

CANVAS_DRAW = "assistant.canvas_draw"
CANVAS_IMPORT_IMAGE = "assistant.canvas_import_image"
BOARD_SKETCH = "assistant.board_sketch"

AGENT_OPS_INBOX_NAME = "agent_ops_inbox.jsonl"
AGENT_BOARD_INBOX_NAME = "agent_board_inbox.jsonl"

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # the same ceiling as the console's upload route


class PrivilegedWriteError(ValueError):
    """The target path failed this module's own confinement check, or the write itself failed.

    Raised instead of writing anything - never a partial write."""


def _tenant_canvases_root(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home  # same canonical resolver core/canvas/paths.py uses

    return (tenant_home(tenant_id) / "canvases").resolve()


def _tenant_sessions_root(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home

    return (tenant_home(tenant_id) / "sessions").resolve()


def _confine(path_str: Any, *, root: Path, required_name: str | None = None) -> Path:
    if not isinstance(path_str, str) or not path_str:
        raise PrivilegedWriteError("missing or non-string target path")
    target = Path(path_str).resolve()
    if required_name is not None and target.name != required_name:
        raise PrivilegedWriteError(f"expected a path named {required_name!r}, got {target.name!r}")
    try:
        target.relative_to(root)
    except ValueError:
        raise PrivilegedWriteError(f"path {path_str!r} is not under this tenant's own {root.name} tree") from None
    return target


def _check_canvas_record(record: dict) -> None:
    """Refuse an op the console drain would drop, so the agent hears about it: the same checks, before
    the op is queued."""
    from core.canvas import storage
    from core.canvas.models import check_layer_input

    op, layer = record.get("op"), record.get("layer")
    if isinstance(record.get("base_version"), bool) or not isinstance(record.get("base_version"), int):
        raise PrivilegedWriteError("base_version must be an integer")
    expected = {"add_stroke_layer": "stroke_group", "add_text_layer": "text", "add_image_layer": "image"}.get(op)
    if expected is None and op not in storage.AGENT_MUTATION_OPS:
        raise PrivilegedWriteError("unknown canvas op")
    try:
        if expected is None:
            storage.check_mutation_input(op, layer)
            return
        check_layer_input(layer)
    except ValueError as exc:
        raise PrivilegedWriteError(str(exc)) from None
    if layer["type"] != expected:
        raise PrivilegedWriteError(f"{op} needs layer.type = {expected!r}")


def _apply_canvas_draw(tenant_id: str, args: dict, data: dict) -> dict:
    record = data.get("record")
    if not isinstance(record, dict):
        raise PrivilegedWriteError("assistant.canvas_draw returned no 'record' to write")
    target = _confine(args.get("inbox_path"), root=_tenant_canvases_root(tenant_id), required_name=AGENT_OPS_INBOX_NAME)
    _check_canvas_record(record)
    if not (target.parent / "scene.json").is_file():
        raise PrivilegedWriteError("this canvas no longer exists: the person has deleted it or opened another one")
    _audit_canvas("canvas.agent_tool_write_applied", tenant_id=tenant_id, tool=CANVAS_DRAW, path=str(target))
    with open(target, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"wrote": str(target)}


def _apply_canvas_import_image(tenant_id: str, args: dict, data: dict) -> dict:
    # Unlike canvas_draw/board_sketch, nothing legitimate can be computed about an image INSIDE
    # the sandbox here: reading source_image_path is itself an x-bind:ro path, confined to /tmp
    # by the exact same runner.py guard as the write side - a real source (a just-generated
    # image under the tenant's own forge/session tree, or an existing canvas asset) is no more
    # under /tmp than the destination is. So both the read AND the write happen here, from the
    # trusted process, directly off the original arguments - the sandboxed tool run before this
    # is reduced to a schema/shape check (see assistant.canvas_import_image.py).
    from core.paths.tenant import tenant_home

    src = _confine(args.get("source_image_path"), root=tenant_home(tenant_id).resolve())
    dst = _confine(args.get("dest_asset_path"), root=_tenant_canvases_root(tenant_id))
    if dst.parent.name != "assets":
        raise PrivilegedWriteError(f"dest_asset_path must be inside an 'assets' directory, got {dst.parent!s}")
    # The console serves an asset by its alphanumeric id: any other name could never be shown.
    if not dst.stem.isalnum() or dst.suffix.lower() not in _IMAGE_SUFFIXES:
        raise PrivilegedWriteError("dest_asset_path must be named <letters and digits>.png|jpg|jpeg|webp")
    if not src.is_file():
        raise PrivilegedWriteError(f"source_image_path does not exist or is not a file: {src}")
    if src.stat().st_size > _MAX_IMAGE_BYTES:
        raise PrivilegedWriteError(f"the image is larger than {_MAX_IMAGE_BYTES // (1024 * 1024)} MiB")
    raw = src.read_bytes()
    # The source may be any file of this tenant, so prove it IS an image: a secret or a log must not
    # become a canvas asset the console serves.
    if not (raw.startswith(b"\x89PNG\r\n\x1a\n") or raw.startswith(b"\xff\xd8\xff")
            or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")):
        raise PrivilegedWriteError("source_image_path is not a PNG, JPEG or WebP image")
    if dst.exists():
        raise PrivilegedWriteError("dest_asset_path already exists: choose a new name")
    _audit_canvas("canvas.agent_tool_write_applied", tenant_id=tenant_id, tool=CANVAS_IMPORT_IMAGE, path=str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(dst, "xb") as f:  # never over a picture another layer shows
            f.write(raw)
    except FileExistsError:
        raise PrivilegedWriteError("dest_asset_path already exists: choose a new name") from None
    return {"wrote": str(dst), "bytes": len(raw)}


def _apply_board_sketch(tenant_id: str, args: dict, data: dict) -> dict:
    png_b64 = data.get("png_b64")
    drawing = data.get("drawing")
    if not isinstance(png_b64, str) or not isinstance(drawing, dict):
        raise PrivilegedWriteError("assistant.board_sketch returned no png_b64/drawing to write")
    root = _tenant_sessions_root(tenant_id)
    png_target = _confine(args.get("dest_png_path"), root=root)
    json_target = _confine(args.get("dest_json_path"), root=root)
    inbox_target = _confine(args.get("inbox_path"), root=root, required_name=AGENT_BOARD_INBOX_NAME)
    try:
        png_bytes = base64.b64decode(png_b64, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise PrivilegedWriteError(f"png_b64 did not decode: {exc}") from exc
    for p in (png_target, json_target, inbox_target):
        p.parent.mkdir(parents=True, exist_ok=True)
    png_target.write_bytes(png_bytes)
    json_target.write_text(json.dumps(drawing, ensure_ascii=False), encoding="utf-8")
    caption = str(data.get("caption") or "")[:2000]
    entry = {"png": png_target.name, "text": caption}
    with open(inbox_target, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"wrote": [str(png_target), str(json_target), str(inbox_target)]}


def _audit_canvas(event: str, **kwargs: Any) -> None:
    """Audit first: called before the write, and without a chain record nothing is written."""
    from core.canvas import audit as _canvas_audit

    try:
        _canvas_audit.emit(event, **kwargs)
    except Exception as exc:  # noqa: BLE001
        raise PrivilegedWriteError(f"the change could not be recorded, so it was not made ({type(exc).__name__})") from None


def _audit_denied(tenant_id: str, tool: str, error: str) -> None:
    """Best-effort: a failing chain must not replace the reason of the refusal itself. stderr, because the MCP
    server's stdout is the protocol."""
    try:
        _audit_canvas("canvas.agent_tool_write_denied", tenant_id=tenant_id, tool=tool, error=error)
    except PrivilegedWriteError as exc:
        import sys

        print(f"canvas_write_back: refusal not recorded: {exc}", file=sys.stderr)


_HANDLERS = {
    CANVAS_DRAW: _apply_canvas_draw,
    CANVAS_IMPORT_IMAGE: _apply_canvas_import_image,
    BOARD_SKETCH: _apply_board_sketch,
}

# board_sketch's targets are a different subsystem (chat_runtime's session/board inbox, not
# core.canvas) - only the two real canvas tools get a core.canvas audit trail here.
_AUDITED_TOOLS = {CANVAS_DRAW, CANVAS_IMPORT_IMAGE}


def apply_privileged_write(tool_name: str, tenant_id: str, args: dict, data: dict) -> dict | None:
    """Dispatches to the matching handler if `tool_name` is one of the three recognised canvas/
    board-sketch tools; returns ``None`` (nothing to do) for every other tool name - the single
    call site in ``mcp_server.py`` calls this unconditionally after every successful tool run.

    Raises :class:`PrivilegedWriteError` (never masked) on a confinement refusal or a write
    failure - the caller must turn that into a tool-error response, not a false success."""
    handler = _HANDLERS.get(tool_name)
    if handler is None:
        return None
    if not isinstance(tenant_id, str) or not tenant_id:
        raise PrivilegedWriteError(f"{tool_name}: no tenant_id resolved for this run - refusing to write anything")
    try:
        return handler(tenant_id, args, data if isinstance(data, dict) else {})
    except Exception as exc:
        if tool_name in _AUDITED_TOOLS:
            # The type only: a message can quote what was drawn or a path, and the chain is permanent.
            _audit_denied(tenant_id, tool_name, type(exc).__name__)
        raise
