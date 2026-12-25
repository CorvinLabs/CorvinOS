"""Web-chat routes — REST session management + WebSocket streaming.

See ``chat_runtime.py`` for the runtime contract and v1 scope notes
(ADR-0037 § Iteration 3a — minimal).

Endpoints
---------
  GET    /v1/console/chat/sessions                 → list sessions
  POST   /v1/console/chat/sessions                 → create session
  DELETE /v1/console/chat/sessions/{sid}           → delete session
  POST   /v1/console/chat/sessions/{sid}/btw       → mid-stream /btw inject (ADR-2220)
  GET    /v1/console/chat/sessions/{sid}/board     → the chat's idea board (ADR-2364)
  PUT    /v1/console/chat/sessions/{sid}/board     → replace the idea board (ADR-2364)
  (POST  /v1/console/chat/sessions takes kind="side" + parent_sid: the side chat of a main chat, ADR-2363)
  WS     /v1/console/chat/sessions/{sid}/stream    → bidirectional turn stream

WebSocket protocol
------------------
Client → server: ``{"type": "user", "text": "..."}``
Server → client: streamed events from ``chat_runtime.stream_turn``
                 (``delta`` / ``tool_use`` / ``tool_diff`` / ``result`` / ``error`` / ``done``)

A session may be cancelled mid-turn by sending ``{"type": "cancel"}``.

Robustness contract (the socket is long-lived, never dropped on a turn
failure):
  * A turn that raises is reported as an in-band ``{"type": "error"}`` +
    ``{"type": "done"}`` — the WebSocket stays open for the next turn.
  * ``{"type": "ping"}`` is answered with ``{"type": "pong"}`` *also while a
    turn is in flight*, giving server→client keepalive during long tool
    calls that emit no deltas (prevents idle-proxy disconnects).
  * The socket only closes on client disconnect or auth/not-found (4401/4404).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import sys
import time
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Literal

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status as http_status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .. import attachments_common as _attachments
from .. import audit as console_audit
from .. import auth as session_auth
from .. import chat_runtime
from .. import followup_grading
from .. import ide_bridge
from .. import live_turns
from .. import voice_claims
from .. import task_manager as tm_module
from ..deps import require_csrf, require_session
from ..utils import read_json_or_empty as _read_json_safe


def _session_chain_paths(tenant_id: str) -> "list[Path]":
    """Audit-chain files a per-session audit view must read, canonical first.

    Every writer (bridge adapter ``audit_event``, console ``_os_audit``, the
    engine-span emitter, the ACS runtime) resolves ``tenant_audit_chain(tenant_id)``
    (ADR-0654). The views used to read the host-global bridge file and
    ``tenants/<tid>/global/<chain file>`` instead, so a fresh turn never showed
    up in them (S-11b). The pre-ADR-0654 files stay readable as history
    (append-only, never merged); callers filter every row by the session's
    ``chat_key`` / run dir, and duplicates are dropped by resolved path.
    """
    from forge import paths as _fp  # type: ignore[import-untyped]
    paths = [_fp.tenant_audit_chain(tenant_id)]
    try:
        paths.extend(_fp.legacy_audit_chains(tenant_id).values())
    except Exception:  # noqa: BLE001 — history is best-effort, canonical is not
        pass
    out: "list[Path]" = []
    seen: set[str] = set()
    for p in paths:
        key = str(Path(p).resolve())
        if key not in seen:
            seen.add(key)
            out.append(Path(p))
    return out


def _iter_chain_lines(tenant_id: str, needles: "tuple[str, ...]" = ()):
    """Stream the raw lines of the chains from ``_session_chain_paths``.

    A line is yielded only when it contains one of ``needles`` (cheap pre-filter:
    a legacy chain can be hundreds of MB and holds every event family). An
    unreadable or missing file is skipped. Always a generator, hence truthy.
    """
    for p in _session_chain_paths(tenant_id):
        try:
            if not p.is_file():
                continue
            with p.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    if needles and not any(n in raw for n in needles):
                        continue
                    yield raw
        except OSError:
            continue

router = APIRouter()

logger = logging.getLogger(__name__)


async def _record_ide_autonomy(rec: Any, sid: str, websocket: Any, msg: dict[str, Any]) -> None:
    """ADR-2369: an IDE on this chat says its person armed autonomous control, or that it ended. Validated (closed codes,
    only from a registered IDE socket of this chat) and recorded in the chain; an invalid message is dropped. Off the
    event loop (awaited to_thread: "Console Event Loop Stays Free")."""
    report = ide_bridge.autonomy_report(rec.tenant_id, sid, websocket, msg)
    if report is None:
        return
    with contextlib.suppress(Exception):
        await asyncio.to_thread(console_audit.ide_autonomy, tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
                                chat_sid=sid, report=report)

# Per-(tenant, sid) turn lock (adversarial review finding): a chat session
# has no server-side concurrency control — two browser tabs open on the
# same session both load their own in-memory WebChatSession copy and, if
# both send a first message concurrently, both compute resume=False and
# spawn independent, non-`--continue` engine subprocesses in the SAME
# workdir. On each tab's next message `--continue` then resumes whichever
# transcript for that cwd has the most recent mtime — possibly the OTHER
# tab's — a genuine cross-tab conversation-bleed, not just a cosmetic
# turn-count race. The before/after workdir snapshot used for artifact
# detection can also cross-attribute a file from one tab's turn to the
# other's persisted history. An in-process lock serializes turns for the
# dominant single-operator-process deployment this project targets; it does
# not cover a multi-worker/multi-process deployment (that would need a
# workdir-scoped fcntl flock, used elsewhere in this codebase).
_SESSION_TURN_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _session_turn_lock(tenant_id: str, sid: str) -> asyncio.Lock:
    key = (tenant_id, sid)
    lock = _SESSION_TURN_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_TURN_LOCKS[key] = lock
    return lock

def _project(sess: chat_runtime.WebChatSession) -> dict[str, Any]:
    return {
        "sid":             sess.sid,
        "chat_key":        sess.chat_key,
        "title":           sess.title or "New Chat",
        "created_at":      sess.created_at,
        "last_active_at":  sess.last_active_at,
        "turn_count":      sess.turn_count,
        "has_workdir":     sess.workdir is not None,
        # ADR-2363: "main" or "side" (the idea board of the main chat parent_sid)
        "kind":            sess.kind,
        "parent_sid":      sess.parent_sid,
    }


def _filter_turns_by_execution_context(
    turns: list[dict[str, Any]],
    *,
    engine_id: str | None = None,
    delegation_mode: str | None = None,
    model_name: str | None = None,
) -> list[dict[str, Any]]:
    """Filter turns by execution context metadata (Phase 2c).

    Only applies to turns that have execution_context (assistant/delegated turns).
    Turns without execution_context are excluded when any filter is active.

    Args:
        turns: List of turn dicts (from read_turns).
        engine_id: Filter by engine_id (e.g., "claude_code", "acs", "tde").
        delegation_mode: Filter by delegation_mode (e.g., "native", "acs", "tde").
        model_name: Filter by model_name (exact match, e.g., "claude-opus-5").

    Returns:
        Filtered list of turns that match all provided filters.
    """
    if not any([engine_id, delegation_mode, model_name]):
        return turns

    filtered = []
    for turn in turns:
        ctx = turn.get("execution_context")
        if not ctx:
            # Skip turns without execution context when filtering is active
            continue

        # All provided filters must match (AND logic)
        if engine_id and ctx.get("engine_id") != engine_id:
            continue
        if delegation_mode and ctx.get("delegation_mode") != delegation_mode:
            continue
        if model_name and ctx.get("model_name") != model_name:
            continue

        filtered.append(turn)

    return filtered


@router.get("/chat/sessions")
def list_chat_sessions(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    items = [_project(s) for s in chat_runtime.list_sessions(rec.tenant_id)]
    return {"tenant_id": rec.tenant_id, "count": len(items), "sessions": items}

class CreateSessionRequest(BaseModel):
    title:         str = Field("", max_length=120)
    re_auth_token: str | None = None  # Optional — sessions are cheap, no PIN required.
    # ADR-2363: a side chat (the idea board of the main chat parent_sid) - one per main chat, outside the 50-chat cap
    kind:          Literal["main", "side"] = "main"
    parent_sid:    str | None = Field(default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    model_config = {"extra": "forbid"}

@router.post("/chat/sessions")
def create_chat_session(
    body: CreateSessionRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    if body.kind == "main" and body.parent_sid:
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, "parent_sid is only for a side chat")
    if body.kind == "side":
        existing = chat_runtime.side_session_of(rec.tenant_id, body.parent_sid) if body.parent_sid else None
        if existing is not None:
            return {"ok": True, "session": _project(existing), "existing": True}
    try:
        sess = chat_runtime.create_session(rec.tenant_id, title=body.title or "", kind=body.kind,
                                           parent_sid=body.parent_sid)
    except chat_runtime.SideChatParentError as e:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, str(e)) from None
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.session.create",
        target_kind="chat_session",
        target_id=sess.sid,
        **({"trigger": "side"} if sess.kind == "side" else {}),
    )
    return {"ok": True, "session": _project(sess)}

@router.delete("/chat/sessions/{sid}")
def delete_chat_session(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    cascaded: list[str] = []
    if not chat_runtime.delete_session(rec.tenant_id, sid, cascaded=cascaded):
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    for gone in [sid, *cascaded]:            # ADR-2363: a main chat's side chat goes with it, recorded like any delete
        followup_grading.forget_chat(rec.tenant_id, f"web:{gone}")
        console_audit.action_performed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action="chat.session.delete",
            target_kind="chat_session",
            target_id=gone,
            **({"trigger": "cascade"} if gone != sid else {}),
        )
    return {"ok": True, "sid": sid, "cascaded": cascaded}

class RenameSessionRequest(BaseModel):
    title: str = Field("", max_length=120)
    model_config = {"extra": "forbid"}

@router.patch("/chat/sessions/{sid}")
def rename_chat_session(
    sid: str,
    body: RenameSessionRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    sess = chat_runtime.rename_session(rec.tenant_id, sid, body.title)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.session.rename",
        target_kind="chat_session",
        target_id=sid,
    )
    return {"ok": True, "session": _project(sess)}

class BtwNoteRequest(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=4000)
    # CONCEPT-0107: how the note was given, and the client's id for it (a
    # retried request with the same id within 60 s returns the first outcome).
    via: Literal["text", "voice"] = "text"
    client_id: str | None = Field(default=None, min_length=8, max_length=64,
                                  pattern=r"^[A-Za-z0-9_-]+$")
    model_config = {"extra": "forbid"}

@router.post("/chat/sessions/{sid}/btw")
async def send_btw_note(
    sid: str,
    body: BtwNoteRequest,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """ADR-2220 — real mid-stream `/btw` injection for the web console.

    Writes ``body.instruction`` into the live ``claude`` subprocess's stdin
    for THIS session's currently-streaming turn, if any — the same
    raw-stdin-fallback + ``guard_prompt_head`` neutraliser path the bridge
    adapter uses for Discord/WhatsApp/Telegram (``inject_btw`` in
    ``corvin_operator/bridges/shared/adapter.py``). Replaces the old
    ``POST /v1/console/btw`` gateway stub, which accepted the request,
    audited nothing and never touched a running subprocess at all — the
    console's per-turn subprocess state lives in THIS process
    (``corvin_console``), not the gateway's, so the handler has to live here
    (see ``chat_runtime.inject_btw_web`` for the registry it reads).

    Response ``status``:
      * ``"injected"``         — written into the live turn's stdin now
      * ``"no_active_stream"`` — no turn is currently streaming for this
        chat, including the race where the turn's own ``result`` event just
        closed the pipe
      * ``"queued"``           — the turn is open but its subprocess has not
        registered stdin yet (pre-spawn gates); flushed after the turn's own
        first message, or reported ``btw_undelivered`` on the WS if the turn
        ends first (CONCEPT-0107)
      * ``"refused"``          — with ``reason``: empty, rate_limited,
        queue_full, gate (L44/L34/L35), guard_unavailable (fail-closed —
        never a raw unguarded write)

    The audit record carries ``trigger="<status>:<via>"`` — never the text.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    outcome = await chat_runtime.inject_btw_web(
        sess, body.instruction, via=body.via, client_id=body.client_id)
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.btw.sent",
        target_kind="chat",
        target_id=sid,
        trigger=f"{outcome.status}:{body.via}",
    )
    out: dict[str, Any] = {"ok": True, "status": outcome.status}
    if outcome.reason:
        out["reason"] = outcome.reason
    if body.client_id:
        out["client_id"] = body.client_id
    return out

