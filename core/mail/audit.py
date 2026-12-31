"""Mail and calendar audit records, metadata only: ids, counts, hashes. Never addresses, subjects, texts or hosts."""
from __future__ import annotations

from core.documents import audit as _documents_audit

_BASE = {"tenant_id", "added_by"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "mail.account_added": frozenset(_BASE | {"account_id", "provider"}),
    "mail.account_removed": frozenset(_BASE | {"account_id"}),
    "mail.agent_searched": frozenset(_BASE | {"account_id", "result_count"}),
    "mail.agent_read": frozenset(_BASE | {"account_id"}),
    "mail.message_moved": frozenset(_BASE | {"account_id"}),
    "mail.attachment_saved": frozenset(_BASE | {"account_id", "item_id"}),
    "mail.draft_saved": frozenset(_BASE | {"draft_id", "version"}),
    "mail.draft_deleted": frozenset(_BASE | {"draft_id"}),
    "mail.send_requested": frozenset(_BASE | {"draft_id", "version", "account_id", "recipient_count",
                                             "attachment_count", "sha256"}),
    "mail.sent": frozenset(_BASE | {"draft_id", "account_id"}),
    "mail.send_failed": frozenset(_BASE | {"draft_id", "account_id"}),
    "mail.send_refused": frozenset(_BASE | {"draft_id"}),
    "mail.event_saved": frozenset(_BASE | {"event_id"}),
    "mail.event_deleted": frozenset(_BASE | {"event_id"}),
    "mail.calendar_subscribed": frozenset(_BASE | {"subscription_id"}),
    "mail.calendar_unsubscribed": frozenset(_BASE | {"subscription_id"}),
}
MailAuditError = _documents_audit.DocumentsAuditError


def emit(event: str, *, tenant_id: str, **details) -> None:
    allowed = ALLOWED_FIELDS[event]
    payload = {**details, "tenant_id": tenant_id}
    if set(payload) - allowed:
        raise MailAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _documents_audit._security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload,
                                        severity="WARNING" if event.endswith(("_refused", "_failed")) else "INFO")
    except Exception as exc:  # noqa: BLE001
        raise MailAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise MailAuditError(f"{event}: audit write returned no chained record")
