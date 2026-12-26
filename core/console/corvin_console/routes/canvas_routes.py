"""Canvas panel — REST + live-broadcast WS (ADR-2371 / CONCEPT-0154).

Phase 2 of the plan in Corvin-Knowledge NOTE-0028 §11. Mutation goes through
``core.canvas.storage`` (the single writer, used identically by the user's
REST calls here and, later, by the agent-ops-inbox drain — see NOTE-0028
§13); every successful mutation additionally publishes onto
``canvas_live`` so every other open viewer of that canvas sees it without
reloading.

NOT yet wired here: the L34 Data Flow Guard check on an uploaded image
before it is persisted (``upload_asset`` below). Flagging explicitly rather
than silently shipping an ungated upload path — this must land before the
asset-upload endpoint is used with real (non-test) image data.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, WebSocket
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import auth as session_auth
from .. import canvas_agent_inbox, canvas_live
from ..deps import require_session

from core.canvas import storage
from core.canvas.models import Canvas, Layer
from core.canvas.paths import CANVAS_OWNER_SCOPES, tenant_canvas_dir

router = APIRouter()


def _agent_inbox_path(tenant_id: str, canvas: Canvas) -> str:
    """The side chat hands this to the agent (as context, with the canvas's current
    ``version``) so it can call ``assistant.canvas_draw``/``assistant.canvas_import_image``
    on THIS canvas instead of guessing a path — the JS extension host must never compose a
    tenant path by hand (CLAUDE.md), and `canvas_agent_inbox.inbox_path_for` is the one
    place that already does it correctly."""
    ref = canvas_live.CanvasRef(
        tenant_id=tenant_id, owner_scope=canvas.owner_scope, owner_ref=canvas.owner_ref,
        canvas_id=canvas.canvas_id,
    )
    return canvas_agent_inbox.inbox_path_for(ref)

#: An uploaded image this large would blow past what a canvas layer needs
#: and is almost certainly the wrong file — reject before it ever reaches
#: disk. Not a substitute for a real per-tenant storage quota (NOTE-0028 §12,
#: open question), just a sane per-asset ceiling.
_MAX_ASSET_BYTES = 10 * 1024 * 1024
_ALLOWED_ASSET_CONTENT_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def _check_scope(owner_scope: str) -> None:
    if owner_scope not in CANVAS_OWNER_SCOPES:
        raise HTTPException(400, f"owner_scope must be one of {sorted(CANVAS_OWNER_SCOPES)}")


def _project_canvas(canvas: Canvas, tenant_id: str) -> dict[str, Any]:
    return {**canvas.to_dict(), "agent_inbox_path": _agent_inbox_path(tenant_id, canvas)}


class CreateCanvasBody(BaseModel):
    title: str = "Untitled"


class RenameCanvasBody(BaseModel):
    title: str


class AppendOpBody(BaseModel):
    op: str
    layer: dict[str, Any]
    base_version: int


@router.get("/canvas/sets/{owner_scope}/{owner_ref}")
def list_canvas_set(
    owner_scope: str, owner_ref: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    canvases = storage.list_canvas_set(rec.tenant_id, owner_scope, owner_ref)
    return {"canvases": [_project_canvas(c, rec.tenant_id) for c in canvases]}


@router.post("/canvas/sets/{owner_scope}/{owner_ref}")
def create_canvas(
    owner_scope: str, owner_ref: str, body: CreateCanvasBody,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    canvas = storage.create_canvas(rec.tenant_id, owner_scope, owner_ref, title=body.title, added_by="user")
    return _project_canvas(canvas, rec.tenant_id)


@router.get("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def get_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    try:
        canvas = storage.load_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return _project_canvas(canvas, rec.tenant_id)


@router.patch("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def rename_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str, body: RenameCanvasBody,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    try:
        canvas = storage.rename_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id, title=body.title)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return _project_canvas(canvas, rec.tenant_id)


@router.delete("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def delete_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    try:
        storage.delete_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id, added_by="user")
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return {"deleted": canvas_id}


@router.post("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/assets")
async def upload_asset(
    owner_scope: str, owner_ref: str, canvas_id: str, file: UploadFile,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    ext = _ALLOWED_ASSET_CONTENT_TYPES.get(file.content_type or "")
    if ext is None:
        raise HTTPException(415, f"unsupported content type: {file.content_type!r}")
    data = await file.read(_MAX_ASSET_BYTES + 1)
    if len(data) > _MAX_ASSET_BYTES:
        raise HTTPException(413, "asset exceeds the per-upload size limit")
    try:
        storage.load_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    asset_id = storage.save_asset(rec.tenant_id, owner_scope, owner_ref, canvas_id, data=data, ext=ext)
    return {"asset_id": asset_id}


@router.get("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/assets/{asset_id}")
def get_asset(
    owner_scope: str, owner_ref: str, canvas_id: str, asset_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> FileResponse:
    _check_scope(owner_scope)
    # asset_id comes straight from storage.save_asset's own uuid4().hex, never
    # user-composed path segments - still re-validate the shape defensively
    # before it reaches a filesystem glob.
    if not asset_id.isalnum():
        raise HTTPException(400, "malformed asset id")
    assets_dir = tenant_canvas_dir(rec.tenant_id, owner_scope, owner_ref, canvas_id) / "assets"
    matches = sorted(assets_dir.glob(f"{asset_id}.*")) if assets_dir.exists() else []
    if not matches:
        raise HTTPException(404, "asset not found")
    return FileResponse(matches[0])


@router.post("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/ops")
def append_op(
    owner_scope: str, owner_ref: str, canvas_id: str, body: AppendOpBody,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope)
    if body.op in storage.MUTATION_OPS:
        try:
            canvas = storage.apply_mutation(
                rec.tenant_id, owner_scope, owner_ref, canvas_id,
                op=body.op, payload=body.layer, added_by="user", base_version=body.base_version,
            )
        except storage.CanvasNotFound:
            raise HTTPException(404, "canvas not found") from None
        except storage.StaleVersion as exc:
            raise HTTPException(409, {
                "reason": "stale_version", "base_version": exc.base_version, "current_version": exc.current_version,
            }) from None
        except ValueError as exc:
            raise HTTPException(400, f"invalid {body.op}: {exc}") from None
        canvas_live.publish_canvas_op(rec.tenant_id, canvas_id, {
            "type": "reload", "op": body.op, "added_by": "user", "version": canvas.version,
        })
        return _project_canvas(canvas, rec.tenant_id)

    try:
        layer = Layer.from_dict({**body.layer, "added_by": "user"})
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"malformed layer: {exc}") from None

    try:
        canvas = storage.append_op(
            rec.tenant_id, owner_scope, owner_ref, canvas_id,
            op=body.op, layer=layer, added_by="user", base_version=body.base_version,
        )
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    except storage.StaleVersion as exc:
        raise HTTPException(409, {
            "reason": "stale_version", "base_version": exc.base_version, "current_version": exc.current_version,
        }) from None

    canvas_live.publish_canvas_op(rec.tenant_id, canvas_id, {
        "type": "op", "op": body.op, "layer": layer.to_dict(),
        "added_by": "user", "version": canvas.version,
    })
    return _project_canvas(canvas, rec.tenant_id)


@router.websocket("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/stream")
async def canvas_stream(
    websocket: WebSocket, owner_scope: str, owner_ref: str, canvas_id: str,
) -> None:
    """Receive-only for the client: every op committed via the REST endpoint
    above (by this viewer or another) is forwarded here. The client learns
    the result of its OWN submission from the REST response; this channel is
    for what OTHER actors (another tab, the agent) just did.
    """
    sid_cookie = websocket.cookies.get("corvin_console_sid")
    rec = session_auth.load_session(sid_cookie) if sid_cookie else None
    if rec is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return
    if owner_scope not in CANVAS_OWNER_SCOPES:
        await websocket.accept()
        await websocket.close(code=4400)
        return
    try:
        storage.load_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id)
    except storage.CanvasNotFound:
        await websocket.accept()
        await websocket.close(code=4404)
        return

    await websocket.accept()
    queue, unsubscribe = canvas_live.subscribe_canvas_live(rec.tenant_id, owner_scope, owner_ref, canvas_id)
    canvas_agent_inbox.ensure_drain_running()
    try:
        await websocket.send_json({"type": "ready", "ts": time.time()})
        while True:
            event = await queue.get()
            await websocket.send_json(event)
    except Exception:  # noqa: BLE001 - client disconnect or send failure both end the loop
        pass
    finally:
        unsubscribe()