@router.get("/chat/sessions/{sid}/board")
def get_chat_board(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """ADR-2364 (T-0652): the chat's idea board (an empty board when it has none or the file is not
    valid). Also drains any pending agent-drawn cards (T-0656 extension) into it first - see
    ``chat_runtime.drain_agent_board_inbox``."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    return {"ok": True, "sid": sid, "board": chat_runtime.drain_agent_board_inbox(sess)}


@router.put("/chat/sessions/{sid}/board")
async def put_chat_board(
    sid: str,
    request: Request,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """ADR-2364 (T-0652): replace the chat's idea board. The body is the board itself ({version: 1, cards: [...]});
    an invalid board or one over 256 KB is refused (422) with every error and the stored board is unchanged.
    Audited as ``chat.board.write`` - never a card's text or a file name."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    raw = await request.body()
    if len(raw) > chat_runtime.BOARD_MAX_BYTES:
        raise HTTPException(422, f"the board is larger than {chat_runtime.BOARD_MAX_BYTES} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(422, "the board is not JSON") from None
    try:
        await asyncio.to_thread(chat_runtime.write_board, sess, doc)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.board.write",
        target_kind="chat",
        target_id=sid,
    )
    return {"ok": True, "sid": sid, "cards": len(doc["cards"])}


@router.get("/chat/sessions/{sid}/turns")
def get_chat_turns(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    limit: int = Query(default=2000, ge=1, le=20000),
    engine_id: str | None = Query(default=None),
    delegation_mode: str | None = Query(default=None),
    model_name: str | None = Query(default=None),
    voice_recaps: bool = Query(default=False),
) -> dict[str, Any]:
    """Return the persisted message history for a chat session.

    Used by the SPA on session-open to re-hydrate the chat view, so a
    tab refresh / page reload does not lose the conversation.

    **Response schema (Phase 2c — ExecutionContext Integration):**
    Each turn may include optional execution_context metadata (assistant turns):

    ```json
    {
      "sid": "...",
      "count": 2,
      "turns": [
        {
          "role": "user",
          "ts": 1234567890.123,
          "parts": [...]
        },
        {
          "role": "assistant",
          "ts": 1234567890.456,
          "parts": [...],
          "execution_context": {
            "engine_id": "claude_code",
            "model_source": "claude",
            "model_name": "claude-3-5-sonnet",
            "delegation_mode": "native",
            "duration_ms": 1234,
            "tokens_input": 150,
            "tokens_output": 50,
            "tool_calls_count": 0,
            "started_at": "2026-07-26T14:32:15Z",
            "completed_at": "2026-07-26T14:32:16.234Z",
            "exit_code": 0
          }
        }
      ]
    }
    ```

    **Query parameters (Phase 2c — ExecutionContext Filtering):**
    - `engine_id` (str, optional): Filter by engine (claude_code, acs, tde)
    - `delegation_mode` (str, optional): Filter by delegation (native, acs, tde, fallback)
    - `model_name` (str, optional): Filter by model name (exact match)
    - `voice_recaps` (bool, default false): an answer without its own recording carries its
      task's voice summary as a "voice" artifact part (IDE plugins)

    Example: `GET /chat/sessions/{sid}/turns?engine_id=acs&delegation_mode=acs`
    returns only assistant turns that were delegated to ACS.

    **Backward compatibility:**
    Turns without execution_context (legacy/user turns) pass through
    without the field. The schema remains optional at the client level.
    """
    # Make sure the caller owns the session (cheap, also gives 404).
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    turns = chat_runtime.read_turns(rec.tenant_id, sid, limit=limit)
    # ADR-0194 Phase 1: surface each turn's archived voice as an artifact part so
    # the rehydrated bubble re-renders its <audio> player. Resolved at read time —
    # the audio is written after the turn is persisted, by design.
    turns = chat_runtime.attach_voice_artifacts(rec.tenant_id, sid, turns)
    if voice_recaps:
        turns = chat_runtime.attach_task_recaps(rec.tenant_id, sid, turns)

    # Phase 2c: Filter by execution_context if query parameters provided.
    # Only applies to turns with execution_context (assistant/delegated turns).
    if engine_id or delegation_mode or model_name:
        turns = _filter_turns_by_execution_context(
            turns,
            engine_id=engine_id,
            delegation_mode=delegation_mode,
            model_name=model_name,
        )

    return {"sid": sid, "count": len(turns), "turns": turns}


_EFFICIENCY_HISTORY_CAP = 50_000


@router.get("/chat/sessions/{sid}/efficiency")
def get_chat_efficiency(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Cost and token-efficiency metrics of one chat (ADR-2324).

    Derived on every read from the persisted turn log - nothing is stored. Only the
    caller's own session resolves (404 otherwise, same as ``/turns``). Definitions,
    denominators and the unknown-is-not-zero rules live in ``chat_efficiency``.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    turns = chat_runtime.read_turns(rec.tenant_id, sid, limit=_EFFICIENCY_HISTORY_CAP)
    from .. import chat_efficiency  # noqa: PLC0415
    return {"sid": sid, **chat_efficiency.compute_chat_efficiency(
        turns, history_truncated=len(turns) >= _EFFICIENCY_HISTORY_CAP)}

_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Also allow forward-slash-separated sub-paths (for ACS output files).
_SAFE_SUBPATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,511}$")
# Matches both acs_runtime format (acs-{ts}-{4hex}) and chat_runtime format (acs-web-{ts}-{3hex})
# plus fixture/demo IDs like acs-demo-full-audit-001
_ACS_RUN_ID_RE = re.compile(r"^acs-[a-z0-9]+-[a-z0-9]{3,12}(-[a-z0-9]+)*$")
_WORKER_ID_RE  = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

@router.get("/chat/sessions/{sid}/workdir/{filepath:path}")
def get_workdir_file(
    sid: str,
    filepath: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> FileResponse:
    """Serve a file from the session workdir (images, PDFs, CSVs generated by Claude).

    filepath may contain forward-slash-separated subdirectories so that ACS
    output files (e.g. acs/runs/<id>/output/chart.png) resolve correctly.
    The resolved path is always verified to stay within the workdir.
    """
    if not _SAFE_SUBPATH.match(filepath):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid path")
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    fpath = sess.workdir / filepath
    # Prevent path traversal — resolved path must stay within workdir.
    try:
        fpath.resolve().relative_to(sess.workdir.resolve())
    except ValueError:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "access denied")
    if not fpath.is_file():
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "file not found")
    mime, _ = mimetypes.guess_type(str(fpath))
    filename = Path(filepath).name
    # Serve INLINE so the browser renders the artifact in-place (images, PDFs,
    # HTML, audio, video) inside the chat. Passing `filename=` would emit
    # `Content-Disposition: attachment`, which forces a download and breaks
    # inline <iframe>/<video>/<audio> rendering. The client's download buttons
    # use the HTML `download` attribute, which still triggers a Save for
    # same-origin URLs regardless of the inline disposition, so downloads keep
    # working. We still advertise the filename so a manual save uses a sane name.
    #
    # The frontend renders HTML artifacts in a `sandbox="allow-scripts"`
    # (no allow-same-origin) <iframe> and SVGs via <img> — both safe against
    # embedded script. But that's purely a frontend convention: a direct
    # top-level navigation to this same URL (copy-link, "open in new tab")
    # loads HTML/SVG same-origin, unsandboxed, executing any embedded script
    # with full access to the real console origin (adversarial review
    # finding). A CSP sandbox header makes the browser enforce the same
    # restriction regardless of how the URL was reached — a JS-disabling,
    # same-origin-denying sandbox with no exceptions, matching the iframe's
    # own attribute.
    # Review R1 (2026-10-05): with the upload type whitelist gone, xhtml/xml
    # uploads were served inline, same-origin, with no sandbox — and no
    # nosniff anywhere. attachments_common.serve_headers decides per type.
    disposition, headers = _attachments.serve_headers(mime)
    return FileResponse(
        path=str(fpath),
        media_type=mime or "application/octet-stream",
        filename=filename,
        content_disposition_type=disposition,
        headers=headers,
    )

@router.get("/chat/sessions/{sid}/workdir-path")
def get_session_workdir_path(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    reveal: bool = Query(False),
) -> dict[str, Any]:
    """Return the session workdir path and optionally open it in the OS file manager.

    ``?reveal=true`` triggers xdg-open / open / explorer.exe on the server.
    For a local self-hosted install the server IS the user's machine, so this
    opens the folder in their native file manager immediately.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    workdir = sess.workdir
    workdir.mkdir(parents=True, exist_ok=True)
    opened = False
    if reveal:
        try:
            if sys.platform == "win32":
                # os.startfile() (Windows-only stdlib call) goes through the
                # same ShellExecute path Explorer itself uses to open a
                # folder — more robust than spawning explorer.exe via
                # subprocess (which depends on it being resolvable on the
                # launching process's PATH, and has had reports of not
                # reliably raising a window when invoked this way for some
                # service/session contexts). Bug report: a Windows install
                # only ever showed the path banner, never an Explorer
                # window — the prior subprocess.Popen(["explorer.exe", ...])
                # call could fail silently (bare except swallowed it with no
                # server-side log at all, see below).
                import os as _os  # noqa: PLC0415
                _os.startfile(str(workdir))  # type: ignore[attr-defined]
            else:
                import subprocess  # noqa: PLC0415
                if sys.platform == "darwin":
                    subprocess.Popen(["open", str(workdir)])
                else:
                    subprocess.Popen(["xdg-open", str(workdir)])
            opened = True
        except Exception:
            # Never silently drop this — a failed reveal with no server log
            # is unreproducible from a bug report alone (this is exactly how
            # the bug above went undiagnosed until the frontend was checked).
            # sid only, no path: workdir sits under the OS home directory and
            # typically embeds the operator's account name — logging it would
            # leak PII into the server log (CLAUDE.md: never leak PII into
            # audit details or log lines). exc_info carries the exception.
            logger.warning("workdir-path reveal failed for sid=%s", sid, exc_info=True)
    return {"ok": True, "path": str(workdir), "opened": opened}


@router.post("/chat/sessions/{sid}/attachments")
async def upload_attachments(
    sid: str,
    request: Request,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> JSONResponse:
    """Upload one or more files into the session workdir/attachments/ directory.

    Returns a list of ``{name, size, mime, path}`` descriptors so the frontend
    can embed the paths in the next user message for Claude to read.

    No file-extension/MIME whitelist (operator decision 2026-10-04, see
    ``attachments_common.py``): path traversal is blocked by
    ``attachments_common.safe_attach_name`` regardless of file type, so a
    type whitelist added no safety beyond what that sanitiser already gives.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    attach_dir = sess.workdir / "attachments"
    files, form = await _attachments.read_upload_form(request)
    try:
        results = await _attachments.receive_uploaded_files(files, attach_dir)
    finally:
        await form.close()

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="upload",
        target_kind="chat_attachment",
        target_id=sid,
    )
    return JSONResponse({"attachments": results})


#: Turns whose client went away mid-turn (reload, closed tab, dropped link) and
#: that were let run to completion. Strong refs: the WebSocket handler that
#: created them returns, and the loop only weakly references a bare task.
_DETACHED_TURNS: "set[asyncio.Task[None]]" = set()

#: A detached turn has no observer, so it gets a wall-clock bound; past it the
#: turn is cancelled and finalised as ``cancelled`` like any interrupted turn.
_DETACHED_TURN_MAX_S_DEFAULT = 1800.0


def _detached_turn_max_s() -> float:
    try:
        return max(60.0, float(os.environ.get("CORVIN_DETACHED_TURN_MAX_S",
                                              _DETACHED_TURN_MAX_S_DEFAULT)))
    except ValueError:
        return _DETACHED_TURN_MAX_S_DEFAULT


