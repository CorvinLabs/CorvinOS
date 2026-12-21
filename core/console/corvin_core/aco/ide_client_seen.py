"""Last-seen tracking for the IDE plugins (VS Code, JetBrains) — feeds feature_snapshot.py.

The console's local-login route (routes/auth_routes.py) is the one place every IDE-plugin
session starts: both the VS Code extension and the JetBrains plugin call
GET /v1/console/auth/local-login once per session, and since the X-Corvin-IDE-Kind header
was added to those clients, that call also says which one it is. Recording a last-seen
timestamp per kind here, read back by collect_feature_snapshot(), is what lets the
corvin-labs.com stats page show "how many instances have a VS Code / JetBrains plugin
connected" without adding a new audit event or a new ping field of its own — it rides the
existing feature-snapshot channel (ADR-0212), which is already anonymous/aggregate-only.

No PII: just two booleans, keyed by instance, with the same 14-day window the Tier-3
geo-tracking already uses (ADR-0208) — "connected recently", never an exact timestamp.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Mirrors the Tier-3 geo "still counts after N days" window (ADR-0208) so the two
# numbers on the stats page describe the same kind of recency.
_RECENT_DAYS = 14
_KNOWN_KINDS = ("vscode", "jetbrains")


def _state_path(home: Path) -> Path:
    return Path(home) / "telemetry" / "ide_clients_seen.json"


def record_ide_client_seen(home: Path, kind: str) -> None:
    """Note that an IDE plugin of this kind connected just now. Fail-soft, never raises."""
    if kind not in _KNOWN_KINDS:
        return
    path = _state_path(home)
    try:
        state = {}
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    state = {}
            except (OSError, ValueError):
                state = {}
        state[kind] = time.time()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
        path.chmod(0o600)
    except Exception as e:  # noqa: BLE001 — fail-soft, this is best-effort telemetry
        logger.debug("ide_client_seen: failed to record %s: %s", kind, e)


def recent_ide_clients(home: Path, within_days: int = _RECENT_DAYS) -> dict:
    """{"vscode": bool, "jetbrains": bool} — seen within the window. Fail-soft: {} on error."""
    path = _state_path(home)
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    cutoff = time.time() - within_days * 86400
    out = {}
    for kind in _KNOWN_KINDS:
        ts = state.get(kind)
        if isinstance(ts, (int, float)) and ts > cutoff:
            out[kind] = True
    return out
