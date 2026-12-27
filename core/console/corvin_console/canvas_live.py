"""Live fan-out for canvas ops (ADR-2371 / CONCEPT-0154).

Mirrors ``chat_runtime.subscribe_voice_live``/``publish_voice_event`` exactly:
a tiny per-canvas in-process pub/sub so every open viewer of a canvas sees a
committed op the moment it lands, regardless of which actor (user via REST,
agent via the ops-inbox drain, see ``canvas_agent_inbox.py``) committed it.
Best-effort: no open WS for a canvas is the common case and must stay
silent — the REST response to the op's own submitter already carries the
result either way, and a late-joining viewer gets the full current
``scene.json`` on connect, not a replay of missed ops. Deliberately NOT a
cross-process/tenant fan-out (unlike ``ccc_pubsub``) — this is scoped to one
running console process.

Also the registry of "which canvases currently have an open viewer" that
``canvas_agent_inbox``'s drain polls — only canvases someone is actually
watching are worth draining; see ``active_canvas_refs()``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class CanvasRef:
    tenant_id: str
    owner_scope: str
    owner_ref: str
    canvas_id: str


@dataclass
class _Entry:
    ref: CanvasRef
    queues: list[asyncio.Queue]
    loops: dict[int, asyncio.AbstractEventLoop | None]


_canvas_live_subs: dict[str, _Entry] = {}


def _key(tenant_id: str, canvas_id: str) -> str:
    return f"{tenant_id}:{canvas_id}"


def subscribe_canvas_live(
    tenant_id: str, owner_scope: str, owner_ref: str, canvas_id: str,
) -> tuple[asyncio.Queue, Callable[[], None]]:
    """Subscribe to live ops for one canvas.

    Returns the queue to await events from and an idempotent unsubscribe
    callback the caller MUST invoke when the connection ends.
    """
    key = _key(tenant_id, canvas_id)
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    entry = _canvas_live_subs.setdefault(
        key, _Entry(ref=CanvasRef(tenant_id, owner_scope, owner_ref, canvas_id), queues=[], loops={}),
    )
    entry.queues.append(q)
    try:
        entry.loops[id(q)] = asyncio.get_running_loop()
    except RuntimeError:
        entry.loops[id(q)] = None       # a synchronous caller (tests) reads the queue itself

    def _unsubscribe() -> None:
        e = _canvas_live_subs.get(key)
        if not e:
            return
        try:
            e.queues.remove(q)
        except ValueError:
            pass
        e.loops.pop(id(q), None)
        if not e.queues:
            _canvas_live_subs.pop(key, None)

    return q, _unsubscribe


def publish_canvas_op(tenant_id: str, canvas_id: str, event: dict[str, Any]) -> None:
    """Push a committed-op event to every open subscriber of this canvas."""
    entry = _canvas_live_subs.get(_key(tenant_id, canvas_id))
    if not entry:
        return
    for q in list(entry.queues):
        loop = entry.loops.get(id(q))
        if loop is None:
            _offer(q, event)
            continue
        try:
            # Ops are committed on worker threads; an asyncio queue may only be touched on its own loop.
            loop.call_soon_threadsafe(_offer, q, event)
        except RuntimeError:
            pass                        # that loop is closed: the viewer is gone


def _offer(q: asyncio.Queue, event: dict[str, Any]) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        # A viewer that far behind notices the gap in the version numbers and reads the canvas again.
        pass


def active_canvas_refs() -> list[CanvasRef]:
    """Every canvas with at least one open WS viewer right now.

    Read by ``canvas_agent_inbox``'s drain loop — a canvas nobody is
    watching is not worth polling for agent-submitted ops.
    """
    return [e.ref for e in list(_canvas_live_subs.values())]
