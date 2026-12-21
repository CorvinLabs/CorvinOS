"""IDE control bridge: the assistant steers the IDE the chat is open in (VS Code), through the chat's own socket.

The IDE (the VS Code extension) says ``{type: "ide_hello", host, actions}`` on the chat socket: which actions its person allows. The assistant
reaches them through the ``corvin-ide`` MCP tool, a separate OS subprocess of the turn that calls ``POST /v1/console/ide/act`` over loopback
with a per-turn token (the pattern of ``browser/internal_auth.py``). ``request()`` sends ``{type: "ide", id, action, args}`` down the socket and
waits for the IDE's ``{type: "ide_result", id, ok, result | error}``. The IDE decides everything that matters (setting off | view | ask, the
question to the person, trusted workspace, paths below the open folders); this module only routes, bounds and audits.

Held in process memory only: a console restart drops sockets, pending requests and tokens - the claude subprocess that held a token is gone too.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import secrets
import threading
import time
import uuid
from typing import Any

#: A token lives as long as one long agentic turn (as the browser token does).
_TOKEN_TTL_S = 1800.0
#: The person may have to answer a question in the IDE: long enough for that, short enough that a vanished IDE frees the turn.
REQUEST_TIMEOUT_S = 150.0
MAX_ACTION_CHARS = 60
MAX_ARGS_BYTES = 256 * 1024
MAX_RESULT_BYTES = 1024 * 1024

_LOCK = threading.Lock()
_TOKENS: dict[str, tuple[str, str, str, float]] = {}      # token -> (tenant, chat sid, sid_fingerprint, expires)
_CLIENTS: dict[tuple[str, str], list["_Client"]] = {}     # (tenant, chat sid) -> the IDE windows on that chat, the one in use last
_WROTE: dict[tuple[str, str], str] = {}                   # (tenant, chat sid) -> the IDE window the person last wrote from
_PENDING: dict[str, tuple["asyncio.Future[dict[str, Any]]", tuple[str, str], "_Client"]] = {}
_ORIGIN: dict[str, Any] = {}                              # token -> the IDE SOCKET its turn was written from (None: a browser tab)
#: The IDE socket the person wrote THIS turn from (ADR-2369; review 2026-12-21 findings 3/4). Set by ``touch`` in the socket handler, right
#: before the turn's task is created - ``asyncio.create_task`` copies it into that turn alone - and read by ``mint`` inside the turn. A
#: per-chat global would hand a later message's window to an earlier turn still waiting for the session lock, and a window id string
#: could be claimed by any socket; the socket object itself can be neither.
TURN_ORIGIN: contextvars.ContextVar[Any] = contextvars.ContextVar("corvin_ide_turn_origin", default=None)
#: How the IDE says it handled an action (ADR-2369): asked the person, ran it without a question (armed autonomy), or refused it
#: under an absolute bound. Closed vocabularies: anything else from the socket is dropped, never recorded.
MODES = frozenset({"asked", "autonomous", "refused", "direct"})
BOUNDS = frozenset({"chat_send", "rating", "consent", "frame", "sensitive", "danger", "executing_file", "forbidden_command",
                    "community", "origin", "not_armed", "level", "rate_limit", "untrusted"})


class _Client:
    def __init__(self, ws: Any, actions: frozenset[str], host: str, window: str = "") -> None:
        self.ws = ws
        self.actions = actions
        self.host = host
        self.window = window or f"socket-{id(ws)}"
        self.lock = asyncio.Lock()


def mint(tenant_id: str, sid: str, sid_fingerprint: str, *, ttl_s: float = _TOKEN_TTL_S) -> str:
    """A fresh token for one chat turn, bound to the chat (the IDE of THAT chat is the only one it can reach)."""
    now = time.monotonic()
    token = secrets.token_urlsafe(32)
    with _LOCK:
        for t in [t for t, (_, _, _, exp) in _TOKENS.items() if exp <= now]:
            _TOKENS.pop(t, None)
            _ORIGIN.pop(t, None)
        _TOKENS[token] = (tenant_id, sid, sid_fingerprint, now + ttl_s)
        # The IDE socket the person wrote THIS turn from (TURN_ORIGIN, carried by the turn's own task): None for a browser tab.
        # The IDE runs an action without a question (ADR-2369) only for a turn started from that same socket.
        _ORIGIN[token] = TURN_ORIGIN.get()
    return token


def origin_of(token: str) -> Any:
    """The IDE socket the turn of ``token`` was written from, or ``None`` (a browser tab, an unknown token)."""
    with _LOCK:
        return _ORIGIN.get(token or "")


def verify(token: str) -> tuple[str, str, str] | None:
    """``(tenant_id, sid, sid_fingerprint)`` of a live token, else ``None`` (fail closed)."""
    if not token:
        return None
    now = time.monotonic()
    with _LOCK:
        entry = _TOKENS.get(token)
        if entry is None or entry[3] <= now:
            _TOKENS.pop(token, None)
            return None
    return entry[0], entry[1], entry[2]


def register(tenant_id: str, sid: str, ws: Any, actions: Any, host: Any = "ide", window: Any = "") -> list[str]:
    """The IDE on ``ws`` offers ``actions`` (a fresh hello replaces the earlier one - the setting may have changed). Returns the accepted names.

    Several windows may show one chat (``window`` tells them apart across reconnects): see ``_pick``. An IDE that offers nothing (control
    switched off) is not connected at all, so no turn is offered a tool that can only refuse."""
    names = sorted({a for a in (actions if isinstance(actions, list) else []) if isinstance(a, str) and 0 < len(a) <= MAX_ACTION_CHARS})[:100]
    key = (tenant_id, sid)
    with _LOCK:
        mine = next((c for c in _CLIENTS.get(key, []) if c.ws is ws), None)
        if names and mine is not None:
            mine.actions = frozenset(names)        # the same object: requests under way still belong to it
        elif names:
            _CLIENTS.setdefault(key, []).append(_Client(ws, frozenset(names), host[:30] if isinstance(host, str) else "ide",
                                                          window[:64] if isinstance(window, str) else ""))
    if not names:
        unregister(tenant_id, sid, ws)
    return names


def touch(tenant_id: str, sid: str, ws: Any) -> None:
    """The person wrote from this socket: if it is an IDE window, the turn steers that one; from a browser tab, whichever IDE is there."""
    key = (tenant_id, sid)
    with _LOCK:
        mine = next((c for c in _CLIENTS.get(key, []) if c.ws is ws), None)
        _WROTE.pop(key, None)
        if mine is not None:
            while len(_WROTE) >= 1000:
                _WROTE.pop(next(iter(_WROTE)))
            _WROTE[key] = mine.window
    TURN_ORIGIN.set(mine.ws if mine is not None else None)     # the turn about to be created carries it (see TURN_ORIGIN)


def _pick(key: tuple[str, str]) -> "_Client | None":
    """The window to steer (under ``_LOCK``): the one the person wrote from - never another project's window in its place while it
    reconnects - else the newest."""
    clients = _CLIENTS.get(key, [])
    want = _WROTE.get(key)
    if want is not None:
        clients = [c for c in clients if c.window == want]
    return clients[-1] if clients else None


def unregister(tenant_id: str, sid: str, ws: Any) -> None:
    """The socket is gone: forget it and fail what it still owed, so no turn waits for an IDE that left."""
    key = (tenant_id, sid)
    with _LOCK:
        clients = _CLIENTS.get(key, [])
        cur = next((c for c in clients if c.ws is ws), None)
        if cur is None:
            return
        clients.remove(cur)
        if not clients:
            _CLIENTS.pop(key, None)
        gone = [rid for rid, (_, _, c) in _PENDING.items() if c is cur]
    for rid in gone:
        _fail(rid, "the IDE disconnected")


def connected(tenant_id: str, sid: str) -> bool:
    with _LOCK:
        return _pick((tenant_id, sid)) is not None


def actions_of(tenant_id: str, sid: str) -> list[str]:
    with _LOCK:
        c = _pick((tenant_id, sid))
        return sorted(c.actions) if c else []


def _fail(rid: str, message: str) -> None:
    with _LOCK:
        entry = _PENDING.pop(rid, None)
    if entry is not None and not entry[0].done():
        entry[0].set_result({"ok": False, "error": message})


def resolve(tenant_id: str, sid: str, ws: Any, msg: dict[str, Any]) -> bool:
    """An ``ide_result`` from the IDE. Only the socket the request went to may answer it."""
    rid = msg.get("id")
    if not isinstance(rid, str):
        return False
    with _LOCK:
        entry = _PENDING.get(rid)
        if entry is None or entry[1] != (tenant_id, sid) or entry[2].ws is not ws:
            return False
        _PENDING.pop(rid, None)
    fut = entry[0]
    if fut.done():
        return False
    meta = {k: msg[k] for k, allowed in (("mode", MODES), ("bound", BOUNDS)) if isinstance(msg.get(k), str) and msg[k] in allowed}
    if msg.get("ok") is True:
        fut.set_result({"ok": True, "result": msg.get("result"), **meta})
    else:
        err = msg.get("error")
        fut.set_result({"ok": False, "error": err[:500] if isinstance(err, str) else "the IDE refused", **meta})
    return True


async def request(tenant_id: str, sid: str, action: str, args: Any = None, *, timeout_s: float = REQUEST_TIMEOUT_S,
                  origin_socket: Any = None) -> dict[str, Any]:
    """One action on the IDE of chat ``sid``. Always answers ``{ok, result | error}`` (plus the IDE's ``mode``/``bound`` when it gave
    them); never raises for an IDE that is absent, slow or says no. ``origin_socket`` is the IDE socket the turn was written from
    (``origin_of``): the request tells the IDE whether it is that very socket (``origin: "this_window"``) or not."""
    if not isinstance(action, str) or not 0 < len(action) <= MAX_ACTION_CHARS:
        return {"ok": False, "error": "action must be a short string"}
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {"ok": False, "error": "args must be an object"}
    with _LOCK:
        client = _pick((tenant_id, sid))
    if client is None:
        return {"ok": False, "error": "no IDE is connected to this chat (open the chat in VS Code with the CorvinOS extension)"}
    if action not in client.actions:
        return {"ok": False, "error": f"this IDE does not offer {action!r} now (its setting corvinos.ide.control decides); it offers: {', '.join(sorted(client.actions)) or 'nothing'}"}
    import json as _json
    if len(_json.dumps(args, default=str)) > MAX_ARGS_BYTES:
        return {"ok": False, "error": "args are too large"}
    rid = uuid.uuid4().hex
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    with _LOCK:
        _PENDING[rid] = (fut, (tenant_id, sid), client)
    try:
        async with client.lock:
            origin = "this_window" if origin_socket is not None and client.ws is origin_socket else "other"
            await client.ws.send_json({"type": "ide", "id": rid, "action": action, "args": args, "origin": origin})
        out = await asyncio.wait_for(fut, timeout=timeout_s)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "the IDE did not answer in time (is a question waiting in VS Code?)"}
    except Exception:  # noqa: BLE001 - a socket that cannot be written is a gone IDE
        unregister(tenant_id, sid, client.ws)
        return {"ok": False, "error": "the IDE disconnected"}
    finally:
        with _LOCK:
            _PENDING.pop(rid, None)
    if out.get("ok") and len(_json.dumps(out.get("result"), default=str)) > MAX_RESULT_BYTES:
        return {"ok": False, "error": "the IDE's answer is larger than 1 MB"}
    return out


#: ``{type: "ide_autonomy", event, level, minutes | reason}`` from an IDE on the chat socket (ADR-2369): the person armed or the mode
#: ended. Closed vocabularies; the record is attributed to the socket's chat, never trusted for anything else.
AUTONOMY_EVENTS = frozenset({"armed", "disarmed"})
AUTONOMY_LEVELS = frozenset({"fill", "press"})
DISARM_REASONS = frozenset({"stop", "expiry", "chat_switch", "restart", "breaker", "setting", "disconnect"})


def autonomy_report(tenant_id: str, sid: str, ws: Any, msg: dict[str, Any]) -> dict[str, Any] | None:
    """The validated fields of an ``ide_autonomy`` message from an IDE registered on this chat, else ``None`` (dropped)."""
    with _LOCK:
        mine = next((c for c in _CLIENTS.get((tenant_id, sid), []) if c.ws is ws), None)
    if mine is None:
        return None
    event, level = msg.get("event"), msg.get("level")
    if event not in AUTONOMY_EVENTS or level not in AUTONOMY_LEVELS:
        return None
    # the window id only as a short digest: the raw id names the window the console steers, so it never enters the chain (review finding 4)
    import hashlib  # noqa: PLC0415
    out: dict[str, Any] = {"event": event, "level": level, "window": hashlib.sha256(mine.window.encode("utf-8")).hexdigest()[:12]}
    if event == "armed":
        minutes = msg.get("minutes")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= 480:
            return None
        out["minutes"] = minutes
    else:
        reason = msg.get("reason")
        if reason not in DISARM_REASONS:
            return None
        out["reason"] = reason
    return out


def _reset_for_tests() -> None:
    with _LOCK:
        _TOKENS.clear()
        _CLIENTS.clear()
        _WROTE.clear()
        _PENDING.clear()
        _ORIGIN.clear()
