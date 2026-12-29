"""Canvas panel — REST + live-broadcast WS (ADR-2371 / CONCEPT-0154).

Phase 2 of the plan in Corvin-Knowledge NOTE-0028 §11. Mutation goes through
``core.canvas.storage`` (the single writer, used identically by the user's
REST calls here and, later, by the agent-ops-inbox drain — see NOTE-0028
§13); every successful mutation additionally publishes onto
``canvas_live`` so every other open viewer of that canvas sees it without
reloading.

Uploaded images stay on this machine: storing one is not a data flow to an engine. The L34 gate applies
where one would happen - when a chat turn hands a drawing to its engine, like any other local file.
Here the bytes only have to BE an image (``_image_ext``), whatever the request claims.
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
from ..deps import require_csrf, require_session

from core.canvas import storage
from core.canvas.models import Canvas, Layer
from core.canvas.paths import CANVAS_OWNER_SCOPES, tenant_canvas_dir
from core.office import index as office_index
from core.office import service as office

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


def _image_ext(data: bytes) -> str | None:
    """png/jpg/webp by the file's own signature; None for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _check_scope(owner_scope: str, owner_ref: str, canvas_id: str | None = None) -> None:
    if owner_scope not in CANVAS_OWNER_SCOPES:
        raise HTTPException(400, f"owner_scope must be one of {sorted(CANVAS_OWNER_SCOPES)}")
    try:
        tenant_canvas_dir("_default", owner_scope, owner_ref, canvas_id or "c")
    except ValueError:
        raise HTTPException(400, "malformed owner or canvas id") from None


def _project_canvas(canvas: Canvas, tenant_id: str) -> dict[str, Any]:
    return {
        **canvas.to_dict(), "agent_inbox_path": _agent_inbox_path(tenant_id, canvas),
        # What this server can do, so a newer page or IDE extension hides what an older one cannot save.
        "ops": ["add_stroke_layer", "add_text_layer", "add_image_layer", *storage.MUTATION_OPS],
    }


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
    _check_scope(owner_scope, owner_ref)
    canvases = storage.list_canvas_set(rec.tenant_id, owner_scope, owner_ref)
    if (owner_scope, owner_ref) == office.PAINT:
        hidden = office_index.trashed(rec.tenant_id)
        canvases = [c for c in canvases if f"drawing:{c.canvas_id}" not in hidden]
    return {"canvases": [_project_canvas(c, rec.tenant_id) for c in canvases]}


@router.post("/canvas/sets/{owner_scope}/{owner_ref}")
def create_canvas(
    owner_scope: str, owner_ref: str, body: CreateCanvasBody,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref)
    canvas = storage.create_canvas(rec.tenant_id, owner_scope, owner_ref, title=body.title, added_by="user")
    return _project_canvas(canvas, rec.tenant_id)


@router.get("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def get_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref, canvas_id)
    try:
        canvas = storage.load_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return _project_canvas(canvas, rec.tenant_id)


@router.patch("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def rename_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str, body: RenameCanvasBody,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref, canvas_id)
    try:
        canvas = storage.rename_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id, title=body.title)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return _project_canvas(canvas, rec.tenant_id)


@router.delete("/canvas/{owner_scope}/{owner_ref}/{canvas_id}")
def delete_canvas(
    owner_scope: str, owner_ref: str, canvas_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref, canvas_id)
    try:
        if (owner_scope, owner_ref) == office.PAINT:  # the shared storage: its trash can give it back
            office.trash_drawing(rec.tenant_id, canvas_id, "user")
        else:
            storage.delete_canvas(rec.tenant_id, owner_scope, owner_ref, canvas_id, added_by="user")
    except (storage.CanvasNotFound, office.ItemNotFound):
        raise HTTPException(404, "canvas not found") from None
    # Whoever still has it open closes it instead of drawing on something that is gone.
    canvas_live.publish_canvas_op(rec.tenant_id, canvas_id, {"type": "deleted"})
    return {"deleted": canvas_id}


@router.post("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/assets")
async def upload_asset(
    owner_scope: str, owner_ref: str, canvas_id: str, file: UploadFile,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref, canvas_id)
    data = await file.read(_MAX_ASSET_BYTES + 1)
    if len(data) > _MAX_ASSET_BYTES:
        raise HTTPException(413, "the image is larger than 10 MB")
    ext = _image_ext(data)
    if ext is None:
        raise HTTPException(415, "only PNG, JPEG and WebP images can be placed on a canvas")
    try:
        asset_id = await asyncio.to_thread(
            storage.save_asset, rec.tenant_id, owner_scope, owner_ref, canvas_id, data=data, ext=ext)
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    return {"asset_id": asset_id}


@router.get("/canvas/{owner_scope}/{owner_ref}/{canvas_id}/assets/{asset_id}")
def get_asset(
    owner_scope: str, owner_ref: str, canvas_id: str, asset_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> FileResponse:
    _check_scope(owner_scope, owner_ref, canvas_id)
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
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    _check_scope(owner_scope, owner_ref, canvas_id)
    where = (rec.tenant_id, owner_scope, owner_ref, canvas_id)
    # The person's op names the layers it touches, so it applies to the current document: somebody else
    # drawing at the same moment must not cost them a stroke. base_version is kept for older clients.
    common = dict(op=body.op, added_by="user", base_version=body.base_version, rebase=True)
    try:
        if body.op in storage.MUTATION_OPS:
            canvas = storage.apply_mutation(*where, payload=body.layer, **common)
            event = {"type": "reload"}
        elif body.op in ("add_stroke_layer", "add_text_layer", "add_image_layer"):
            layer = Layer.from_input(body.layer, added_by="user")
            try:
                canvas = storage.append_op(*where, layer=layer, **common)
            except storage.DuplicateLayer:      # the same request again: it is already there
                return _project_canvas(storage.load_canvas(*where), rec.tenant_id)
            event = {"type": "op", "layer": canvas.layers[-1].to_dict()}
        else:
            raise ValueError("unknown canvas op")
    except storage.CanvasNotFound:
        raise HTTPException(404, "canvas not found") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    canvas_live.publish_canvas_op(rec.tenant_id, canvas_id, {
        **event, "op": body.op, "added_by": "user", "version": canvas.version,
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
        # Wait for the viewer leaving as well as for the next event: with events alone, a closed page on a quiet
        # canvas stayed subscribed for good, and its inbox was polled for nobody.
        gone = asyncio.create_task(_until_closed(websocket))
        try:
            while True:
                next_event = asyncio.create_task(queue.get())
                await asyncio.wait({gone, next_event}, return_when=asyncio.FIRST_COMPLETED)
                if gone.done():
                    next_event.cancel()
                    break
                await websocket.send_json(next_event.result())
        finally:
            gone.cancel()
    except Exception:  # noqa: BLE001 - client disconnect or send failure both end the loop
        pass
    finally:
        unsubscribe()


async def _until_closed(websocket: WebSocket) -> None:
    with contextlib.suppress(Exception):
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass
