"""``/v1/console/office`` - the Storage page's API, and what one office app takes from another (core/office)."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from core.office import service
from core.sheets import host as sheets_host

from .. import auth as session_auth
from ..deps import require_csrf, require_session
from .office_common import call, save_upload

router = APIRouter()
Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]


class FolderBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    parent: str | None = None


class NameBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class MoveBody(BaseModel):
    folder: str | None = None


class StarBody(BaseModel):
    on: bool


class OpenBody(BaseModel):
    app: str = Field(pattern="^(documents|sheets|slides|paint)$")


class InsertBody(BaseModel):
    source: str
    target: str
    sheet: str | None = None
    range: str | None = None
    chart_id: str | None = None
    after: str | None = None
    slide_id: str | None = None
    as_picture: bool = False


@router.get("/office/items")
async def items(rec: Read, folder: str | None = None, q: str = "", kind: str = "", view: str = "folder") -> dict:
    return await call(service.listing, rec.tenant_id, folder=folder, query=q, kind=kind, view=view)


@router.get("/office/items/{item_id}")
async def item(item_id: str, rec: Read) -> dict:
    return await call(service.item, rec.tenant_id, item_id)


@router.get("/office/items/{item_id}/parts")
async def parts(item_id: str, rec: Read) -> dict:
    """The sheets and charts of a workbook, for the insert dialog."""
    kind, _, ident = item_id.partition(":")
    if kind != "wb":
        return {"sheets": []}
    workbook = await call(sheets_host.get, rec.tenant_id, ident)
    return {"sheets": [{"sheet_id": s["sheet_id"], "name": s["name"],
                        "charts": [{"chart_id": c["chart_id"], "title": c["title"] or c["type"]} for c in s["charts"]]}
                       for s in workbook["sheets"]]}


@router.post("/office/folders")
async def create_folder(body: FolderBody, rec: Write) -> dict:
    return await call(service.create_folder, rec.tenant_id, body.name, body.parent, "user")


@router.put("/office/folders/{folder_id}")
async def rename_folder(folder_id: str, body: NameBody, rec: Write) -> dict:
    await call(service.rename_folder, rec.tenant_id, folder_id, body.name, "user")
    return {"ok": True}


@router.delete("/office/folders/{folder_id}")
async def remove_folder(folder_id: str, rec: Write) -> dict:
    await call(service.remove_folder, rec.tenant_id, folder_id, "user")
    return {"ok": True}


@router.post("/office/items/{item_id}/move")
async def move(item_id: str, body: MoveBody, rec: Write) -> dict:
    await call(service.move, rec.tenant_id, item_id, body.folder, "user")
    return {"ok": True}


@router.post("/office/items/{item_id}/star")
async def star(item_id: str, body: StarBody, rec: Write) -> dict:
    await call(service.star, rec.tenant_id, item_id, body.on)
    return {"ok": True}


@router.post("/office/items/{item_id}/rename")
async def rename(item_id: str, body: NameBody, rec: Write) -> dict:
    await call(service.rename, rec.tenant_id, item_id, body.name, "user")
    return {"ok": True}


@router.post("/office/items/{item_id}/trash")
async def trash(item_id: str, rec: Write) -> dict:
    await call(service.trash, rec.tenant_id, item_id, "user")
    return {"ok": True}


@router.post("/office/items/{item_id}/restore")
async def restore(item_id: str, rec: Write) -> dict:
    await call(service.restore, rec.tenant_id, item_id, "user")
    return {"ok": True}


@router.delete("/office/items/{item_id}")
async def delete_forever(item_id: str, rec: Write) -> dict:
    await call(service.delete_forever, rec.tenant_id, item_id, "user")
    return {"ok": True}


@router.post("/office/items/{item_id}/duplicate")
async def duplicate(item_id: str, rec: Write) -> dict:
    return await call(service.duplicate, rec.tenant_id, item_id, "user")


@router.post("/office/items/{item_id}/open")
async def open_in(item_id: str, body: OpenBody, rec: Write) -> dict:
    return await call(service.open_in, rec.tenant_id, item_id, body.app, "user")


@router.post("/office/upload")
async def upload(rec: Write, file: UploadFile, folder: Annotated[str | None, Form()] = None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "upload"
        await save_upload(file, source, service.MAX_UPLOAD)
        return await call(service.add_file, rec.tenant_id, source, file.filename or "file", "user", folder or None)


@router.get("/office/items/{item_id}/download")
async def download(item_id: str, rec: Read, format: str = "") -> FileResponse:
    if format not in ("", "docx", "pdf", "md", "xlsx", "csv", "pptx", "png"):
        raise HTTPException(400, "unknown format")
    tmp = Path(tempfile.mkdtemp(prefix="office-download-"))
    try:
        out, name, mime = await call(service.download, rec.tenant_id, item_id, tmp, format, "user")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return FileResponse(out, filename=name, media_type=mime, headers={"X-Content-Type-Options": "nosniff"},
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


@router.post("/office/insert")
async def insert(body: InsertBody, rec: Write) -> dict:
    done = await call(service.insert, rec.tenant_id, body.source, body.target, "user", sheet=body.sheet, area=body.range,
               chart_id=body.chart_id, after=body.after, slide_id=body.slide_id, as_picture=body.as_picture)
    return {"ok": True, "note": done.get("note")}


@router.post("/office/documents/{doc_id}/refresh")
async def refresh(doc_id: str, rec: Write) -> dict:
    document = await call(service.refresh_links, rec.tenant_id, doc_id, "user")
    return {"refreshed": document["refreshed"]}
