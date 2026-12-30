"""PreResponse dispatch for the console chat (Guardian reply filter).

``chat_runtime`` passes every stream-json ``assistant`` / ``result`` event of the engine through
:func:`filter_event` BEFORE it is recorded, spoken or shown, so a blocked reply is replaced everywhere (live
stream, saved transcript, TTS) - never only on screen.

Cost for an install without a PreResponse layer: one cached directory scan every ``_TTL_S`` seconds.
A layer with ``fail_mode: closed`` that cannot run replaces the reply instead of letting it through.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[2]
_TTL_S = 5.0
_cache: dict[str, tuple[float, bool]] = {}
_lock = threading.Lock()
UNAVAILABLE = "This answer was stopped because the safety filter is not available."


def _registry_module():
    for p in (str(_REPO / "corvin_operator" / "forge"), str(_REPO / "corvin_operator" / "bridges" / "shared"),
              str(_REPO)):
        if p not in sys.path:
            sys.path.insert(0, p)
    import extension_registry as reg  # type: ignore
    return reg


def _subscribers(tenant_id: str):
    reg = _registry_module()
    r = reg.ExtensionRegistry(tenant_id=tenant_id)
    r.discover()
    return reg, r, [m for m in r.list_extensions()
                    if m.enabled and any(h.event == "PreResponse" for h in m.hooks)]


def active(tenant_id: str, now: float | None = None) -> bool:
    """True when an enabled extension subscribes to PreResponse (cached; errors count as 'not active')."""
    now = time.monotonic() if now is None else now
    with _lock:
        hit = _cache.get(tenant_id)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
    try:
        value = bool(_subscribers(tenant_id)[2])
    except Exception:  # noqa: BLE001 - cannot tell: the per-call path below decides fail-closed
        value = False
    with _lock:
        _cache[tenant_id] = (now, value)
    return value


def reset_cache() -> None:
    with _lock:
        _cache.clear()


def filter_text(tenant_id: str, text: str) -> str:
    """The reply itself, or the layer's replacement message when it is blocked."""
    if not text or not text.strip():
        return text
    try:
        reg, registry, subs = _subscribers(tenant_id)
        if not subs:
            return text
        res = registry.run_pre_response(text, reg.HookContext(tenant_id=tenant_id))
        return (res.reason or UNAVAILABLE) if res.is_deny else text
    except Exception:  # noqa: BLE001
        # active() said a layer is there but it cannot be consulted: closed layers must not fail open.
        return UNAVAILABLE


def filter_event(tenant_id: str, evt: dict[str, Any]) -> dict[str, Any]:
    """Return ``evt`` with blocked text replaced. Events that carry no model text are returned unchanged."""
    if not active(tenant_id):
        return evt
    etype = evt.get("type")
    if etype == "result" and isinstance(evt.get("result"), str):
        return {**evt, "result": filter_text(tenant_id, evt["result"])}
    if etype == "assistant":
        msg = evt.get("message") or {}
        blocks = msg.get("content")
        if isinstance(blocks, list):
            new = [({**b, "text": filter_text(tenant_id, str(b.get("text", "")))}
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text") else b)
                   for b in blocks]
            return {**evt, "message": {**msg, "content": new}}
    return evt
