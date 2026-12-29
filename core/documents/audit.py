"""Documents audit records, metadata only: ids, counts, versions, hashes. Never titles, text or paths.

Same shape as ``core/slides/audit.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path

_BASE = {"tenant_id", "doc_id", "added_by"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "documents.document_created": frozenset(_BASE),
    "documents.document_deleted": frozenset(_BASE),
    "documents.document_imported": frozenset(_BASE),
    "documents.ops_applied": frozenset(_BASE | {"version", "op_count"}),
    "documents.op_refused": frozenset(_BASE),
    "documents.undone": frozenset(_BASE | {"version"}),
    "documents.redone": frozenset(_BASE | {"version"}),
    "documents.exported": frozenset(_BASE | {"format", "sha256", "bytes", "block_count"}),
}
SEVERITY = {name: "WARNING" if name.endswith("_refused") else "INFO" for name in ALLOWED_FIELDS}


class DocumentsAuditError(RuntimeError):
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
        raise DocumentsAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload, severity=SEVERITY[event])
    except Exception as exc:  # noqa: BLE001 - any failure means "not recorded"
        raise DocumentsAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise DocumentsAuditError(f"{event}: audit write returned no chained record")
