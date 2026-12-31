"""Child Safety audit records: metadata only (ids, counts, codes, categories). Never a password, text or path.

Same shape as core/slides/audit.py: allow-list registered at emit time, severity explicit, and a failed chain
write raises so the caller treats the action as NOT done.
"""
from __future__ import annotations

import sys
from pathlib import Path

_B = {"tenant_id"}
ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "childsafety.setup": frozenset(_B | {"profile"}),
    "childsafety.auth_ok": frozenset(_B),
    "childsafety.auth_failed": frozenset(_B | {"failures"}),
    "childsafety.auth_lockout": frozenset(_B | {"failures", "locked_s"}),
    "childsafety.config_changed": frozenset(_B | {"profile", "enabled", "window_count", "timezone"}),
    "childsafety.access_set": frozenset(_B | {"mode", "minutes"}),
    "childsafety.grant_created": frozenset(_B | {"kind", "target", "minutes"}),
    "childsafety.request_denied": frozenset(_B | {"kind", "target"}),
    "childsafety.password_changed": frozenset(_B),
    "childsafety.recovery_used": frozenset(_B),
    "childsafety.disabled": frozenset(_B),
    "childsafety.notify_changed": frozenset(_B | {"enabled", "channel", "detail"}),
    "childsafety.child_added": frozenset(_B | {"child", "profile"}),
    "childsafety.child_updated": frozenset(_B | {"child", "profile"}),
    "childsafety.child_removed": frozenset(_B | {"child"}),
    "childsafety.pin_viewed": frozenset(_B | {"child"}),
    "childsafety.pin_changed": frozenset(_B | {"child"}),
    "childsafety.child_entered": frozenset(_B | {"child"}),
    "childsafety.child_left": frozenset(_B | {"child"}),
    "childsafety.pin_failed": frozenset(_B | {"failures", "locked_s"}),
}
SEVERITY = {
    "childsafety.auth_failed": "WARNING", "childsafety.auth_lockout": "WARNING",
    "childsafety.recovery_used": "CRITICAL", "childsafety.pin_viewed": "WARNING",
    "childsafety.pin_failed": "WARNING", "childsafety.child_removed": "WARNING", "childsafety.disabled": "CRITICAL",
    "childsafety.password_changed": "WARNING", "childsafety.request_denied": "INFO",
}


class ChildSafetyAuditError(RuntimeError):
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
        raise ChildSafetyAuditError(f"{event}: fields not allow-listed: {sorted(set(payload) - allowed)}")
    try:
        from core.paths import tenant_audit_chain

        sec = _security_events()
        sec.register_event_allowlist(event, allowed)
        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = sec.audit_write_or_die(chain, event, details=payload,
                                        severity=SEVERITY.get(event, "INFO"))
    except Exception as exc:  # noqa: BLE001 - any failure means "not recorded"
        raise ChildSafetyAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    if not (isinstance(record, dict) and record.get("hash")):
        raise ChildSafetyAuditError(f"{event}: audit write returned no chained record")
