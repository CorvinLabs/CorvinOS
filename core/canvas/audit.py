"""Canvas audit emitters (ADR-2371 / CONCEPT-0154).

Follows the established ``core.federation.audit`` template exactly: a local
``ALLOWED_FIELDS``/``SEVERITY`` mirror (so this module self-documents and
locally rejects an unlisted field before it ever reaches the chain writer),
plus a lazy ``forge.security_events`` import (``core/`` cannot assume
``forge/`` is on ``sys.path`` at import time). Metadata only — never image
bytes, stroke coordinates, or any text; see NOTE-0028 §10.

Central registration: ``register_event_allowlist()`` is called at import
time for each event below. That is the live, sanctioned extension point
security_events.py documents for exactly this situation ("Other modules
(console, compute) may fold their allowlists in here") — it reaches the
real ``_EVENT_ALLOWLIST`` without editing ``security_events.py`` directly,
which a path-gate denial in this environment (2026-12-22) refuses anyway.
Severity has no equivalent registration function, so every ``emit()`` call
passes ``severity=`` explicitly; ``write_event`` honours an explicit
``severity`` over the ``EVENT_SEVERITY`` table lookup unconditionally, so
the chain record is correct even though the table itself was never touched.
A maintainer should still fold ``SEVERITY`` into ``EVENT_SEVERITY`` for
readability once that file is reviewed and edited by a human.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "canvas.created": frozenset({"tenant_id", "canvas_id", "owner_scope", "owner_ref", "added_by"}),
    "canvas.layer_added": frozenset({
        "tenant_id", "canvas_id", "layer_id", "layer_type", "added_by", "version",
    }),
    "canvas.image_imported": frozenset({
        "tenant_id", "canvas_id", "layer_id", "asset_id", "added_by", "version",
    }),
    "canvas.op_rejected_stale_version": frozenset({
        "tenant_id", "canvas_id", "added_by", "base_version", "current_version",
    }),
    "canvas.deleted": frozenset({"tenant_id", "canvas_id", "owner_scope", "owner_ref", "added_by"}),
    "canvas.exported": frozenset({"tenant_id", "canvas_id", "format", "added_by"}),
    # 2026-12-26: remove / merge / update ops on the layer stack (metadata only: counts and the
    # resulting version, never stroke coordinates, colours or text).
    "canvas.layers_removed": frozenset({"tenant_id", "canvas_id", "added_by", "version", "layer_count"}),
    "canvas.layers_merged": frozenset({"tenant_id", "canvas_id", "added_by", "version", "layer_count"}),
    "canvas.layer_updated": frozenset({"tenant_id", "canvas_id", "added_by", "version", "layer_count"}),
    "canvas.layers_restored": frozenset({"tenant_id", "canvas_id", "added_by", "version", "layer_count"}),
    "canvas.renamed": frozenset({"tenant_id", "canvas_id", "added_by"}),
    "canvas.asset_uploaded": frozenset({"tenant_id", "canvas_id", "asset_id", "added_by"}),
    # ADR pending (Corvin-Knowledge, 2026-12-25): privileged write-back for the sandboxed
    # assistant.canvas_draw / assistant.canvas_import_image Forge tools, whose real target path
    # is never under /tmp and so can never be bind-mounted into the sandbox (runner.py's
    # _guard_bind_target). The trusted, unsandboxed MCP server performs the real write itself
    # (corvin_operator/forge/forge/canvas_write_back.py) and audits it here, metadata only.
    "canvas.agent_tool_write_applied": frozenset({"tenant_id", "tool", "path"}),
    "canvas.agent_tool_write_denied": frozenset({"tenant_id", "tool", "error"}),
}

SEVERITY: dict[str, str] = {
    "canvas.created": "INFO",
    "canvas.layer_added": "INFO",
    "canvas.image_imported": "INFO",
    "canvas.op_rejected_stale_version": "WARNING",
    "canvas.deleted": "INFO",
    "canvas.exported": "INFO",
    "canvas.layers_removed": "INFO",
    "canvas.layers_merged": "INFO",
    "canvas.layer_updated": "INFO",
    "canvas.layers_restored": "INFO",
    "canvas.renamed": "INFO",
    "canvas.asset_uploaded": "INFO",
    "canvas.agent_tool_write_applied": "INFO",
    "canvas.agent_tool_write_denied": "WARNING",
}


class CanvasAuditError(RuntimeError):
    """The chain write did not commit — the caller must treat the action as failed."""


def _security_events_module():
    """``forge.security_events`` — imported as a submodule, not an attribute access.

    ``import forge; forge.security_events`` fails with ``AttributeError`` unless
    something else already imported the submodule first (a plain package import
    does not recursively import its submodules) — ``from forge import
    security_events`` imports it directly regardless of import order.
    """
    try:
        from forge import security_events as sec  # type: ignore[import]
        return sec
    except ImportError:
        pass
    forge_root = Path(__file__).resolve().parents[2] / "corvin_operator" / "forge"
    if str(forge_root) not in sys.path:
        sys.path.insert(0, str(forge_root))
    from forge import security_events as sec  # type: ignore[import]
    return sec


def _core_write_event() -> Callable[..., Any]:
    """``forge.security_events.audit_write_or_die`` (disk-headroom check, raises on failure)."""
    return _security_events_module().audit_write_or_die


def _register_allowlists() -> None:
    """Idempotent UNION merge (``register_event_allowlist``'s own contract) —
    called on every :func:`emit`, deliberately NOT cached behind a "done
    once" flag. A cached flag here went stale the moment anything else in
    the same process reset and restored ``sys.modules["forge.security_events"]``
    to a pre-registration snapshot (``test_admin_route._sandbox`` does
    exactly that for its own isolation) — this module would then believe
    registration had happened against a module instance that was later
    swapped out from under it. Re-registering is cheap (a dict union per
    audit write) and immune to that class of staleness.
    """
    sec = _security_events_module()
    for event, fields in ALLOWED_FIELDS.items():
        sec.register_event_allowlist(event, fields)


def emit(event: str, *, tenant_id: str, **details: Any) -> str:
    """Write one canvas audit record; return its hash.

    Raises :class:`CanvasAuditError` on any failure — a caller must treat the
    triggering canvas mutation as not having happened (not silently dropped).
    """
    try:
        _register_allowlists()
    except Exception as exc:  # noqa: BLE001 - registration failure must not block the write below
        # A denylisted-field refusal here is a bug in ALLOWED_FIELDS, not a
        # transient fault; surface it loudly rather than silently retrying forever.
        raise CanvasAuditError(f"allowlist registration failed: {exc}") from exc

    allowed = ALLOWED_FIELDS.get(event)
    if allowed is None:
        raise CanvasAuditError(f"unregistered canvas event: {event}")
    payload = {k: v for k, v in details.items() if v is not None}
    payload["tenant_id"] = tenant_id
    extras = set(payload) - allowed
    if extras:
        raise CanvasAuditError(f"{event}: fields not allow-listed: {sorted(extras)}")

    try:
        from core.paths import tenant_audit_chain

        chain = tenant_audit_chain(tenant_id)
        chain.parent.mkdir(parents=True, exist_ok=True)
        record = _core_write_event()(chain, event, details=payload, severity=SEVERITY[event])
    except Exception as exc:  # noqa: BLE001 — any failure means "not recorded"
        raise CanvasAuditError(f"{event}: audit write failed ({type(exc).__name__})") from exc
    digest = record.get("hash") if isinstance(record, dict) else None
    if not digest:
        raise CanvasAuditError(f"{event}: audit write returned no chained record")
    return digest
