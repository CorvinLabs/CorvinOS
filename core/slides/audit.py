"""Slides audit records, metadata only: ids, counts, versions, hashes. Never titles, text, notes or paths.

Same shape as ``core/canvas/audit.py``: the allow-list is registered at emit time and the severity is
passed explicitly, so a record is complete without an entry in the central tables.
"""
from __future__ import annotations

import sys
from pathlib import Path

_BASE = {"tenant_id", "deck_id", "added_by"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "slides.deck_created": frozenset(_BASE),
    "slides.deck_deleted": frozenset(_BASE),
    "slides.deck_imported": frozenset(_BASE),
    "slides.ops_applied": frozenset(_BASE | {"version", "op_count"}),
    "slides.op_refused": frozenset(_BASE),
    "slides.undone": frozenset(_BASE | {"version"}),
    "slides.exported": frozenset(_BASE | {"sha256", "bytes", "slide_count"}),
    "slides.narration_requested": frozenset(_BASE | {"slide_count"}),
    "slides.narration_refused": frozenset(_BASE),
}
SEVERITY = {name: "WARNING" if name.endswith("_refused") else "INFO" for name in ALLOWED_FIELDS}


class SlidesAuditError(RuntimeError):
    """The chain write did not commit - the caller must treat the action as not allowed."""


def _security_events():
    try:
        from forge import security_events  # type: ignore[import]
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "corvin_operator" / "forge"))
        from forge import security_events  # type: ignore[import]
    return security_events


def emit(event: str, *, tenant_id: str, **details) -> None:
    allowed = ALLOWED_FIELDS[event]
    payload = {**details, "tenant_id": tenant_id}
    if set(payload) - allowed:
        raise SlidesAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload, severity=SEVERITY[event])
    except Exception as exc:  # noqa: BLE001 - any failure means "not recorded"
        raise SlidesAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise SlidesAuditError(f"{event}: audit write returned no chained record")
