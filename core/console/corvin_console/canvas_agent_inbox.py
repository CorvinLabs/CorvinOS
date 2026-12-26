"""Drain for the agent-ops inbox (ADR-2371 / CONCEPT-0154, NOTE-0028 §13).

A Forge-sandboxed tool (``assistant.canvas_draw`` / ``assistant.canvas_import_image``,
see the matching tool definitions) has no network access, so it cannot call
this console's WS broadcast or REST API directly — it can only write a file
it holds an ``x-bind: rw`` path for. It appends one JSON line per op to the
canvas's own ``agent_ops_inbox.jsonl`` (a file ONLY that tool ever writes —
never ``ops.log.jsonl`` itself, which stays single-writer through
:func:`core.canvas.storage.append_op`).

This module is the other half: a lightweight poll loop, running only while
at least one WS viewer has a canvas open (``canvas_live.active_canvas_refs()``),
that drains each inbox through the SAME ``append_op`` the REST handler uses
— one canonical writer of the scene document, two producers into its queue
— then broadcasts the result exactly like a user-submitted op. Every line
read from this file is tagged ``added_by="agent"`` unconditionally,
regardless of what the line itself claims: the inbox's identity (which file
it is) is the trust boundary, not a self-reported field inside it.

Follows the "Console Event Loop Stays Free" rule: the loop lives on an
``asyncio`` task, blocking file I/O runs via ``asyncio.to_thread``, and it
self-terminates when nobody is watching any canvas instead of polling
forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from core.canvas import storage
from core.canvas.models import Layer
from core.canvas.paths import tenant_canvas_dir

from . import canvas_live

logger = logging.getLogger(__name__)

INBOX_FILE = "agent_ops_inbox.jsonl"
_POLL_INTERVAL_S = 0.75

_drain_task: asyncio.Task | None = None
_offsets: dict[str, int] = {}


def ensure_drain_running() -> None:
    """Start the drain loop if it isn't already running. Idempotent."""
    global _drain_task
    if _drain_task is not None and not _drain_task.done():
        return
    _drain_task = asyncio.create_task(_drain_loop())


def inbox_path_for(ref: canvas_live.CanvasRef) -> str:
    """The exact path a canvas's agent-ops inbox lives at — this is the value
    an orchestration layer must supply as ``assistant.canvas_draw``'s
    ``inbox_path`` argument (the Forge sandbox cannot compute it itself; see
    the module docstring)."""
    canvas_dir = tenant_canvas_dir(ref.tenant_id, ref.owner_scope, ref.owner_ref, ref.canvas_id)
    return str(canvas_dir / INBOX_FILE)


def _read_new_lines(path: str, key: str) -> list[dict]:
    """Blocking file read — call via ``asyncio.to_thread``. Returns parsed
    JSON lines appended since the last call for this *key*, skipping any
    line that fails to parse (a torn write mid-append) rather than raising."""
    import os

    if not os.path.exists(path):
        return []
    offset = _offsets.get(key, 0)
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read()
    # Consume complete lines only: a line still being appended stays for the next round
    # instead of being read torn and lost.
    chunk = chunk[: chunk.rfind(b"\n") + 1]
    _offsets[key] = offset + len(chunk)
    lines = []
    for raw in chunk.decode("utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            lines.append(json.loads(raw))
        except json.JSONDecodeError:
            logger.warning("canvas agent inbox: dropped unparseable line in %s", path)
    return lines


def _drain_one(ref: canvas_live.CanvasRef) -> None:
    key = canvas_live._key(ref.tenant_id, ref.canvas_id)  # noqa: SLF001 - same-package helper
    path = inbox_path_for(ref)
    for entry in _read_new_lines(path, key):
        if entry.get("op") in storage.MUTATION_OPS:
            _drain_mutation(ref, entry)
            continue
        try:
            raw = dict(entry["layer"])
            raw.setdefault("created_at", time.time())
            layer = Layer.from_dict({**raw, "added_by": "agent"})
            canvas = storage.append_op(
                ref.tenant_id, ref.owner_scope, ref.owner_ref, ref.canvas_id,
                op=entry["op"], layer=layer, added_by="agent", base_version=entry["base_version"],
                rebase=entry.get("rebase") is True,
            )
        except storage.DuplicateLayer:
            continue
        except storage.StaleVersion:
            logger.info("canvas agent inbox: dropped stale op for canvas %s", ref.canvas_id)
            continue
        except (KeyError, TypeError, ValueError):
            logger.warning("canvas agent inbox: dropped malformed op for canvas %s", ref.canvas_id)
            continue
        canvas_live.publish_canvas_op(ref.tenant_id, ref.canvas_id, {
            "type": "op", "op": entry["op"], "layer": layer.to_dict(),
            "added_by": "agent", "version": canvas.version,
        })


def _drain_mutation(ref: canvas_live.CanvasRef, entry: dict) -> None:
    """Remove / merge / update ops from the agent. Same single writer (``apply_mutation``,
    which holds the canvas flock and checks ``base_version``), tagged ``agent`` regardless of
    what the line claims. Broadcast as a ``reload`` so every viewer re-reads the document."""
    try:
        canvas = storage.apply_mutation(
            ref.tenant_id, ref.owner_scope, ref.owner_ref, ref.canvas_id,
            op=entry["op"], payload=entry.get("layer") or {}, added_by="agent",
            base_version=entry["base_version"], rebase=entry.get("rebase") is True,
        )
    except storage.DuplicateLayer:
        return
    except storage.StaleVersion:
        logger.info("canvas agent inbox: dropped stale mutation for canvas %s", ref.canvas_id)
        return
    except (KeyError, TypeError, ValueError):
        logger.warning("canvas agent inbox: dropped malformed mutation for canvas %s", ref.canvas_id)
        return
    canvas_live.publish_canvas_op(ref.tenant_id, ref.canvas_id, {
        "type": "reload", "op": entry["op"], "added_by": "agent", "version": canvas.version,
    })


async def _drain_loop() -> None:
    while True:
        refs = canvas_live.active_canvas_refs()
        if not refs:
            return  # self-terminate; ensure_drain_running() restarts it on next viewer
        for ref in refs:
            try:
                await asyncio.to_thread(_drain_one, ref)
            except Exception:  # noqa: BLE001 - one broken canvas must not stop the others, but never silently
                logger.exception("canvas agent inbox: drain failed for canvas %s", ref.canvas_id)
        await asyncio.sleep(_POLL_INTERVAL_S)
