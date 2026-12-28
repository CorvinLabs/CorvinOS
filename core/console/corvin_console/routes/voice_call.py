"""Voice call of a chat (main or side chat): one WebSocket, audio in, audio out.

Client -> server: binary = PCM16 mono 16 kHz frames;
  ``{"type":"playing","on":bool}`` while it plays audio; ``{"type":"announce","text":...}``
  to have a finished chat answer spoken.
Server -> client: ``ready`` · ``listening`` · ``transcript`` · ``delegate`` (send this as a chat
  message) · ``audio`` (base64 WAV) · ``hangup`` · ``error``.

The call adds no privilege: work goes through the chat's normal send path, so the
pre-spawn gates, quota and audit apply unchanged. Audit records carry no text.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Depends, WebSocket, WebSocketDisconnect

from .. import audit as console_audit
from .. import auth as session_auth
from .. import chat_runtime, voice_call
from ..deps import require_session
from . import voice as _voice  # noqa: F401 - puts the voice scripts on sys.path
from .voice import _display_language

_log = logging.getLogger(__name__)
router = APIRouter()

_MAX_CALLS = 4
_MAX_FRAME_BYTES = 64 * 1024
_MAX_ANNOUNCE_CHARS = 20_000
_HOLD_S = 1.8          # how long an unfinished sentence waits for its continuation
_MAX_HOLDS = 2
_active_calls = 0


def _lang() -> str:
    """The language set under Voice (profile display language); English when none is set."""
    return (_display_language() or "").lower().split("-")[0] or "en"


@router.get("/voice/call/status")
def voice_call_status(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    lang = _lang()
    reason = voice_call.availability(lang)
    return {"available": reason is None, "reason": reason, "lang": lang}


def _same_origin(websocket: WebSocket) -> bool:
    """A browser always sends Origin; a foreign page must not open a microphone channel."""
    origin = websocket.headers.get("origin")
    if not origin or origin.startswith("vscode-"):
        return True
    return urlsplit(origin).netloc == websocket.headers.get("host")


async def _audit(rec: session_auth.SessionRecord, sid: str, action: str, trigger: str | None = None) -> None:
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            console_audit.action_performed, tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint, action=action,
            target_kind="chat", target_id=sid, trigger=trigger)


@router.websocket("/chat/sessions/{sid}/voice-call")
async def voice_call_socket(
    websocket: WebSocket,
    sid: str,
    corvin_console_sid: Annotated[str | None, Cookie()] = None,
) -> None:
    global _active_calls
    rec = session_auth.load_session(corvin_console_sid) if corvin_console_sid else None
    sess = chat_runtime.get_session(rec.tenant_id, sid) if rec is not None else None
    await websocket.accept()  # before close(), or the browser only sees code 1006
    if rec is None or sess is None:
        await websocket.close(code=4401 if rec is None else 4404)
        return
    if not _same_origin(websocket):
        await websocket.close(code=4403)
        return
    lang = _lang()
    reason = await asyncio.to_thread(voice_call.availability, lang)
    if reason is None and _active_calls >= _MAX_CALLS:
        reason = "Too many voice calls are running."
    if reason is not None:
        await websocket.send_json({"type": "error", "message": reason})
        await websocket.close(code=4503)
        return

    _active_calls += 1
    send_lock = asyncio.Lock()
    jobs: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=4)
    endpointer = voice_call.Endpointer()

    async def send(payload: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    async def say(text: str, kind: str, spoken_lang: str = lang) -> None:
        wav = await asyncio.to_thread(voice_call.synthesize, text, spoken_lang, rec.tenant_id)
        await send({"type": "audio", "kind": kind, "text": text,
                    "wav": base64.b64encode(wav).decode("ascii")})

    held_pcm, held_text, holds, hold_until = b"", "", 0, 0.0

    async def handle(kind: str, data: Any) -> None:
        nonlocal held_pcm, held_text, holds, hold_until
        if kind == "announce":
            spoken = voice_call.speakable(data, lang)
            if spoken:
                await say(spoken, "answer")
            return
        if kind == "flush":
            text = held_text       # nothing more came: what was said is the request
        else:
            data = held_pcm + data
            text = await asyncio.to_thread(voice_call.transcribe, data, lang)
            if holds < _MAX_HOLDS and voice_call.unfinished(text):
                held_pcm, held_text, holds = data, text, holds + 1
                hold_until = asyncio.get_running_loop().time() + _HOLD_S
                await send({"type": "listening"})
                return
        held_pcm, held_text, holds = b"", "", 0
        intent, payload = voice_call.classify(text, lang)
        if intent == "ignore":
            await send({"type": "listening"})
            return
        await send({"type": "transcript", "text": text})
        await _audit(rec, sid, "voice.call.utterance", intent)
        if intent == "delegate":
            await send({"type": "delegate", "text": payload})
            fixed = voice_call.phrase_lang(lang)
            await say(voice_call.ACK[fixed], "ack", fixed)
            return
        # Answered here: record it so the chat does not forget the exchange (ADR-2102).
        await asyncio.to_thread(chat_runtime.record_side_turn, sess, text, payload)
        await say(payload, intent, voice_call.phrase_lang(lang))
        if intent == "hangup":
            await send({"type": "hangup"})

    async def worker() -> None:
        try:
            try:
                await asyncio.to_thread(voice_call.warm_up, lang, rec.tenant_id)
            except Exception:  # noqa: BLE001 - never leave the caller on "connecting"
                _log.error("voice call: the speech models could not be loaded", exc_info=True)
                await send({"type": "error", "message": "The local speech models could not be loaded."})
                await websocket.close(code=4503)
                return
            await send({"type": "ready", "lang": lang})
            while True:
                if held_pcm:
                    try:
                        kind, data = await asyncio.wait_for(jobs.get(), 0.2)
                    except TimeoutError:
                        if endpointer.active or asyncio.get_running_loop().time() < hold_until:
                            continue
                        kind, data = "flush", b""
                else:
                    kind, data = await jobs.get()
                try:
                    await handle(kind, data)
                except WebSocketDisconnect:
                    raise
                except Exception:  # noqa: BLE001 - one bad utterance does not end the call
                    _log.warning("voice call: %s failed", kind, exc_info=True)
                    await send({"type": "error", "message": "That did not work, please say it again."})
        except (WebSocketDisconnect, RuntimeError):
            return

    await _audit(rec, sid, "voice.call.started")
    task = asyncio.create_task(worker())
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            frame = message.get("bytes")
            if frame is not None:
                if len(frame) > _MAX_FRAME_BYTES:
                    break
                for event, pcm in endpointer.feed(frame):
                    if event == "speech_start":
                        await send({"type": "listening", "speech": True,
                                    "barge_in": endpointer.assistant_speaking})
                    elif not jobs.full():
                        jobs.put_nowait(("utterance", pcm))
                continue
            try:
                body = json.loads(message.get("text") or "")
            except json.JSONDecodeError:
                continue
            if not isinstance(body, dict):
                continue
            if body.get("type") == "playing":
                endpointer.assistant_speaking = bool(body.get("on"))
            elif body.get("type") == "announce" and isinstance(body.get("text"), str) and not jobs.full():
                jobs.put_nowait(("announce", body["text"][:_MAX_ANNOUNCE_CHARS]))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        _active_calls -= 1
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await _audit(rec, sid, "voice.call.ended")
