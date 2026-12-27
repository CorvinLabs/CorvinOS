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
from pathlib import Path

from core.canvas import storage
from core.canvas.models import Layer
from core.canvas.paths import tenant_canvas_dir

from . import canvas_live

logger = logging.getLogger(__name__)

INBOX_FILE = "agent_ops_inbox.jsonl"
OFFSET_FILE = "agent_ops_inbox.offset"
_POLL_INTERVAL_S = 0.75

_drain_task: asyncio.Task | None = None
_progress: dict[str, _Progress] = {}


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


def _offset_path(ref: canvas_live.CanvasRef) -> Path:
    return Path(inbox_path_for(ref)).with_name(OFFSET_FILE)


class _Progress:
    """How far one canvas's inbox has been applied. The position survives a restart in ``OFFSET_FILE``;
    the set of applied ops (from the ops log, read once per process) covers the gap between applying an
    op and noting the new position, and inboxes from before the position was kept."""

    def __init__(self, ref: canvas_live.CanvasRef) -> None:
        self.offset = 0
        self.waiting = False        # an op could not be saved; logged once, not every round
        try:
            self.offset = max(0, int(_offset_path(ref).read_text(encoding="utf-8").strip() or 0))
        except (OSError, ValueError):
            pass
        self.applied: set[str] = set()
        log = Path(inbox_path_for(ref)).with_name(storage.OPS_LOG_FILE)
        if log.exists():
            with open(log, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        self.applied.add(_op_key(json.loads(line)))
                    except (ValueError, AttributeError, TypeError):
                        continue


def _op_key(record: dict) -> str:
    """What makes two deliveries the same op: its id, else (entries without one) its content."""
    if record.get("op_id"):
        return f"id:{record['op_id']}"
    layer = record.get("payload") if "payload" in record else record.get("layer")
    if str(record.get("op", "")).startswith("add_"):
        return f"add:{(layer or {}).get('layer_id')}"
    return f"{record.get('op')}:{json.dumps(layer, sort_keys=True)}"


def _drain_one(ref: canvas_live.CanvasRef) -> None:
    """Apply everything new in one inbox. Blocking - call via ``asyncio.to_thread``.

    A line that can never work costs exactly that line. Anything else (the audit chain or the disk is not
    writable just now) keeps the op and everything after it for the next round: the agent was told it is drawn.
    """
    key = canvas_live._key(ref.tenant_id, ref.canvas_id)  # noqa: SLF001 - same-package helper
    path = Path(inbox_path_for(ref))
    if not path.exists():
        _progress.pop(key, None)
        return
    progress = _progress.get(key)
    if progress is None:
        progress = _progress[key] = _Progress(ref)
    if path.stat().st_size <= progress.offset:
        return
    with open(path, "rb") as f:
        f.seek(progress.offset)
        chunk = f.read()
    # Complete lines only: one still being appended stays for the next round instead of being read torn.
    for raw in chunk[: chunk.rfind(b"\n") + 1].splitlines(keepends=True):
        if raw.strip():
            try:
                _apply_entry(ref, json.loads(raw.decode("utf-8")), progress)
            except storage.CanvasNotFound:
                return
            except storage.StaleVersion:
                logger.info("canvas agent inbox: dropped stale op for canvas %s", ref.canvas_id)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                # The type only: the message may quote the drawing.
                logger.warning("canvas agent inbox: dropped an op for canvas %s (%s)", ref.canvas_id, type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 - temporary: nothing was stored, try again next round
                if not progress.waiting:
                    logger.warning("canvas agent inbox: canvas %s cannot be saved now (%s), trying again", ref.canvas_id, type(exc).__name__)
                progress.waiting = True
                return
        progress.waiting = False
        progress.offset += len(raw)
        _offset_path(ref).write_text(str(progress.offset), encoding="utf-8")


def _apply_entry(ref: canvas_live.CanvasRef, entry: dict, progress: _Progress) -> None:
    op, op_key = entry["op"], _op_key(entry)
    if op_key in progress.applied:
        return
    common = dict(op=op, added_by="agent", base_version=entry["base_version"],
                  rebase=entry.get("rebase") is True, op_id=entry.get("op_id"))
    where = (ref.tenant_id, ref.owner_scope, ref.owner_ref, ref.canvas_id)
    if op in storage.AGENT_MUTATION_OPS:
        canvas = storage.apply_mutation(*where, payload=entry.get("layer"), **common)
        event = {"type": "reload", "op": op, "added_by": "agent", "version": canvas.version}
    else:
        # Tagged agent whatever the line claims: which file it came from is the trust boundary.
        layer = Layer.from_input(entry["layer"], added_by="agent")
        try:
            canvas = storage.append_op(*where, layer=layer, **common)
        except storage.DuplicateLayer:
            return
        event = {"type": "op", "op": op, "layer": canvas.layers[-1].to_dict(), "added_by": "agent",
                 "version": canvas.version}
    progress.applied.add(op_key)
    canvas_live.publish_canvas_op(ref.tenant_id, ref.canvas_id, event)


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
