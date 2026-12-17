"""One owner per spoken voice summary (ADR-2349).

A chat's events reach EVERY socket of the chat (``live_turns.py``), and each
client that has Voice on used to speak a finished answer on its own: the IDE chat
that asked it, the console tab on the same chat (a browser tab, or the console
the IDE shows in an editor tab), a second browser. Measured with a real console,
the console SPA and the VS Code chat: two plays and two syntheses for one turn.

The rule, decided here and nowhere else:

* A turn's summary is spoken ONCE: the first claim for a key wins, every later
  claim is refused, a replay after a reconnect included.
* The client that SENT the turn owns its voice while it is connected and sent
  ``voice_on``: it declared that it will speak. A watcher is refused as long as
  that socket is open. If the sender is gone (closed, reloaded, offline) or
  muted, the first watcher with Voice on speaks it: a turn is never silent
  because the sender left.
* Refused clients still show the player: the owner's synthesis is announced to
  every socket as the live ``voice`` event.

Keys: a turn is claimed under its live-turn id (``result.turn_id``); a task
recap under ``recap:<task id>``. State is in memory, bounded, and per tenant and
chat; a restart forgets it (a claim only has to outlive the delivery of one turn).
This is arbitration between the clients of ONE person, not a security boundary:
``origin`` is what the client says it is.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

#: Claims kept (oldest dropped first) and how long one stays valid.
MAX_ENTRIES = 1024
TTL_S = 3600.0

REASON_GRANTED = "granted"
REASON_TAKEN = "already_claimed"
REASON_SENDER_PLAYS = "sender_plays"


@dataclass
class _Entry:
    created: float
    #: live_turns socket token of the sender, when it declared ``voice_on``.
    sender_token: str | None = None
    claimed: bool = False


_lock = threading.Lock()
_entries: "OrderedDict[tuple[str, str, str], _Entry]" = OrderedDict()


def _gc(now: float) -> None:
    while _entries:
        key, entry = next(iter(_entries.items()))
        if len(_entries) > MAX_ENTRIES or now - entry.created > TTL_S:
            _entries.pop(key)
        else:
            break


def _entry(tenant_id: str, sid: str, key: str, now: float) -> _Entry:
    k = (tenant_id, sid, key)
    entry = _entries.get(k)
    if entry is None:
        entry = _entries[k] = _Entry(created=now)
        _gc(now)
    return entry


def register_sender(tenant_id: str, sid: str, turn_id: str, sender_token: str) -> None:
    """The socket ``sender_token`` started ``turn_id`` with Voice on: it will speak it."""
    with _lock:
        _entry(tenant_id, sid, turn_id, time.time()).sender_token = sender_token


def claim(
    tenant_id: str,
    sid: str,
    key: str,
    *,
    origin: bool,
    sender_connected: Callable[[str], bool],
) -> tuple[bool, str]:
    """Ask to speak ``key``. Returns ``(granted, reason)``; the first grant is final."""
    with _lock:
        entry = _entry(tenant_id, sid, key, time.time())
        if entry.claimed:
            return False, REASON_TAKEN
        if not origin and entry.sender_token and sender_connected(entry.sender_token):
            return False, REASON_SENDER_PLAYS
        entry.claimed = True
        return True, REASON_GRANTED


def reset_for_tests() -> None:
    with _lock:
        _entries.clear()
