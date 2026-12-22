"""Live fan-out for canvas ops (ADR-2371 / CONCEPT-0154).

Mirrors ``chat_runtime.subscribe_voice_live``/``publish_voice_event`` exactly:
a tiny per-canvas in-process pub/sub so every open viewer of a canvas sees a
committed op the moment it lands, regardless of which actor (user via REST,
agent via the ops-inbox drain) committed it. Best-effort: no open WS for a
canvas is the common case and must stay silent — the REST response to the
op's own submitter already carries the result either way, and a late-joining
viewer gets the full current `scene.json` on connect, not a replay of missed
ops. Deliberately NOT a cross-process/tenant fan-out (unlike ``ccc_pubsub``) —
this is scoped to one running console process.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

_canvas_live_subs: dict[str, list[asyncio.Queue]] = {}


def _key(tenant_id: str, canvas_id: str) -> str:
    return f"{tenant_id}:{canvas_id}"


def subscribe_canvas_live(tenant_id: str, canvas_id: str) -> tuple[asyncio.Queue, Callable[[], None]]:
    """Subscribe to live ops for one canvas.

    Returns the queue to await events from and an idempotent unsubscribe
    callback the caller MUST invoke when the connection ends.
    """
    key = _key(tenant_id, canvas_id)
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    _canvas_live_subs.setdefault(key, []).append(q)

    def _unsubscribe() -> None:
        subs = _canvas_live_subs.get(key)
        if not subs:
            return
        try:
            subs.remove(q)
        except ValueError:
            pass
        if not subs:
            _canvas_live_subs.pop(key, None)

    return q, _unsubscribe


def publish_canvas_op(tenant_id: str, canvas_id: str, event: dict[str, Any]) -> None:
    """Push a committed-op event to every open subscriber of this canvas."""
    subs = _canvas_live_subs.get(_key(tenant_id, canvas_id))
    if not subs:
        return
    for q in list(subs):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass
