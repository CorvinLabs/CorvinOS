"""``/v1/console/slides`` - the Slides panel's API (Marketplace plugin ``slides``, core/slides).

A request body can never name a server file: ops with ``file``/``poster`` are refused here, media arrive as
uploads and drawings are addressed by canvas id.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from core.canvas.paths import tenant_canvas_dir
from core.office import service as office
from core.slides import audit, host

from .. import auth as session_auth
from ..deps import require_csrf, require_session

logger = logging.getLogger(__name__)
router = APIRouter()

_MAX_UPLOAD = 100 * 1024 * 1024
_CANVAS_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TTS_GATE_ENGINES = ("video_producer_openai", "video_producer_edge")  # the two hosts of the voice chain

Read = Annotated[session_auth.SessionRecord, Depends(require_session)]
Write = Annotated[session_auth.SessionRecord, Depends(require_csrf)]


async def _call(fn, *args, **kwargs) -> Any:
    """Run a deck operation off the event loop and turn its refusals into HTTP answers."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except host.SlidesUnavailable as exc:
        raise HTTPException(404, str(exc)) from None
    except (host.DeckNotFound, office.ItemNotFound):
        raise HTTPException(404, "not found") from None
    except audit.SlidesAuditError:
        raise HTTPException(503, "the change could not be recorded, so it was not made") from None
    except ImportError:
        raise HTTPException(503, "python-pptx is not installed on this host") from None
    except ValueError as exc:  # DeckError
        raise HTTPException(400, str(exc)) from None


class CreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class OpsBody(BaseModel):
    ops: list[dict] = Field(min_length=1, max_length=500)
    base_version: int | None = None


class DrawingBody(BaseModel):
    slide_id: str
    canvas_id: str
    x: float = 60
    y: float = 120
    w: float = 840
    h: float = 360


class NarrateBody(BaseModel):
    slide_id: str | None = None
    lang: str = Field(default="en", pattern="^[a-z]{2}$")


@router.get("/slides/decks")
async def list_decks(rec: Read) -> dict:
    return {"decks": await _call(host.list_decks, rec.tenant_id)}


@router.post("/slides/decks")
async def create_deck(body: CreateBody, rec: Write) -> dict:
    return await _call(host.create, rec.tenant_id, body.title, "user")


@router.get("/slides/decks/{deck_id}")
async def get_deck(deck_id: str, rec: Read) -> dict:
    return await _call(host.get, rec.tenant_id, deck_id)


@router.post("/slides/import")
async def import_deck(rec: Write, file: UploadFile) -> dict:
    title = Path(file.filename or "").stem[:200] or "Imported presentation"
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source.pptx"
        await _save_upload(file, source)
        return await _call(host.import_file, rec.tenant_id, source, title, "user")


@router.post("/slides/decks/{deck_id}/template")
async def set_template(deck_id: str, rec: Write, file: UploadFile) -> dict:
    await _call(host.deck_path, rec.tenant_id, deck_id)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "template.pptx"
        await _save_upload(file, source)
        # refuse now what the export would refuse later
        await _call(_check_template, rec.tenant_id, source)
        return await _call(host.apply, rec.tenant_id, deck_id,
                           [{"op": "set_template", "file": str(source)}], "user")


def _check_template(tenant_id: str, source: Path) -> None:
    host.engine(tenant_id, "export")._from_template(source)


@router.delete("/slides/decks/{deck_id}")
async def delete_deck(deck_id: str, rec: Write) -> dict:
    """Into the Storage trash; deleting for good is a second step there."""
    await _call(office.trash, rec.tenant_id, f"deck:{deck_id}", "user")
    return {"trashed": deck_id}


@router.post("/slides/decks/{deck_id}/ops")
async def apply_ops(deck_id: str, body: OpsBody, rec: Write) -> dict:
    for op in body.ops:
        element = op.get("element")
        if "file" in op or (isinstance(element, dict) and ("file" in element or "poster" in element)):
            raise HTTPException(400, "files are added by upload, not by path")
    return await _call(host.apply, rec.tenant_id, deck_id, body.ops, "user", body.base_version)


@router.post("/slides/decks/{deck_id}/undo")
async def undo(deck_id: str, rec: Write) -> dict:
    return await _call(host.undo, rec.tenant_id, deck_id, "user")


async def _save_upload(upload: UploadFile, target: Path) -> None:
    size = 0
    with target.open("wb") as out:
        while chunk := await upload.read(1 << 20):
            size += len(chunk)
            if size > _MAX_UPLOAD:
                raise HTTPException(413, "the file is larger than 100 MB")
            await asyncio.to_thread(out.write, chunk)


def _suffix(path: Path) -> Path:
    """Name the file after what its bytes are; the client's file name is not trusted."""
    head = path.read_bytes()[:12]
    ext = (".png" if head.startswith(b"\x89PNG") else ".jpg" if head.startswith(b"\xff\xd8\xff")
           else ".mp4" if head[4:8] == b"ftyp" else ".wav" if head[:4] == b"RIFF" else ".mp3")
    return path.rename(path.with_suffix(ext))


@router.post("/slides/decks/{deck_id}/media")
async def add_media(
    deck_id: str, rec: Write, file: UploadFile,
    slide_id: Annotated[str, Form()], kind: Annotated[str, Form(pattern="^(image|video|audio)$")],
    x: Annotated[float, Form()] = 280, y: Annotated[float, Form()] = 150,
    w: Annotated[float, Form()] = 400, h: Annotated[float, Form()] = 225,
    poster: UploadFile | None = None,
) -> dict:
    await _call(host.deck_path, rec.tenant_id, deck_id)
    with tempfile.TemporaryDirectory() as tmp:
        await _save_upload(file, Path(tmp) / "media")
        element = {"type": kind, "x": x, "y": y, "w": w, "h": h, "file": str(_suffix(Path(tmp) / "media"))}
        if poster is not None and kind == "video":
            await _save_upload(poster, Path(tmp) / "poster")
            element["poster"] = str(_suffix(Path(tmp) / "poster"))
        return await _call(host.apply, rec.tenant_id, deck_id,
                           [{"op": "add_element", "slide_id": slide_id, "element": element}], "user")


