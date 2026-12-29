"""Sheets audit records, metadata only: ids, counts, versions, hashes. Never titles, cell contents or paths."""
from __future__ import annotations

from core.documents import audit as _documents_audit

_BASE = {"tenant_id", "wb_id", "added_by"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "sheets.workbook_created": frozenset(_BASE),
    "sheets.workbook_deleted": frozenset(_BASE),
    "sheets.workbook_imported": frozenset(_BASE),
    "sheets.ops_applied": frozenset(_BASE | {"version", "op_count"}),
    "sheets.op_refused": frozenset(_BASE),
    "sheets.undone": frozenset(_BASE | {"version"}),
    "sheets.redone": frozenset(_BASE | {"version"}),
    "sheets.exported": frozenset(_BASE | {"format", "sha256", "bytes", "sheet_count"}),
}
SheetsAuditError = _documents_audit.DocumentsAuditError


def emit(event: str, *, tenant_id: str, **details) -> None:
    allowed = ALLOWED_FIELDS[event]
    payload = {**details, "tenant_id": tenant_id}
    if set(payload) - allowed:
        raise SheetsAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _documents_audit._security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload,
                                        severity="WARNING" if event.endswith("_refused") else "INFO")
    except Exception as exc:  # noqa: BLE001
        raise SheetsAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise SheetsAuditError(f"{event}: audit write returned no chained record")
