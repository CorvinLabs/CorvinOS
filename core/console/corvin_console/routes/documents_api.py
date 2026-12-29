"""``/v1/console/documents`` - the Documents panel's API (Marketplace plugin ``documents``, core/documents).

A request body can never name a server file: ops with ``file``/``asset`` are refused here, pictures arrive as
uploads and Paint canvases are addressed by their ids.
"""
from __future__ import annotations

import asyncio
import copy
import re
import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from core.canvas import storage as canvas_storage
from core.canvas.models import Layer
from core.canvas.paths import tenant_canvas_dir
from core.documents import audit, host
from core.office import service as office

from .. import auth as session_auth
from ..deps import require_csrf, require_session

router = APIRouter()

_MAX_UPLOAD = 50 * 1024 * 1024
_CANVAS_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BLOCK_ID = re.compile(r"[0-9a-f]{8}")
_MEDIA_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "md": "text/markdown; charset=utf-8",
}

Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]


async def _call(fn, *args, **kwargs) -> Any:
    """Run a document operation off the event loop and turn its refusals into HTTP answers."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except host.DocumentsUnavailable as exc:
        raise HTTPException(404, str(exc)) from None
    except (host.DocumentNotFound, canvas_storage.CanvasNotFound, office.ItemNotFound):
        raise HTTPException(404, "not found") from None
    except audit.DocumentsAuditError:
        raise HTTPException(503, "the change could not be recorded, so it was not made") from None
    except ImportError:
        raise HTTPException(503, "python-docx or Pillow is not installed on this host") from None
    except ValueError as exc:  # DocumentError
        raise HTTPException(400, str(exc)) from None


class CreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    template: str = "blank"
    lang: str = Field(default="en", pattern="^(de|en)$")


class OpsBody(BaseModel):
    ops: list[dict] = Field(min_length=1, max_length=500)
    base_version: int | None = None


class CanvasBody(BaseModel):
    block_id: str | None = None


class DrawingBody(BaseModel):
    owner_ref: str
    canvas_id: str
    block_id: str | None = None
    after: str | None = None


def _owns(owner_ref: str, doc_id: str) -> bool:
    """A document may only take drawings from its own Paint canvas sets."""
    return bool(re.fullmatch(rf"documents-{re.escape(doc_id)}(-[0-9a-f]{{8}})?", owner_ref))


@router.get("/documents")
async def list_documents(rec: Read) -> dict:
    return {"documents": await _call(host.list_documents, rec.tenant_id),
            "templates": await _call(host.templates, rec.tenant_id)}


@router.post("/documents")
async def create_document(body: CreateBody, rec: Write) -> dict:
    return await _call(host.create, rec.tenant_id, body.title, "user", body.template, body.lang)


@router.post("/documents/import")
async def import_document(rec: Write, file: UploadFile) -> dict:
    title = Path(file.filename or "").stem[:200] or "Imported document"
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source.docx"
        await _save_upload(file, source)
        return await _call(host.import_file, rec.tenant_id, source, title, "user")


@router.get("/documents/{doc_id}")
async def get_document(doc_id: str, rec: Read) -> dict:
    return await _call(host.get, rec.tenant_id, doc_id)


@router.delete("/documents/{doc_id}")
async def delete_document(doc_id: str, rec: Write) -> dict:
    """Into the Storage trash; deleting for good is a second step there."""
    await _call(office.trash, rec.tenant_id, f"doc:{doc_id}", "user")
    return {"trashed": doc_id}


@router.post("/documents/{doc_id}/ops")
async def apply_ops(doc_id: str, body: OpsBody, rec: Write) -> dict:
    for op in body.ops:
        for holder in (op, op.get("block"), op.get("fields")):
            if isinstance(holder, dict) and ({"file", "asset", "layers"} & set(holder)):
                raise HTTPException(400, "pictures and drawings are added by their own requests")
    return await _call(host.apply, rec.tenant_id, doc_id, body.ops, "user", body.base_version)


@router.post("/documents/{doc_id}/undo")
async def undo(doc_id: str, rec: Write) -> dict:
    return await _call(host.undo, rec.tenant_id, doc_id, "user")


@router.post("/documents/{doc_id}/redo")
async def redo(doc_id: str, rec: Write) -> dict:
    return await _call(host.undo, rec.tenant_id, doc_id, "user", redo=True)


async def _save_upload(upload: UploadFile, target: Path) -> None:
    size = 0
    with target.open("wb") as out:
        while chunk := await upload.read(1 << 20):
            size += len(chunk)
            if size > _MAX_UPLOAD:
                raise HTTPException(413, "the file is larger than 50 MB")
            await asyncio.to_thread(out.write, chunk)


@router.post("/documents/{doc_id}/image")
async def add_image(doc_id: str, rec: Write, file: UploadFile,
                    after: Annotated[str | None, Form()] = None) -> dict:
    await _call(host.document_path, rec.tenant_id, doc_id)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "picture"
        await _save_upload(file, source)
        op: dict[str, Any] = {"op": "add_block", "block": {"type": "image", "file": str(source)}}
        if after:
            op["after"] = after
        return await _call(host.apply, rec.tenant_id, doc_id, [op], "user")


def _open_canvas(tenant_id: str, doc_id: str, block_id: str | None) -> dict:
    """The Paint canvas set of one drawing block, with a canvas that shows the block as it is now."""
    host.document_path(tenant_id, doc_id)
    if block_id is None:  # a new drawing: the document's scratch canvas, empty again
        scratch = f"documents-{doc_id}"
        sets = canvas_storage.list_canvas_set(tenant_id, "project", scratch)
        latest = max(sets, key=lambda c: c.updated_at, default=None)
        if latest is not None and latest.layers:
            canvas_storage.create_canvas(tenant_id, "project", scratch, title="Drawing", added_by="user")
        return {"owner_ref": scratch}
    owner_ref = f"documents-{doc_id}-{block_id}"
    document = host.get(tenant_id, doc_id)
    block = next((b for b in document["blocks"] if b["block_id"] == block_id and b["type"] == "drawing"), None)
    if block is None:
        raise host.DocumentNotFound(block_id)
    wanted = [Layer.from_input({k: v for k, v in layer.items() if k != "asset"}
                               | ({"asset_ref": "x"} if layer.get("type") == "image" else {}), added_by="user")
              for layer in block["layers"]]
    sets = canvas_storage.list_canvas_set(tenant_id, "project", owner_ref)
    latest = max(sets, key=lambda c: c.updated_at, default=None)
    if latest is not None and _same(latest.layers, wanted):
        return {"owner_ref": owner_ref}
    canvas = canvas_storage.create_canvas(tenant_id, "project", owner_ref, title="Drawing", added_by="user")
    assets = host.document_path(tenant_id, doc_id).with_name("assets")
    for raw in block["layers"]:
        layer = copy.deepcopy(raw)
        if layer.get("type") == "image":
            name = layer.pop("asset")
            layer["asset_ref"] = canvas_storage.save_asset(
                tenant_id, "project", owner_ref, canvas.canvas_id, data=(assets / name).read_bytes(),
                ext=name.rsplit(".", 1)[-1], added_by="user")
        canvas_storage.append_op(tenant_id, "project", owner_ref, canvas.canvas_id, op="add_layer",
                                 layer=Layer.from_input(layer, added_by="user"), added_by="user", base_version=0,
                                 rebase=True)
    return {"owner_ref": owner_ref}


def _same(stored, wanted) -> bool:
    def shape(layers):
        return [(l.layer_id, l.type, {k: v for k, v in l.to_dict().items()
                                      if k not in ("created_at", "added_by", "asset_ref")}) for l in layers]

    return shape(stored) == shape(wanted)


@router.post("/documents/{doc_id}/drawing/open")
async def open_drawing(doc_id: str, body: CanvasBody, rec: Write) -> dict:
    if body.block_id is not None and not _BLOCK_ID.fullmatch(body.block_id):
        raise HTTPException(400, "malformed block id")
    return await _call(_open_canvas, rec.tenant_id, doc_id, body.block_id)


@router.post("/documents/{doc_id}/drawing")
async def put_drawing(doc_id: str, body: DrawingBody, rec: Write) -> dict:
    """Take the Paint canvas the panel drew into the document: a new block, or an update of one."""
    await _call(host.document_path, rec.tenant_id, doc_id)
    if not _CANVAS_ID.fullmatch(body.canvas_id) or not _owns(body.owner_ref, doc_id):
        raise HTTPException(400, "this canvas does not belong to the document")
    scene = tenant_canvas_dir(rec.tenant_id, "project", body.owner_ref, body.canvas_id) / "scene.json"
    if not scene.is_file():
        raise HTTPException(404, "drawing not found")
    if body.block_id:
        op: dict[str, Any] = {"op": "update_block", "block_id": body.block_id, "fields": {"file": str(scene)}}
    else:
        op = {"op": "add_block", "block": {"type": "drawing", "file": str(scene)}}
        if body.after:
            op["after"] = body.after
    return await _call(host.apply, rec.tenant_id, doc_id, [op], "user")


@router.get("/documents/{doc_id}/assets/{name}")
async def get_asset(doc_id: str, name: str, rec: Read) -> FileResponse:
    return FileResponse(await _call(host.asset_path, rec.tenant_id, doc_id, name),
                        headers={"X-Content-Type-Options": "nosniff"})


@router.get("/documents/{doc_id}/export")
async def export(doc_id: str, rec: Read, format: str = "docx", inline: bool = False) -> FileResponse:
    if format not in _MEDIA_TYPES:
        raise HTTPException(400, "format must be docx, pdf or md")
    tmp = Path(tempfile.mkdtemp(prefix="documents-export-"))
    try:
        out, document = await _call(host.export, rec.tenant_id, doc_id, tmp, format, "user")
    except RuntimeError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(503, str(exc)) from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    name = re.sub(r"[^\w .-]+", "_", document["title"]).strip(" .")[:80] or "document"
    return FileResponse(
        out, filename=f"{name}.{format}", media_type=_MEDIA_TYPES[format],
        content_disposition_type="inline" if inline and format == "pdf" else "attachment",
        headers={"X-Content-Type-Options": "nosniff"},
        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))
