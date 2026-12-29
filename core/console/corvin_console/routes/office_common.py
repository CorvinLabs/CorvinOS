"""What the office routes share: refusals as HTTP answers, and bounded uploads."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile

from core.canvas import storage as canvas_storage
from core.documents import host as documents_host
from core.office import service
from core.sheets import host as sheets_host
from core.slides import audit as slides_audit
from core.slides import host as slides_host

_NOT_FOUND = (documents_host.DocumentNotFound, sheets_host.WorkbookNotFound, slides_host.DeckNotFound,
              canvas_storage.CanvasNotFound, service.ItemNotFound)
_UNAVAILABLE = (documents_host.DocumentsUnavailable, sheets_host.SheetsUnavailable, slides_host.SlidesUnavailable)


async def call(fn, *args, **kwargs) -> Any:
    """Run an office operation off the event loop and turn its refusals into HTTP answers."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except _UNAVAILABLE as exc:
        raise HTTPException(404, str(exc)) from None
    except _NOT_FOUND:
        raise HTTPException(404, "not found") from None
    except (documents_host.audit.DocumentsAuditError, slides_audit.SlidesAuditError):
        raise HTTPException(503, "the change could not be recorded, so it was not made") from None
    except ImportError:
        raise HTTPException(503, "a library of this office app is not installed on this host") from None
    except ValueError as exc:  # the apps' own refusals
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:  # LibreOffice missing or failed
        raise HTTPException(503, str(exc)) from None


async def save_upload(upload: UploadFile, target: Path, limit: int) -> None:
    size = 0
    with target.open("wb") as out:
        while chunk := await upload.read(1 << 20):
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, f"the file is larger than {limit // (1024 * 1024)} MB")
            await asyncio.to_thread(out.write, chunk)