#: The armed wall-clock bound of each unattended turn, keyed by (tenant, sid).
_DETACHED_WATCHDOGS: "dict[tuple[str, str], asyncio.TimerHandle]" = {}


def _disarm_detached_watchdog(tenant_id: str, sid: str) -> None:
    handle = _DETACHED_WATCHDOGS.pop((tenant_id, sid), None)
    if handle is not None:
        handle.cancel()


def _detach_turn(task: "asyncio.Task[None] | None", *, tenant_id: str,
                 sid_fingerprint: str, sid: str) -> None:
    """A socket of this chat went away: let its running turn FINISH instead of
    cancelling it. A completed task is what owes the operator a voice summary
    (and an answer in the history) when they come back; cancelling it on a
    reload threw both away.

    The wall-clock bound only applies while NO socket of the chat is attached:
    a reconnect disarms it (see the connect path), and it is re-armed only when
    the last attached socket leaves. Call this after that socket has left
    ``live_turns`` so ``attached_count`` counts the sockets still watching."""
    if task is None:
        # This socket did not start the turn; it may be a viewer of one that runs
        # on another socket of the chat.
        live = [t for t in chat_runtime.live_turn_tasks(tenant_id, sid) if not t.done()]
        task = live[0] if live else None
    if task is None or task.done():
        return
    _disarm_detached_watchdog(tenant_id, sid)
    if live_turns.attached_count(tenant_id, sid) > 0:
        return

    def _watchdog_cancel() -> None:
        _DETACHED_WATCHDOGS.pop((tenant_id, sid), None)
        chat_runtime.note_cancel_reason(tenant_id, sid, "detached_timeout")
        task.cancel()

    watchdog = asyncio.get_running_loop().call_later(_detached_turn_max_s(), _watchdog_cancel)
    _DETACHED_WATCHDOGS[(tenant_id, sid)] = watchdog
    _DETACHED_TURNS.add(task)

    def _done(t: "asyncio.Task[None]") -> None:
        watchdog.cancel()
        if _DETACHED_WATCHDOGS.get((tenant_id, sid)) is watchdog:
            _DETACHED_WATCHDOGS.pop((tenant_id, sid), None)
        _DETACHED_TURNS.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("detached chat turn failed (sid=%s): %r", sid, t.exception())

    task.add_done_callback(_done)
    with contextlib.suppress(Exception):
        console_audit.action_performed(
            tenant_id=tenant_id, sid_fingerprint=sid_fingerprint,
            action="chat.turn.detached", target_kind="chat", target_id=sid,
        )