@router.post("/slides/decks/{deck_id}/drawing")
async def add_drawing(deck_id: str, body: DrawingBody, rec: Write) -> dict:
    """Snapshot the Paint canvas the panel drew for this deck onto a slide."""
    await _call(host.deck_path, rec.tenant_id, deck_id)
    if not _CANVAS_ID.fullmatch(body.canvas_id):
        raise HTTPException(400, "malformed canvas id")
    scene = tenant_canvas_dir(rec.tenant_id, "project", f"slides-{deck_id}", body.canvas_id) / "scene.json"
    if not scene.is_file():
        raise HTTPException(404, "drawing not found")
    element = {"type": "drawing", "file": str(scene), "x": body.x, "y": body.y, "w": body.w, "h": body.h}
    return await _call(host.apply, rec.tenant_id, deck_id,
                       [{"op": "add_element", "slide_id": body.slide_id, "element": element}], "user")


def _narration_refusal(tenant_id: str, chat_key: str, text: str) -> str | None:
    """L35 for both speech hosts and L34 for the notes text; any doubt refuses."""
    from .. import _spawn_gates  # noqa: F401,PLC0415 - puts bridges/shared on sys.path
    from spawn_gates import check_l34, check_l35  # type: ignore

    for engine_id in _TTS_GATE_ENGINES:
        refusal = check_l35(engine_id, tenant_id, channel="web", chat_key=chat_key) or check_l34(
            engine_id, tenant_id, prompt=text, persona="assistant", channel="web", chat_key=chat_key)
        if refusal:
            return refusal
    return None


async def _speak(text: str, lang: str, out: Path) -> Path:
    """One MP3 or WAV through the CorvinOS voice chain (OpenAI, edge-tts, Piper)."""
    from .. import native_tts

    prep = native_tts.prepare(text, out, lang)
    proc = await asyncio.create_subprocess_exec(*prep.argv, env=prep.env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), prep.timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(504, "speech synthesis timed out") from None
    result = native_tts.finish(prep, proc.returncode, stdout.decode(errors="replace"),
                               stderr.decode(errors="replace"))
    if result.mime in ("audio/mpeg", "audio/wav", "audio/x-wav"):
        return _suffix(result.path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    mp3 = out.with_name(out.stem + "-converted.mp3")
    convert = await asyncio.create_subprocess_exec(ffmpeg, "-loglevel", "error", "-y", "-i", str(result.path), str(mp3))
    if await convert.wait() != 0:
        raise HTTPException(502, "the spoken audio could not be converted")
    return mp3


@router.post("/slides/decks/{deck_id}/narrate")
async def narrate(deck_id: str, body: NarrateBody, rec: Write) -> dict:
    deck = await _call(host.get, rec.tenant_id, deck_id)
    wanted = [s for s in deck["slides"] if s["notes"].strip() and body.slide_id in (None, s["slide_id"])]
    if not wanted:
        raise HTTPException(400, "there are no notes to speak")
    who = {"tenant_id": rec.tenant_id, "deck_id": deck_id, "added_by": "user"}
    try:
        refusal = await asyncio.to_thread(_narration_refusal, rec.tenant_id, f"slides-{deck_id}",
                                          "\n".join(s["notes"] for s in wanted))
    except Exception as exc:  # noqa: BLE001 - a gate that cannot run refuses
        logger.warning("slides: narration gate failed (%s)", type(exc).__name__)
        refusal = "the data flow check could not run"
    if refusal:
        await _call(audit.emit, "slides.narration_refused", **who)
        raise HTTPException(403, refusal)
    await _call(audit.emit, "slides.narration_requested", slide_count=len(wanted), **who)
    with tempfile.TemporaryDirectory() as tmp:
        for index, slide in enumerate(wanted):
            try:
                spoken = await _speak(slide["notes"], body.lang, Path(tmp) / f"{index}.mp3")
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("slides: narration failed (%s)", type(exc).__name__)
                raise HTTPException(502, "no voice could be produced on this host") from None
            current = await _call(host.get, rec.tenant_id, deck_id)
            if any(s["slide_id"] == slide["slide_id"] and s["notes"] == slide["notes"] for s in current["slides"]):
                deck = await _call(host.apply, rec.tenant_id, deck_id, [
                    {"op": "set_narration", "slide_id": slide["slide_id"], "file": str(spoken)}], "user")
    return deck


@router.get("/slides/decks/{deck_id}/assets/{name}")
async def get_asset(deck_id: str, name: str, rec: Read) -> FileResponse:
    return FileResponse(await _call(host.asset_path, rec.tenant_id, deck_id, name),
                        headers={"X-Content-Type-Options": "nosniff"})


@router.get("/slides/decks/{deck_id}/export")
async def export(deck_id: str, rec: Read) -> FileResponse:
    deck = await _call(host.get, rec.tenant_id, deck_id)
    tmp = Path(tempfile.mkdtemp(prefix="slides-export-"))
    try:
        await _call(host.export, rec.tenant_id, deck_id, tmp / "deck.pptx", "user")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    name = re.sub(r"[^\w .-]+", "_", deck["title"]).strip(" .")[:80] or "slides"
    return FileResponse(
        tmp / "deck.pptx", filename=f"{name}.pptx",
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))
