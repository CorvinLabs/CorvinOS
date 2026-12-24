"""Console-UI audit emitters.

Thin wrappers over ``forge.security_events.write_event`` enforcing
the metadata-only rule. Every console event lands in the OWNER's
tenant chain at ``<tenant_home>/global/forge/audit.jsonl`` — the
console is single-tenant by construction.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_REPO = _THIS_DIR.parents[2]
_FORGE_PATH = _REPO / "corvin_operator" / "forge"
if str(_FORGE_PATH) not in sys.path:
    sys.path.insert(0, str(_FORGE_PATH))

from forge import paths as _forge_paths  # noqa: E402
from forge import security_events as _security_events  # noqa: E402

_log = logging.getLogger("corvin.console.audit")


# L16 compliance: metadata-only allowlist blocks secrets, tokens, PII, exception details, paths
_FORBIDDEN_FIELDS = frozenset({
    "sid", "session_id", "cleartext_sid",
    "csrf_secret", "csrf",
    "token", "bearer_token", "cleartext_token",
    "password", "secret",
})

_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "console.session_started": frozenset({
        "tenant_id", "token_fingerprint", "sid_fingerprint",
        "user_agent_class",
    }),
    "console.session_ended": frozenset({
        "sid_fingerprint", "reason", "tenant_id",
    }),
    "console.session_denied": frozenset({
        "reason", "token_fingerprint", "user_agent_class",
    }),
    "console.action_performed": frozenset({
        "action", "target_kind", "target_id",
        "sid_fingerprint", "tenant_id",
        "run_id",          # optional — workflow run correlation ID (DSGVO Art. 30)
        "step_id",         # optional — checkpoint step that was approved (EU AI Act Art. 14)
        "trigger",         # optional — "manual" | "scheduled" | "api"
        "mode",            # optional — ide.action (ADR-2369): "asked" | "autonomous" (not individually confirmed) | "refused" | "direct"
        "bound",           # optional — ide.action refused under an absolute bound (ADR-2369): a closed code, never a value
    }),
    # ADR-2369 - the person armed autonomous IDE control, or it ended. Closed codes and the window id only.
    "ide.autonomy.armed": frozenset({
        "tenant_id", "sid_fingerprint", "target_id", "level", "minutes", "window",
    }),
    "ide.autonomy.disarmed": frozenset({
        "tenant_id", "sid_fingerprint", "target_id", "level", "reason", "window",
    }),
    # ADR-2369 - an IDE action refused under an absolute bound (no level lifts it). The action name and the bound, never a value.
    "ide.autonomy.refused": frozenset({
        "tenant_id", "sid_fingerprint", "target_id", "action", "bound",
    }),
    "console.action_denied": frozenset({
        "action", "target_kind", "target_id",
        "sid_fingerprint", "tenant_id", "reason",
        "run_id",
    }),
    "console.action_failed": frozenset({
        "action", "target_kind", "target_id",
        "sid_fingerprint", "tenant_id", "reason",
        "run_id",          # optional - the forge run this failure belongs to (ADR-2253)
    }),
    # ADR-0120 — engine auto-detection + onboarding
    "setup.engine_probe_run": frozenset({
        "found_count", "engine_ids",
    }),
    "setup.onboarding_complete": frozenset({
        "default_engine", "engine_count",
    }),
    # ADR-0131 — Agent Lifecycle Governance
    "agent.charter_created": frozenset({
        "agent_id", "kind", "scope", "tenant_id", "sid_fingerprint",
    }),
    "agent.charter_renewed": frozenset({
        "agent_id", "prior_version", "tenant_id", "sid_fingerprint",
    }),
    "agent.sign_off": frozenset({
        "agent_id", "signer_role", "scope_target", "tenant_id", "sid_fingerprint",
    }),
    "agent.sign_off_revoked": frozenset({
        "agent_id", "signer_role", "prior_scope", "tenant_id", "sid_fingerprint",
    }),
    "agent.compliance_check_failed": frozenset({
        "agent_id", "check_id", "tenant_id",
    }),
    "agent.review_pending": frozenset({
        "agent_id", "days_until_review", "tenant_id",
    }),
    "agent.review_overdue": frozenset({
        "agent_id", "days_overdue", "tenant_id",
    }),
    "agent.orphan_detected": frozenset({
        "agent_id", "missing_role", "tenant_id",
    }),
    "agent.pending_sunset": frozenset({
        "agent_id", "days_until_sunset", "tenant_id",
    }),
    "agent.sunset": frozenset({
        "agent_id", "kind", "final_scope", "tenant_id",
    }),
    "agent.charter_single_owner_exception": frozenset({
        "agent_id", "tenant_id",
    }),
    "agent.session_start_blocked": frozenset({
        "agent_id", "reason", "tenant_id", "sid_fingerprint",
    }),
    # Phase 2b — L16 Audit Chain Integration (ADR-0248)
    "console.execution_context": frozenset({
        "turn_id", "session_id", "tenant_id",
        "engine_id", "model_source", "model_name",
        "delegation_mode", "acs_run_id", "tde_router_decision",
        "duration_ms", "tokens_input", "tokens_output",
        "tool_calls_count", "started_at", "completed_at", "exit_code",
        "turn_number",  # optional: turn index in session
    }),
    # Phase 4 — Console Plugin Integration (ADR-0366 + ADR-0299)
    # ``title`` is operator/AI-typed free text → only its length enters the
    # chain (round-4 review: a name or e-mail typed as a panel title was
    # copied verbatim into the permanent GDPR Art. 30 trail).
    "console.panel_created": frozenset({
        "panel_id", "title_len", "nav_group", "icon",
        "tenant_id", "sid_fingerprint",
        "created_by",  # "ai" | fingerprint of operator
    }),
    "console.panel_deleted": frozenset({
        "panel_id", "tenant_id", "sid_fingerprint",
        "deleted_by",  # fingerprint of operator
    }),
    # Phase 5.1 — Marketplace discovery + SLO (ADR-0892). These carry decision
    # context that does not fit action_performed's fixed vocabulary, so they are
    # emitted through system_event() under their own event_type. Registering them
    # here keeps the strict pre-write gate AND the core writer's floor in sync.
    # 2026-09-21: the canary discovery gate is gone (every indexed plugin is
    # listed), so rollout_enabled/rollout_pct/is_canary no longer exist to
    # record. The allowlist is fail-closed — an emitter that adds a field
    # without adding it HERE raises AuditFieldNotAllowed and 500s the route,
    # which is what it did until this entry was updated in the same commit.
    "marketplace.discover": frozenset({
        "tenant_id", "sid_fingerprint",
        "indexed_count", "visible_tiers",
    }),
    "marketplace.slo_check": frozenset({
        "tenant_id", "sid_fingerprint",
        "status", "p99_latency_ms", "error_rate_pct", "sample_count",
        "breached", "circuit_breaker_open", "timestamp",
    }),
    "marketplace.skills.discover": frozenset({
        "tenant_id", "sid_fingerprint",
        "category", "layer", "installed_only", "count",
    }),
    # NOTE: the raw search string is operator free text and never leaves the
    # process — only its length and the result count are auditable.
    "marketplace.skills.search": frozenset({
        "tenant_id", "sid_fingerprint", "query_len", "results",
    }),
    "marketplace.skills.install": frozenset({
        "tenant_id", "sid_fingerprint", "skill_id", "job_id", "version",
    }),
    "marketplace.skills.uninstall": frozenset({
        "tenant_id", "sid_fingerprint", "skill_id", "version",
    }),
    "marketplace.skills.rate": frozenset({
        "tenant_id", "sid_fingerprint", "skill_id", "rating", "has_comment",
    }),
    # ACO self-healing / integrity (corvin_core.aco). These fire from background
    # loops that have no SessionRecord, so they are system events, not operator
    # actions. Every one of them used to call action_performed(action=..., details=...)
    # — a TypeError swallowed by the surrounding best-effort try/except, so none
    # of these records ever reached the chain.
    # No free-text field here: the core writer's denylist refuses to re-admit a
    # content key, and a nerve signal's message is unbounded operator-visible
    # text. Length + an 8-hex digest correlate a record with its log line
    # without the chain carrying the line itself.
    "aco.nerve_signal": frozenset({
        "tenant_id", "fiber_id", "signal_type", "severity",
        "message_len", "message_digest8",
    }),
    "aco.integrity_alert": frozenset({
        "tenant_id", "critical_count", "checks_failed",
    }),
    "aco.integrity_scan": frozenset({
        "tenant_id", "critical_count", "high_count", "checks_failed",
    }),
    "aco.boot_heal": frozenset({
        "tenant_id", "sessions_scanned", "sessions_repaired", "total_delta_loss",
    }),
    # ADR-2352 - IDE navigation. Counts and closed codes only: never a path, a title or an entity id.
    "kb.nav_index_built": frozenset({
        "tenant_id", "kb_key", "entities", "anchors", "skipped", "duration_ms", "outcome",
    }),
    "kb.nav_repo_map_changed": frozenset({
        "tenant_id", "entries", "outcome",
    }),
    "aco.engine_heal": frozenset({
        "tenant_id",
        "engine_ok", "engine_id", "engine_action",
        "tts_ok", "tts_provider", "tts_action",
        # ``warnings`` is free text (exception/probe messages) → count only.
        "stt_ok", "stt_provider", "warning_count",
    }),
    # ADR-2362 (Corvin-Knowledge) — tenant backup & restore control (2026-12-18
    # incident follow-up). Never a raw filesystem path in the chain — the
    # snapshot's epoch (also in its filename) is enough to locate it from
    # an operator session; a git commit sha is an id, not content.
    "tenant_backup.config_updated": frozenset({
        "tenant_id", "branch",
    }),
    "tenant_backup.backup_started": frozenset({
        "tenant_id", "branch",
    }),
    "tenant_backup.backup_completed": frozenset({
        "tenant_id", "changed", "commit",
    }),
    "tenant_backup.backup_failed": frozenset({
        "tenant_id", "reason",
    }),
    "tenant_backup.restore_started": frozenset({
        "tenant_id", "mode", "ref",
    }),
    "tenant_backup.restore_snapshot_created": frozenset({
        "tenant_id", "snapshot_epoch",
    }),
    "tenant_backup.restore_completed": frozenset({
        "tenant_id", "mode", "dirs_restored",
    }),
    "tenant_backup.restore_failed": frozenset({
        "tenant_id", "reason",
    }),
    "tenant_backup.restart_requested": frozenset({
        "tenant_id",
    }),
}


def _register_console_allowlists() -> None:
    """Fold the console's allowlist into the CORE writer's registry (R2-A8).

    Two allowlists guard every console record and they were never introduced to
    each other. This module checks ``details`` against ``_ALLOWED_FIELDS`` and
    raises on anything unexpected — a strict pre-write gate. It then hands the
    record to ``security_events.write_event``, whose own default-deny floor
    (ADR-0640) admits only keys from a registered per-event allowlist or, absent
    one, the universal vocabulary. Nothing registered the console's, so the
    floor silently dropped every console-specific key it did not happen to know:

      * ``console.action_performed`` lost ``target_kind`` — the writer's own
        literal names ``target_type``, and the console emits ``target_kind``;
      * ``console.session_started`` lost ``token_fingerprint`` and
        ``user_agent_class``.

    Both landed in ``_dropped_fields`` instead of the record, so the chain kept
    "an action was performed" without saying on WHAT — in the surface whose
    entire job is operator attribution (ADR-0015). Registered here, next to the
    definition, so the two lists cannot drift apart again. Both spellings of the
    target key are registered: the console emits ``target_kind`` and other
    emitters use ``target_type``.
    """
    for event_type, fields in _ALLOWED_FIELDS.items():
        extra = set()
        if "target_kind" in fields:
            extra.add("target_type")
        if "target_type" in fields:
            extra.add("target_kind")
        _security_events.register_event_allowlist(event_type, set(fields) | extra)


_register_console_allowlists()


class AuditFieldNotAllowed(Exception):
    """A detail key is on the forbidden or off-allowlist list."""


def classify_user_agent(ua: str | None) -> str:
    if not ua or not isinstance(ua, str):
        return "unknown"
    lo = ua.lower()
    if lo.startswith("curl/"):
        return "cli-curl"
    if any(k in lo for k in ("iphone", "ipad", "android", "mobile")):
        return "browser-mobile"
    if any(k in lo for k in ("mozilla", "chrome", "safari", "firefox", "edge", "webkit")):
        return "browser-desktop"
    if any(k in lo for k in ("python-urllib", "httpx/", "wget/", "go-http-client", "powershell")):
        return "cli-other"
    return "unknown"


def _audit_path(tenant_id: str | None) -> Path:
    """Resolve the chain path. Falls back to _default for anonymous denials."""
    tid = tenant_id if tenant_id else "_default"
    return _forge_paths.tenant_global_dir(tid) / "forge" / "audit.jsonl"


def _emit(
    event_type: str,
    *,
    tenant_id: str | None,
    details: dict[str, Any],
    severity: str | None = None,
    strict: bool = False,
) -> None:
    """Write one record. ``strict=True``: a chain write that does not commit raises
    :class:`AuditWriteFailed` (HTTP 503), so the request is refused instead of answered as a
    success with no record. The audit-first emitters pass it (round 3, R3-NEW-8):
    ``panel_created`` / ``panel_deleted``,
    ``workflow_attachment_uploaded`` / ``_deleted``, ``workflow_ready_overridden``. The
    default stays best-effort for informational records (sessions, denials, failures,
    read contexts, run-finished) and for ``action_performed`` (see there), where raising
    would only hide the original outcome or report failure for an action that already ran."""
    bad = _FORBIDDEN_FIELDS.intersection(details.keys())
    if bad:
        raise AuditFieldNotAllowed(
            f"forbidden fields in {event_type}: {sorted(bad)}"
        )
    allowed = _ALLOWED_FIELDS.get(event_type)
    if allowed is not None:
        extra = set(details.keys()) - allowed
        if extra:
            raise AuditFieldNotAllowed(
                f"{event_type}: unknown fields {sorted(extra)}; "
                f"allowed={sorted(allowed)}"
            )
    chain = _audit_path(tenant_id)
    try:
        _security_events.write_event(
            chain, event_type, details=details, severity=severity,
        )
    except Exception as exc:  # chain unreachable / refused
        # Review 2026-11-19 (SEC-9): the best-effort branch used to drop the
        # record without a trace. The one refusal that matters most is
        # ``AuditTenantMismatch`` - a console record for tenant X written from
        # a process bound to tenant Y is refused by the chain writer, so every
        # console action of every non-process tenant went unrecorded and
        # nothing said so. A lost record is now an ERROR line (event type,
        # tenant and exception class only - never the details).
        mismatch = isinstance(exc, getattr(_security_events, "AuditTenantMismatch", ()))
        _log.error(
            "console audit record LOST: event=%s tenant=%s cause=%s%s",
            event_type, tenant_id if tenant_id else "_default", type(exc).__name__,
            " (record tenant differs from the process tenant; the chain writer refused it)"
            if mismatch else "",
        )
        if strict:
            raise AuditWriteFailed(f"{event_type}: chain write did not commit ({type(exc).__name__})") from exc


try:  # the console always has FastAPI; a bare import of this module may not
    from fastapi import HTTPException as _HTTPException
except Exception:  # noqa: BLE001  # pragma: no cover
    _HTTPException = None  # type: ignore[assignment]

#: What the operator is told. A mutation emitter is called after the change in
#: most routes, so this must not claim that nothing happened.
_AUDIT_REFUSAL_DETAIL = (
    "The action could not be recorded in the audit log, so the request was refused. "
    "Check the audit chain of this tenant before retrying."
)

if _HTTPException is not None:
    class AuditWriteFailed(_HTTPException, RuntimeError):  # type: ignore[misc,valid-type]
        """A required audit write did not commit.

        Round 3 (R3-NEW-8): it is an ``HTTPException`` with status 503, so a
        route that does not handle it answers 503 instead of 200 - the mutation
        emitters are strict by default and there are ~270 call sites, none of
        which had to change. It stays a ``RuntimeError`` for the callers that
        catch it as one.
        """

        def __init__(self, reason: str = "") -> None:
            _HTTPException.__init__(self, status_code=503, detail=_AUDIT_REFUSAL_DETAIL)
            self.reason = reason
            self.args = (reason,)

        def __str__(self) -> str:
            return self.reason
else:  # pragma: no cover
    class AuditWriteFailed(RuntimeError):  # type: ignore[no-redef]
        """A required audit write did not commit."""

        status_code = 503
        detail = _AUDIT_REFUSAL_DETAIL

        def __init__(self, reason: str = "") -> None:
            super().__init__(reason)
            self.reason = reason


def session_started(
    *,
    tenant_id: str,
    token_fingerprint: str,
    sid_fingerprint: str,
    user_agent: str | None = None,
) -> None:
    _emit(
        "console.session_started",
        tenant_id=tenant_id,
        details={
            "tenant_id":         tenant_id,
            "token_fingerprint": token_fingerprint,
            "sid_fingerprint":   sid_fingerprint,
            "user_agent_class":  classify_user_agent(user_agent),
        },
        severity="INFO",
    )


def session_ended(
    *,
    tenant_id: str,
    sid_fingerprint: str,
    reason: str,
) -> None:
    _emit(
        "console.session_ended",
        tenant_id=tenant_id,
        details={
            "sid_fingerprint": sid_fingerprint,
            "reason":          reason,
            "tenant_id":       tenant_id,
        },
        severity="INFO",
    )


def action_performed(
    *,
    tenant_id: str,
    sid_fingerprint: str,
    action: str,
    target_kind: str,
    target_id: str,
    run_id: str | None = None,
    step_id: str | None = None,
    trigger: str | None = None,
    strict: bool = False,
    mode: str | None = None,
    bound: str | None = None,
) -> None:
    """One emit per successful mutation. Audit details are curated;
    NEVER include the cleartext memory body, persona JSON or tool
    impl source.

    Best-effort by default (R3-NEW-8 decision): most routes call this AFTER the
    change, so a 503 on a failed write would report failure for an action that
    already ran, and ~270 call sites would turn any chain hiccup into one. A lost
    record is not silent, though: ``_emit`` logs it at ERROR level with the cause
    (``AuditTenantMismatch`` for a session whose tenant differs from the process
    tenant). The real fix is a tenant context on the chain writer (needs an ADR).
    ``strict=True`` is for audit-FIRST callers that refuse the action instead."""
    details: dict[str, Any] = {
        "action":          action,
        "target_kind":     target_kind,
        "target_id":       target_id,
        "sid_fingerprint": sid_fingerprint,
        "tenant_id":       tenant_id,
    }
    if run_id is not None:
        details["run_id"] = run_id
    if step_id is not None:
        details["step_id"] = step_id
    if trigger is not None:
        details["trigger"] = trigger
    if mode is not None:
        details["mode"] = mode
    if bound is not None:
        details["bound"] = bound
    _emit(
        "console.action_performed",
        tenant_id=tenant_id,
        details=details,
        severity="INFO",
        strict=strict,
    )


def ide_autonomy(*, tenant_id: str, sid_fingerprint: str, chat_sid: str, report: dict[str, Any]) -> None:
    """ADR-2369: the person armed autonomous IDE control for a chat, or it ended (``ide_bridge.autonomy_report`` validated it)."""
    event = "ide.autonomy.armed" if report["event"] == "armed" else "ide.autonomy.disarmed"
    details: dict[str, Any] = {"tenant_id": tenant_id, "sid_fingerprint": sid_fingerprint, "target_id": chat_sid,
                               "level": report["level"], "window": report["window"]}
    details.update({"minutes": report["minutes"]} if event == "ide.autonomy.armed" else {"reason": report["reason"]})
    _emit(event, tenant_id=tenant_id, details=details, severity="WARNING" if event == "ide.autonomy.armed" else "INFO")


def ide_autonomy_refused(*, tenant_id: str, sid_fingerprint: str, chat_sid: str, action: str, bound: str) -> None:
    """ADR-2369: the IDE refused an action under an absolute bound - no autonomy level lifts it."""
    _emit("ide.autonomy.refused", tenant_id=tenant_id, severity="WARNING",
          details={"tenant_id": tenant_id, "sid_fingerprint": sid_fingerprint, "target_id": chat_sid, "action": action,
                   "bound": bound})


def action_denied(
    *,
    tenant_id: str,
    sid_fingerprint: str,
    action: str,
    target_kind: str,
    target_id: str,
    reason: str,
    run_id: str | None = None,
) -> None:
    """Emit when an action is blocked by policy (consent gate, zone check, etc.)."""
    details: dict[str, Any] = {
        "action":          action,
        "target_kind":     target_kind,
        "target_id":       target_id,
        "sid_fingerprint": sid_fingerprint,
        "tenant_id":       tenant_id,
        "reason":          reason,
    }
    if run_id is not None:
        details["run_id"] = run_id
    _emit(
        "console.action_denied",
        tenant_id=tenant_id,
        details=details,
        severity="WARNING",
    )


def action_failed(
    *,
    tenant_id: str,
    sid_fingerprint: str,
    action: str,
    target_kind: str,
    target_id: str,
    reason: str,
    run_id: str | None = None,
) -> None:
    details: dict[str, Any] = {
        "action":          action,
        "target_kind":     target_kind,
        "target_id":       target_id,
        "sid_fingerprint": sid_fingerprint,
        "tenant_id":       tenant_id,
        "reason":          reason,
    }
    if run_id is not None:
        details["run_id"] = run_id
    _emit(
        "console.action_failed",
        tenant_id=tenant_id,
        details=details,
        severity="WARNING",
    )


def forge_run_started(*, tenant_id: str, run_id: str, run_kind: str) -> None:
    """ADR-2253: a forge run began. Metadata only - never the request."""
    _emit("forge_run.started", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "run_id": run_id, "run_kind": run_kind})


def forge_run_finished(*, tenant_id: str, run_id: str, run_kind: str, status: str,
                       artifact_kind: str = "", artifact_id: str = "", event_count: int = 0,
                       truncated: bool = False) -> None:
    """ADR-2253: a forge run ended (success or failed). Counts and ids only."""
    _emit("forge_run.finished", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "run_id": run_id, "run_kind": run_kind, "status": status,
                   "artifact_kind": artifact_kind, "artifact_id": artifact_id,
                   "event_count": int(event_count), "truncated": bool(truncated)})


def forge_intake_item(*, tenant_id: str, report: dict, run_id: str = "") -> None:
    """ADR-2254: one record per analysed attachment. ``report`` is an ``ItemReport.to_dict()`` - closed codes, counts and a hash
    prefix; it carries no file name and no cell value, and this function copies only the fields below."""
    verdict = report.get("verdict")
    event = {"admitted": "forge_intake.item_admitted", "admitted_redacted": "forge_intake.item_redacted"}.get(
        verdict, "forge_intake.item_refused")
    details = {
        "tenant_id": tenant_id, "item_id": str(report.get("item_id", ""))[:40], "kind": "tabular",
        "format": str(report.get("fmt", "")), "data_class": str(report.get("data_class", "")),
        "size_bytes": int(report.get("size_bytes") or 0), "sha256_prefix": str(report.get("sha256_prefix", "")),
        "pii_kinds_count": sum(int(v) for v in (report.get("pii_kinds") or {}).values()),
        "columns": int(report.get("columns") or 0), "reason_code": str(report.get("reason_code", "")),
    }
    if run_id:
        details["run_id"] = run_id
    _emit(event, tenant_id=tenant_id, details=details, severity="WARNING" if event.endswith("refused") else None)


def nav_index_built(*, tenant_id: str, kb_key: str, entities: int, anchors: int, skipped: int,
                    duration_ms: int, outcome: str) -> None:
    """ADR-2352: one record per anchor-index build. Best-effort - the index is derived and rebuildable, so a
    refused chain write is logged as an ERROR line and the build is still served. ``outcome``: ok | truncated |
    error. No path, title or entity id."""
    _emit("kb.nav_index_built", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "kb_key": kb_key, "entities": int(entities), "anchors": int(anchors),
                   "skipped": int(skipped), "duration_ms": int(duration_ms), "outcome": outcome})


def nav_repo_map_changed(*, tenant_id: str, entries: int, outcome: str) -> None:
    """ADR-2352: the tenant's IDE repo map was replaced. AUDIT-FIRST (``strict=True``): raises
    :class:`AuditWriteFailed` (HTTP 503) when the record does not commit, and the caller then leaves the file
    unchanged. Only the entry count - never a name or a remote."""
    _emit("kb.nav_repo_map_changed", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "entries": int(entries), "outcome": outcome}, strict=True)


def workflow_attachment_uploaded(*, tenant_id: str, wid: str, att_id: str, size_bytes: int, mime: str,
                                 sha256_prefix: str, sid_fingerprint: str) -> None:
    """CONCEPT-0115: one record per stored workflow attachment. Ids, size, a closed mime shape and a
    hash prefix only - never the file name or any content."""
    _emit("workflow.attachment_uploaded", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "att_id": att_id, "size_bytes": int(size_bytes),
                   "mime": mime, "sha256_prefix": sha256_prefix, "sid_fingerprint": sid_fingerprint},
          strict=True)


def workflow_attachment_deleted(*, tenant_id: str, wid: str, att_id: str, sid_fingerprint: str,
                                reason_code: str = "operator") -> None:
    _emit("workflow.attachment_deleted", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "att_id": att_id,
                   "sid_fingerprint": sid_fingerprint, "reason_code": reason_code},
          strict=True)


def workflow_attachment_snapshot(*, tenant_id: str, wid: str, rid: str, att_id: str, size_bytes: int,
                                 sha256_prefix: str, method: str = "link") -> None:
    """One record per attachment frozen for a run. ``method`` is closed: ``link`` (a hard link of
    the store file, no disk used) or ``copy`` (the filesystem refused a link)."""
    _emit("workflow.attachment_snapshot", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "rid": rid, "att_id": att_id,
                   "size_bytes": int(size_bytes), "sha256_prefix": sha256_prefix,
                   "method": method if method in ("link", "copy") else "copy"})


def workflow_attachment_refused(*, tenant_id: str, wid: str, att_id: str, reason_code: str,
                                sid_fingerprint: str = "") -> None:
    """A referenced attachment was refused before any spawn (missing, changed, foreign, unreadable)."""
    _emit("workflow.attachment_refused", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "att_id": att_id[:40],
                   "reason_code": reason_code, "sid_fingerprint": sid_fingerprint})


def workflow_readiness_checked(*, tenant_id: str, wid: str, ready: bool, failing: int, unmeasured: int,
                               elapsed_ms: int, sid_fingerprint: str = "") -> None:
    """ADR-2275: one record per readiness report served. Counts and a flag only (the check is
    synthetic, and the record says so); never YAML text, node ids or user text."""
    _emit("workflow.readiness_checked", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "ready": bool(ready), "failing": int(failing),
                   "unmeasured": int(unmeasured), "elapsed_ms": int(elapsed_ms), "synthetic": True,
                   "sid_fingerprint": sid_fingerprint})


DESIGN_REPAIR_CODES = ("yaml_regenerated", "field_added", "node_replaced")


def workflow_design_repaired(*, tenant_id: str, wid: str, code: str, count: int) -> None:
    """ADR-2275: the designer rewrote a draft after a validator error. ``code`` is a closed set."""
    _emit("workflow.design_repaired", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid,
                   "code": code if code in DESIGN_REPAIR_CODES else "yaml_regenerated", "count": int(count)})


def workflow_ready_overridden(*, tenant_id: str, wid: str, reason_len: int, failing: int,
                              sid_fingerprint: str = "") -> None:
    """ADR-2275: the operator marked a draft ready past a failing readiness report. The reason's
    LENGTH is recorded, never its text."""
    _emit("workflow.ready_overridden", tenant_id=tenant_id,
          details={"tenant_id": tenant_id, "wid": wid, "reason_len": int(reason_len),
                   "failing": int(failing), "sid_fingerprint": sid_fingerprint}, severity="WARNING",
          strict=True)


def session_denied(
    *,
    reason: str,
    tenant_id: str | None = None,
    token_fingerprint: str | None = None,
    user_agent: str | None = None,
) -> None:
    details: dict[str, Any] = {
        "reason":           reason,
        "user_agent_class": classify_user_agent(user_agent),
    }
    if token_fingerprint is not None:
        details["token_fingerprint"] = token_fingerprint
    _emit(
        "console.session_denied",
        tenant_id=tenant_id,
        details=details,
        severity="WARNING",
    )


def execution_context(
    *,
    turn_id: str,
    session_id: str,
    tenant_id: str,
    engine_id: str,
    model_source: str,
    model_name: str,
    delegation_mode: str,
    duration_ms: int,
    exit_code: int,
    acs_run_id: str | None = None,
    tde_router_decision: str | None = None,
    tokens_input: int | None = None,
    tokens_output: int | None = None,
    tool_calls_count: int = 0,
    started_at: str | None = None,
    completed_at: str | None = None,
    turn_number: int = -1,
) -> None:
    """Emit execution context for every turn — L16 compliance (ADR-0248).

    Captures engine, model, delegation, and performance metadata for every OS
    turn across all engines (Claude Code, ACS, TDE). Used for:
      - Performance analytics (avg duration per engine/model)
      - Audit trail (who used which engine/model)
      - Cost estimation (tokens × model pricing)
      - Debugging (failures tagged with engine/exit_code)

    Args:
        turn_id: Unique turn identifier (uuid or turn_key)
        session_id: Chat session identifier (sid or chat_key)
        tenant_id: Tenant ID for audit correlation
        engine_id: Engine used (claude_code | acs | tde)
        model_source: Model source (claude | openrouter | …)
        model_name: Normalized model name (e.g. "claude-3-5-sonnet")
        delegation_mode: How turn was delegated (native | acs | tde | fallback)
        duration_ms: Wall-clock milliseconds from start to completion
        exit_code: 0 (success) or non-zero (error)
        acs_run_id: ACS run UUID if delegated to ACS
        tde_router_decision: TDE router decision log if TDE used
        tokens_input: Input tokens consumed (if available)
        tokens_output: Output tokens produced (if available)
        tool_calls_count: Number of tool invocations
        started_at: RFC 3339 timestamp when turn started
        completed_at: RFC 3339 timestamp when turn completed
        turn_number: 0-indexed turn number in session
    """
    details: dict[str, Any] = {
        "turn_id":           turn_id,
        "session_id":        session_id,
        "tenant_id":         tenant_id,
        "engine_id":         engine_id,
        "model_source":      model_source,
        "model_name":        model_name,
        "delegation_mode":   delegation_mode,
        "duration_ms":       duration_ms,
        "exit_code":         exit_code,
        "tool_calls_count":  tool_calls_count,
    }
    if acs_run_id is not None:
        details["acs_run_id"] = acs_run_id
    if tde_router_decision is not None:
        details["tde_router_decision"] = tde_router_decision
    if tokens_input is not None:
        details["tokens_input"] = tokens_input
    if tokens_output is not None:
        details["tokens_output"] = tokens_output
    if started_at is not None:
        details["started_at"] = started_at
    if completed_at is not None:
        details["completed_at"] = completed_at
    if turn_number >= 0:
        details["turn_number"] = turn_number

    _emit(
        "console.execution_context",
        tenant_id=tenant_id,
        details=details,
        severity="INFO",
    )


def panel_created(
    *,
    tenant_id: str,
    panel_id: str,
    title: str,
    nav_group: str,
    icon: str,
    sid_fingerprint: str,
    created_by: str,
) -> None:
    """Emit when a panel is created (ADR-0366 + ADR-0299).

    Args:
        panel_id: Stable panel identifier
        title: Panel title (from HTML or user input)
        nav_group: Nav sidebar group ("ai" | "build" | etc.)
        icon: Icon name ("Sparkles" | etc.)
        created_by: "ai" (from chat worker) or operator fingerprint
    """
    _emit(
        "console.panel_created",
        tenant_id=tenant_id,
        details={
            "panel_id": panel_id,
            # Length only — the title is free text (see the allowlist).
            "title_len": len(title or ""),
            "nav_group": nav_group,
            "icon": icon,
            "tenant_id": tenant_id,
            "sid_fingerprint": sid_fingerprint,
            "created_by": created_by,
        },
        severity="INFO",
        strict=True,
    )


def panel_deleted(
    *,
    tenant_id: str,
    panel_id: str,
    sid_fingerprint: str,
    deleted_by: str,
) -> None:
    """Emit when a panel is deleted (ADR-0366 + ADR-0299)."""
    _emit(
        "console.panel_deleted",
        tenant_id=tenant_id,
        details={
            "panel_id": panel_id,
            "tenant_id": tenant_id,
            "sid_fingerprint": sid_fingerprint,
            "deleted_by": deleted_by,
        },
        severity="INFO",
        strict=True,
    )


def system_event(
    *,
    tenant_id: str | None,
    event: str,
    details: dict[str, Any],
    severity: str = "INFO",
) -> None:
    """Generic background/system event emitter for callers that don't have
    their own dedicated wrapper (e.g. routes/models.py's periodic model-
    catalog refresh). ``event`` is the free-form event_type string; unlike
    the named wrappers above it has no entry in _ALLOWED_FIELDS, so _emit()
    skips the field-allowlist check for it (still subject to
    _FORBIDDEN_FIELDS)."""
    _emit(
        event,
        tenant_id=tenant_id,
        details=details,
        severity=severity,
    )


def emit_audit(event_type: str, details: dict[str, Any]) -> None:
    """Positional form of :func:`system_event` for routes that carry the
    tenant inside ``details`` (``routes/plugin_upload.py``,
    ``routes/skills_v2.py``). Both imported this name before it existed; the
    import in plugin_upload made the whole console app unimportable, which
    removes ``/console`` and every ``/v1/console/*`` route on the next boot."""
    system_event(
        tenant_id=details.get("tenant_id"),
        event=event_type,
        details=details,
    )