@router.websocket("/chat/sessions/{sid}/stream")
async def chat_stream(
    websocket: WebSocket,
    sid: str,
    corvin_console_sid: Annotated[str | None, Cookie()] = None,
) -> None:
    """Bidirectional WebSocket — client sends user turns, server streams events.

    Authentication: the same session-cookie the REST API uses. The
    WebSocket upgrade carries the cookie automatically when same-origin.
    """
    # Manual auth check — FastAPI dependencies don't run for WebSocket
    # without a custom dependency-wrapper; doing it inline keeps the
    # control flow obvious.
    #
    # ACCEPT, then close with the code. A close() BEFORE accept() is sent as an
    # HTTP 403 on the handshake, and the browser reports that as close code 1006
    # — never 4401/4404 — so the frontend's "Session expired" / "Chat session not
    # found" branches (chat-registry.ts) were unreachable and it retried every
    # 30 s forever: a chat removed by the 50-per-tenant cap kept a tab in
    # "reconnecting" for 1.5 h on 2026-11-07 (52 handshakes answered 403).
    # Nothing but the close frame is sent on these paths.
    rec = session_auth.load_session(corvin_console_sid) if corvin_console_sid else None
    sess = chat_runtime.get_session(rec.tenant_id, sid) if rec is not None else None
    if rec is None or sess is None:
        await websocket.accept()
        await websocket.close(code=4401 if rec is None else 4404)
        return

    await websocket.accept()
    await websocket.send_json({"type": "ready", "session": _project(sess)})
    # The operator is back: finish any voice summary a previous process (or a
    # failed attempt) still owed. Once per process and tenant; runs detached.
    chat_runtime.resume_owed_task_summaries(rec.tenant_id)
    chat_runtime.resume_missing_session_summaries(rec.tenant_id)
    with contextlib.suppress(Exception):
        console_audit.action_performed(
            tenant_id=rec.tenant_id,
            sid_fingerprint=rec.sid_fingerprint,
            action="chat.ws.connected",
            target_kind="chat",
            target_id=sid,
        )

    # Live voice-attach (ADR-0194): /voice/tts and /voice/segment persist their
    # audio and publish onto this sid via chat_runtime.publish_voice_event AFTER
    # this WS has already sent "done" for the turn — so it cannot ride the
    # stream_turn generator below and needs its own forwarding task instead.
    _voice_queue, _voice_unsub = chat_runtime.subscribe_voice_live(sid)

    async def _forward_voice_events() -> None:
        while True:
            event = await _voice_queue.get()
            with contextlib.suppress(Exception):
                await websocket.send_json(event)

    _voice_forward_task = asyncio.create_task(_forward_voice_events())

    # A turn of this chat that is already running (started by another socket —
    # this tab before a reload, another tab) streams to THIS socket too: replay
    # what it produced so far, then forward it live (live_turns.py). The
    # snapshot goes out before the forwarder starts, so it precedes every
    # queued event.
    _hub_token = live_turns.new_token()
    _hub_snapshot, _hub_queue, _hub_unsub = live_turns.subscribe(rec.tenant_id, sid, _hub_token)
    # Someone is watching the chat again: a running turn is no longer unattended.
    _disarm_detached_watchdog(rec.tenant_id, sid)
    for _ev in _hub_snapshot:
        with contextlib.suppress(Exception):
            await websocket.send_json(_ev)

    async def _forward_hub_events() -> None:
        while True:
            event = await _hub_queue.get()
            with contextlib.suppress(Exception):
                await websocket.send_json(event)

    _hub_forward_task = asyncio.create_task(_forward_hub_events())

    async def _cleanup_voice_forward() -> None:
        # Also tears down the live-turn subscription: both forwarders end with
        # the socket.
        for _t in (_voice_forward_task, _hub_forward_task):
            _t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _t
        _voice_unsub()
        _hub_unsub()

    # _stream_task holds the asyncio.Task running stream_turn while a turn is
    # in flight.  A cancel message (or a WebSocket disconnect) cancels the task,
    # which propagates CancelledError into the async generator so aclosing()
    # calls gen.aclose() and the subprocess is terminated cleanly.
    _stream_task: asyncio.Task[None] | None = None

    # PLAN-0932 / ADR-2101 P4 task half: the task_id a /resume command scoped
    # THIS connection to, if any. WebChatSession.task_id (ADR-0649) is
    # deliberately transient and never round-tripped through the session
    # meta file (see its field comment in chat_runtime.py) — "set by the web
    # API" never had a real setter anywhere in this codebase until /resume
    # below. Kept as a local here (not on `sess`) because this closure, not
    # the dataclass, is the thing both the setter (/resume) and the user
    # (the disconnect snapshot further down) can actually share.
    _active_task_id: str | None = None

    async def _maybe_snapshot_active_task() -> None:
        if not _active_task_id:
            return
        try:
            from core.session_manager.context_bridge import maybe_snapshot_context  # noqa: PLC0415
            maybe_snapshot_context(
                rec.tenant_id, _active_task_id, sid,
                task_state={"title": sess.title, "turn_count": sess.turn_count},
            )
        except Exception:  # noqa: BLE001 — never let a snapshot break teardown
            logger.exception("context_bridge: snapshot-on-disconnect failed (sid=%s)", sid)

    # Once the client is gone the turn keeps running (see _detach_turn); its
    # events then have nobody to go to. A dead socket is a delivery fact, not a
    # turn failure: stop sending and keep consuming. Other send errors (e.g. an
    # unserialisable event) still propagate and fail the turn as before.
    _ws_gone = False

    async def _send(payload: dict[str, Any]) -> None:
        nonlocal _ws_gone
        if _ws_gone:
            return
        try:
            await websocket.send_json(payload)
        except (WebSocketDisconnect, RuntimeError, OSError):
            _ws_gone = True
            ide_bridge.unregister(rec.tenant_id, sid, websocket)

    # Set by _run_turn when the turn it ran was stopped from another tab
    # (live_turns.request_cancel) — distinguishes that from a chat deletion.
    _operator_cancelled = False

    async def _run_turn(prompt: str, route_phase: object | None = None) -> None:
        # Robustness contract: a turn failure must NEVER drop the WebSocket.
        # stream_turn yields its own {"error"}/{"done"} on handled failures,
        # but it can still raise before the first yield (task-dir mkdir,
        # create_task, arg build, subprocess spawn) or mid-stream (engine /
        # MCP / I/O hiccup). Any such exception is converted to an in-band
        # error+done event so the chat shows the failure and the socket stays
        # open for the next turn. Only CancelledError (genuine cancel /
        # client disconnect) propagates to the outer handler for cleanup.
        nonlocal _operator_cancelled
        _task = asyncio.current_task()
        _loop = asyncio.get_running_loop()
        _turn_id: str | None = None

        async def _emit(event: dict[str, Any]) -> None:
            # Every event of the turn goes to the hub (other sockets, late
            # joiners) AND to this socket — the hub even when this socket is
            # gone, which is exactly when a reloaded tab needs it.
            if _turn_id is not None and event.get("type") == "result":
                # The id every client claims the turn's voice summary under
                # (voice_claims.py): the owner's copy, the fan-out and the replay buffer
                # all carry it, so a replay after a reconnect names the same turn.
                event = {**event, "turn_id": _turn_id}
            if _turn_id is not None:
                live_turns.publish(rec.tenant_id, sid, _turn_id, event)
            await _send(event)

        try:
            async with _session_turn_lock(rec.tenant_id, sid):
                # The socket's session object is as old as the connection;
                # another tab, a rename or a delete may have changed the chat
                # since. Each turn runs on what is on disk now (resume decision,
                # title), and a deleted chat runs nothing.
                fresh = chat_runtime.get_session(rec.tenant_id, sid)
                if fresh is None:
                    await _send({"type": "error", "message": "This chat was deleted."})
                    await _send({"type": "done"})
                    return
                # Outcome-grounded grading: THIS prompt grades the skills the
                # previous turn injected (consent-gated, never raises, no text kept).
                await followup_grading.grade_followup(rec, fresh.chat_key, prompt)
                chat_runtime.register_live_turn(rec.tenant_id, sid, _loop, _task)
                _turn_id = live_turns.begin(rec.tenant_id, sid, _hub_token)
                if chat_runtime.voice_on_for(rec.tenant_id, sid):
                    # The sender declared Voice on: it speaks this turn while it is connected.
                    voice_claims.register_sender(rec.tenant_id, sid, _turn_id, _hub_token)
                await _send({"type": "turn_started", "turn_id": _turn_id})
                try:
                    async with contextlib.aclosing(
                        chat_runtime.stream_turn(fresh, prompt, sid_fingerprint=rec.sid_fingerprint,
                                                 route_phase=route_phase)
                    ) as gen:
                        async for event in gen:
                            await _emit(event)
                finally:
                    chat_runtime.unregister_live_turn(rec.tenant_id, sid, _loop, _task)
        except asyncio.CancelledError:
            raise
        except Exception as _exc:  # noqa: BLE001 — never let a turn kill the socket
            logger.exception("chat turn failed (sid=%s)", sid)
            _exc_type = type(_exc).__name__
            _exc_msg = str(_exc)
            with contextlib.suppress(Exception):
                console_audit.action_failed(
                    tenant_id=rec.tenant_id,
                    sid_fingerprint=rec.sid_fingerprint,
                    action="chat.turn.failed",
                    target_kind="chat",
                    target_id=sid,
                    reason=f"{_exc_type}: {_exc_msg[:200]}",
                )
            # LimitOverrunError (or its ValueError re-raise) means a single JSON line from
            # the subprocess exceeded the StreamReader buffer — typically a very large tool result.
            if isinstance(_exc, (ValueError, asyncio.LimitOverrunError)) and (
                "Separator is found" in _exc_msg or "chunk is longer than limit" in _exc_msg
            ):
                _user_msg = (
                    "Claude's response contained a line too large for the stream buffer "
                    "(tool result or file content exceeded 8 MB). Try a shorter request or "
                    "avoid reading very large files in one shot."
                )
            elif isinstance(_exc, tm_module.QuotaExceededError):
                # NOT "unexpected": the per-chat concurrency cap is a designed,
                # actionable condition, and the catch-all wording actively
                # misdirected — an operator whose chat had accumulated five
                # orphaned `running` tasks (2026-09-21) read "unexpected" and
                # went looking for a crash. The exception text is a bare count,
                # no user content, so it is safe to show verbatim.
                _user_msg = (
                    f"This chat already has too many turns running at once ({_exc_msg}). "
                    "Wait for them to finish, or open a new chat."
                )
            else:
                _user_msg = f"The turn failed unexpectedly ({_exc_type}). Check server logs for details."
            with contextlib.suppress(Exception):
                await _emit({"type": "error", "message": _user_msg})
            with contextlib.suppress(Exception):
                await _send({"type": "done"})
        finally:
            # After stream_turn closed, i.e. after the turn was persisted: the
            # attached sockets' "done" makes them reconcile with the record.
            if _turn_id is not None:
                _operator_cancelled = live_turns.end(rec.tenant_id, sid, _turn_id)

    try:
        while True:
            try:
                raw = await websocket.receive_text()
            except WebSocketDisconnect:
                _ws_gone = True
                ide_bridge.unregister(rec.tenant_id, sid, websocket)
                await _cleanup_voice_forward()
                _detach_turn(_stream_task, tenant_id=rec.tenant_id,
                             sid_fingerprint=rec.sid_fingerprint, sid=sid)
                await _maybe_snapshot_active_task()
                return
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "invalid json"})
                continue
            if not isinstance(msg, dict):
                # A syntactically-valid but non-object JSON message (e.g. the
                # bare text "42" or "[1,2]") parses fine but has no .get() —
                # would otherwise crash the whole connection with an
                # uncaught AttributeError (adversarial review finding).
                await websocket.send_json({"type": "error", "message": "expected a JSON object"})
                continue
            mtype = msg.get("type")
            if mtype == "user":
                prompt = str(msg.get("text") or "").strip()
                if not prompt:
                    await websocket.send_json({"type": "error", "message": "empty user text"})
                    continue
                # The Voice-on toggle is a client preference; the turn carries it so
                # the server-side recap (ADR-2097) is regenerated after EVERY turn
                # while it is on, not only every 3rd.
                chat_runtime.note_voice_on(rec.tenant_id, sid, bool(msg.get("voice_on")))
                ide_bridge.touch(rec.tenant_id, sid, websocket)       # two windows on one chat: steer the one written from
                # PLAN-0932 / ADR-2101 P4 task half: /resume <task_id> is the
                # production setter WebChatSession.task_id never had (see the
                # field's comment in chat_runtime.py — "set by the web API"
                # was aspirational). Handled HERE, not in slash_commands.py:
                # that dispatcher is a pure function of its arguments with no
                # access to this connection's live state, and the task_id a
                # restore/snapshot needs to track is exactly that — per-
                # connection, not persisted session metadata (ADR-0649
                # documents task_id as transient by design). Tries a restore
                # immediately so a returning user sees their prior snapshot
                # the same turn they resume.
                _resume_head, _, _resume_arg = prompt.partition(" ")
                if _resume_head.lower() == "/resume":
                    _resume_task_id = _resume_arg.strip()
                    if not _resume_task_id:
                        _sc_reply = ("Usage: `/resume <task_id>` — scopes this chat to a task "
                                     "and restores its saved context, if any.")
                    else:
                        try:
                            from core.session_manager.context_bridge import maybe_restore_context  # noqa: PLC0415, E501
                            _snap = maybe_restore_context(rec.tenant_id, _resume_task_id)
                        except Exception:  # noqa: BLE001 — a broken bridge must never break chat
                            logger.exception("context_bridge: restore failed (sid=%s)", sid)
                            _snap = None
                        _active_task_id = _resume_task_id
                        if _snap is not None:
                            _sc_reply = (f"Resumed task `{_resume_task_id}` — restored a snapshot "
                                         f"from {_snap.snapshot_timestamp}.")
                        else:
                            _sc_reply = (f"This chat is now scoped to task `{_resume_task_id}` "
                                         "(no prior snapshot found — starting fresh).")
                    chat_runtime.record_side_turn(sess, prompt, _sc_reply)
                    await websocket.send_json({"type": "delta", "text": _sc_reply})
                    await websocket.send_json({"type": "done"})
                    continue
                # `/btw` typed over the WebSocket (ADR-2220 / CONCEPT-0107): the
                # SPA never sends it here — it strips the prefix when nothing
                # runs and POSTs /chat/sessions/{sid}/btw while a reply streams —
                # but an API client may, and until 2026-10-21 the dispatcher
                # answered "not available in the web console". Same semantics
                # as the SPA: steer the chat's live turn (started from another
                # socket) if there is one, else it is simply the next message.
                _btw_head, _, _btw_rest = prompt.partition(" ")
                if _btw_head.lower() == "/btw":
                    _btw_text = _btw_rest.strip()
                    if not _btw_text:
                        await websocket.send_json({"type": "error", "message":
                                                   "Type a note after /btw to steer the running reply."})
                        continue
                    if live_turns.live_turn_id(rec.tenant_id, sid) is not None:
                        try:
                            _btw_out = await chat_runtime.inject_btw_web(sess, _btw_text, via="text")
                            _btw_status, _btw_reason = _btw_out.status, _btw_out.reason
                        except Exception:  # noqa: BLE001 — a steering failure never drops the socket
                            logger.exception("ws /btw injection failed (sid=%s)", sid)
                            _btw_status, _btw_reason = "refused", "error"
                        with contextlib.suppress(Exception):
                            console_audit.action_performed(
                                tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
                                action="chat.btw.sent", target_kind="chat", target_id=sid,
                                trigger=f"{_btw_status}:ws",
                            )
                        await websocket.send_json({"type": "btw_status", "status": _btw_status,
                                                   **({"reason": _btw_reason} if _btw_reason else {})})
                        await websocket.send_json({"type": "done"})
                        continue
                    prompt = _btw_text   # nothing is running: an ordinary message
                # ADR-0193: no more pre-turn browser classification/routing here.
                # The native corvin-browser MCP tool is available to the model's
                # own tool-use reasoning in the normal turn below — exactly like
                # any other tool — so a message mentioning "website"/"login"/a
                # domain no longer risks losing the whole turn to a browser
                # subprocess (Phase 1 shipped the tool; this removes the
                # classifier that used to hijack the turn in front of it).
                # Slash-command dispatcher (command center): handle every console
                # slash-command deterministically so it NEVER leaks to the LLM as a
                # confusing prompt. Returns None for CCC commands (/create*/erase/
                # audit → handled downstream by entity_extract) and for plain text;
                # a string is the assistant reply for this turn (no engine spawn, no
                # chat-turn quota charge). A dispatcher error must never break chat.
                try:
                    from .. import slash_commands as _slash  # noqa: PLC0415
                    _sc_reply = _slash.handle(
                        prompt,
                        tier=getattr(rec, "tier", None),
                        tenant_id=rec.tenant_id,
                        fingerprint=rec.sid_fingerprint,
                        # Chat-conversation id, NOT the login fingerprint — stateful
                        # commands (/plugin-builder) must stay scoped to this one
                        # conversation, not bleed into every other tab/chat under
                        # the same login (see slash_commands.handle()'s docstring).
                        session_key=sid,
                        configured_engine=chat_runtime._configured_os_engine(rec.tenant_id),
                    )
                except Exception:  # noqa: BLE001
                    _sc_reply = None
                if _sc_reply is not None:
                    try:
                        console_audit.action_performed(
                            tenant_id=rec.tenant_id,
                            sid_fingerprint=rec.sid_fingerprint,
                            action="chat.slash_command",
                            target_kind="chat",
                            target_id=sid,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    # Recorded BEFORE the send (a disconnect must not lose it):
                    # the session ledger re-supplies it to later turns (ADR-2102).
                    chat_runtime.record_side_turn(sess, prompt, _sc_reply)
                    await websocket.send_json({"type": "delta", "text": _sc_reply})
                    await websocket.send_json({"type": "done"})
                    continue
                # Guard: engine must be configured before we charge the quota.
                # Skip it when the turn will DELEGATE — ACS workers are engine-
                # independent, so a tenant on opencode/codex (or with claude
                # missing) can still delegate from chat. Refusing here would both
                # break delegation and contradict the refusal text, which itself
                # points users at the delegation path.
                # ONE L5 phase decision for this turn, read by the guard below AND
                # carried into the turn: two separate readiness reads could answer
                # differently (review r2_s2-2).
                # Off the event loop (review DLG-14): the decision reads rollback
                # state and the readiness cache, and the guard's mirror of the
                # turn's route may read the learned router config — file I/O
                # that stalled every connection of this process while it ran.
                _route_phase = await asyncio.to_thread(
                    chat_runtime.turn_phase_decision, rec.tenant_id)
                _engine_msg = chat_runtime.get_engine_unavailable_message(rec.tenant_id)
                if _engine_msg and await asyncio.to_thread(
                        chat_runtime.will_delegate, sess, prompt,
                        phase_decision=_route_phase):
                    _engine_msg = None
                # /create task and /erase are answered by the command itself
                # (chat_runtime CCC hook) — they need no engine, so a missing
                # engine must not turn them into a 503.
                if _engine_msg:
                    try:
                        from .. import slash_commands as _slash_ccc  # noqa: PLC0415
                        if _slash_ccc.is_ccc(prompt):
                            _engine_msg = None
                    except Exception:  # noqa: BLE001
                        pass
                if _engine_msg:
                    # A cleared Phase 2 Skill route onto the unavailable engine is the
                    # Skill's harm: record decision + judged failure, like the bridge.
                    await asyncio.to_thread(
                        chat_runtime.record_unavailable_skill_route,
                        sess, prompt, phase_decision=_route_phase)
                    await websocket.send_json({
                        "type": "error", "code": 503,
                        "message": _engine_msg,
                    })
                    await websocket.send_json({"type": "done"})
                    continue
                # ADR-0150 LIC-WEBCHAT-SPAWN-01: each user turn spawns a paid
                # `claude -p`. Charge the SEPARATE chat_turns_per_day axis (NOT the
                # compute-workload counter — that would make free chat 1/day) before
                # spawning. On 402 send an in-band error and keep the socket open.
                try:
                    from ._compute_license_gate import enforce_chat_turns  # noqa: PLC0415
                    enforce_chat_turns(
                        rec.tenant_id, rec.sid_fingerprint,
                        audit_action="chat.turn_started", channel="chat",
                    )
                except HTTPException:
                    await websocket.send_json({
                        "type": "error", "code": 402,
                        "message": "daily chat-turn limit reached (chat_turns_per_day)",
                    })
                    await websocket.send_json({"type": "done"})
                    continue
                # Run stream_turn as a Task so that a concurrent cancel message
                # (or WebSocket disconnect) can interrupt it.  We race the task
                # against the next receive_text() so we can react to "cancel"
                # while the generator is running.
                _stream_task = asyncio.create_task(_run_turn(prompt, _route_phase))
                _user_cancelled = False
                try:
                    while not _stream_task.done():
                        recv_task = asyncio.create_task(websocket.receive_text())
                        done, _ = await asyncio.wait(
                            {_stream_task, recv_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if recv_task in done:
                            try:
                                side_raw = recv_task.result()
                            except WebSocketDisconnect:
                                _ws_gone = True
                                ide_bridge.unregister(rec.tenant_id, sid, websocket)
                                await _cleanup_voice_forward()
                                _detach_turn(_stream_task, tenant_id=rec.tenant_id,
                                             sid_fingerprint=rec.sid_fingerprint, sid=sid)
                                await _maybe_snapshot_active_task()
                                return
                            try:
                                side_msg = json.loads(side_raw)
                                if not isinstance(side_msg, dict):
                                    side_msg = {}
                            except json.JSONDecodeError:
                                side_msg = {}
                            if side_msg.get("type") == "cancel":
                                _user_cancelled = True
                                chat_runtime.note_cancel_reason(rec.tenant_id, sid, "operator")
                                _stream_task.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await _stream_task
                                await websocket.send_json({"type": "done"})
                                with contextlib.suppress(Exception):
                                    console_audit.action_performed(
                                        tenant_id=rec.tenant_id,
                                        sid_fingerprint=rec.sid_fingerprint,
                                        action="chat.turn.cancelled",
                                        target_kind="chat",
                                        target_id=sid,
                                    )
                                break
                            # The assistant's own IDE tool runs INSIDE a turn: its answer (and a changed setting) arrive mid-turn.
                            if side_msg.get("type") == "ide_result":
                                ide_bridge.resolve(rec.tenant_id, sid, websocket, side_msg)
                            elif side_msg.get("type") == "ide_autonomy":
                                await _record_ide_autonomy(rec, sid, websocket, side_msg)
                            elif side_msg.get("type") == "ide_hello":
                                ide_bridge.register(rec.tenant_id, sid, websocket, side_msg.get("actions"), side_msg.get("host"), side_msg.get("window"))
                            if side_msg.get("type") == "ping":
                                # Answer client heartbeats DURING a turn too.
                                # This is the only server→client traffic while a
                                # long tool call runs with no deltas, so it keeps
                                # the socket alive through idle-killing proxies
                                # (and lets the client confirm liveness).
                                with contextlib.suppress(Exception):
                                    await websocket.send_json({"type": "pong"})
                            # Other mid-turn messages are ignored — only cancel
                            # and ping are actioned while a turn is in flight.
                        else:
                            # _stream_task finished; cancel the pending recv.
                            recv_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await recv_task
                    if _stream_task.cancelled() and not _user_cancelled:
                        # Cancelled from outside this socket: stopped from
                        # another tab of this chat, or the chat was deleted.
                        # Close the turn for the client too, or its UI stays
                        # "streaming" forever. A user cancel on THIS socket
                        # already answered "done" above.
                        with contextlib.suppress(Exception):
                            if not _operator_cancelled:
                                await websocket.send_json({"type": "error", "message": "This chat was deleted."})
                            # `cancelled`: the turn was stopped, it did not finish —
                            # a steering note it received was not answered (CONCEPT-0107).
                            await websocket.send_json({"type": "done", "cancelled": True})
                        _operator_cancelled = False
                    elif not _stream_task.cancelled():
                        # Propagate any exception from the turn task.
                        _stream_task.result()
                except asyncio.CancelledError:
                    raise
                finally:
                    _stream_task = None
            elif mtype == "ping":
                await websocket.send_json({"type": "pong"})
            elif mtype == "ide_hello":
                # The IDE this chat is open in says which of its actions its person allows (corvinos.ide.control).
                ide_bridge.register(rec.tenant_id, sid, websocket, msg.get("actions"), msg.get("host"), msg.get("window"))
            elif mtype == "ide_result":
                ide_bridge.resolve(rec.tenant_id, sid, websocket, msg)
            elif mtype == "ide_autonomy":
                await _record_ide_autonomy(rec, sid, websocket, msg)
            elif mtype == "cancel":
                # Not this socket's turn. If the chat has a live turn started
                # elsewhere (this tab before a reload, another tab) and this
                # socket is attached to it, stop it — the stop button is shown
                # for an attached turn as well.
                if live_turns.request_cancel(rec.tenant_id, sid) and \
                        chat_runtime.cancel_live_turn(rec.tenant_id, sid):
                    with contextlib.suppress(Exception):
                        console_audit.action_performed(
                            tenant_id=rec.tenant_id,
                            sid_fingerprint=rec.sid_fingerprint,
                            action="chat.turn.cancelled",
                            target_kind="chat",
                            target_id=sid,
                        )
                    await websocket.send_json({"type": "info", "message": "stopping the running turn"})
                else:
                    await websocket.send_json({"type": "info", "message": "no active turn"})
            else:
                await websocket.send_json({"type": "error", "message": f"unknown type: {mtype!r}"})
    except WebSocketDisconnect:
        _ws_gone = True
        ide_bridge.unregister(rec.tenant_id, sid, websocket)
        with contextlib.suppress(Exception):
            console_audit.action_performed(
                tenant_id=rec.tenant_id,
                sid_fingerprint=rec.sid_fingerprint,
                action="chat.ws.disconnected",
                target_kind="chat",
                target_id=sid,
            )
        await _cleanup_voice_forward()
        _detach_turn(_stream_task, tenant_id=rec.tenant_id,
                     sid_fingerprint=rec.sid_fingerprint, sid=sid)
        await _maybe_snapshot_active_task()
        return
    finally:
        ide_bridge.unregister(rec.tenant_id, sid, websocket)      # whatever ended this socket (an error, too)
        # Belt-and-suspenders: both normal-exit paths above already call this,
        # but any OTHER exception escaping the loop (only WebSocketDisconnect is
        # caught above) must not skip it — else _voice_forward_task/_hub_forward_task
        # and the sid's _voice_live_subs entry leak forever. Idempotent (cancelling
        # an already-cancelled task and unsubscribing twice are both no-ops).
        await _cleanup_voice_forward()

# ── Task API (ADR-0080 M1) ──────────────────────────────────────────────

@router.get("/chat/sessions/{sid}/tasks")
def list_session_tasks(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    status: str | None = Query(None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    view: Literal["full", "summary"] = Query(default="full"),
) -> dict[str, Any]:
    """List all tasks for a chat session with optional filtering and pagination.

    ``view=summary`` is the cheap shape a status indicator polls: the ``limit``
    newest tasks from their metadata snapshots only, a capped
    ``instruction_preview`` instead of the full input, and the server clock
    (``now``, epoch seconds) so the client never mixes two clocks.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    tasks_dir = sess.workdir / "tasks"
    tm = tm_module.TaskManager(tasks_dir)

    if view == "summary":
        summaries = tm.list_task_summaries(sess.chat_key, limit=limit)
        if status:
            summaries = [t for t in summaries if t["status"] == status]
        return {
            "sid": sid,
            "chat_key": sess.chat_key,
            "now": time.time(),
            "count": len(summaries),
            "tasks": summaries,
        }
    all_tasks = tm.list_tasks(sess.chat_key)

    # Filter by status if provided
    if status:
        filtered_tasks = [t for t in all_tasks if t.status.value == status]
    else:
        filtered_tasks = all_tasks

    # Pagination
    total = len(filtered_tasks)
    tasks_page = filtered_tasks[offset:offset + limit]

    return {
        "sid": sid,
        "chat_key": sess.chat_key,
        "total": total,
        "limit": limit,
        "offset": offset,
        "count": len(tasks_page),
        "tasks": [t.to_dict() for t in tasks_page],
    }

@router.get("/chat/sessions/{sid}/tasks/{task_id}")
def get_session_task(
    sid: str,
    task_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Get task metadata by ID."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    tasks_dir = sess.workdir / "tasks"
    tm = tm_module.TaskManager(tasks_dir)
    task = tm.get_task(task_id)

    if task is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "task not found")

    # Security: ensure task belongs to this session
    if task.chat_key != sess.chat_key:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "task not in this session")

    return {"ok": True, "task": task.to_dict()}

async def _event_stream_gen(
    tm: tm_module.TaskManager,
    task_id: str,
    start_seq: int | None,
) -> AsyncIterator[str]:
    """Generate SSE events for a task."""
    # events_since is a SYNC generator (plain def) — `async for` over it
    # raises TypeError at runtime. Sync iteration inside this async def is
    # legal; the file read is small and non-blocking in practice.
    for seq, event in tm.events_since(task_id, start_seq=start_seq):
        yield f"id: {seq}\n"
        yield f"data: {json.dumps(event)}\n"
        yield "\n"

@router.get("/chat/sessions/{sid}/tasks/{task_id}/events")
async def stream_task_events(
    sid: str,
    task_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    last_event_id: str | None = Query(None),
) -> StreamingResponse:
    """Stream task events via SSE (Server-Sent Events).

    Query: ?last_event_id=5 to resume from event sequence 5.
    Browser automatically sends Last-Event-ID header on reconnect.
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    tasks_dir = sess.workdir / "tasks"
    tm = tm_module.TaskManager(tasks_dir)
    task = tm.get_task(task_id)

    if task is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "task not found")

    if task.chat_key != sess.chat_key:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "task not in this session")

    # Parse start_seq from Last-Event-ID header or query param
    start_seq = None
    if last_event_id:
        try:
            start_seq = int(last_event_id)
        except ValueError:
            pass

    return StreamingResponse(
        _event_stream_gen(tm, task_id, start_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

@router.get("/chat/sessions/{sid}/tasks/{task_id}/timeline")
def get_session_task_timeline(
    sid: str,
    task_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """What happened to this task, in order: transitions and the notices the user was sent
    (PLAN-0958 P2). A read model of the task's event log; tenant comes from the session."""
    from .. import task_timeline
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    tm = tm_module.TaskManager(sess.workdir / "tasks")
    task = tm.get_task(task_id)
    if task is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "task not found")
    if task.chat_key != sess.chat_key:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "task not in this session")
    return {"ok": True, "task_id": task_id, "status": task.status.value if task.status else None,
            "rows": task_timeline.timeline(tm, task_id)}


@router.delete("/chat/sessions/{sid}/tasks/{task_id}")
def cancel_session_task(
    sid: str,
    task_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Cancel a task."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    tasks_dir = sess.workdir / "tasks"
    tm = tm_module.TaskManager(tasks_dir)
    task = tm.get_task(task_id)

    if task is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "task not found")

    if task.chat_key != sess.chat_key:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "task not in this session")

    ok = tm.cancel_task(task_id)
    if not ok:
        raise HTTPException(
            http_status.HTTP_409_CONFLICT,
            "task is not in a cancellable state",
        )

    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action="chat.task.cancel",
        target_kind="chat_task",
        target_id=task_id,
    )
    return {"ok": True, "task_id": task_id}

# ── WDAT Audit Trail (ADR-0109) ───────────────────────────────────────────────

_THIS_DIR_CHAT = Path(__file__).resolve().parent
_SHARED_PATH = _THIS_DIR_CHAT.parents[3] / "corvin_operator" / "bridges" / "shared"
if str(_SHARED_PATH) not in sys.path:
    sys.path.insert(0, str(_SHARED_PATH))

def _list_session_acs_runs(workdir: Path) -> list[dict[str, Any]]:
    """Return ACS run summaries from a session's workdir."""
    runs_dir = workdir / "acs" / "runs"
    runs: list[dict[str, Any]] = []
    if not runs_dir.exists():
        return runs
    for run_dir in sorted(runs_dir.iterdir(), reverse=True):
        if not run_dir.is_dir():
            continue
        manifest = _read_json_safe(run_dir / "manifest.json")
        result_file = run_dir / "result.json"
        result = _read_json_safe(result_file)
        # A run is active when result.json doesn't exist yet (no final state written)
        is_active = not result_file.exists()
        runs.append({
            "run_id":        run_dir.name,
            "workflow_id":   manifest.get("workflow_id") or result.get("workflow_id", ""),
            "status":        result.get("status") or ("running" if is_active else "unknown"),
            "is_active":     is_active,
            "started_at":    manifest.get("started_at") or run_dir.stat().st_mtime,
            "total_workers": result.get("workers_spawned", 0),
            "iterations":    result.get("iterations", 0),
            "duration_s":    result.get("elapsed_s", 0.0),
        })
    return runs

def _build_wdat_graph(
    report: dict[str, Any],
    tool_calls_by_worker: "dict[str, list[dict[str, Any]]] | None" = None,
    engine_timing_by_worker: "dict[str, dict[str, Any]] | None" = None,
) -> dict[str, Any]:
    """Transform wdat_report output into React Flow nodes + edges.

    Four-level graph (ADR-0109 M6):
        Manager → Workers → Engine (wdat_engine) → Tool-calls (wdat_tool)

    engine_timing_by_worker comes from acs.engine_started/completed events
    in the audit chain and enriches engine nodes with actual timing data.
    """
    nodes: list[dict] = []
    edges: list[dict] = []
    tool_calls_by_worker   = tool_calls_by_worker   or {}
    engine_timing_by_worker = engine_timing_by_worker or {}

    STATUS_COLORS = {
        "success": "#00E676",
        "partial": "#FF9800",
        "failed":  "#FF1744",
    }

    # spawn_nonce → iteration number from manager decisions
    nonce_to_iter: dict[str, int] = {}
    manager_decisions = report.get("manager_decisions") or []
    for d in manager_decisions:
        if d.get("spawn_nonce"):
            nonce_to_iter[d["spawn_nonce"]] = int(d.get("iteration", 0))

    # ── Layout constants: vertical-first (iterations stack top → bottom) ──────
    # Mirror the layout used by ComputeGraphView.tsx so both graph surfaces
    # read the same way: iter column at x=0, workers fan right per row.
    ITER_X      =   0    # x-centre of all manager-decision (iteration) nodes
    W_START     = 210    # x-offset from ITER_X to the first worker column
    X_WORKER    = 170    # horizontal gap between workers in the same depth row
    DEPTH_ROW_H = 150    # extra y per sub-worker depth level within one iteration
    Y_ROW_MIN   = 210    # minimum row height (worker + engine + tools + gap)

    # Pre-group workers by iteration so row heights can be calculated up-front.
    workers = report.get("workers") or []
    workers_by_iter: dict[int, list[dict]] = {}
    for w in workers:
        it = nonce_to_iter.get(w.get("spawn_nonce") or "", 0)
        workers_by_iter.setdefault(it, []).append(w)

    # Sorted iteration numbers and per-iteration Y positions (accumulated).
    sorted_iters = sorted({int(d.get("iteration", 0)) for d in manager_decisions})
    iter_y: dict[int, float] = {}
    current_y = 0.0
    for it in sorted_iters:
        iter_y[it] = current_y
        wlist = workers_by_iter.get(it, [])
        max_depth = max((int(w.get("depth") or 0) for w in wlist), default=0)
        has_tools  = any(w.get("worker_id", "") in tool_calls_by_worker for w in wlist)
        row_h = Y_ROW_MIN + max_depth * DEPTH_ROW_H + (60 if has_tools else 0)
        current_y += row_h

    # Track which manager-decision node IDs exist so edge generation can guard
    # against dangling edges for workers with unmatched spawn_nonce (fallback it=0).
    mgr_node_ids: set[int] = set()

    # Manager decision nodes — one per iteration, stacked vertically
    for d in sorted(manager_decisions, key=lambda x: int(x.get("iteration", 0))):
        it = int(d.get("iteration", 0))
        iy = iter_y.get(it, 0.0)
        mgr_node_ids.add(it)
        nodes.append({
            "id":       f"mgr_{it}",
            "type":     "wdat_manager",
            "position": {"x": float(ITER_X), "y": iy},
            "data": {
                "label":         f"Iter {it}\n{d.get('decision_type', '?')}",
                "iteration":     it,
                "decision_type": d.get("decision_type"),
                "decision_hash": (d.get("decision_hash") or "")[:16],
                "n_subtasks":    d.get("n_subtasks", 0),
                "spawn_nonce":   (d.get("spawn_nonce") or "")[:8],
                "model_id":      d.get("model_id", ""),
            },
        })

    # Worker nodes — horizontal fan right of their iteration row, grouped by depth.
    # depth=0 workers sit at iter_y; depth-N workers sit depth*DEPTH_ROW_H lower.
    worker_positions: dict[str, tuple[float, float]] = {}

    for it, wlist in workers_by_iter.items():
        base_y = iter_y.get(it, 0.0)
        # Group workers by depth so each depth level gets its own horizontal row.
        depth_groups: dict[int, list[dict]] = {}
        for w in wlist:
            d_lv = int(w.get("depth") or 0)
            depth_groups.setdefault(d_lv, []).append(w)

        for depth, dlist in sorted(depth_groups.items()):
            for j, w in enumerate(dlist):
                x = float(ITER_X + W_START + j * X_WORKER)
                y = base_y + depth * DEPTH_ROW_H
                status = w.get("status")
                color  = STATUS_COLORS.get(status or "", "#6e7681")
                engine = (w.get("engine") or "?")[:16]
                wid    = w["worker_id"]
                tool_n = len(tool_calls_by_worker.get(wid, []))
                worker_positions[wid] = (x, y)
                nodes.append({
                    "id":       f"worker_{wid}",
                    "type":     "wdat_worker",
                    "position": {"x": x, "y": y},
                    "data": {
                        "label":            f"{engine}\n{status or '?'}",
                        "worker_id":        wid,
                        "depth":            depth,
                        "parent_worker_id": w.get("parent_worker_id"),
                        "status":           status,
                        "confidence":       w.get("confidence"),
                        "color":            color,
                        "instruction_hash": (w.get("instruction_hash") or "")[:16],
                        "output_hash":      (w.get("output_hash") or "")[:16],
                        "duration_ms":      w.get("duration_ms"),
                        "tokens_used":      w.get("tokens_used"),
                        "tool_count":       tool_n,
                        "engine_attestation": w.get("engine_attestation") or {},
                    },
                })

    # Edges: manager → top-level workers (guard: skip if mgr node doesn't exist)
    for it, wlist in workers_by_iter.items():
        if it not in mgr_node_ids:
            continue
        for w in wlist:
            if not w.get("parent_worker_id"):
                edges.append({
                    "id":       f"e_mgr{it}_{w.get('worker_id', 'unknown')}",
                    "source":   f"mgr_{it}",
                    "target":   f"worker_{w.get('worker_id', 'unknown')}",
                    "style":    {"stroke": "#555", "strokeWidth": 1},
                    "markerEnd": {"type": "arrowclosed", "color": "#555"},
                })

    # Edges: parent worker → sub-worker (delegation)
    for w in workers:
        pid = w.get("parent_worker_id")
        if pid:
            edges.append({
                "id":       f"e_sub_{pid}_{w['worker_id']}",
                "source":   f"worker_{pid}",
                "target":   f"worker_{w['worker_id']}",
                "animated": True,
                "style":    {"stroke": "#E040FB", "strokeWidth": 2, "strokeDasharray": "5,3"},
                "markerEnd": {"type": "arrowclosed", "color": "#E040FB"},
            })

    # ── Engine attestation nodes (wdat_engine) ─────────────────────────────────
    # One engine node per worker, between the worker pill and the tool-call row.
    # Data comes from engine_attestation in acs.worker_traced (post-completion)
    # or from model_id / engine field in acs.worker_spawned (while running).
    # Layout: worker_y + ENGINE_Y_OFFSET
    ENGINE_Y_OFFSET = 88  # px below worker top → engine node top

    ENGINE_COLORS: dict[str, str] = {
        "claude_code": "#60a5fa",   # blue
        "codex_cli":   "#34d399",   # green
        "opencode":    "#fb923c",   # orange
        "copilot":     "#f472b6",   # pink
    }
    DEFAULT_ENGINE_COLOR = "#6e7681"

    # engine centre positions — tool-call nodes hang from these
    engine_positions: dict[str, tuple[float, float]] = {}

    for wid, (wx, wy) in worker_positions.items():
        w_data = next((w for w in workers if w["worker_id"] == wid), None)
        if not w_data:
            continue
        att       = w_data.get("engine_attestation") or {}
        engine_id = att.get("engine_id") or "claude_code"
        model_id  = att.get("model_id") or w_data.get("engine") or "?"
        locality  = att.get("locality") or ""
        color     = ENGINE_COLORS.get(engine_id, DEFAULT_ENGINE_COLOR)

        ey = wy + ENGINE_Y_OFFSET
        # engine node is 110 px wide — position its left edge so centre = wx
        ex_left = wx - 55.0
        engine_positions[wid] = (wx, ey)  # store centre for tool layout

        # Merge audit-chain timing (acs.engine_started/completed) if available
        timing = engine_timing_by_worker.get(wid) or {}

        nodes.append({
            "id":       f"engine_{wid}",
            "type":     "wdat_engine",
            "position": {"x": ex_left, "y": ey},
            "data": {
                "label":       model_id[:22],
                "engine_id":   timing.get("engine_id") or engine_id,
                "model_id":    timing.get("model_id")  or model_id,
                "locality":    timing.get("locality")   or locality,
                "color":       color,
                "worker_id":   wid,
                "duration_ms": timing.get("duration_ms"),
                "tokens_used": timing.get("tokens_used"),
                "exit_code":   timing.get("exit_code"),
            },
        })
        edges.append({
            "id":     f"e_eng_{wid}",
            "source": f"worker_{wid}",
            "target": f"engine_{wid}",
            "style":  {"stroke": color, "strokeWidth": 1.5},
            "markerEnd": {"type": "arrowclosed", "color": color},
        })

    # ── Tool-call nodes (wdat_tool) ────────────────────────────────────────────
    # Hang below the engine node, laid out in a horizontal row.
    TOOL_COLORS = {"allow": "#00E676", "deny": "#FF1744"}
    TOOL_W   = 80   # node width  (matches WdatToolNode CSS)
    TOOL_GAP = 8    # horizontal gap between nodes
    TOOL_Y_OFFSET = 50  # px below engine node top → tool row

    for wid, calls in tool_calls_by_worker.items():
        if not calls:
            continue
        # Prefer hanging off engine node; fall back to worker for missing workers
        if wid in engine_positions:
            cx, cy = engine_positions[wid]
            ty = cy + TOOL_Y_OFFSET
            parent = f"engine_{wid}"
        elif wid in worker_positions:
            cx, cy = worker_positions[wid]
            ty = cy + ENGINE_Y_OFFSET + TOOL_Y_OFFSET
            parent = f"worker_{wid}"
        else:
            continue

        n = len(calls)
        row_width = n * TOOL_W + (n - 1) * TOOL_GAP
        start_x = cx - row_width / 2.0

        # Single anchor edge parent → first tool (groups the fan visually)
        edges.append({
            "id":     f"e_tools_{wid}",
            "source": parent,
            "target": f"tool_{wid}_0",
            "style":  {"stroke": "#334155", "strokeWidth": 1, "strokeDasharray": "3,3"},
        })

        for i, tc in enumerate(calls):
            tool_id  = f"tool_{wid}_{i}"
            decision = tc.get("decision", "allow")
            color    = TOOL_COLORS.get(decision, "#6e7681")
            tx       = start_x + i * (TOOL_W + TOOL_GAP)

            nodes.append({
                "id":       tool_id,
                "type":     "wdat_tool",
                "position": {"x": tx, "y": ty},
                "data": {
                    "label":     tc.get("tool", "?"),
                    "decision":  decision,
                    "color":     color,
                    "seq":       tc.get("seq", i + 1),
                    "worker_id": wid,
                },
            })
            if i > 0:
                edges.append({
                    "id":     f"e_tool_{wid}_{i}",
                    "source": parent,
                    "target": tool_id,
                    "style":  {"stroke": "#334155", "strokeWidth": 1, "strokeDasharray": "3,3"},
                })

    return {
        "mode":  "wdat",
        "nodes": nodes,
        "edges": edges,
        "meta": {
            "run_id":                  report.get("run_id", ""),
            "chain_integrity":         report.get("chain_integrity", "empty"),
            "total_workers":           report.get("total_workers", 0),
            "total_manager_decisions": report.get("total_manager_decisions", 0),
            "eu_ai_act":               report.get("eu_ai_act") or {},
        },
    }

@router.get("/chat/sessions/{sid}/wdat")
def list_session_wdat_runs(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """List ACS runs with WDAT audit data for a chat session."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    # Scan BOTH the persisted workdir AND the canonically-resolved one. The
    # persisted workdir is an absolute path captured at session creation; if
    # CORVIN_HOME later changes (repo moved / service.env pin missing) it goes
    # stale while ACS writes under the live home — re-deriving via
    # chat_runtime._workdir keeps the Worker-Engine graph visible (the worker
    # graph must ALWAYS render). Dedupe by run_id.
    runs: list[dict[str, Any]] = []
    _seen_run_ids: set[str] = set()
    for _wd in (sess.workdir, chat_runtime._workdir(rec.tenant_id, sid)):
        for _r in _list_session_acs_runs(_wd):
            if _r["run_id"] not in _seen_run_ids:
                _seen_run_ids.add(_r["run_id"])
                runs.append(_r)
    return {
        "sid":   sid,
        "count": len(runs),
        "runs":  runs,
    }

@router.get("/chat/sessions/{sid}/wdat/{run_id}/graph")
def get_session_wdat_graph(
    sid: str,
    run_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """Return a React Flow graph for a WDAT audit run."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    # Validate run_id format to prevent path traversal (same pattern as get_worker_trace)
    if not _ACS_RUN_ID_RE.match(run_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid run_id format")

    # Verify run belongs to this session. Check the persisted workdir AND the
    # canonically-resolved one — a stale persisted absolute path (post CORVIN_HOME
    # change) must not 404 a run that exists under the live home (the worker graph
    # must always render; wdat_report below glob-scans the live home anyway).
    run_dir = sess.workdir / "acs" / "runs" / run_id
    if not run_dir.exists():
        _alt = chat_runtime._workdir(rec.tenant_id, sid) / "acs" / "runs" / run_id
        if not _alt.exists():
            raise HTTPException(http_status.HTTP_404_NOT_FOUND, "run not found in this session")

    try:
        import wdat_report as _wr  # type: ignore[import-untyped]
        from forge import paths as _fp_wr  # type: ignore[import-untyped]
        report = _wr.generate_report(run_id, tenant_id=rec.tenant_id, corvin_home=_fp_wr.corvin_home())
    except Exception as exc:
        import logging as _logging
        _logging.getLogger(__name__).exception("WDAT report generation failed for run_id=%s", run_id)
        raise HTTPException(http_status.HTTP_500_INTERNAL_SERVER_ERROR, "WDAT report generation failed") from exc

    # Single audit-chain pass: collect forge.tool_executed + acs.engine_* events
    # for this run, so the graph can show engine nodes and tool-call nodes.
    from forge import paths as _fp  # type: ignore[import-untyped]

    _GRAPH_EVENT_TYPES = {"forge.tool_executed", "acs.engine_started", "acs.engine_completed"}

    tool_calls_by_worker: dict[str, list[dict[str, Any]]] = {}
    # engine_timing[worker_id] = {started_at, completed_at, duration_ms, tokens_used, engine_id, model_id}
    engine_timing_by_worker: dict[str, dict[str, Any]] = {}

    _chain_lines = _iter_chain_lines(rec.tenant_id, ("forge.tool_executed", "acs.engine_"))
    if _chain_lines:
        try:
            raw_tool_calls: list[dict[str, Any]] = []
            for line in _chain_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                et = obj.get("event_type")
                if et not in _GRAPH_EVENT_TYPES:
                    continue
                details = obj.get("details") or {}
                if details.get("run_id") != run_id:
                    continue

                wid = details.get("worker_id", "")
                if et == "forge.tool_executed":
                    raw_tool_calls.append({
                        "ts":        obj.get("ts", 0.0),
                        "tool":      details.get("tool_name", ""),
                        "decision":  details.get("decision", "allow"),
                        "worker_id": wid,
                    })
                elif et == "acs.engine_started":
                    entry = engine_timing_by_worker.setdefault(wid, {})
                    entry["started_at"] = obj.get("ts", 0.0)
                    entry.setdefault("engine_id", details.get("engine_id", ""))
                    entry.setdefault("model_id",  details.get("model_id", ""))
                    entry.setdefault("locality",   details.get("locality", ""))
                elif et == "acs.engine_completed":
                    entry = engine_timing_by_worker.setdefault(wid, {})
                    entry["completed_at"] = obj.get("ts", 0.0)
                    entry["duration_ms"]  = details.get("duration_ms")
                    entry["tokens_used"]  = details.get("tokens_used")
                    entry["exit_code"]    = details.get("exit_code")
                    # prefer completed-event values (API-confirmed) over started-event
                    if details.get("engine_id"):
                        entry["engine_id"] = details["engine_id"]
                    if details.get("model_id"):
                        entry["model_id"] = details["model_id"]
                    if details.get("locality"):
                        entry["locality"] = details["locality"]

            # Group first, then number per-worker so seq reflects the
            # order of calls WITHIN each worker (not across all workers).
            raw_tool_calls.sort(key=lambda e: e["ts"])
            for tc in raw_tool_calls:
                tool_calls_by_worker.setdefault(tc["worker_id"], []).append(tc)
            for per_worker in tool_calls_by_worker.values():
                for i, tc in enumerate(per_worker, 1):
                    tc["seq"] = i
        except OSError:
            pass

    return _build_wdat_graph(
        report,
        tool_calls_by_worker=tool_calls_by_worker,
        engine_timing_by_worker=engine_timing_by_worker,
    )

@router.get("/chat/sessions/{sid}/wdat/{run_id}/workers/{worker_id}/trace")
def get_worker_trace(
    sid: str,
    run_id: str,
    worker_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """ADR-0109 M6 — return the ordered tool-call trace for a single ACS worker.

    Reads forge.tool_executed events from the WDAT audit chain filtered by
    run_id and worker_id. Metadata only — no tool input params or output.
    """
    if not _ACS_RUN_ID_RE.match(run_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid run_id format")
    if not _WORKER_ID_RE.match(worker_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid worker_id format")

    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    run_dir = sess.workdir / "acs" / "runs" / run_id
    if not run_dir.exists():
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "run not found in this session")

    # Read the WDAT audit chain for forge.tool_executed events.
    # Use forge.paths.corvin_home() — same resolver as the rest of the console —
    # to avoid the empty-string Path("").expanduser() == Path(".") pitfall.
    from forge import paths as _fp  # type: ignore[import-untyped]

    tool_calls: list[dict[str, Any]] = []
    _chain_lines = _iter_chain_lines(rec.tenant_id, ("forge.tool_executed",))
    if _chain_lines:
        try:
            for line in _chain_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("event_type") != "forge.tool_executed":
                    continue
                details = obj.get("details") or {}
                if details.get("run_id") != run_id:
                    continue
                if details.get("worker_id") != worker_id:
                    continue
                tool_calls.append({
                    "ts":        obj.get("ts", 0.0),
                    "tool":      details.get("tool_name", ""),
                    "decision":  details.get("decision", "allow"),
                })
        except OSError:
            pass

    # Sort by timestamp (turn_seq not yet emitted; ts is sufficient)
    tool_calls.sort(key=lambda e: e["ts"])
    for i, tc in enumerate(tool_calls, 1):
        tc["seq"] = i

    denied  = sum(1 for t in tool_calls if t["decision"] == "deny")
    return {
        "worker_id":  worker_id,
        "run_id":     run_id,
        "tool_calls": tool_calls,
        "summary": {
            "total_calls":  len(tool_calls),
            "denied_calls": denied,
            "error_calls":  0,
        },
    }

# ── OS-Turn Audit (EU AI Act Art. 12/13 — every user interaction) ─────────────

_OS_TURN_EVENTS = {"os_turn.started", "os_turn.tool_called", "os_turn.completed"}

@router.get("/chat/sessions/{sid}/os-turns")
def list_session_os_turns(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    limit: int = Query(default=20, ge=1, le=500),
) -> dict[str, Any]:
    """List recent OS-turn audit entries for a console chat session.

    An OS-turn is one round of user-message → OS-engine-spawn → reply.
    Each turn emits os_turn.started, zero or more os_turn.tool_called, and
    os_turn.completed. This endpoint reconstructs turns from the L16 audit
    chain filtered by the session's chat_key.

    Metadata only — no prompt text, no tool inputs/outputs (GDPR Art. 5).
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    chat_key = sess.chat_key  # e.g. "web:<sid>"
    from forge import paths as _fp  # type: ignore[import-untyped]

    # os_turn.* events are written by the bridge adapter, whose audit chain
    # is unified (scope-independent) at corvin_home()/global/forge — mirror
    # of bridges/shared/audit.py::_forge_workspace_root(). On a fully
    # migrated install corvin_home()/global is the ADR-0007 compat symlink
    # to tenants/_default/global, so this converges with the tenant path.
    # Exposure stays per-session via the chat_key filter below.

    # Single pass: collect os_turn.* events for this chat_key, group by turn_id.
    turns_by_id: dict[str, dict[str, Any]] = {}
    turns_order: list[str] = []

    try:
        with contextlib.nullcontext(_iter_chain_lines(rec.tenant_id, ('"os_turn.',))) as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                # Cheap substring pre-filter: the chain holds every event
                # family; skip the json.loads for the vast majority of
                # non-os_turn lines (file is read fully per request).
                if '"os_turn.' not in raw:
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                et = ev.get("event_type", "")
                if et not in _OS_TURN_EVENTS:
                    continue
                d = ev.get("details") or {}
                if d.get("chat_key") != chat_key:
                    continue
                turn_id = d.get("turn_id", "")
                if not turn_id:
                    continue
                if turn_id not in turns_by_id:
                    turns_by_id[turn_id] = {
                        "turn_id":    turn_id,
                        "persona":    d.get("persona", ""),
                        # Chain records carry epoch-float "ts"; the SPA
                        # expects ISO-8601 (it slices HH:MM:SS out of it).
                        # Use gmtime + Z suffix to match the execution-log
                        # endpoint format (avoids display-time skew when
                        # the server is not in UTC).
                        "started_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ",
                            time.gmtime(float(ev.get("ts", 0.0) or 0.0)),
                        ),
                        "tools":      [],
                        "completed":  False,
                        "duration_ms": 0,
                        "tools_called": 0,
                        "exit_code":   0,
                        "timed_out":   False,
                        # Requested model from os_turn.started; the
                        # completed event overwrites with the confirmed one.
                        "model":       d.get("model", ""),
                    }
                    turns_order.append(turn_id)
                t = turns_by_id[turn_id]
                if et == "os_turn.tool_called":
                    # M3: include seq for execution-log ordering; old events
                    # without seq get sequential position (len+1 as fallback).
                    seq = d.get("seq") or (len(t["tools"]) + 1)
                    t["tools"].append({"name": d.get("tool_name", ""), "seq": seq})
                elif et == "os_turn.completed":
                    t["completed"] = True
                    t["duration_ms"] = d.get("duration_ms", 0)
                    t["tools_called"] = d.get("tools_called", 0)
                    t["exit_code"] = d.get("exit_code", 0)
                    t["timed_out"] = d.get("timed_out", False)
                    if d.get("model"):  # confirmed model wins, but never
                        t["model"] = d["model"]  # erase the requested one
    except OSError:
        pass

    # Return most-recent first, capped at limit
    turns = [turns_by_id[tid] for tid in reversed(turns_order)][:limit]
    return {"sid": sid, "chat_key": chat_key, "count": len(turns), "turns": turns}

# ── Execution Log — flat chronological view of all OS + ACS events ────────────
# Returns a unified timeline of os_turn.* + acs.* events for a session so the
# console can render the "all calls" deep-dive tab. Metadata-only per GDPR Art. 5.

_EXEC_LOG_EVENTS = {
    # OS-turn lifecycle
    "os_turn.started", "os_turn.tool_called", "os_turn.completed",
    # ADR-0213 — ACS delegation result -> CLI transcript sync
    "os_turn.context_sync",
    # ACS run + manager lifecycle
    "acs.run_start", "acs.run_error",
    "acs.manager_call", "acs.manager_decided", "acs.manager_error",
    "acs.manager_l34_blocked", "acs.manager_l35_blocked",
    "acs.manager_gates_unavailable",
    # ACS worker lifecycle
    "acs.worker_spawned", "acs.worker_traced", "acs.worker_error",
    "acs.worker_gates_unavailable", "acs.worker_l34_blocked",
    # Engine lifecycle
    "acs.engine_started", "acs.engine_completed", "acs.engine_error",
    # Sub-delegation
    "acs.delegation",
    # Gate chain + convergence diagnostics
    "acs.gate_chain_evaluated", "acs.gate_abort", "acs.max_rejections_reached",
    "acs.m4_adaptive_workers", "acs.loss_plateau", "acs.loss_regression",
    # Budget
    "acs.budget_exhausted",
    # Workflow terminal events
    "acs.workflow_complete", "acs.workflow_failed",
}
_EXEC_LOG_ALLOWED_DETAILS: set[str] = {
    # OS-turn fields
    "model", "model_id", "engine_id", "duration_ms", "tokens_used",
    "tool_name", "seq", "tools_called", "exit_code", "timed_out",
    # Worker / engine fields
    "worker_id", "run_id", "turn_id", "iteration", "decision_type",
    "status", "workers_spawned", "passed", "aggregate_score",
    "gate_count", "loss_total", "loss_delta", "confidence",
    "n_subtasks", "artifact_count", "locality", "engine",
    # Traceability / integrity hashes (non-PII)
    "spawn_nonce", "instruction_hash", "decision_hash", "output_hash",
    # Worker spawn context
    "depth", "parent_worker_id", "subtask_count", "can_delegate",
    # Adaptive / convergence fields
    "adaptive_n", "base_n", "loss_gap",
    # Budget / error / gate fields
    "count", "reason", "max_loops", "max_depth",
}

@router.get("/chat/sessions/{sid}/execution-log")
def get_session_execution_log(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    """Return a flat chronological list of all OS-turn + ACS events for this session.

    Gives the console its 'all calls' deep-dive view — every engine invocation,
    tool call, worker spawn, and manager decision in temporal order.
    Metadata-only: no prompt text, no tool inputs/outputs (GDPR Art. 5).
    """
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    chat_key = sess.chat_key
    from forge import paths as _fp  # type: ignore[import-untyped]

    # ONE canonical chain (+ pre-ADR-0654 history): see _session_chain_paths.
    audit_paths = _session_chain_paths(rec.tenant_id)

    def _parse_chain(path: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if not path.is_file():
            return result
        try:
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    if '"os_turn.' not in raw and '"acs.' not in raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    et = ev.get("event_type", "")
                    if et not in _EXEC_LOG_EVENTS:
                        continue
                    d = ev.get("details") or {}
                    # os_turn: chat_key lives inside details (bridge audit format)
                    # acs.*:   top-level chat_key is populated by acs_runtime
                    ev_chat_key = d.get("chat_key") or ev.get("chat_key") or ""
                    if ev_chat_key and ev_chat_key != chat_key:
                        continue
                    # ACS events without chat_key: scope by session workdir presence
                    if not ev_chat_key and et.startswith("acs."):
                        run_id = d.get("run_id", "")
                        if run_id and not (sess.workdir / "acs" / "runs" / run_id).is_dir():
                            continue
                    result.append(ev)
        except OSError:
            pass
        return result

    entries: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for ev in (e for p in audit_paths for e in _parse_chain(p)):
        d = ev.get("details") or {}
        # Dedup by all discriminating fields — seq distinguishes multiple
        # tool_called events within the same turn; worker_id + iteration
        # distinguish per-worker events within the same ACS run.
        dedup_key = (
            f'{ev.get("event_type")}:'
            f'{d.get("turn_id") or ""}:'
            f'{d.get("run_id") or ""}:'
            f'{d.get("worker_id") or ""}:'
            f'{d.get("iteration") or 0}:'
            f'{d.get("seq") or 0}'
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        et = ev.get("event_type", "")
        d = ev.get("details") or {}
        ts = float(ev.get("ts", 0.0) or 0.0)
        # Build a metadata-only detail dict
        safe_d: dict[str, Any] = {
            k: v for k, v in d.items() if k in _EXEC_LOG_ALLOWED_DETAILS
        }
        entries.append({
            "ts":         ts,
            "ts_iso":     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "event_type": et,
            "role":       "os" if et.startswith("os_turn.") else "acs",
            "details":    safe_d,
        })

    entries.sort(key=lambda e: e["ts"])
    entries = entries[-limit:]
    return {"sid": sid, "chat_key": chat_key, "count": len(entries), "entries": entries}


# ── ADR-0171 M3 — universal engine spans (engine-agnostic) ───────────────────
_ENGINE_SPAN_EVENTS = {"engine.span.start", "engine.span.end"}
_ENGINE_SPAN_ALLOWED_DETAILS: set[str] = {
    "span_id", "parent_span_id", "role", "engine_id", "model_id",
    "run_id", "turn_id", "started_at", "status", "duration_ms",
    "tokens_used", "tool_call_count",
    "trace_available",  # ADR-0172 M1: drill-down signal
}


@router.get("/chat/sessions/{sid}/engine-spans")
def list_session_engine_spans(
    sid: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    role: str = Query(default="", description="filter: os|manager|worker (empty=all)"),
    limit: int = Query(default=500, ge=1, le=4000),
) -> dict[str, Any]:
    """ADR-0171 — the UNIVERSAL engine-span view: every engine invocation (OS or
    worker, any engine_id, ACS-delegated or direct) as one paired span. Built from
    engine.span.start/end across BOTH audit chains, so the console renders every
    engine engine-agnostically — independent of the ACS/compute path. Metadata
    only (GDPR Art. 5)."""
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")
    chat_key = sess.chat_key
    from forge import paths as _fp  # type: ignore[import-untyped]
    audit_paths = _session_chain_paths(rec.tenant_id)
    # Run dirs that belong to this session (persisted + canonical home — same
    # stale-workdir fallback as /wdat so a home change can't hide spans).
    _run_roots = []
    for _wd in (sess.workdir, chat_runtime._workdir(rec.tenant_id, sid)):
        rd = _wd / "acs" / "runs"
        if rd.is_dir() and rd not in _run_roots:
            _run_roots.append(rd)

    def _in_session(ev: dict[str, Any]) -> bool:
        d = ev.get("details") or {}
        ck = d.get("chat_key") or ev.get("chat_key") or ""
        if ck:
            return ck == chat_key
        # Worker spans carry no chat_key → scope by the run dir living under the session.
        run_id = d.get("run_id", "")
        if run_id:
            return any((root / run_id).is_dir() for root in _run_roots)
        return False

    spans: dict[str, dict[str, Any]] = {}
    for path in audit_paths:
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    if '"engine.span.' not in raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("event_type") not in _ENGINE_SPAN_EVENTS:
                        continue
                    if not _in_session(ev):
                        continue
                    d = {k: v for k, v in (ev.get("details") or {}).items()
                         if k in _ENGINE_SPAN_ALLOWED_DETAILS}
                    span_id = d.get("span_id")
                    if not span_id:
                        continue
                    cur = spans.setdefault(span_id, {"span_id": span_id, "completed": False})
                    cur.update({k: v for k, v in d.items() if k != "span_id"})
                    try:
                        _ts = float(ev.get("ts", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        _ts = 0.0  # corrupted/hand-edited line — never 500 the view
                    if ev.get("event_type") == "engine.span.end":
                        cur["completed"] = True
                        cur["ts_end"] = _ts
                    else:
                        cur.setdefault("ts_start", _ts)
        except OSError:
            continue

    out = list(spans.values())
    if role:
        out = [s for s in out if s.get("role") == role]
    # Fall back to ts_end so an end-only span (start rotated out) still orders
    # chronologically instead of sorting to 0 and being truncated by out[-limit:].
    out.sort(key=lambda s: s.get("ts_start") or s.get("started_at")
             or s.get("ts_end") or 0.0)
    out = out[-limit:]
    # Roll up the engines seen so the UI can label "every engine audited".
    engines = sorted({s.get("engine_id") for s in out if s.get("engine_id")})
    roles = sorted({s.get("role") for s in out if s.get("role")})
    return {"sid": sid, "chat_key": chat_key, "count": len(out),
            "engines": engines, "roles": roles, "spans": out}


# ── ADR-0172 M2 — Worker-Trace endpoints ─────────────────────────────────────

@router.get("/chat/sessions/{sid}/worker-trace/{run_id}/{worker_id}")
def get_worker_deep_trace(
    sid: str,
    run_id: str,
    worker_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """ADR-0172 M2 — tool-call trace for a single worker invocation.

    Reads the pre-extracted workers/<worker_id>.trace.jsonl written by the ACS
    runtime after the worker subprocess completed. Metadata only (GDPR Art. 5):
    tool names, sequence, decision (allow/deny) — never tool input or output.

    Returns 404 when no trace file exists (older run, cancelled worker, or
    engine that does not produce tool-call data).
    """
    if not _ACS_RUN_ID_RE.match(run_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid run_id format")
    if not _WORKER_ID_RE.match(worker_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid worker_id format")

    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    run_dir = sess.workdir / "acs" / "runs" / run_id
    if not run_dir.exists():
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "run not found in this session")

    try:
        from worker_trace import read_trace, summarize_trace  # type: ignore[import-untyped]
    except ImportError:
        raise HTTPException(http_status.HTTP_501_NOT_IMPLEMENTED,
                            "worker_trace module not available")

    trace_file = run_dir / "workers" / f"{worker_id}.trace.jsonl"
    events = read_trace(trace_file)
    if not events:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "no trace for this worker")

    # Split by event type: tool.called vs. agent.spawned
    tool_calls = [e for e in events if e.get("event") == "tool.called"]
    agent_calls = [e for e in events if e.get("event") == "agent.spawned"]

    # Safe field projection — never expose anything outside the allowed set.
    _TRACE_FIELDS = {"ts", "seq", "tool_name", "decision", "duration_ms",
                     "exit_code", "child_span_id", "depth"}
    return {
        "worker_id":  worker_id,
        "run_id":     run_id,
        "span_id":    events[0].get("span_id", "") if events else "",
        "tool_calls": [{k: v for k, v in e.items() if k in _TRACE_FIELDS}
                       for e in tool_calls],
        "agent_calls": [{k: v for k, v in e.items() if k in _TRACE_FIELDS}
                        for e in agent_calls],
        "summary":    summarize_trace(events),
    }


@router.get("/chat/sessions/{sid}/run-trace/{run_id}")
def get_run_trace(
    sid: str,
    run_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    """ADR-0172 M2 — aggregated tool-call trace for all workers in an ACS run.

    Reads all workers/*.trace.jsonl files under the run directory and returns
    a per-worker summary + a span-tree index keyed on span_id. Metadata only.
    """
    if not _ACS_RUN_ID_RE.match(run_id):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "invalid run_id format")

    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    run_dir = sess.workdir / "acs" / "runs" / run_id
    if not run_dir.exists():
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "run not found in this session")

    try:
        from worker_trace import read_trace, summarize_trace  # type: ignore[import-untyped]
    except ImportError:
        raise HTTPException(http_status.HTTP_501_NOT_IMPLEMENTED,
                            "worker_trace module not available")

    workers_dir = run_dir / "workers"
    workers: list[dict[str, Any]] = []
    if workers_dir.is_dir():
        for trace_file in sorted(workers_dir.glob("*.trace.jsonl")):
            wid = trace_file.stem.replace(".trace", "")
            events = read_trace(trace_file)
            if not events:
                continue
            span_id = events[0].get("span_id", "") if events else ""
            workers.append({
                "worker_id": wid,
                "span_id":   span_id,
                "summary":   summarize_trace(events),
            })

    return {
        "run_id":       run_id,
        "worker_count": len(workers),
        "workers":      workers,
        "total_tool_calls": sum(w["summary"]["total_tool_calls"] for w in workers),
    }


@router.get("/chat/sessions/{sid}/debug")
def get_session_debug_log(
    sid: str,
    n: int = 200,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)] = ...,
) -> dict[str, Any]:
    """Return the last *n* structured debug events from <workdir>/chat_debug.jsonl.

    Events cover: turn.start, delegation.decision, acs.run.start/done,
    turn.done, plus any error/retry events emitted by the streaming engine.
    Useful for autonomous debugging — read to understand exactly what happened
    in a session without needing to reproduce the issue.

    Query params:
      n — max events to return (default 200, max 2000)
    """
    n = min(max(1, n), 2000)
    sess = chat_runtime.get_session(rec.tenant_id, sid)
    if sess is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "session not found")

    def _read_jsonl(path: Path) -> list[dict]:
        events: list[dict] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        events.append({"_raw": line, "_parse_error": True})
        except FileNotFoundError:
            pass
        return events

    # Collect from current + up to 2 rotated files (oldest first)
    base = sess.workdir / "chat_debug.jsonl"
    all_events: list[dict] = []
    for suffix in [".jsonl.2", ".jsonl.1", ""]:
        p = base.with_suffix(suffix) if suffix else base
        all_events.extend(_read_jsonl(p))

    # Return last n
    tail = all_events[-n:] if len(all_events) > n else all_events
    return {
        "ok": True,
        "sid": sid,
        "total_events": len(all_events),
        "returned": len(tail),
        "events": tail,
    }
