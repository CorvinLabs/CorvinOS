"""``/v1/console/sheets`` - the Sheets panel's API (Marketplace plugin ``sheets``, core/sheets)."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from core.office import service
from core.sheets import host

from .. import auth as session_auth
from ..deps import require_csrf, require_session
from .office_common import call, save_upload

router = APIRouter()
_MAX_UPLOAD = 25 * 1024 * 1024
_MEDIA = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv; charset=utf-8"}
Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]


class CreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    template: str = "blank"
    lang: str = Field(default="en", pattern="^(de|en)$")


class OpsBody(BaseModel):
    ops: list[dict] = Field(min_length=1, max_length=500)
    base_version: int | None = None


@router.get("/sheets")
async def list_workbooks(rec: Read) -> dict:
    return {"workbooks": await call(host.list_workbooks, rec.tenant_id),
            "templates": await call(host.templates, rec.tenant_id)}


@router.post("/sheets")
async def create(body: CreateBody, rec: Write) -> dict:
    return await call(host.create, rec.tenant_id, body.title, "user", body.template, body.lang)


@router.post("/sheets/import")
async def import_workbook(rec: Write, file: UploadFile) -> dict:
    name = Path(file.filename or "").name
    suffix = Path(name).suffix.lower()
    kind = "xlsx" if suffix in (".xlsx", ".xlsm") else "csv" if suffix in (".csv", ".tsv", ".txt") else None
    if kind is None:
        raise HTTPException(400, "open an .xlsx, .xlsm, .csv or .tsv file")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / f"source{suffix}"
        await save_upload(file, source, _MAX_UPLOAD)
        return await call(host.import_file, rec.tenant_id, source, Path(name).stem[:200] or "Imported", "user", kind)


@router.get("/sheets/{wb_id}")
async def get(wb_id: str, rec: Read) -> dict:
    return await call(host.get, rec.tenant_id, wb_id)


@router.delete("/sheets/{wb_id}")
async def trash(wb_id: str, rec: Write) -> dict:
    """Into the Storage trash; deleting for good is a second step there."""
    await call(service.trash, rec.tenant_id, f"wb:{wb_id}", "user")
    return {"trashed": wb_id}


@router.post("/sheets/{wb_id}/ops")
async def apply(wb_id: str, body: OpsBody, rec: Write) -> dict:
    return await call(host.apply, rec.tenant_id, wb_id, body.ops, "user", body.base_version)


@router.post("/sheets/{wb_id}/undo")
async def undo(wb_id: str, rec: Write) -> dict:
    return await call(host.undo, rec.tenant_id, wb_id, "user")


@router.post("/sheets/{wb_id}/redo")
async def redo(wb_id: str, rec: Write) -> dict:
    return await call(host.undo, rec.tenant_id, wb_id, "user", redo=True)


@router.get("/sheets/{wb_id}/charts/{chart_id}")
async def chart(wb_id: str, chart_id: str, rec: Read) -> Response:
    data = await call(host.chart_png, rec.tenant_id, wb_id, chart_id)
    return Response(data, media_type="image/png", headers={"X-Content-Type-Options": "nosniff",
                                                           "Cache-Control": "no-store"})


@router.get("/sheets/{wb_id}/export")
async def export(wb_id: str, rec: Read, format: str = "xlsx", sheet: str | None = None) -> FileResponse:
    if format not in _MEDIA:
        raise HTTPException(400, "format must be xlsx or csv")
    tmp = Path(tempfile.mkdtemp(prefix="sheets-export-"))
    try:
        out, workbook = await call(host.export, rec.tenant_id, wb_id, tmp, format, "user", sheet)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    name = "".join(c if c.isalnum() or c in " .-_" else "_" for c in workbook["title"]).strip(" .")[:80] or "workbook"
    return FileResponse(out, filename=f"{name}.{format}", media_type=_MEDIA[format],
                        headers={"X-Content-Type-Options": "nosniff"},
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))
