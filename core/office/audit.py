"""Audit records of the storage, metadata only: item ids, counts, hashes. Never names, content or paths."""
from __future__ import annotations

from core.documents import audit as _documents_audit

_BASE = {"tenant_id", "item_id", "added_by"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "office.folder_created": frozenset(_BASE),
    "office.folder_removed": frozenset(_BASE),
    "office.item_moved": frozenset(_BASE),
    "office.item_renamed": frozenset(_BASE),
    "office.item_trashed": frozenset(_BASE),
    "office.item_restored": frozenset(_BASE),
    "office.item_deleted": frozenset(_BASE),
    "office.item_copied": frozenset(_BASE | {"source_id"}),
    "office.item_inserted": frozenset(_BASE | {"source_id"}),
    "office.file_uploaded": frozenset(_BASE | {"bytes", "sha256"}),
    "office.file_downloaded": frozenset(_BASE | {"format"}),
}
OfficeAuditError = _documents_audit.DocumentsAuditError


def emit(event: str, *, tenant_id: str, **details) -> None:
    """Fail-closed like the apps: no chain record, no change."""
    allowed = ALLOWED_FIELDS[event]
    payload = {**details, "tenant_id": tenant_id}
    if set(payload) - allowed:
        raise OfficeAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _documents_audit._security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload, severity="INFO")
    except Exception as exc:  # noqa: BLE001
        raise OfficeAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise OfficeAuditError(f"{event}: audit write returned no chained record")
