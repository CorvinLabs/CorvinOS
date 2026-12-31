"""Structured security events with optional sha256 hash-chain.

Every event is a JSON object with these stable fields:

    ts          (float)  unix epoch seconds
    event_type  (str)    one of EVENT_SEVERITY's keys (or any string;
                         unknown types default to severity INFO)
    severity    (str)    INFO | WARNING | ERROR | CRITICAL
    run_id      (str)    optional — empty when not tied to a specific run
    tool        (str)    optional — tool name when applicable
    details     (object) free-form, event-specific

When ``hash_chain=True`` (the default), each record additionally carries:

    prev_hash   (str)    the ``hash`` of the previous record (or "" for the
                         first chain entry)
    hash        (str)    sha256(prev_hash || canonical_record_json)[:16]

Tampering with any field of a record, or removing/inserting a record,
breaks the chain at that point and ``verify_chain`` reports the offset —
**but only for append-time / partial tampering.** The hash is keyless
``sha256``, so a writer-capable attacker who edits a record AND recomputes
every subsequent hash produces a chain that ``verify_chain`` still accepts.
Full-rewrite resistance requires the ADR-0137 external anchor (keyed MAC /
NBAC genesis / TSA), which is verified separately. Do not rely on this
self-verification alone as tamper-evidence against an attacker with write
access to the chain file.
"""
from __future__ import annotations

import collections
import fcntl
import hashlib
import errno
import heapq
import hmac
import json
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

# 2026-08-03, reported live: a real Windows install's audit.jsonl accumulated
# 1092 scattered hash-chain breaks over its history and eventually hit a
# hard, non-recoverable boot failure (ADR-0232/0233 tripwire, no override —
# core/compliance/corvin_compliance_reports/tripwire.py). Root cause: this
# module's cross-process write lock is `fcntl.flock()`, and forge's own
# Windows compat shim (forge/_wincompat.py, installed before any forge
# submodule's `import fcntl` runs) intentionally degrades flock/lockf to a
# NO-OP on Windows — correct for forge's REGISTRY files (single-host,
# already atomic via temp-file+rename per that shim's own docstring), but
# that assumption does not hold here: the lock below exists BECAUSE
# voice-adapter and forge-MCP-server are different PROCESSES writing the
# same chain — exactly the "cross-process advisory locks" case the shim's
# docstring waves off as "a Linux multi-process-deployment concern". That
# dismissal is wrong for CorvinOS specifically: adapter + console + N
# bridge daemons are separate processes on every platform, Windows
# included, so multi-process is the NORMAL case here, not an edge one.
# With no real lock, two racing processes can both read the same
# `prev_hash` and both append a record claiming to follow it — a
# hash-chain fork that manifests as exactly the observed scattered,
# intermittent corruption, permanent because the chain is append-only.
#
# Fixed with real Windows locking via msvcrt.locking() for this one
# security-critical section, instead of relying on the (correctly) inert
# fcntl shim. msvcrt has no whole-file or shared/exclusive distinction like
# flock — the portable fix locks a single, well-known byte as a pure mutex
# indicator: every writer/reader locks that SAME byte before touching the
# file, regardless of where the real read/append happens, which correctly
# serializes access. Operates on the raw fd via os.lseek (not the buffered
# TextIOWrapper's own seek) so it is unaffected by the file being opened in
# append mode. Locking a byte beyond the current EOF is well-defined Windows
# behaviour and the standard basis for this exact cross-platform idiom.
#
# 2026-08-06, reported live (Discord, CLAG L22.engine_spawn): that sentinel
# byte must NOT be offset 0. Unlike POSIX flock, Windows LockFile ranges are
# MANDATORY and enforced per-HANDLE, not per-process — a locked byte is
# unreadable even by the process that locked it, through any other handle.
# write_event() takes this lock on its append handle and then calls
# _last_hash(path), which opens the chain a SECOND time and scans it in
# _TAIL_BLOCK (8 KiB) blocks from the end. On a chain smaller than one block
# that scan starts at offset 0 — i.e. straight into our own lock —
# and fails with ERROR_LOCK_VIOLATION → PermissionError [Errno 13].
# Symptom: after the very first record (size==0 short-circuits the scan) NO
# hash-chained write ever succeeds again; only hash_chain=False events land,
# and CLAG fail-closes every engine spawn with `audit_write_failed`. The same
# collision hits audit_health_check(), whose verify_chain() re-read under the
# read lock surfaced as `verify_errored / PermissionError`. Note this is NOT
# the read-only-attribute failure fixed in 0.10.112 (that one is a genuine
# os.open EACCES); the retry added there cannot help, because this
# PermissionError is raised by the read inside _last_hash, not by os.open.
# So: lock a byte far past any plausible EOF, where it can never overlap a
# real record. Every participant derives it from the same constant, so the
# cross-process mutex the lock exists for is fully preserved.
#
# Branches on msvcrt's IMPORTABILITY, not sys.platform, and checks it at
# call time rather than gating the def at module-import time — the module
# only exists on a real Windows Python build, so this is equivalent in
# production, but it also means a test can monkeypatch the module-level
# `msvcrt` name (e.g. a fake module) to exercise the Windows branch on any
# platform, instead of needing an import-time reload.
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


# Offset of the Windows mutex sentinel byte: 1 TiB, i.e. past the EOF of any
# audit chain that could exist (the rotation threshold is orders of magnitude
# below this). Locking beyond EOF is legal and does not extend the file.
_LOCK_SENTINEL_OFFSET = 1 << 40


def _win_blocking_flock() -> bool:
    """True when ``fcntl`` is a Corvin Windows shim whose ``flock`` is a real,
    blocking ``LockFileEx`` on the same 1 TiB sentinel byte.

    ``msvcrt.locking(LK_LOCK)`` is NOT a blocking lock: it retries once per
    SECOND and raises ``OSError`` (EDEADLOCK) after 10 attempts. Every contended
    audit write therefore stalled >= 1 s, and one that waited > 10 s was lost
    (``write_event`` raised). Prefer the shim; msvcrt stays the fallback.
    """
    # Both sys.modules shims (corvin_core/_wincompat.py, forge/_wincompat.py)
    # install the same LockFileEx-backed ``_win_flock``.
    return getattr(getattr(fcntl, "flock", None), "__name__", "") == "_win_flock"


def _lock_chain(fh, shared: bool = False) -> None:
    if msvcrt is not None:
        if _win_blocking_flock():
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            return
        fd = fh.fileno()
        saved = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, _LOCK_SENTINEL_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        finally:
            os.lseek(fd, saved, os.SEEK_SET)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)


def _unlock_chain(fh) -> None:
    if msvcrt is not None:
        if _win_blocking_flock():
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return
        fd = fh.fileno()
        saved = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, _LOCK_SENTINEL_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.lseek(fd, saved, os.SEEK_SET)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


EVENT_SEVERITY: dict[str, str] = {
    # A mandatory plugin (state.MANDATORY_PLUGINS) was not switched off or removed
    "plugin.disable_denied": "WARNING",
    "plugin.uninstall_denied": "WARNING",
    # Mail & Calendar (core/mail/audit.py): ids and counts, never addresses or text
    "mail.account_added": "INFO",
    "mail.account_removed": "INFO",
    "mail.agent_searched": "INFO",
    "mail.agent_read": "INFO",
    "mail.message_moved": "INFO",
    "mail.attachment_saved": "INFO",
    "mail.draft_saved": "INFO",
    "mail.draft_deleted": "INFO",
    "mail.send_requested": "INFO",
    "mail.sent": "INFO",
    "mail.send_failed": "WARNING",
    "mail.send_refused": "WARNING",
    "mail.event_saved": "INFO",
    "mail.event_deleted": "INFO",
    "mail.calendar_subscribed": "INFO",
    "mail.calendar_unsubscribed": "INFO",
    # ── Slides (Marketplace plugin `slides`, core/slides) — metadata only ───
    "slides.deck_created": "INFO",
    "slides.deck_deleted": "INFO",
    "slides.deck_imported": "INFO",
    "slides.ops_applied": "INFO",
    "slides.op_refused": "WARNING",
    "slides.undone": "INFO",
    "slides.exported": "INFO",
    "slides.narration_requested": "INFO",
    "slides.narration_refused": "WARNING",
    # ADR-2092 — L5 routing loop (delegation_policy.route_and_record + monitoring/)
    "routing.phase2_decision":   "INFO",
    "routing.phase2_refused":    "INFO",
    # ADR-0251 D2 — a hook answered an engine/route outside the permitted set
    # (delegation_policy._resolve_worker_engine / _resolve_delegation_route): refused
    "plugin.extension_engine_refused": "WARNING",
    "plugin.extension_route_refused":  "WARNING",
    # Plugin-Builder development workflow (core/plugins/plugin_builder/v2_integration.py)
    "plugin_builder.development": "INFO",
    "plugin_builder.build": "INFO",
    "plugin_builder.scaffold": "INFO",
    "routing.rollback_triggered": "WARNING",
    "routing.rollback_reset":    "INFO",
    # compensating record: the reset record committed, the state write failed (still tripped)
    "routing.rollback_reset_not_applied": "WARNING",
    # the judge could not take the per-tenant rollback lock: tenant held tripped (fail-closed)
    "routing.rollback_unverified": "WARNING",
    # an unverified hold released: the lock works again and a judged window found no trip
    "routing.rollback_hold_released": "INFO",
    # ADR-2253 - one record when a forge run (skill/tool/plugin/layer) starts and one when it finishes.
    "forge_run.started":         "INFO",
    "forge_run.finished":        "INFO",
    # ADR-2254 - one record per attachment the Forge intake analysed. item_enriched is NOT registered: nothing emits it yet.
    "forge_intake.item_admitted": "INFO",
    "forge_intake.item_redacted": "INFO",
    "forge_intake.item_refused":  "WARNING",
    # CONCEPT-0115 / ADR-2270 - workflow attachment store (console/corvin_console/audit.py::workflow_attachment_*).
    "workflow.attachment_uploaded": "INFO",
    "workflow.attachment_deleted":  "INFO",
    "workflow.attachment_snapshot": "INFO",
    "workflow.attachment_refused":  "WARNING",
    # WFB-R1-09 - a DAG-engine (corvin_workflows ClaudeCliEngine) spawn refused by the pre-spawn
    # gates (L44 / L34 / L35 / capability). Metadata only: no prompt text, no refusal wording.
    "workflow.spawn_refused":       "WARNING",
    "workflow.node_model_resolved": "INFO",
    # ADR-2275 - workflow readiness gate (console/corvin_console/audit.py::workflow_readiness_*,
    # workflow_design_repaired). Scalars only: no YAML text, no user text, no node ids.
    "workflow.readiness_checked":   "INFO",
    "workflow.design_repaired":     "INFO",
    "workflow.ready_overridden":    "WARNING",
    # ADR-2276 - the peer_agent DAG node (core/workflows/corvin_workflows/peer_gate.py). Scalars only:
    # no instruction text, no peer answer, no instance ids beyond the pinned one.
    "workflow.peer_delegated":        "INFO",
    "workflow.peer_completed":        "INFO",
    "workflow.peer_refused":          "WARNING",
    "workflow.peer_outcome_unknown":  "WARNING",
    # registry lifecycle (past-tense canonical names, emitted by registry.py)
    "tool.created":              "INFO",
    "tool.deleted":              "INFO",
    "tool.promoted":             "INFO",
    # security: secrets guard (runner.py — tool with meta.secrets + use_sandbox=False)
    "forge.secrets_no_sandbox":  "WARNING",
    "tool.tamper_detected":      "WARNING",
    # policy enforcement
    "policy.import_denied":      "WARNING",
    "policy.namespace_denied":   "WARNING",
    "policy.budget_clamped":     "INFO",
    "acl.persona_denied":        "WARNING",
    # capability/persona gate (layer 9 — cross-persona forge access)
    "tool.namespace_denied":     "WARNING",
    "skill.namespace_denied":    "WARNING",
    "policy.reloaded":           "INFO",
    "policy.reload_failed":      "ERROR",
    # runtime guardrails
    "rate_limit.exceeded":       "WARNING",
    "circuit_breaker.rejected":  "WARNING",
    "circuit_breaker.opened":    "WARNING",
    "circuit_breaker.half_open": "INFO",
    "circuit_breaker.closed":    "INFO",
    # other
    "permission.denied":         "WARNING",
    "secret.redacted":           "INFO",
    "budget.exceeded":           "WARNING",
    # layer 16 v3 — secret vault (capability-style injection)
    "tool.secrets_injected":     "INFO",
    "acl.persona_secret_denied": "WARNING",
    "secret.vault_missing":      "WARNING",
    "secret.vault_malformed":    "ERROR",
    # integrity
    "audit.integrity_violation": "CRITICAL",
    # R4 — chain-convergence seam. Emitted ONCE into the canonical chain when a
    # writer that used to resolve a different file for the same tenant scope
    # starts writing here; names the superseded chain's path key, its final tail
    # hash and its record count so an auditor following the canonical chain can
    # reach the historical file and verify it. Never a merge, never a rewrite —
    # the chains are append-only.
    "audit.chain_supersedes":    "WARNING",
    # ADR-2058 — operator acknowledgement that the anchored chain was LOST (no
    # backup of its tail survives). First record of the fresh chain; names the
    # lost chain by genesis + last anchored tail from the out-of-tree identity
    # record. Written only by forge.chain_loss — never by a boot path.
    "audit.chain_loss_acknowledged": "CRITICAL",
    # Layer 34 — Data classification + flow guard (ADR-0042)
    "data_flow.approved":        "INFO",
    "orchestration.batch_completed": "INFO",
    "data_flow.blocked":         "CRITICAL",
    # T-0226 / ADR-2268 — boot report: a tenant's engine_compliance relabels a bundled
    # US-cloud engine as a safer place; L34 refuses that tenant's spawns until fixed.
    "data_flow.relabel_rejected": "WARNING",
    # T-0221 / ADR-2268 — a turn L34 would refuse ran on the operator's sensitive provider
    # (INFO), or the route was available and the turn was refused anyway (WARNING).
    "data_flow.rerouted": "INFO",
    "data_flow.reroute_refused": "WARNING",
    # Layer 35 — Network egress lockdown (ADR-0043)
    # ADR-0167 M1 — Entangled License Ratchet integration
    "egress.approved":           "INFO",
    "egress.blocked":            "CRITICAL",
    "egress.policy_disabled":    "WARNING",
    "egress.preset_loaded":      "INFO",
    "egress.ratchet_decision":   "INFO",     # M1: ratchet-derived policy decision
    "egress.ratchet_committed":  "INFO",     # M1: commitment hash written to chain
    # Layer 36 — GDPR Art. 17 erasure orchestrator (ADR-0045)
    "erasure.requested":         "WARNING",
    "erasure.applied":           "INFO",
    "erasure.skipped":           "INFO",
    "erasure.failed":            "CRITICAL",
    "erasure.completed":         "WARNING",
    # Layer 37 — Audit-at-rest encryption + retention (ADR-0044)
    "audit.rotation_link":          "INFO",
    "audit.rotation_started":       "INFO",
    "audit.rotation_failed":        "CRITICAL",
    "audit.segment_sealed":         "INFO",
    "audit.segment_retired":        "INFO",
    "audit.unseal_requested":       "WARNING",
    "audit.segment_timestamped":    "INFO",     # RFC 3161 TSA timestamp applied — non-fatal
    "audit.tsa_request_failed":     "WARNING",  # TSA unavailable — non-fatal by design (CLAUDE.md)
    # session lifecycle (layer 8 — /new /clear /reset and the daily timeout sweep)
    "session.reset":             "INFO",
    "session.timeout":           "INFO",
    # path_gate hook (layer 10 — direct-FS-write protection on forge/skill-forge workspaces)
    "path_gate.denied":          "WARNING",
    # ADR-0109 M6 — engine-trace: tool call annotated with ACS worker context.
    # Allowed fields: tool_name, worker_id, run_id, decision, tenant_id.
    # Forbidden: tool input params, output content, file paths.
    "forge.tool_executed":       "INFO",
    "forge.tool_rejected":       "WARNING",
    # path_gate AST gate — LLM-generated Python code execution (layer 10 extension)
    # Metadata only: language, outcome, blocked_reason. Never code content.
    "code.exec_attempt":         "INFO",
    "code.exec_blocked":         "WARNING",
    # layer-16 v2 — network-sharing audit (visibility for browser/research personas)
    "tool.network_share":        "INFO",
    # layer-16 v2 — PIN-elevation lifecycle (E)
    "auth.elevation_grant":      "INFO",
    "auth.elevation_revoke":     "INFO",
    "auth.elevation_required":   "WARNING",
    # STT layer (engine-agnostic speech-to-text — voice notes from bridges)
    "voice.transcribed":         "INFO",
    "voice.transcribe_failed":   "WARNING",
    # ADR-0008 — bridges runtime state migration (in-repo → ~/.corvin/bridges/)
    "bridges.path_migrated":     "INFO",
    # ADR-0012 — large-data snapshot layer (data-locality + PII redaction)
    "data.registered":           "INFO",
    "data.snapshot_generated":   "INFO",
    "data.pii_detected":         "INFO",
    "data.unregistered":         "INFO",
    "data.policy_violated":      "WARNING",
    "data.snapshot_oversized":   "WARNING",
    # ADR-0023 Layer 32 — strict-anonymisation snapshot mode.
    # Metadata only — no field names, no values, no regex hits in
    # clear. Per-event allow-list in corvin_data/mcp_handlers.py.
    "data.strict_anonymisation_applied":     "INFO",
    "data.anonymisation_rejected_pii_leak":  "WARNING",
    # ADR-0013 — compute-worker plugin (out-of-LLM-loop iteration driver)
    "compute.run_started":         "INFO",
    "compute.iteration_completed": "INFO",
    "compute.run_terminal":        "INFO",
    "compute.run_failed":          "WARNING",
    "compute.worker_unreachable":  "WARNING",
    "compute.run_recovering":      "INFO",
    # ADR-0026 — Compute Fabric (fabric backends, Oracle, parallel, datasource adapters)
    # Metadata only — parameter values, weights, training data, Oracle output NEVER in chain.
    # steering_keys carries key NAMES only, never direction/magnitude.
    "compute.backend_session_started":  "INFO",
    "compute.epoch_completed":          "INFO",
    "compute.oracle_steer_applied":     "INFO",
    "compute.oracle_subprocess_failed": "WARNING",
    "compute.shard_completed":          "INFO",
    "compute.aggregation_completed":    "INFO",
    "compute.backend_plugin_enabled":   "INFO",
    "compute.backend_plugin_disabled":  "INFO",
    "compute.checkpoint_written":       "INFO",
    "compute.artifact_registered":      "INFO",
    "compute.resource_slot_denied":     "WARNING",
    # ADR-0099 — Anthropic Batch API compute backend.
    # Metadata only — no prompt text, no inference output, no batch content.
    "compute.batch_submitted":     "INFO",
    "compute.batch_completed":     "INFO",
    "compute.batch_partial":       "WARNING",
    "compute.batch_cancelled":     "INFO",
    "compute.batch_gate_blocked":  "WARNING",
    "compute.batch_api_error":     "ERROR",
    "compute.batch_fallback":      "INFO",
    # ADR-0026 Section D — DataSourceAdapter system.
    # Metadata only — credentials, raw data, raw watermark values NEVER in chain.
    # watermark fields are sha256[:8] hashes, never raw values.
    "datasource.registered":            "INFO",
    # RAG provider lifecycle + queries (console custom_provider / rag routes,
    # bridges/shared/rag_audit_events.py). Content-free: ids, counts, closed enums.
    "rag.provider_created":             "INFO",
    "rag.provider_failed":              "WARNING",
    "rag.query_executed":               "INFO",
    "rag.query_blocked":                "WARNING",
    "datasource.schema_refreshed":      "INFO",
    "datasource.connection_tested":     "INFO",
    "datasource.connection_failed":     "WARNING",
    "datasource.watermark_advanced":    "INFO",
    "datasource.residency_violation":   "WARNING",
    "datasource.pii_detected":          "INFO",
    "datasource.adapter_enabled":       "INFO",
    "datasource.adapter_disabled":      "INFO",
    "datasource.preview_generated":     "INFO",
    "datasource.unregistered":          "INFO",
    # ADR-0014 — admin-UI plugin (operator-facing web console)
    "admin.session_started":       "INFO",
    "admin.session_ended":         "INFO",
    "admin.session_denied":        "WARNING",
    "admin.action_performed":      "INFO",
    "admin.action_failed":         "WARNING",
    "admin.export_generated":      "INFO",
    # ADR-0015 — corvin-console plugin (owner-self-service web UI)
    "console.session_started":          "INFO",
    "console.session_ended":            "INFO",
    "console.session_denied":           "WARNING",
    # Review SRF-1 — DNS-rebinding guard (corvin_console/host_guard.py, whatsapp daemon)
    "http.host_rejected":               "WARNING",
    "console.action_performed":         "INFO",
    # ADR-2369 - autonomous IDE control: arming is a WARNING (Corvin acts without single confirmations), the end INFO,
    # a refusal under an absolute bound a WARNING.
    "ide.autonomy.armed":               "WARNING",
    "ide.autonomy.disarmed":            "INFO",
    "ide.autonomy.refused":             "WARNING",
    "console.action_failed":            "WARNING",
    "console.engine_setting_updated":   "INFO",  # ADR-0067 M2.4
    # Layer 26 — autonomous user-style learner (closed-loop bullet pipeline)
    "user_style.candidate_proposed":  "INFO",
    "user_style.candidate_rejected":  "WARNING",
    "user_style.bullet_promoted":     "INFO",
    "user_style.bullet_rolled_back":  "WARNING",
    # Layer 27 — personal tools (user's permanent forge library, me.* namespace)
    "tool.user_saved":     "INFO",
    "tool.user_removed":   "INFO",
    # Layer 28 — conversation recall + user modeling (ADR-0016)
    # Metadata only — text content never lands in the chain.
    "memory.turn_indexed":          "INFO",
    "memory.recall_query":          "INFO",
    "memory.indexing_failed":       "WARNING",
    "memory.user_model_distilled":  "INFO",
    "memory.user_model_distill_failed": "WARNING",
    "memory.user_model_forgotten":  "INFO",
    # Layer 28 — GDPR Art. 17 recall purge (L36 handler emits per-layer confirmation).
    # Metadata only: layer_id, count. subject_id is NEVER logged (pseudonymity).
    "memory.recall_purged":         "WARNING",
    # Session ledger (session-drift analysis 2026-10-02, L0/L4): the chat's
    # append-only verbatim turn record and its re-supply into each spawn.
    "session_ledger.boundary":           "INFO",
    "session_ledger.context_resupplied": "INFO",
    "session_ledger.append_failed":      "WARNING",
    # Layer 28.1 — GDPR Art. 17 turn deletion (conversation_recall.forget()).
    # Metadata only: channel, chat_key, before_ts, rows_deleted. Never text content.
    # Detail allow-list lives in conversation_recall.py::_AUDIT_ALLOWED_FIELDS.
    "memory.turns_forgotten":       "WARNING",
    # Social federation (Layer 39 CorvinFed) — deletion tracking.
    # Metadata only: post_id_prefix (≤8 hex chars), actor_id_prefix (≤16 chars).
    # Audit-first invariant: emitted BEFORE the deletion executes.
    "social.post_deleted":          "INFO",
    "social.actor_deleted":         "INFO",
    # Layer 22 — WorkerEngine session lifecycle (ADR-0049)
    "worker_session.deleted":       "INFO",
    # a2a_worker._emit_worker_session_audit (review DLG-16): a pinned A2A worker session.
    "worker_session.created":       "INFO",
    "worker_session.resumed":       "INFO",
    "worker_session.stale_evicted": "INFO",
    # Layer 18 — Bridge access control: observer/whitelist management
    "bridge.observer_removed":      "INFO",
    # ADR-0166 — Session Participation Gate (SPG)
    "spg.mode_changed":             "INFO",
    "spg.guest_invited":            "INFO",
    "spg.guest_removed":            "INFO",
    "spg.message_dropped":          "INFO",
    # App-bound channels (ADR-2333): a chat that belongs to one plugin. Counts only, never text.
    "channel_binding.claimed":      "INFO",
    "channel_binding.activated":    "INFO",
    "channel_binding.refused":      "WARNING",
    "channel_binding.suspended":    "WARNING",
    "channel_binding.released":     "INFO",
    "channel_binding.routed":       "INFO",
    "channel_binding.dropped":      "INFO",
    # ADR-0017 Phase III — license-gate plugin (corvin-license).
    # Metadata only — JWT body / customer_id / signing key NEVER in chain.
    "license.activated":            "INFO",
    "license.expired":              "WARNING",
    "license.grace_started":        "WARNING",
    "license.violated":             "WARNING",
    "license.revoked":              "WARNING",
    # Review 2026-11-27: CRL state audit (corvin_operator/license/crl.py).
    "license.crl_stale":            "WARNING",
    "license.crl_updated":          "INFO",
    # ADR-0019 — customer-self-service portal (GET /v1/license/me).
    # Metadata only — JWT bytes returned to the client never appear
    # in the chain (only the customer + bearer fingerprints).
    "license.portal_served":        "INFO",
    "license.portal_denied":        "WARNING",
    # ADR-0093 M1.4 — sync-disable anomaly signal (WARNING, not ERROR:
    # air-gapped deployments legitimately set this; the signal is for
    # operators who see it unexpectedly in their aggregated audit logs).
    "license.sync_disabled":        "WARNING",
    # ADR-0094 — resource-quota enforcement events.
    # Metadata only: feature name, tier, requested/limit values, channel, chat_key.
    # Never log task text, instruction content, or file paths.
    "license.limit_exceeded":        "WARNING",
    "license.instance_id_mismatch":  "WARNING",   # Personal tier bound to wrong installation
    "license.gate_bypassed":         "CRITICAL",  # CORVIN_AGENTS_SKIP_LIVE without CORVIN_INTEGRATION_TEST
    "license.module_unavailable":    "CRITICAL",  # license import failed → gates are fail-open
    "license.gate_error":            "WARNING",   # unexpected exception in a license gate (ADR-0138 M2)
    "license.instance_id_mode_error": "WARNING",  # instance_id.json is world/group-readable (ADR-0138 M3)
    "license.token_source":          "INFO",      # token discovery source at boot (ADR-0138 M5 A3)
    "audit.instance_seed_rotated":   "CRITICAL",  # new instance_seed.key on existing chain (ADR-0138 M5 G1)
    "compute.quota_exceeded":        "WARNING",
    "engine.blocked_by_license":     "WARNING",
    "bridge.blocked_by_license":     "WARNING",
    "tenant.blocked_by_license":     "WARNING",
    # ADR-0032 — AWPKG package lifecycle
    "package.installed":            "INFO",
    "package.removed":              "INFO",
    "package.install_denied":       "WARNING",
    "package.inspect":              "INFO",
    # ADR-0017 Phase II — compliance-reports plugin (corvin-compliance-reports).
    # Metadata only — report content never lands in the chain (output_path
    # + metadata stats are the only fields surfaced).
    "compliance.report_generated":  "INFO",
    "compliance.report_failed":     "WARNING",
    # Layer 29 — corvin-delegate plugin (Claude Code as OS, other engines
    # as swappable workers). Metadata only — prompt/output text NEVER in
    # the chain. Per-event allow-list in corvin_delegate/audit.py.
    "delegate.invoked":             "INFO",
    "delegate.completed":           "INFO",
    "delegate.failed":              "WARNING",
    # Layer 29.3a — faithfulness judge on worker output.
    "delegate.output_judged":       "INFO",
    # Layer 29.4a — tenant policy + engine-zone gate (datenresidenz).
    "delegate.engine_policy_denied": "WARNING",
    "delegate.zone_policy_denied":   "WARNING",
    # Layer 29.5 — bwrap sandbox lifecycle.
    "delegate.sandboxed":           "INFO",
    "delegate.sandbox_unavailable": "WARNING",
    # Layer 29.6 — pre-flight prompt-safety classifier metadata.
    "delegate.prompt_classified":   "INFO",
    # Layer 30 (ADR-0022) — engine-agnostic Forge + SkillForge via delegation.
    # Metadata only — skill bodies + MCP-config contents NEVER in the chain.
    # Per-event allow-list in corvin_delegate/audit.py.
    "delegate.skill_injected":      "INFO",
    "delegate.mcp_wired":           "INFO",
    # Layer 29.5 Phase 3 (ADR-0024) — adaptive OS-turn model selection.
    # Metadata only — prompt/system-prompt text NEVER in the chain.
    # Per-event allow-list + forbidden-fields in model_selector.py.
    "os_model.selected":            "INFO",
    "os_model.escalated":           "WARNING",
    # ADR-2259 — Free-tier allowance for AUTOMATIC model downgrading. State
    # TRANSITIONS only (never one record per turn) + operator config changes.
    # Metadata only: ratios, USD totals, tier — never prompt text.
    "cost.optimize_capped":         "INFO",
    "cost.optimize_resumed":        "INFO",
    "cost.optimize_config_changed": "INFO",
    # ADR-0017 Phase V — corvin-enterprise plugin mount lifecycle.
    # Emitted from the proprietary overlay; registered here so the
    # severity contract is the open-core's source of truth.
    "enterprise.mounted":           "INFO",
    "enterprise.feature_denied":    "WARNING",
    # ADR-0017 Phase V — corvin-enterprise scheduled-reports feature
    # (the first commercial premium feature). Metadata only — report
    # bodies live on disk, never in the chain. Per-event allow-list
    # in corvin_enterprise/audit.py.
    "scheduled_report.created":     "INFO",
    "scheduled_report.deleted":     "INFO",
    "scheduled_report.fired":       "INFO",
    "scheduled_report.skipped":     "WARNING",
    "scheduled_report.failed":      "WARNING",
    # ADR-0019 — license-signing & distribution pipeline.
    # Metadata only — JWT bytes / signing key NEVER in chain.
    # cloud.license_requested emitted by the Stripe-webhook receiver;
    # cloud.license_signed by the air-gapped signer's outbound writer;
    # cloud.license_sign_rejected by the signer when a request is
    # malformed / off-tier / HMAC-mismatched (distinct from
    # license.violated which fires at install time);
    # cloud.license_delivered / cloud.license_delivery_failed by the
    # delivery service (Mailgun + /v1/licenses/me portal endpoint).
    "cloud.license_requested":      "INFO",
    "cloud.license_signed":         "INFO",
    "cloud.license_sign_rejected":  "WARNING",
    "cloud.license_delivered":      "INFO",
    "cloud.license_delivery_failed": "WARNING",
    # ADR-0020 Layer 30 Phase 30.1 — Engine-Trust-Härtung.
    # Per-engine manifest tier-gate + binary-pin events. Phases 30.2
    # (canary-drift) and 30.3 (output-sentinel) register their own
    # event-types when they land. Metadata only — manifest body /
    # binary bytes / output text NEVER in chain. Per-event allow-list
    # in operator/bridges/shared/engine_trust.py.
    "engine.trust_tier_violated":    "WARNING",
    "engine.trust_manifest_expired": "WARNING",
    "engine.binary_hash_mismatch":   "WARNING",
    "engine.trust_manifest_missing": "WARNING",
    # ADR-0020 Layer 30 Phase 30.2 — Refusal-Canary-Loop.
    # Daily-probed engine refusal scores + drift detection. Metadata
    # only — probe text / LLM output / verdict text NEVER in chain.
    # Per-event allow-list in operator/voice/scripts/engine_canary.py.
    "engine.refusal_probe_completed": "INFO",
    "engine.refusal_probe_failed":    "WARNING",
    "engine.canary_probes_updated":   "INFO",
    "engine.canary_drift_detected":   "WARNING",
    # ADR-0020 Layer 30 Phase 30.3 — Output-Sentinel.
    # Per-spawn second-sight LLM judge against assistant output.
    # Metadata only — judge verdict text + LLM output NEVER in chain.
    # Per-event allow-list in operator/bridges/shared/output_sentinel.py.
    "engine.sentinel_blocked":      "WARNING",
    "engine.sentinel_passed":       "INFO",
    "engine.sentinel_unparseable":  "WARNING",
    # ADR-0021 Layer 31 — Supply-Chain-Härtung.
    # Drift-detection + regulator-defensibility paper-trail. Metadata
    # only — dependency lists, CVE bodies, exploit text, signature
    # bytes, private keys NEVER in chain. Per-event allow-list in
    # core/gateway/corvin_gateway/sbom.py and
    # operator/voice/scripts/supply_chain_verify.py.
    "supply_chain.sbom_verified":           "INFO",
    "supply_chain.sbom_missing":            "WARNING",
    "supply_chain.dep_hashes_updated":      "INFO",
    "supply_chain.dep_hash_mismatch":       "WARNING",
    "supply_chain.cve_detected":            "WARNING",
    "supply_chain.capability_drift":        "WARNING",
    "supply_chain.signature_rekor_verified": "INFO",
    "supply_chain.signature_chain_break":    "WARNING",
    # Phase 31.1.2 extras for operational visibility
    "supply_chain.frozen_baseline_breach_attempted": "WARNING",
    "supply_chain.cve_check_skipped":       "WARNING",
    # ADR-0067 M2.2 — HermesEngine OS-turn lifecycle events. Historical only:
    # Hermes was removed per ADR-2091; kept so existing chain records parse.
    # Metadata only — engine_id, persona, error_class. NEVER prompt/output/URL.
    "hermes.turn_start":        "INFO",
    "hermes.turn_end":          "INFO",
    "hermes.turn_error":        "WARNING",
    "hermes.stream_timeout":    "WARNING",
    "hermes.ollama_unavailable": "WARNING",
    # ADR-0067 M2.2 — OpenCodeEngine OS-turn lifecycle (parity fix).
    "opencode.turn_start":      "INFO",
    "opencode.turn_end":        "INFO",
    "opencode.turn_error":      "WARNING",
    "opencode.stream_timeout":  "WARNING",
    # Layer-29 companion — per-chat worker-engine preference switch.
    # Metadata only — engine_id + model alias land in the chain; no
    # prompt / output / user-free-text. Per-event allow-list in
    # operator/bridges/shared/engine_switch.py::_AUDIT_ALLOWED.
    "engine.pref_switched":                 "INFO",
    # ADR-0052 F1 — Compliance Assertion Layer (CAL)
    # Emitted when a CAL predicate denies an action. CRITICAL severity ensures
    # voice-audit verify surfaces these immediately. Metadata only:
    # action_type, reason, predicate_count — no user content, no prompt.
    "compliance_assertion.violated":        "CRITICAL",
    # ADR-0052 F3 — audit disk-headroom monitoring
    "audit.disk_headroom_low":              "WARNING",
    "audit.disk_full_blocked":              "CRITICAL",
    # ADR-0052 F4 — consent TOCTOU drop
    "consent.toctou_drop":                  "WARNING",
    # L16 consent gate (consent.py) — the other 7 consent events. Routine
    # grant/revoke/expiry lifecycle is INFO; a corrupted store is CRITICAL
    # (data-security audit 2026-10-05: registered for the positive allowlist
    # below — every field these 7 already emit happened to pass the generic
    # vocabulary floor, so this closes a FUTURE field-drop risk, not an
    # active one; audit.chain_anchor_stale below is the active one).
    "consent.granted":                      "INFO",
    "consent.revoked":                      "INFO",
    "consent.expired":                      "INFO",
    "consent.store_corrupted":              "CRITICAL",
    "consent.observer_dropped":             "INFO",
    "consent.share_admitted":               "INFO",
    "consent.consume_drift":                "WARNING",
    # ADR-0044 (L37) — the audit chain's own self-monitoring events.
    # chain_anchor_stale's 4 fields are NOT on the generic vocabulary floor —
    # every emission today drops them all, so the one event meant to say
    # "chain grew past a stale anchor, tail X→Y, count A→B" currently says
    # nothing (data-security audit 2026-10-05).
    "audit.chain_anchor_stale":             "INFO",
    "audit.chain_gap_detected":             "CRITICAL",
    # ADR-0052 F5 — worker memory path escape
    "worker_memory.path_escape":            "CRITICAL",
    # ADR-0052 F8 — forge sandbox bwrap failures
    "forge.bwrap_unavailable":              "CRITICAL",
    "forge.vault_injection_failed":         "CRITICAL",
    # ADR-0052 F9 — skill content drift / injection suspended
    "skill_forge.content_drift":            "WARNING",
    "skill_forge.content_rehash":           "INFO",
    "skill_forge.injection_suspended":      "CRITICAL",
    # ADR-0052 F10 — instance identity rotation
    "instance_identity.rotated":            "WARNING",
    "instance_identity.missing":            "CRITICAL",
    # Instance Binding Certificate (IBC) lifecycle — instance identity + key management.
    # Metadata only — cert body, key material, hardware identifiers NEVER in chain.
    "instance.ibc_issued":                  "INFO",
    "instance.ibc_verified":                "INFO",
    "instance.ibc_expired":                 "WARNING",
    "instance.ibc_revoked":                 "CRITICAL",
    "instance.key_rotated":                 "WARNING",
    # ADR-0869 credential rotation scripts (scripts/credential_rotation_phase1.py,
    # scripts/rotate_corvin_keys_phase2.py). Counts and a digest only — never a
    # credential name/value or its masked prefix.
    "credential_rotation.baseline_documented": "INFO",
    "credential_rotation.rotated":             "WARNING",
    "instance.ibc_sig_failed":              "CRITICAL",
    "instance.ibc_hardware_mismatch":       "WARNING",
    "instance.crl_refreshed":               "INFO",
    "instance.crl_refresh_failed":          "WARNING",
    "instance.ibc_renew_failed":            "WARNING",
    # ADR-0145 M3 — hardware tethering
    "instance.hardware_bound":              "INFO",
    # ADR-0153 M3 — per-event instance_id / Ed25519 audit-signature attestation.
    # Emitted best-effort; never blocks a chain write.
    "instance.audit_sig_failed":            "WARNING",   # signing failed at write time
    "instance.audit_sig_verified":          "INFO",      # verify path: signature OK
    "instance.audit_sig_invalid":           "WARNING",   # verify path: bad signature
    # ADR-0153 M4 — CorvinID cert lifecycle (erasure + deanonymisation).
    # Strictly metadata — no email, no full UUID, no cert content in chain.
    "identity.certificate_revoked":         "WARNING",   # audit-first: before cert deletion
    "identity.resolution_requested":        "CRITICAL",  # deanonymisation — always CRITICAL
    # ADR-0052 F6 — disclosure uid coverage
    "disclosure.uid_family_remap":          "WARNING",
    # ADR-0052 F7 — quota lock timeout
    "quota.lock_timeout":                   "WARNING",
    # Layer 38 — A2A core receiver/sender lifecycle (ADR-0048, eight canonical events).
    # Metadata only — instruction text, worker output, attachment content NEVER in chain.
    # Allow-list: task_id, origin_id, endpoint_id, persona, channel, chat_key, reason,
    #   nonce_prefix, status, filter_pass_count, filter_reject_count, engine_id,
    #   ttl_s, duration_ms, sender_instance_id, instance_id_match, http_status.
    "A2A.envelope_received":    "INFO",     # audit-first — written before any spawn or response
    "A2A.envelope_sent":        "INFO",
    "A2A.engine_spawned":       "INFO",
    "A2A.result_filtered":      "INFO",
    "A2A.response_signed":      "INFO",
    "A2A.response_received":    "INFO",
    "A2A.request_rejected":     "WARNING",  # security-relevant: failed validation/HMAC/nonce
    "A2A.response_rejected":    "WARNING",
    "A2A.nonce_store_fallback": "WARNING",  # in-memory nonce store active (no persistent store)
    # Operator wiped the local A2A feed content store (a2a_feed.py, Agent Hub
    # live feed). Counts only — never message text, peer content or names.
    "A2A.feed_cleared":         "WARNING",
    # ADR-2099 Phase 2 — operator confirmed a chat-staged a2a_send pending
    # record (a2a_chat_pending_send.py). INFO: a deliberate human click, not
    # an anomaly. Never carries message text, only peer_id + pending_id.
    "A2A.chat_staged_send_confirmed": "INFO",
    "A2A.chat_staged_send_discarded": "INFO",
    "A2A.bash_denied_without_network": "WARNING",
    "a2a.group_message_received": "INFO",
    "A2A.reconnect_applied": "INFO",
    "A2A.reconnect_rejected": "WARNING",
    "A2A.reconnect_failed": "WARNING",
    "A2A.subagents_force_restricted": "WARNING",
    "A2A.worker_platform_credentials_refused": "WARNING",
    # Refutation RD-4 (a2a_worker): an env-credential host (ANTHROPIC_API_KEY /
    # CLAUDE_CODE_OAUTH_TOKEN, no login file, no platform) refused an A2A worker whose
    # origin may read the environment — the sibling of the platform refusal above.
    "A2A.worker_engine_credential_refused": "WARNING",
    # Refutation RD-1 (acs_runtime.build_worker_env): the operator's closed
    # spec.worker_env.keep list, audited once per process+tenant when loaded/changed.
    "worker_env.keep_loaded": "INFO",
    # Refutation RD-8: the workflow runner's records, written by the orchestration MCP
    # server (prefix ``workflow``) onto the tenant chain. A terminal FAILED run is
    # raised to ERROR and a CANCELLED one to WARNING by the sink (state-derived).
    "workflow.run.started": "INFO",
    "workflow.run.resumed": "INFO",
    "workflow.run.level": "INFO",
    "workflow.run.paused": "INFO",
    "workflow.run.terminal": "INFO",
    "workflow.run.resume_refused": "WARNING",
    # Refutation RS-13: a pre-existing workflow chat log found group/other
    # accessible on append and tightened to 0o600 (once per file).
    "workflow.chat_log_mode_repaired": "INFO",
    "workflow.node.started": "INFO",
    "workflow.node.completed": "INFO",
    "workflow.node.skipped": "INFO",
    # Stop reached inside a fan_out / delegation_loop (ADR-2338): the run ends cancelled.
    "workflow.node.cancelled": "WARNING",
    "workflow.node.branch_skipped": "INFO",
    "workflow.node.attempt_failed": "WARNING",
    "workflow.node.failed": "WARNING",
    "workflow.node.branch_failed": "WARNING",
    # core/monitoring/metrics_recorders.WorkflowMetricsRecorder (was on the unregistered
    # baseline).
    "workflow.completed": "INFO",
    "A2A.attestation_disabled_bypass": "WARNING",
    "a2a.manifest_required_unavailable": "WARNING",
    # 2026-09-25 A2A adversarial review — events added by the fixes.
    "A2A.instance_pinned":            "INFO",     # TOFU pin of the peer instance id
    "A2A.friendship_paired":          "INFO",     # issuer completed a pairing (audit-first)
    "A2A.friendship_url_updated":     "WARNING",  # a repeat ack re-pointed a peer URL
    "A2A.friendship_peer_revoked":    "WARNING",  # the peer revoked the friendship (signed notice)
    "A2A.relay_fallback_used":        "INFO",
    "A2A.relay_expired_dropped":      "INFO",   # T-0252: a queued task whose sender had stopped waiting is not run
    "A2A.outbox_enqueued":            "INFO",   # T-0252 step 2: a message for an offline peer is kept
    "A2A.outbound_refused":           "WARNING",  # ADR-2294: refused locally (endpoint_role_unset), nothing sent
    "A2A.outbox_retried":             "INFO",   # T-0252 step 2: one more attempt (fresh envelope, same task_id)
    "A2A.outbox_closed":              "INFO",   # T-0252 step 2: sent|delivered|expired|cancelled|unconfirmed|failed
    "A2A.ping_result":                "INFO",
    # ADR-2242 message lifecycle: stage changes on the receiver, status queries both sides.
    "A2A.task_stage_changed":         "INFO",
    "A2A.task_status_queried":        "INFO",
    # ADR-2287 large objects by signed reference (a2a_objects.py). Metadata only: ref-id prefix,
    # size, sha256 prefix, classification, origin, closed reason codes. Never a name, never bytes.
    "A2A.object_issued":              "INFO",     # holder: a reference was issued (audit-first)
    "A2A.object_pulled":              "INFO",     # holder: a pull started/completed, or an out-of-order chunk (audit-first)
    "A2A.object_expired":             "INFO",     # holder: TTL passed or pull budget used up
    "A2A.object_refused":             "WARNING",  # holder: issue/inline/pull refused by a gate
    "A2A.object_fetched":             "INFO",     # requester: a pull finished (ok or refused)
    "A2A.reconnect_sent":             "INFO",
    "A2A.reconnect_send_failed":      "WARNING",
    # Layer 38 M4 — A2A Invite-Token Protocol (ADR-0063)
    # Metadata only — hk/rk/url/iid/full-token NEVER in chain.
    # Allow-list: ikey (16-hex prefix), oid, lbl, exp, su, pa, bidirectional.
    "A2A.invite_created":   "INFO",
    "A2A.invite_accepted":  "INFO",
    "A2A.invite_revoked":   "WARNING",
    # Layer 38 — A2A connectivity manager (a2a_connectivity.py, concept
    # a2a-robust-connectivity 2026-09-24). Transitions only, never per tick.
    # Allow-list: endpoint_id (pairing kid), reason (state token), source
    # (transport / port / origin enum), reachable. NEVER addresses, keys, URLs.
    "A2A.connection_state":     "INFO",     # WARNING when a connection degrades
    "A2A.ingress_state":        "INFO",     # dedicated A2A ingress started/stopped/failed
    "A2A.relay_listener_state": "INFO",     # relay listener started/stopped at runtime
    "A2A.my_url_updated":       "INFO",     # auto-managed advertised URL changed
    # ADR-0096 — MCP Plugin Manager
    # Allow-list: tool_id, source, scope, tenant_id, reason, sha256_prefix (16 hex).
    # NEVER: secret values, full URLs with credentials, tool output, runtime command.
    "mcp_plugin.installed":    "INFO",
    "mcp_plugin.activated":    "INFO",
    "mcp_plugin.deactivated":  "INFO",
    "mcp_plugin.removed":      "WARNING",
    "mcp_plugin.spawn_blocked": "CRITICAL",
    # ADR-0101 — Task Worker Pool: WorkerEngine integration + gate compliance.
    # Metadata only — instruction text / prompt / output NEVER in chain.
    # Per-event allow-list enforced in task_worker_pool.py::_task_audit_emit().
    # chat_key_prefix: first 8 chars only (never full session ID).
    "task.spawn_started":   "INFO",
    "task.spawn_terminal":  "INFO",
    "task.spawn_denied":    "WARNING",
    # ADR-2056 — Task-Tracking SSOT work items (core/task_tracking/service.py).
    # ids, enums and field NAMES only — never title/description/assignee/run_ref.
    "task_item.created":            "INFO",
    "task_item.updated":            "INFO",
    "task_item.deleted":            "WARNING",
    "task_item.restored":           "INFO",
    "task_item.decision_recorded":  "INFO",
    "task_item.dependency_added":   "INFO",
    "task_item.dependency_removed": "INFO",
    "task_item.run_linked":         "INFO",
    "task_item.run_unlinked":       "INFO",
    "task_item.imported":           "INFO",
    "task_item.rolled_back":        "WARNING",
    # Knowledge-base projection (Corvin-Knowledge, ADR-2205): one summary record per
    # applied/blocked projection, one per board transition of a KB item. The per-item
    # writes stay task_item.created/updated with actor_kind "sync".
    "task_item.projection_applied": "INFO",
    "task_item.projection_blocked": "WARNING",
    "task_item.kb_transition":      "INFO",
    # console "new item" on a KB-bound board (kb new); emitted since ADR-2205 but never
    # registered, so its details fell to the vocabulary floor (found 2026-11-08, T-0348)
    "task_item.kb_create":          "INFO",
    # ADR-2337 team members: a KB card's assignee (`kb assign`) and a member change (`kb member`),
    # audit-first from the console; ids and enums only - never a GitHub login, a name or a token
    "task_item.kb_assign":          "INFO",
    "team.member_changed":          "INFO",
    # ADR-2315 projects: audit-first; fields in _EVENT_ALLOWLIST (ids and enums, never a path or free text)
    "project.plan_created":         "INFO",
    "project.created":              "INFO",
    # Daily Start plugin routes (core/console/corvin_console/routes/daily_start_api.py): kinds and counts, never an entry's text
    "daily_start.entry_created":    "INFO",
    "daily_start.entry_changed":    "INFO",
    "daily_start.entry_deleted":    "INFO",
    "daily_start.examples_seeded":  "INFO",
    "daily_start.examples_removed": "INFO",
    "daily_start.welcome_video":    "INFO",
    "daily_start.store_migrated":   "INFO",
    # Legacy: the same plugin's events under its name until 1.0.0 (Tagesstart, renamed 2026-12-06). Nothing emits them any
    # more; they stay registered because existing audit chains hold them and readers resolve their severity and fields.
    "tagesstart.entry_created":     "INFO",
    "tagesstart.entry_changed":     "INFO",
    "tagesstart.entry_deleted":     "INFO",
    "tagesstart.examples_seeded":   "INFO",
    "tagesstart.examples_removed":  "INFO",
    "tagesstart.welcome_video":     "INFO",
    "project.adopted":              "INFO",
    "project.renamed":              "INFO",
    "project.settings_changed":     "WARNING",
    "project.root_changed":         "WARNING",
    "project.attached":             "INFO",
    "project.detached":             "INFO",
    "project.moved":                "WARNING",
    "project.opened":               "INFO",
    "project.feature_toggled":      "INFO",
    "project.repaired":             "INFO",
    "project.registry_removed":     "WARNING",
    "project.blocked":              "WARNING",
    # ADR-2321 Decision 14: where new projects go / the workspace binding (to = managed|root, outcome only - never a path or key)
    "project.storage_changed":      "WARNING",
    "project.relocated":            "WARNING",
    "project.deleted":              "WARNING",
    # REVIEW-0065: trash entries the sweep could not bind to a deletion, moved to .trash/.quarantine (a count, never a name)
    "project.trash_quarantined":    "WARNING",
    "project.restored":             "WARNING",
    # ADR-2322 Decision 11: a refused folder-browser request (reason_class only - never a path or a name)
    "project.browse_refused":       "WARNING",
    "project.video_created":        "INFO",
    # ADR-2323 Decisions 12/15: sharing a project (project ids, counts and closed vocabularies - never a path, title or match)
    "project.exported":             "INFO",
    "project.export_refused":       "WARNING",
    "project.import_validated":     "INFO",
    "project.import_rejected":      "WARNING",
    # ADR-2323 Decisions 13/14: the apply of an import and a duplicate (requested / applied / error)
    "project.imported":             "INFO",
    "project.duplicated":           "INFO",
    # ADR-2343: one repository per project, shared with a team (never an address, a host, a path or a file name)
    "project.saved":                "INFO",
    "project.autosaved":            "INFO",
    "project.synced":               "WARNING",
    "project.joined":               "WARNING",
    # ADR-0103 — A2A Network Membership Attestation.
    # Metadata only — SesT bytes, instruction, pairing cert body NEVER in chain.
    # Allow-list: instance_id, sest_fp_prefix (16 hex chars), pairing_id,
    # origin_id, endpoint_id, reason, grace_days_remaining, manifest_age_days.
    "a2a.pairing_authorized":   "INFO",
    "a2a.pairing_denied":       "WARNING",
    "a2a.manifest_fetched":     "INFO",
    "a2a.manifest_stale":       "WARNING",
    "a2a.attestation_failed":   "WARNING",
    # ADR-0141 — Layer Integrity Protocol (LIP). Metadata only — NEVER file
    # paths, file content, or modification timestamps. Allow-list:
    # reason, missing, layer_count, mismatch_count, host, instance_id_match,
    # protocol_version, persona, channel, chat_key.
    "security.capability_missing":       "CRITICAL",  # Tier 3 — mandatory layer absent
    "layer_integrity.verified":          "INFO",      # Tier 1 — manifest + layer hashes ok
    "layer_integrity.manifest_invalid":  "CRITICAL",  # Tier 1 — manifest present but unverifiable
    "layer_integrity.manifest_absent":   "WARNING",   # Tier 1 — pre-rollout state (no manifest yet)
    "layer_integrity.mismatch":          "CRITICAL",  # Tier 1 — a layer file hash differs from manifest
    "a2a.layer_integrity_mismatch":      "WARNING",   # Tier 2 — peer envelope hash rejected
    "a2a.peer_audit_anomaly":            "WARNING",   # Tier 4 — peer chain not advancing (advisory)
    # NOTE: ADR-0142 ext.* events are registered further below (co-located with
    # their positive allow-list); do not duplicate them here.
    # ADR-0104 — Autonomous Compute Shell (ACS, Layer 25b).
    # Second compute engine alongside L25 Compute Worker; handles agentic
    # decision loops (DELEGATE/COMPLETE/FAIL manager protocol).
    # Metadata only — manager JSON, worker output, task instructions,
    # workflow goals, artifact content NEVER in chain.
    # Allow-list: run_id, workflow_id, tenant_id, engine_id, iteration,
    # worker_id, decision, status, gate_id, reason, tokens_used, depth.
    "acs.run_start":            "INFO",
    "acs.run_error":            "ERROR",
    "acs.workflow_complete":    "INFO",
    "acs.workflow_failed":      "WARNING",
    "acs.budget_exhausted":     "WARNING",
    "acs.manager_call":         "INFO",
    "acs.manager_error":        "WARNING",
    "acs.manager_parse_error":  "WARNING",
    "acs.delegation":           "INFO",
    "acs.worker_spawned":        "INFO",
    "acs.worker_skills_injected": "INFO",
    "acs.tool_forged":           "INFO",
    "acs.tool_forge_rejected":   "WARNING",
    "acs.tool_published":        "INFO",
    "acs.tool_publish_rejected": "WARNING",
    "acs.skill_forged":          "INFO",
    "acs.skill_forge_rejected":  "WARNING",
    "acs.skill_persist_failed":  "WARNING",
    "acs.worker_traced":         "INFO",
    "acs.manager_decided":       "INFO",
    "acs.worker_error":         "WARNING",
    "acs.worker_l34_blocked":     "WARNING",
    "acs.worker_l35_blocked":     "WARNING",
    "acs.worker_l35_unavailable": "WARNING",  # L35 gate failed to load (YAML error, import error)
    "acs.l34_unavailable":       "WARNING",  # L34 gate module unavailable (matches l35_unavailable)
    # L44 acceptable-use (ADR-0143) gate at the ACSRuntime.run chokepoint.
    # check_l44 itself emits the canonical house_rules.{allowed,denied,escalated}
    # event; these two are run-scoped markers (metadata only — never goal text).
    "acs.run_blocked_house_rules":     "WARNING",  # L44 deny/escalate — run refused, no spawn
    "acs.house_rules_gate_unavailable": "CRITICAL",  # spawn_gates unimportable — fail-closed DENY
    "acs.datasource_snapshot":   "INFO",     # ADR-0127 datasource binding snapshot taken
    "acs.gate_chain_evaluated": "INFO",
    "acs.gate_abort":           "WARNING",
    "acs.max_rejections_reached": "WARNING",
    # ACS manager-level gate events — parallel to worker-level l34/l35 entries above.
    "acs.manager_l34_blocked":       "WARNING",
    "acs.manager_l35_blocked":       "WARNING",
    "acs.manager_gates_unavailable": "WARNING",
    "acs.worker_gates_unavailable":  "WARNING",
    # ACS adaptive + convergence diagnostics (ADR-0105 M4).
    "acs.m4_adaptive_workers": "INFO",
    "acs.loss_plateau":        "WARNING",
    "acs.loss_regression":     "WARNING",
    # ACS-X (ADR-0155) — Autonomous Command Selector Extended. Metadata only:
    # primitive class, confidence, path (heuristic/llm), channel/chat_key.
    # NEVER: task text, user message, directive content, LLM prompt/response.
    "acs_x.classified":          "INFO",     # primitive selected for incoming task
    "acs_x.directive_injected":  "INFO",     # <acs_directive> block added to system prompt
    "acs_x.fallback_llm":        "INFO",     # Haiku-4.5 used (heuristic confidence < 0.7)
    "acs_x.classify_failed":     "WARNING",  # exception during classification — fail-open
    "acs_x.persona_suppressed":  "INFO",     # directive suppressed: worker persona can't execute primitive (ADR-0160 M4a)
    # ATO — Autonomous Task Orchestration (ADR-0164 M3/M4)
    "task_orchestrator.plan_generated":    "INFO",     # M3 Forge tool: structured plan emitted
    "task_orchestrator.convergence_low":   "WARNING",  # M4: conv_rate < 0.60 over >=5 samples
    "task_orchestrator.goal_template_weak":"WARNING",  # M4: goal_revision_rate > 0.30 over >=5 samples
    "task_orchestrator.strategy_drift":    "WARNING",  # M4: strategy_correction_rate > 0.20 over >=5 samples
    # ATO — Dispatch integration (ADR-0165 M5/M6/M7).
    # *_hint = advisory (Phase 1): plan computed, no actual routing.
    # *_routed = actual (Phase 2): real engine dispatch or L25 bypass occurred.
    "task_orchestrator.delegation_hint":   "INFO",    # M5 advisory: delegation target computed
    "task_orchestrator.delegation_routed": "INFO",    # M5 actual: engine dispatched per plan
    "task_orchestrator.model_selected":    "INFO",    # M6: advisory model hint computed
    "task_orchestrator.compute_hint":      "INFO",    # M7 advisory: compute strategy computed
    "task_orchestrator.compute_routed":    "INFO",    # M7 actual: compute bypass activated
    # Chat Command Center (ADR-0168) — CCC entity extraction and routing.
    # Details: entity_type, confidence, forced (bool), action_id, tenant_id.
    # NEVER: prompt text, slot values that may contain PII (names, UIDs).
    "ccc.entity_extracted":  "INFO",    # M1: entity plan computed from chat prompt
    "ccc.action_dispatched": "INFO",    # M2: command router dispatched to OS subsystem
    "ccc.action_error":      "WARNING", # M2: dispatch failed
    # Engine-level lifecycle events — allow correlation of WorkerEngine
    # execution with the ACS worker that spawned it.
    # Allow-list: run_id, worker_id, engine_id, model_id, locality,
    # tenant_id, duration_ms, tokens_used, exit_code.
    # NEVER: prompt text, output text, tool input/output.
    "acs.engine_started":       "INFO",
    "acs.engine_completed":     "INFO",
    "acs.engine_error":         "WARNING",
    # EU AI Act Art. 14 — Human oversight audit.
    # Emitted by the dialectic gate when an operator explicitly disables AI
    # deliberation for a security-relevant site (skill_promotion, forge_creation,
    # path_gate, session_reset, auto_routing) whose bundle default is NOT "off".
    # Metadata only: site, override_source (profile/config), persona, channel_id.
    # NEVER: decision content, thesis/antithesis text.
    "human_oversight.override":  "WARNING",
    # OS-turn audit (EU AI Act Art. 12/13: traceability for every user interaction).
    # Metadata only — no prompt text, no output, no tool inputs/outputs (GDPR Art. 5).
    # Allowed fields: turn_id, chat_key, persona, tool_name, duration_ms,
    #   tools_called, exit_code, timed_out, model (model id only).
    "os_turn.started":          "INFO",
    "os_turn.tool_called":      "INFO",
    "os_turn.completed":        "INFO",
    "os_turn.error":            "WARNING",
    # ADR-0116 M1 — Delegation Context.
    # delegation_id: UUID4 generated per delegate_* tool call; threads through
    # all child events so the parent chain can reconstruct the full delegation tree.
    # Allow-list: delegation_id, turn_id, engine_id, persona, channel, chat_key,
    #   target_engine, duration_ms, relay_count, status.
    # NEVER: prompt text, tool inputs, tool outputs (GDPR Art. 5).
    "delegation.started":       "INFO",
    "delegation.ended":         "INFO",
    "delegation.error":         "WARNING",
    "worker.relay_block_start": "INFO",
    "worker.event_relayed":     "INFO",
    "worker.relay_block_end":   "INFO",
    # ADR-0116 M2 — Worker Audit Gateway.
    # Workers call audit.write_event MCP tool; server validates event_type
    # against this allowlist and strips unknown/forbidden keys from details.
    "audit.worker_event_written":  "INFO",
    "audit.worker_event_rejected": "WARNING",
    # ADR-0116 M4 — A2A Chain Anchoring.
    # chain tail hashes in HMAC-covered wire protocol payload.
    # Allow-list: task_id, peer_instance_id, our_chain_tail (16-hex prefix),
    #   peer_chain_tail (16-hex prefix), nonce_prefix, match.
    # NEVER: full chain hashes (only 16-hex prefix), chain content.
    "A2A.chain_anchor_sent":      "INFO",
    "A2A.chain_anchor_received":  "INFO",
    "A2A.chain_anchor_verified":  "INFO",
    "A2A.chain_tail_unavailable": "WARNING",
    # ADR-0117 M1 — Genesis Block.
    # Allow-list: instance_id, network_id, software_commit, network_pubkey_fp,
    #   issued_at, genesis_hash_prefix (16-hex only).
    # NEVER: genesis_sig, full hash.
    "chain.genesis":             "INFO",
    "chain.genesis_invalid":     "CRITICAL",
    "chain.genesis_missing":     "WARNING",
    # ADR-0117 M2 — Epoch Certificates.
    # Allow-list: instance_id, network_id, epoch_number, genesis_hash_prefix,
    #   chain_tail_prefix, expires_at.
    # NEVER: cert_sig, full hashes.
    "chain.epoch_issued":        "INFO",
    "chain.epoch_stale":         "WARNING",
    "chain.epoch_offline":       "WARNING",
    "chain.epoch_hard_deadline": "CRITICAL",
    # ADR-0117 M4 — Per-Envelope Chain DNA.
    # Allow-list: task_id, origin_id, our_genesis_hash_prefix,
    #   peer_genesis_hash_prefix, network_id, match.
    # NEVER: full hashes, genesis_sig.
    "A2A.chain_dna_verified":       "INFO",
    "A2A.chain_dna_mismatch":       "WARNING",
    "A2A.chain_dna_genesis_absent": "WARNING",
    # ADR-0121 — CorvinFlow multi-node orchestration (EU AI Act Art. 12/13/14).
    # Metadata only — step task templates, step outputs, flow inputs NEVER in chain.
    # Allow-list: run_id, flow_id, flow_version, step_id, target_node, node_type,
    #   step_count, status, reason, tokens_used, steps_done, wall_time_elapsed_s.
    # NEVER: task text, output text, budget snapshots with financial data.
    "mesh_flow.run_started":      "INFO",
    "mesh_flow.run_completed":    "INFO",
    "mesh_flow.run_paused":       "INFO",
    "mesh_flow.step_dispatched":  "INFO",
    "mesh_flow.budget_exceeded":  "WARNING",
    "mesh_flow.checkpoint_paused": "WARNING",
    "mesh_flow.audit_bypassed":   "CRITICAL",
    # ADR-0132 — License-Seeded Audit DNA (LSAD).
    # chain_dna field is injected into every hash-chained event's details by
    # write_event(); these two events mark DNA seed transitions.
    "license.chain_dna_seeded":   "INFO",    # adapter sets paid/free DNA seed at boot
    "license.chain_dna_mismatch": "CRITICAL", # verify detects tampering/tier-switch
    # ADR-0133 — Chain-Locked Adaptive Gating (CLAG).
    # Allow-list: layer_id, epoch, tail_hash_prefix (16 hex), dna_prefix (16 hex),
    #   cit_fp (16 hex), ttl, prev_epoch_tail_prefix, reason_code.
    # NEVER: full HMAC, full tail hash, instruction/output text, user identifiers.
    "audit.cit_issued":       "INFO",     # gate() issued a Chain Integrity Token
    "audit.epoch_anchor":     "INFO",     # epoch boundary checkpoint
    "chain.integrity_failed": "CRITICAL", # chain broken — operation blocked
    # ADR-0135 — Chain Continuity Anchor.
    # Allow-list: tail_hash_prefix (16 hex), event_count.
    # NEVER: full tail hash, anchor HMAC key, HMAC value.
    "audit.chain_anchor_written":   "INFO",
    "audit.chain_anchor_verified":  "INFO",
    "audit.chain_anchor_absent":    "WARNING",
    "audit.chain_continuity_break": "CRITICAL",
    # ADR-0136 — Free-tier LSAD DNA authenticity (per-instance seed).
    # Allow-list: chain_dna_tier ("free" or "paid"), instance_seed_fp (first 8 hex).
    # NEVER: instance_seed_hex, full fingerprint, any key material.
    "audit.chain_metadata":         "INFO",
    # Bridge events missing from earlier revisions — must mirror audit.py
    "bridge.reset_prewarned":         "WARNING",
    "bridge.budget_rejected":         "WARNING",
    "bridge.engine_policy_denied":    "WARNING",
    # OS-model routing decisions of the AUTOMATIC Tiers 2.7 / 2.8
    # (model_selector.resolve_os_model_with_source → adapter._audit_event).
    # Metadata only: class, confidence, model ids — never the user's message.
    "bridge.workload_model_selection": "INFO",
    "bridge.ato_model_selection":      "INFO",
    # ADR-0127 datasource binding — explicit registrations (already in allowlist above)
    "tool.datasource_env_injected":   "INFO",
    # ADR-0142 — Layer Extension API (ext.* lifecycle + runtime).
    # Metadata only — allow-list: name, version, scope, event_type, hook, reason
    # (plus reserved tenant_id/channel/chat_key/user/persona). NEVER hook
    # input/output content. Positive allow-list registered below.
    "ext.installed":                  "INFO",
    "ext.removed":                    "INFO",
    "ext.enabled":                    "INFO",
    "ext.disabled":                   "INFO",
    "ext.hook_denied":                "WARNING",
    "ext.load_failed":                "WARNING",
    "ext.core_namespace_rejected":    "CRITICAL",
    # ADR-0156 M7 — Custom Layer Registry lifecycle.
    # Metadata only — allow-list: layer_name, tier, tenant_id, channel, reason.
    # NEVER manifest contents, tool code, secret values, or file paths.
    "custom_layer.installed":         "INFO",
    "custom_layer.enabled":           "INFO",
    "custom_layer.disabled":          "INFO",
    "custom_layer.removed":           "INFO",
    "custom_layer.boot_limit_exceeded":             "WARNING",
    "custom_layer.boot_limit_enforcement_failed":   "CRITICAL",
    # ADR-0157 — L44 Resilient Classifier (house_rules.*).
    # Emitted by the provider-chain wrapper; details are metadata-only.
    # provider_fallback: historical only — the local classifier it fell back
    # from was removed per ADR-2091; kept so existing chain records keep their severity.
    "house_rules.provider_fallback":    "INFO",    # M3: Hermes failed, cloud Haiku used
    "house_rules.classifier_degraded":  "WARNING", # M4: N errors in sliding window
    # ADR-2091 — tenant runs floor_only (egress denies the cloud classifier
    # host): the decision was taken on the Tier-0 floor, no classifier ran.
    "house_rules.floor_only":           "INFO",
    # Refutation RS-10 (2026-11-05): the L44 decision records themselves had no
    # severity entry, so spawn_gates' construction-failure deny (which looks its
    # severity up here) was written as INFO. Same mapping as HouseRulesGate._decide.
    "house_rules.denied":               "CRITICAL",
    "house_rules.escalated":            "WARNING",
    "house_rules.warned":               "WARNING",
    "house_rules.allowed":              "INFO",
    # PHASE 1: Critical Audit 100% Completeness (2026-09-24)
    # ─────────────────────────────────────────────────────────────────────────
    # Layer 10 — Context Engineering (context_snapshots.py)
    # Metadata only: snapshot_id, user_id, tenant_id, preserved/added field counts.
    # NEVER: field values, cleared context state, user PII.
    "context.snapshot_created":         "INFO",    # Layer 10: snapshot taken
    "context.snapshot_restored":        "INFO",    # Layer 10: snapshot applied
    "context.field_preserved":          "INFO",    # Layer 10: field marked preserved
    "context.field_added":              "INFO",    # Layer 10: field added to snapshot
    # Layer 22 — Compute Safety (corvin_compute/audit.py)
    # Metadata only: job_id, error_message (sanitized), recovery_attempted.
    # NEVER: computation params, intermediate results, user instructions.
    "compute.checkpoint_corrupted":     "WARNING", # L22: checkpoint verification failed
    "compute.deadlock_detected":        "WARNING", # L22: iteration timeout / deadlock
    "compute.iteration_diverged":       "WARNING", # L22: loss regression detected
    # Layer 22 — Extended Worker Lifecycle (corvin_compute/audit.py — Phase 2)
    # Metadata only: worker_id, worker_type, cpu_cores, memory_mb, current_loss.
    # NEVER: execution parameters, output, task data.
    "compute.worker_spawn_initiated":   "INFO",    # L22: worker spawn started
    "compute.worker_heartbeat":         "INFO",    # L22: worker status update
    "compute.worker_terminated":        "INFO",    # L22: worker termination
    # Layer 25 — ACS L34 Flow Guard (acs_runtime/acs.py)
    # Metadata only: acs_id, classification labels, gate_enforcement, bypassed flag.
    # NEVER: input data, output, classified content.
    "acs.l34_gate_passed":              "INFO",    # L25: data flow gate passed
    # Phase 3 GAP-3: ACS Delegation Path L34 Data Flow Classification (ADR-0613)
    "data_flow.classification_acs":     "INFO",    # L34: ACS delegation data flow classified
    # Layer 36 — GDPR Art. 17 Erasure (bridges/shared/erasure_orchestrator.py)
    # Metadata only: erasure_id, tenant_id, isolation_valid boolean.
    # NEVER: subject_id (subject_id is pseudonymised in chain as-is).
    "erasure.tenant_boundary_checked":  "INFO",    # L36: cross-tenant isolation verified
    "erasure.cross_tenant_detected":    "WARNING", # L36: cross-tenant request attempted
    # PHASE 2: A2A & Plugin Audit Events (2026-09-26)
    # ─────────────────────────────────────────────────────────────────────────
    # Layer 38 — A2A Nonce Block & Offline Pairing (corvin_operator/bridges/shared/a2a_audit.py)
    # Metadata only: nonce_prefix, peer_id, task_id. NEVER: full nonce, payload content.
    "a2a.genesis_block_created":        "INFO",    # L38: NBAC chain initialized
    "a2a.offline_pair_initiated":       "INFO",    # L38: offline pairing started
    # ADR-2295 — out-of-band fingerprint confirm (an operator action, each side)
    # and its refusal (mismatch / reuse). Fingerprint PREFIX only, never keys.
    "a2a.offline_pair_confirmed":       "INFO",
    "a2a.offline_pair_refused":         "WARNING",
    "a2a.nonce_collision_detected":     "WARNING", # L38: nonce collision in validation
    # Child Safety / Guardian layer (core/child_safety/audit.py, layer/hooks/guardian_core.py): metadata only.
    "childsafety.setup": "INFO",
    "childsafety.auth_ok": "INFO",
    "childsafety.auth_failed": "WARNING",
    "childsafety.auth_lockout": "WARNING",
    "childsafety.config_changed": "INFO",
    "childsafety.access_set": "INFO",
    "childsafety.grant_created": "INFO",
    "childsafety.request_denied": "INFO",
    "childsafety.password_changed": "WARNING",
    "childsafety.recovery_used": "CRITICAL",
    "childsafety.disabled": "CRITICAL",
    "childsafety.notify_changed": "WARNING",
    "childsafety.child_added": "INFO",
    "childsafety.child_updated": "INFO",
    "childsafety.child_removed": "WARNING",
    "childsafety.pin_viewed": "WARNING",
    "childsafety.pin_changed": "INFO",
    "childsafety.child_entered": "INFO",
    "childsafety.child_left": "INFO",
    "childsafety.pin_failed": "WARNING",
    "guardian.access_blocked": "INFO",
    "guardian.report_queued": "WARNING",
    # Layer 4 — Plugin Lifecycle (core/plugins/corvin_plugins/lifecycle.py)
    # Metadata only: plugin_id, error_class. NEVER: error text with sensitive content.
    "plugin.initialization_failed":     "WARNING", # L4: plugin boot error
    "plugin.execution_timeout":         "WARNING", # L4: plugin execution timeout
    "plugin.health_check_failed":       "WARNING", # L4: plugin health check failed (ADR-0923)
    # ADR-2285: an action triggered by a Claude Code mod, REPORTED BY THE MOD (attribution, not proof).
    # Metadata only: mod, command, skill, score. NEVER: answer text, prompts, tool input/output.
    "mod.command_executed":             "INFO",
    # CONCEPT-0112 P3: the shared failure class of an interrupted turn (corvin_core/failure_classes.py).
    # Metadata only: class code, reason code, which surface classified it, the exit status.
    "turn.failure_classified":          "INFO",
    # Layer Forge (ADR-2222, core/orchestration/layer_forge/audit.py)
    # Metadata only: ids, versions, counts, statuses, exception class names.
    # NEVER: manifest bodies, gate output, file contents, exception messages.
    "layer_forge.definition_proposed":     "INFO",
    "layer_forge.definition_rejected":     "WARNING",
    "layer_forge.quality_gate_evaluated":  "INFO",
    "layer_forge.enforcement_evaluated":   "INFO",
    "layer_forge.definition_transitioned": "INFO",
    "layer_forge.review_evaluated":     "INFO",
    "layer_forge.review_override_applied":     "WARNING",
    "layer_forge.definition_outcome_feedback":     "INFO",
    "layer_forge.gate_threshold_suggested":     "INFO",
    "layer_forge.gate_threshold_applied":     "INFO",
    "layer_forge.canary_rollout_assigned":     "INFO",
    "layer_forge.canary_rollback":     "WARNING",
    "layer_forge.plan_generated":     "INFO",
    "layer_forge.plan_failed":     "WARNING",
    "layer_forge.optimizer_config_updated":     "INFO",
    # Forge Bundle (ADR-2229 + Phase 4 per-item export) — mirrored in core/forge_bundle/audit.py::SEVERITY.
    # Personal knowledge base (ADR-2325/2326/2327); mirrored in core/personal_kb/audit.py.
    # ADR-2352 - IDE navigation anchor index + repo map (console, core/console/corvin_console/audit.py).
    "kb.nav_index_built": "INFO",
    "kb.nav_repo_map_changed": "INFO",
    "personal_kb.owner_created": "INFO",
    "personal_kb.unlocked": "INFO",
    "personal_kb.unlock_failed": "WARNING",
    "personal_kb.locked": "INFO",
    "personal_kb.passphrase_changed": "WARNING",
    "personal_kb.recovery_used": "WARNING",
    "personal_kb.key_rotated": "WARNING",
    "personal_kb.pair_issued": "INFO",
    "personal_kb.pair_confirmed": "WARNING",
    "personal_kb.pair_failed": "WARNING",
    "personal_kb.identity_unbound": "WARNING",
    "personal_kb.entity_written": "INFO",
    "personal_kb.write_failed": "WARNING",
    "personal_kb.entity_forgotten": "INFO",
    "personal_kb.captured": "INFO",
    "personal_kb.capture_dropped": "INFO",
    "personal_kb.context_injected": "INFO",
    "personal_kb.context_withheld": "INFO",
    "personal_kb.expired": "INFO",
    "personal_kb.migrated": "INFO",
    "personal_kb.promoted": "INFO",
    "personal_kb.exported": "WARNING",
    "personal_kb.policy_updated": "INFO",
    "personal_kb.policy_rolled_back": "WARNING",
    "personal_kb.policy_refused": "WARNING",
    "personal_kb.policy_confirmed": "INFO",
    "personal_kb.policy_unfrozen": "INFO",
    "personal_kb.learning_frozen": "WARNING",
    "personal_kb.decoder_stage": "INFO",
    "personal_kb.decoder_objection": "INFO",
    "personal_kb.decoder_swept": "INFO",
    "personal_kb.decoder_proposal": "INFO",
    "personal_kb.erasure_started": "WARNING",
    "erasure.personal_kb_deleted": "WARNING",
    "forge_bundle.exported": "INFO",
    "forge_bundle.item_exported": "INFO",
    "forge_bundle.import_validated": "INFO",
    "forge_bundle.import_rejected": "WARNING",
    "forge_bundle.artifact_intake_started": "INFO",
    "forge_bundle.artifact_staged": "INFO",
    "forge_bundle.artifact_failed": "WARNING",
    "forge_bundle.quarantine_accepted": "INFO",
    "forge_bundle.quarantine_rejected": "INFO",
    "forge_bundle.artifact_created": "INFO",
    # Federation Local Agent Registry (CONCEPT-0097 Phase 1) — mirrored in
    # core/federation/audit.py::SEVERITY.
    "federation.local_agent_registered": "INFO",
    "federation.local_agent_deregistered": "INFO",
    "federation.local_agent_registration_rejected": "WARNING",
    # Federation cross-peer (ADR-2232, CONCEPT-0097 Phases 2-4) — mirrored in
    # core/federation/audit.py::SEVERITY and a2a_federation.py (receiver side).
    "federation.catalog_served": "INFO",
    "federation.catalog_refused": "WARNING",
    "federation.catalog_fetched": "INFO",
    "federation.task_received": "INFO",
    "federation.task_rejected": "WARNING",
    "federation.task_completed": "INFO",
    "federation.task_delegated": "INFO",
    "federation.task_result_received": "INFO",
    "federation.conversation_started": "INFO",
    "federation.conversation_turn": "INFO",
    "federation.conversation_ended": "INFO",
    "federation.conversation_operator_message": "INFO",
    "federation.conversation_settings_changed": "INFO",
    "federation.conversation_paused": "INFO",
    "federation.conversation_resumed": "INFO",
    # Peer-chat `/ask @mine` — a one-shot local turn dispatched from a peer
    # thread (ADR-2235 Phase 2). Metadata only: the answer text lives in the
    # tenant-local conversation transcript (kind=ask), never in the chain.
    "federation.local_ask": "INFO",
    # ADR-2294 — the operator states a paired endpoint's GDPR role (endpoint_role.set_endpoint_role);
    # mirrored in core/federation/audit.py. Endpoint id, closed role, actor - never free text.
    "federation.endpoint_role_set": "INFO",
    # Blender render path of the removed legacy video pipeline (the pipeline left the core 2026-11;
    # the event types stay registered so records already on a hash chain keep their severity)
    # Metadata only: file paths, resolution/codec/frame/duration numbers, error_class.
    # NEVER: subprocess stdout/stderr, exception message text.
    "blender.render_start":             "INFO",
    "blender.bpy_script_generated":     "INFO",
    "blender.render_complete":          "INFO",
    "blender.render_validation_failed": "WARNING",
    "blender.render_error":             "ERROR",
    # Discovery relay (corvin_operator/discovery_relay/relay.py, ADR-2061).
    # Identifiers + numbers only. NEVER: endpoint URL, kid, tier_enc, org key.
    "discovery.instance_registered":    "INFO",
    "discovery.instance_heartbeat":     "INFO",
    "discovery.catalog_queried":        "INFO",
    "discovery.housekeeping_complete":  "INFO",
    # Plugin execution outcome (core/plugins/corvin_plugins/registry.py, ADR-0923).
    "plugin.executed":                  "INFO",
    "plugin.remediation_attempted":     "INFO",    # registry_sync remediation (ADR-2067)
    # Centralized config manager (core/config, via corvin_gateway.config_audit).
    "config.fetch_failed":              "WARNING",
    "config.fetch_error":               "CRITICAL",
    "config.set_rejected":              "WARNING",
    "config.set_success":               "INFO",
    "config.set_error":                 "CRITICAL",
    "config.drift_detected":            "WARNING",
    # A2A pairing (corvin_a2a.py) — allowlisted below, severity was missing.
    "a2a.friendship.imported":          "INFO",
    "a2a.relay.enabled_for_pairing":    "INFO",
    # Video Producer worker milestones (ADR-0695 EventType extensions), emitted
    # via core.learning.event_store.EventStore.write_event -> _audit_chain_first
    # as "learning.<EventType.value>" -- content-free (never the `signal` dict).
    "learning.scene_rendered":          "INFO",
    "learning.quality_feedback":        "INFO",
    "learning.upload_progress":         "INFO",
    "learning.production_complete":     "INFO",
    # PHASE 3 — Audit Completeness (ADR-2040–2044, 2026-09-24)
    # ─────────────────────────────────────────────────────────────────────────
    # Layer 10 — Context Engineering Audit (corvin_operator/context_engineering/snapshot.py)
    # Metadata only: size_bytes, field_count, tenant_id. NEVER: context values, PII.
    "context.snapshot_generated":       "INFO",    # L10: context snapshot created
    "context.edited":                   "INFO",    # L10: context field edited (hash prefix only)
    "context.overflow":                 "WARNING", # L10: context size exceeded limit
    "context.prompt_injection_detected":"CRITICAL",# L10: prompt injection detected in context
    "context.snapshot_taken":           "INFO",    # L10: context snapshot captured (Phase 3 GAP-1)
    "context.adapted":                  "INFO",    # L10: context adapted for task/agent (Phase 3 GAP-1)
    "context.duplicate_memory_merged":  "INFO",    # ADR-2098: CSPR collapsed same-topic memory matches
    "goal_drift.alert_raised":          "WARNING", # PLAN-0931/ADR-2101 P3: GoalAlignmentMonitor fired
    "context_bridge.snapshot_created":  "INFO",    # PLAN-0932/ADR-2101 P4: task/goal state snapshotted
    "context_bridge.restored":          "INFO",    # PLAN-0932/ADR-2101 P4: snapshot restored into a new session
    "context_bridge.restore_failed":    "WARNING", # PLAN-0932/ADR-2101 P4: missing/corrupt snapshot
    "context.cache_flushed":            "INFO",    # L10: context cache cleared (Phase 3 GAP-1)
    "context.audit_validated":          "INFO",    # L10: context audit trail validated (Phase 3 GAP-1)
    # Layer 22 — Compute Fabric Safety Audit (core/compute/compute_runtime.py)
    # Metadata only: epoch, shard_id, layer_id, nan_count, process_id, wait_duration_ms.
    # NEVER: checkpoint data, gradient values, process arguments.
    "compute.checkpoint_corruption":    "CRITICAL",# L22: checkpoint hash mismatch (data corruption)
    "compute.gradient_nan_detected":    "CRITICAL",# L22: NaN detected in gradient tensor
    "compute.resource_deadlock":        "CRITICAL",# L22: worker process timeout (deadlock)
    # Phase 3 GAP-2: Layer 22 Worker Model Resolution & Safety (ADR-0759)
    "worker.model_resolved":            "INFO",    # L22: worker model resolved (provider + cost)
    "worker.span_end_fields":           "INFO",    # L22: worker span end with token split
    "worker.admission_checked":         "INFO",    # L22: worker admission checked (credential auth)
    "worker.secret_stripped":           "INFO",    # L22: worker secrets stripped/restored
    # Layer 25 — ACS L34 Bypass Detection (corvin_operator/bridges/shared/acs_runtime.py)
    # Metadata only: worker_id, gate_id, reason. NEVER: task data, worker output.
    "acs.worker_l34_bypass_attempt":    "CRITICAL",# L25: worker bypassed L34 data flow gate
    "acs.l34_gate_unavailable":         "WARNING", # L25: L34 gate unavailable (fail-closed deny)
    # Layer 36 — Erasure Cross-Tenant Isolation (core/gdpr/erasure_orchestrator.py)
    # Metadata only: job_id, source_tenant, target_tenant, deleted_count, total_count.
    # NEVER: record IDs, user data, erasure targets.
    "erasure.cross_tenant_check_failed":"CRITICAL",# L36: erasure job cross-tenant violation
    "erasure.partial_failure":          "WARNING", # L36: erasure partial failure (some records failed)
    "erasure.record_delete_failed":     "ERROR",   # L36: single record deletion error
    # Phase 3 GAP-4: L36 Erasure Cross-Tenant Isolation Verification (ADR-0563)
    "erasure.cross_tenant_isolation_check": "INFO", # L36: cross-tenant isolation verified before erasure
    # ─────────────────────────────────────────────────────────────────────────
    # Adversarial review round 2 (2026-09-27): emitters added in the last three
    # days that had no registry entry (so their fields fell to the vocabulary
    # floor). Content-free field sets in _EVENT_ALLOWLIST below.
    # L5 Phase 2a dual-write routing (core/skills/os_skills/monitoring/dual_write.py)
    "l5_routing_dual_write":            "INFO",
    "l5_routing_rollback_active":       "WARNING",
    "l5_routing_metrics":               "INFO",
    # Deployment drift alert (core/monitoring/drift_detector.py::_audit_alert)
    "deployment.drift_alert":           "WARNING",
    # Plugin lifecycle queue drained to the chain (core/audit/event_queue.py)
    "plugin.lifecycle_loaded":          "INFO",
    "plugin.lifecycle_executed":        "INFO",
    "plugin.lifecycle_error":           "WARNING",
    "plugin.lifecycle_disabled":        "WARNING",
    # Registry CORE-plugin replacement (core/plugins/corvin_plugins/registry.py)
    "plugin.replaced":                  "WARNING",
    "plugin.replace_failed":            "ERROR",
    # Learning outcome sink A2 (emitter core/learning/outcome_sink_a2.py retired by
    # ADR-2282; the registration stays so old chain records keep their severity)
    "learning.outcome_processed":       "INFO",
    # Infinite session (core/infinite_session/, also registered at runtime)
    "infinite_session.bridge_created":  "INFO",
    "infinite_session.context_restored":"INFO",
    # Bridge adapter task lifecycle (corvin_operator/bridges/shared/adapter.py)
    "task.started":                     "INFO",
    "task.completed":                   "INFO",
    "task.failed":                      "WARNING",
    # PLAN-0958 P1: a task whose process died without a terminal event (resumable, not terminal)
    "task.interrupted":                 "WARNING",
    # PLAN-0958 P2: the user was told about an interruption / resume / ending (kind + channel only)
    "task.notice_sent":                 "INFO",
    # Task supervision + retry classification (ADR-2107, task_supervisor.py)
    "task.retry_classified":            "INFO",
    # Background-child scope (ADR-2236, bridges/shared/bg_scope.py)
    "bgscope.child_started":            "INFO",
    "bgscope.child_finished":           "INFO",
    "bgscope.waiting":                  "INFO",
    "bgscope.completed":                "INFO",
    "bgscope.child_cap_exceeded":       "WARNING",
    "bgscope.wakeup_cap_exceeded":      "WARNING",
    "bgscope.cancelled":                "WARNING",
    # Skill A/B testing (core/skills/ab_testing.py)
    "ab_experiment_created":            "INFO",
    "ab_analysis_started":              "INFO",
    "ab_analysis_completed":            "INFO",
    "ab_auto_rollout_promoted":         "WARNING",
    "ab_auto_rollout_reverted":         "WARNING",
    # Skill marketplace installer (core/skills/marketplace_installer.py,
    # marketplace_skill_integration.py)
    "marketplace_discovery_failed":     "WARNING",
    "skill_discovery_error":            "WARNING",
    "skill_install_initiated":          "INFO",
    "skill_installed":                  "INFO",
    "skill_install_failed":             "WARNING",
    "skill_verification_failed":        "WARNING",
    "skill_registration_failed":        "WARNING",
    "skill_registry_save":              "INFO",
    "skill_registry_saved":             "INFO",
    "skill_registry_save_failed":       "ERROR",
    "skill_canary_promotion_initiated": "INFO",
    "skill_canary_promoted":            "INFO",
    "skill_canary_promotion_failed":    "WARNING",
    "skill_rollback_initiated":         "WARNING",
    "skill_rolled_back":                "WARNING",
    "skill_rollback_failed":            "ERROR",
    # Operator approval gate (core/compliance/operator_approval_system.py)
    "operator_approval.requested":      "INFO",
    "operator_approval.decided":        "INFO",
    "operator_approval.expired":        "WARNING",
    # Storyboard timeline of the removed legacy video pipeline (event types kept for existing chains)
    "video_producer.timeline_event":    "INFO",
    # PLAN-0942: a grounding pack (knowledge-base decisions + code excerpts) left the
    # host with a video job, or the gates refused it. Ids, digest and size only —
    # never pack text.
    "video_producer.grounding_released": "INFO",
    "video_producer.grounding_refused":  "WARNING",
    # PLAN-0945: a tenant's own video style (palette/fonts/logo) was imported, stored, removed or
    # applied to a job. Ids, sizes and counts only - never a filename, a colour, or any slide text.
    "video_producer.style_imported":     "INFO",
    "video_producer.style_saved":        "INFO",
    "video_producer.style_deleted":      "INFO",
    "video_producer.style_applied":      "INFO",
    # ADR-2247 R2b: the HOST's record of a video job's lifecycle (start, the one terminal state, a
    # completed job's degradations). Ids, counts, durations and closed enums - never task text.
    "video_producer.job_started":        "INFO",
    "video_producer.job_completed":      "INFO",
    "video_producer.job_failed":         "WARNING",
    "video_producer.job_cancelled":      "INFO",
    "video_producer.job_degraded":       "WARNING",
    # ADR-2247 R3: an operator deleted a finished job (record, video directory, report, sidecar
    # entries). Ids, the job's end status and counts only - never task text, never a user id.
    "video_producer.job_deleted":        "INFO",
    # ADR-2247 R5 (T-0094): the operator asked for the post-hoc cue_alignment measurement of a job -
    # started (audit-first, before the narration audio goes to whisper-1), refused by a gate, completed.
    # Ids, a closed gate/verdict vocabulary and numbers only - never narration, never an exception text.
    "video_producer.measure_started":    "INFO",
    "video_producer.measure_refused":    "WARNING",
    "video_producer.measure_completed":  "INFO",
    # ADR-2249 D3 (T-0111): the tenant's image assets for `still` scenes - an upload (accepted or
    # refused, written BEFORE the asset is committed), a deletion (before the files go) and a read of
    # the image bytes (before they are served). Ids, sizes, counts and closed enums only - never the
    # caption, a hotspot text, the provenance URL, a filename or the uploading user's id.
    "video_producer.asset_uploaded":     "INFO",
    "video_producer.asset_deleted":      "INFO",
    "video_producer.asset_accessed":     "INFO",
    # T-0194: caption/hotspots of a stored asset changed (before the change is written)
    "video_producer.asset_updated":      "INFO",
    # ADR-2249 D4 (T-0113): website capture as an asset - the tenant switch changed (before it changes),
    # a capture started (before any egress) and finished (accepted / refused / failed; an accepted one
    # BEFORE the asset is committed). The host and a sha256 prefix of the URL only - never the URL, its
    # path or query, the caption, a hotspot text or the uploading user's id.
    # PLG-11 (2026-10-21): Playwright's Chromium is installed only on an explicit operator
    # request (POST /video/web-slides/install), never from a GET; both ends are recorded.
    "video_producer.web_slides_install_requested": "INFO",
    "video_producer.web_slides_install_finished": "INFO",
    "video_producer.capture_setting_changed": "INFO",
    # 2026-10-24: narration engine / maximum length (stored in the plugin registry record, the
    # single source of truth) and the tenant's default video style; both audit-first.
    "video_producer.settings_changed":   "INFO",
    "video_producer.style_default_changed": "INFO",
    "video_producer.template_default_changed": "INFO",  # CONCEPT-0137: the tenant's default video template
    "video_producer.capture_started":    "INFO",
    "video_producer.capture_finished":   "INFO",
    # ADR validation framework (core/deployment/adr_validation_framework.py via
    # core/deployment/audit_sink — mirrored statically so the floor does not
    # depend on import order)
    "deployment.adr_violation_detected":            "WARNING",
    "deployment.weekly_compliance_report":          "INFO",
    "deployment.compliance_approved_for_transition": "INFO",
    # Unified loss optimizer epoch (core/learning/unified_loss_optimizer.py)
    "learning.optimizer_epoch":         "INFO",
    # Plugin execution learning event (registry._emit_plugin_executed → event_store)
    "learning.plugin_executed":         "INFO",
    # core/compliance/audit_chain_writer.AuditChainWriter callers (now routed
    # through write_event): console intent router, control-plane override
    # authority + subsystem registry, orchestration safety validator.
    "intent_classified_skill_gen":    "INFO",
    "intent_classified_autonomy":     "INFO",
    "intent_classified_feedback":     "INFO",
    "intent_classified_ambiguous":    "INFO",
    "intent_classified_error":        "INFO",
    "intent_denied_ambiguous":        "WARNING",
    "override_requested":             "WARNING",
    "override_approve_denied":        "WARNING",
    "override_approved":              "WARNING",
    "override_rejected":              "INFO",
    "override_interrupted":           "WARNING",
    "subsystem_registered":           "INFO",
    "subsystem_unregistered":         "INFO",
    "subsystem_health_checked":       "INFO",
    "safety_violation":               "WARNING",
    # core/deployment/audit_sink register_events() declarations (deployment /
    # marketplace / discovery), mirrored statically so the floor and the
    # completeness gate do not depend on import order.
    "deployment.canary.decision":     "INFO",
    "deployment.incident_detected":   "WARNING",
    "deployment.master.approval_escalated_to_admin":  "INFO",
    "deployment.master.automatic_transition":  "INFO",
    "deployment.master.day_advanced":  "INFO",
    "deployment.master.operator_approval_granted":  "INFO",
    "deployment.master.operator_approval_rejected":  "INFO",
    "deployment.master.operator_approval_requested":  "INFO",
    "deployment.master.premature_phase_2a_reverted":  "WARNING",
    "deployment.phase_unlocked":      "WARNING",
    "deployment.rollback_executed":   "WARNING",
    "deployment.rollback_execution_failed":  "ERROR",
    "discovery.handshake_retry_scheduled":  "INFO",
    "discovery.pairing_failed":       "WARNING",
    "discovery.pairing_token_created":  "INFO",
    "discovery.peer_paired":          "INFO",
    "discovery.peer_pairing_failed":  "WARNING",
    "discovery.peer_pairing_initiated":  "INFO",
    "marketplace.ecosystem_alert_raised":  "WARNING",
    "marketplace.index_loaded":       "INFO",
    "marketplace.manifest_invalid":   "WARNING",
    "marketplace.plugin_capability_denied":  "WARNING",
    "marketplace.plugin_deploy_refused":  "WARNING",
    "marketplace.plugin_deployed":    "INFO",
    "marketplace.plugin_rolled_back":  "WARNING",
    "marketplace.plugin_signature_checked":  "INFO",
    "marketplace.plugin_version_disabled":  "WARNING",
    "marketplace.signing_certificate_revoked":  "WARNING",
    "marketplace.skill_installation_completed":  "INFO",
    "marketplace.skill_installation_failed":  "WARNING",
    "marketplace.skill_installation_started":  "INFO",
    "marketplace.skill_rated":        "INFO",
    "marketplace.skill_uninstalled":  "INFO",
    # core/vibe loss signals + learning-loop tracker (emitters in core/vibe/ retired
    # by ADR-2282; the vibe.* registrations stay for old chain records)
    "vibe.loss_signal":                 "WARNING",
    "vibe.convergence_point":           "INFO",
    "vibe.loop_cycle":                  "INFO",
    # Learning events registered at runtime by core/learning/event_persistence
    # (_LEARNING_EVENT_ALLOWLISTS) and core/task_tracking/snapshots — mirrored.
    "hybrid_context_merge":           "INFO",
    "hybrid_context_request_enriched":  "INFO",
    "learning.attention":             "INFO",
    "learning.attention.consumed":    "INFO",
    "learning.attention.refunded":    "INFO",
    "learning.confidence":            "INFO",
    "learning.confidence.score":      "INFO",
    "learning.confidence_scored":     "INFO",
    "learning.config_updated":        "INFO",
    "learning.decision":              "INFO",
    "learning.decision.record":       "INFO",
    "learning.enriched_outcome_event":  "INFO",
    "learning.erasure":               "WARNING",
    "learning.feedback":              "INFO",
    "learning.feedback.user_provided":  "INFO",
    # ADR-0534 feedback trust gate (core/learning/feedback_gate.py)
    "learning.feedback_accepted":             "INFO",
    # compensates a feedback_accepted whose ledger append failed (review c120 r2_s1-9)
    "learning.feedback_not_stored":           "WARNING",
    # a void that did not reach every ledger file: the "accepted" still counts (refutation RL-1/RL-2)
    "learning.feedback_void_failed":          "ERROR",
    "learning.feedback_throttled":            "WARNING",
    "learning.feedback_rejected":             "WARNING",
    "learning.feedback_reality_mismatch":     "WARNING",
    "learning.adversarial_feedback_detected": "ERROR",
    # ADR-2304 learning brake (core/skills/os_skills/skill_adapter.py BRAKE_EVENTS)
    "learning.frozen":                        "WARNING",
    "learning.unfrozen":                      "INFO",
    "learning.freeze_refused_write":          "WARNING",
    "learning.freeze_not_applied":            "ERROR",
    "learning.unfreeze_not_applied":          "ERROR",
    "learning.freeze_failed":                 "WARNING",
    "learning.geo_mismatch":          "WARNING",
    "learning.hyperparameter_changed":  "INFO",
    "learning.method.discovered":     "INFO",
    "learning.method.observation":    "INFO",
    "learning.metric":                "INFO",
    "learning.metric.aggregated":     "INFO",
    "learning.operator.rated_skill":  "INFO",
    "learning.operator.rated_tool":   "INFO",
    "learning.optimizer_config_updated":  "INFO",
    "learning.outcome":               "INFO",
    "learning.outcome.observed":      "INFO",
    "learning.outcome_aggregated":    "INFO",
    "learning.parameter_update_recorded":  "INFO",
    "learning.phase2b.confidence_trend_recorded":  "INFO",
    "learning.phase2b.convergence_detected":  "INFO",
    "learning.phase2b.divergence_detected":  "WARNING",
    "learning.phase2b.false_convergence_detected":  "INFO",
    "learning.phase2b.optimization_triggered":  "INFO",
    "learning.phase2b.phase_transition_recorded":  "INFO",
    "learning.phase2b.threshold_adjusted":  "INFO",
    "learning.phase7_config_updated":  "INFO",
    "learning.phase7_feedback":       "INFO",
    "learning.phase7_skill_executed":  "INFO",
    "learning.plugin_confidence_updated":  "INFO",
    "learning.plugin_error_recovered":  "INFO",
    "learning.preference":            "INFO",
    "learning.preference.set":        "INFO",
    "learning.retention":             "INFO",
    # event_persistence.cleanup_old_events skipped a partition holding foreign-tenant
    # records (review 2026-11-05 LW-6: was unregistered, so it landed at INFO)
    "learning.cross_tenant_contamination_detected": "CRITICAL",
    # event_persistence.repair_foreign_records moved / removed other tenants' records
    # from a tenant's partition, once (refutation 2026-11-05 RL-10)
    "learning.cross_tenant_records_repaired": "WARNING",
    "learning.skill_executed":        "INFO",
    "learning.token.metrics":         "INFO",
    "learning.tool.executed":         "INFO",
    "task_item.rollback_executed":    "WARNING",
    "user_context_cascade_deleted":   "WARNING",
    "user_context_erasure_cascade_complete":  "WARNING",
    # core/remediation/_audit + L5 rollback detector + skills boot (mirrored).
    "l5_rollback_triggered":          "WARNING",
    "remediation.approval_decided":   "INFO",
    "remediation.approval_escalated":  "WARNING",
    "remediation.approval_expired":   "WARNING",
    "remediation.approval_requested":  "WARNING",
    "remediation.executed":           "INFO",
    "remediation.lifecycle":          "INFO",
    "remediation.remediation_cancelled":  "INFO",
    "skill_validation_not_performed":  "WARNING",
    # Checkpoint manager (core/vibe_engineering/checkpoint_manager.py)
    "checkpoint_written":               "INFO",
    "checkpoint_integrity_failed":      "CRITICAL",
    # Adversarial review round 2 (2026-09-27): events a module registered only
    # at runtime (console audit, agent charter, ACO, marketplace, Skills, L5
    # routing, learning optimizers), mirrored statically.
    "aco.boot_heal": "INFO",
    "aco.engine_heal": "INFO",
    "aco.integrity_alert": "INFO",
    # PLAN-0969 WP-3: a front-end render failure, content-free signature only.
    "console.client_error": "WARNING",
    "aco.integrity_scan": "INFO",
    "aco.nerve_signal": "INFO",
    "agent.charter_created": "INFO",
    "agent.charter_renewed": "INFO",
    "agent.charter_single_owner_exception": "INFO",
    "agent.compliance_check_failed": "WARNING",
    "agent.orphan_detected": "WARNING",
    "agent.pending_sunset": "INFO",
    "agent.review_overdue": "WARNING",
    "agent.review_pending": "INFO",
    "agent.session_start_blocked": "WARNING",
    "agent.sign_off": "INFO",
    "agent.sign_off_revoked": "INFO",
    "agent.sunset": "INFO",
    "confidence_updated": "INFO",
    "console.action_denied": "WARNING",
    "console.execution_context": "INFO",
    "console.panel_created": "INFO",
    "console.panel_deleted": "INFO",
    "vault.secret_deleted": "INFO",
    "cost_variance_updated": "INFO",
    "infinite_session.snapshot_archived": "INFO",
    "infinite_session.snapshot_created": "INFO",
    "l5_routing_phase_refused": "WARNING",
    "learned_threshold_updated": "INFO",
    "marketplace.discover": "INFO",
    "marketplace.skills.discover": "INFO",
    "marketplace.skills.install": "INFO",
    "marketplace.skills.rate": "INFO",
    "marketplace.skills.search": "INFO",
    "marketplace.skills.uninstall": "INFO",
    "marketplace.slo_check": "INFO",
    "setup.engine_probe_run": "INFO",
    "setup.onboarding_complete": "INFO",
    "skill.auto.disabled": "INFO",
    "skill.disable.refused": "WARNING",
    "skill.executed": "INFO",
    "skill.injection.gated": "INFO",  # ADR-2175 T-0104 per-turn injection gate measurement
    "skill.migrated": "INFO",  # ADR-2175 prompt skill entered the registry / changed hash
    # core/skills/os_skills/audit_integration.py (console DoD-verifier route and
    # SkillExecutionAuditor) — its import of a nonexistent
    # core.compliance.audit_backend dropped every one of these until round 5.
    "skill_executed": "INFO",
    "skill_feedback": "INFO",
    "skill_config_updated": "INFO",
    # ADR-2283 — the L5 k=2 OperatorApprovalGate (core/skills/feedback_stability.py),
    # written through the strict CoreAuditBackend, which dots the gate's
    # ``skill_approval_*`` names: these dotted names are what reaches the chain.
    "skill.approval.requested": "INFO",
    "skill.approval.granted": "INFO",
    "skill.approval.denied": "INFO",
    "skill.approval.revoked": "WARNING",
    # ADR-2283 — the flow-guard learning route (console /flow/feedback) via the strict
    # CoreAuditBackend, which dots LearningEvent's ``skill_feedback`` type.
    "skill.feedback": "INFO",
    # core/learning/anomaly_monitor.py via core/background/learning_host.py (ADR-2284 §2),
    # edge-triggered, emitted at WARNING.
    "skill.convergence_stall": "WARNING",
    "skill.latency_regression": "WARNING",
    "skill.manually.disabled": "INFO",
    "skill.manually.enabled": "INFO",
    "workflow_config_updated": "INFO",
    "workflow_routing_decision": "INFO",
    "os_turn.engine_substituted": "INFO",
    "skill.create": "INFO",
    "skill.create_forced_scope": "INFO",
    "skill.bootstrap_grade_failed": "WARNING",
    "skill.delete": "INFO",
    "skill.grade": "INFO",
    # compensates a skill.grade whose persistence failed (review c120 r2_s1-10)
    "skill.grade_not_persisted": "WARNING",
    "skill.promote": "INFO",
    "skill.scope_denied": "WARNING",
    "tde.bench_snapshot": "INFO",
    "tde.delegation_decision": "INFO",
    "tde.engine_selected": "INFO",
    "tde.l34_blocked": "WARNING",
    "tde.l34_prescan": "INFO",
    "tde.loss_recorded": "INFO",
    "tde.plan_executed": "INFO",
    "tde.step_delegated": "INFO",
    "tde.step_executed_local": "INFO",
    "deployment.rollout.day_advanced": "INFO",
    "deployment.rollout.rollback_executed": "WARNING",
    "deployment.rollout.phase_1_gate_passed": "INFO",
    "deployment.rollout.operator_approval": "INFO",
    "deployment.rollout.phase_2a_gate_passed": "INFO",
    "deployment.rollout.phase_2b_approval_requested": "INFO",
    "deployment.rollout.skill_activated_to_primary": "INFO",
    "plugin.panel.panel_registered": "INFO",
    "plugin.panel.panel_enabled": "INFO",
    "plugin.panel.panel_disabled": "INFO",
    "plugin.panel.panel_unregistered": "INFO",
    "plugin.panel.panel_unregistered_on_plugin_uninstall": "INFO",
    "skill.path_refused": "WARNING",
    "skill.install_refused": "WARNING",
    "skill.installed": "INFO",
    "skill.model_selector.invoked": "INFO",
    "skill.model_selector.fallback_used": "WARNING",
    "skill.model_selector.route_failed": "WARNING",
    "skill.model_selector.all_providers_failed": "WARNING",
    "skill.model_selector.classified": "INFO",
    "console.consent_granted": "INFO",
    "console.consent_revoked": "INFO",
    "deprecated_api_call": "INFO",
    "os_model.classified": "INFO",
    "chat.model_pin_changed": "INFO",
    "task_item.approval_decided": "INFO",
    "workflow.background_start": "INFO",
    "deployment.canary.canary_validation_run": "INFO",
    "deployment.canary.canary_gate_evaluated": "INFO",
    "deployment.canary.canary_decision_made": "INFO",
    "deployment.canary.canary_escalation_allowed": "INFO",
    "deployment.canary.canary_escalation_blocked": "WARNING",
    "deployment.canary.canary_rollback_triggered": "WARNING",
    "deployment.canary.skill_feedback": "INFO",
    "snapshot_created": "INFO",
    "snapshot_deleted": "INFO",
    "snapshot_restore_failed": "WARNING",
    "decision.dialectical": "INFO",
    "dialectic.rate_limited": "WARNING",
    # Adversarial review round 4 (2026-09-27): events the Forge MCP server and
    # the license capability API emit that were in neither registry — they
    # defaulted to INFO and fell to the vocabulary floor with no per-event
    # contract. corvin_operator/forge/forge/mcp_server.py (compute / fabric /
    # datasource license gates, compute permit, forge license gate, TEB).
    "compute.license.checked":        "INFO",
    "compute.license.denied":         "WARNING",
    "compute.license.fabric_checked": "INFO",
    "compute.license.fabric_denied":  "WARNING",
    "compute.license.gate_error":     "WARNING",
    "compute.permit.server_error":    "WARNING",
    "compute.permit.fail_closed":     "WARNING",
    "datasource.connected":           "INFO",
    "datasource.license_denied":      "WARNING",
    # Chat tools datasource_query / rag_query (forge MCP server). Metadata only:
    # the SQL text and the query text are never recorded (a hash stands in).
    "datasource.query_executed":      "INFO",
    "datasource.query_refused":       "WARNING",
    "datasource.query_failed":        "WARNING",
    "rag.tool_query":                 "INFO",
    "license.enforcement_unavailable": "WARNING",
    "license.capability_decision":    "INFO",
    # context_engineering/stages/{toolforge,skillforge}.py — ADR-0701 licence
    # refusal of a forge stage on the TURN tenant (degrade-not-block).
    "forge.stage_skipped_unlicensed": "INFO",
    "teb.path_gate.denied":           "WARNING",
    # corvin_operator/voice/hooks/path_gate.py::run_self_test (boot canary)
    "path_gate.self_test_failed":     "CRITICAL",
    # corvin_operator/license/cli.py::_audit_features_url_override
    "license.features_url_override":  "WARNING",
    # Adversarial review round 2 (2026-09-27): events that had a positive
    # allowlist but no severity (the writer defaulted them to INFO).
    "a2a.manifest_cache_sig_invalid": "WARNING",
    "bridge.read_only_drop": "WARNING",
    "compute.backprop_gate_opened": "INFO",
    "compute.hac_budget_reallocated": "INFO",
    "compute.hac_root_loss_computed": "INFO",
    "compute.hac_round_started": "INFO",
    "compute.hac_started": "INFO",
    "compute.run_aborted": "WARNING",
    "engine.span.end": "INFO",
    "engine.span.start": "INFO",
    "erasure.trail_failed": "WARNING",
    "gateway.webhook_secret_missing": "WARNING",
    # Gateway run dispatch (core/gateway/corvin_gateway/dispatcher.py). The two
    # policy denials used to get a severity by an import-time setdefault in the
    # dispatcher and no allowlist at all (review 2026-11-05, DLG-16); the
    # routing decision was written through a function that does not exist
    # (DLG-5).
    "gateway.engine_denied": "WARNING",
    "gateway.zone_denied": "WARNING",
    "intelligent_routing_decision": "INFO",
    "instance.attestation_failed": "WARNING",
    "instance.attestation_verified": "INFO",
    "plugin.boot_layer_rejected": "WARNING",
    "plugin.disabled": "INFO",
    "plugin.load_failed": "WARNING",
    "plugin.updated": "INFO",
    "plugin.update_denied": "WARNING",
    "plugin.update_failed": "WARNING",
    "plugin.loaded": "INFO",
    "plugin.marketplace_sync_failed": "WARNING",
    "plugin.unloaded": "INFO",
    # `corvin plugin install` (core/gateway/corvin_gateway/plugin_cmd.py) and the
    # registry lifecycle (core/plugins/corvin_plugins/state.py::install).
    "plugin.installed": "INFO",
    # ADR-2365/2366: a plugin's own IDE window and its sharing as a corvin.surface file (never content).
    "plugin.ide_surface.registered": "INFO",
    "plugin.ide_surface.rejected": "WARNING",
    "plugin.ide_surface.enabled": "INFO",
    "plugin.ide_surface.disabled": "INFO",
    "plugin.ide_surface.unregistered": "INFO",
    "plugin.ide_surface.imported": "INFO",
    "plugin.ide_surface.import_refused": "WARNING",
    "plugin.ide_surface.exported": "INFO",
    "plugin.already_present": "INFO",
    "plugin.install_cancelled": "INFO",
    "plugin.install_failed": "WARNING",
    "plugin.signature_verification_failed": "WARNING",
    "ulo.objective_created": "INFO",
    "ulo.objective_deleted": "INFO",
    "ulo.objective_updated": "INFO",
    "ulo.store_corrupted": "WARNING",
    "vault.forget": "INFO",
    "vault.get": "INFO",
    "vault.set": "INFO",
    "vault.unlock": "INFO",
    # Review 2026-11-05 (SEC-9): security events the completeness scan could
    # not see (written through adapter._audit_event / _audit_write / audit_emit)
    # and so ran at the default INFO with floored details. Fields: _EVENT_ALLOWLIST.
    "engine_trust.gate_fail_open": "WARNING",
    "engine_trust.config_invalid": "CRITICAL",
    "consent.gate_unavailable_drop": "WARNING",
    "consent.group_chat_non_consenting_participants": "WARNING",
    "gate_pipeline.self_test_failed": "CRITICAL",
    "security.config_conflict": "WARNING",
    "house_rules.allowed_after_lowconf": "WARNING",
    "plugin.security_violation": "ERROR",
    "plugin.consent_granted": "WARNING",
    "plugin.config_changed": "INFO",  # settings replaced: counts and a changed flag, no names, no digest
    "tenant.path_migrated": "INFO",
    "compliance.crash_recovery": "WARNING",
    # EU AI Act Art. 73 incident lifecycle (incident_tracker.py, SEC-7).
    "incident.opened": "CRITICAL",
    "incident.status_changed": "INFO",
    "incident.closed": "INFO",
}


_write_lock = threading.Lock()

#: The ONE event type that may legitimately enter the chain without a ``hash``:
#: the CRITICAL gap marker a health check writes when the chain it reports on is
#: already broken (so the marker cannot depend on a sound predecessor). Even
#: this record is bound to the chain: the writer stamps ``prev_hash`` = the
#: current tail and (when a key exists) a keyed ``mac``, and ``verify_chain``
#: refuses it anywhere else (2026-09-07 adversarial finding F-A1: a forged
#: hash-less record was previously accepted at ANY position).
CHAIN_GAP_EVENT = "audit.chain_gap_detected"


class AuditTenantMismatch(ValueError):
    """``write_event(details={"tenant_id": X})`` was called while the process
    tenant is Y — the record is refused and a type/count-only
    ``audit.tenant_mismatch`` record lands in the CONTEXT tenant's chain.

    A ``ValueError`` rather than a ``PermissionError``: the latter is an
    ``OSError`` and would be swallowed by the I/O-resilience handlers of every
    best-effort caller. Enforced at the chain chokepoint (F-A6) so the 30+
    direct ``write_event`` callers cannot bypass the wrapper's check.
    """


def _current_tenant_id() -> str:
    """Process tenant (``CORVIN_TENANT_ID`` → ``_default``). Fail-CLOSED: an
    invalid env value or an unimportable resolver refuses the write."""
    try:
        current_tenant = None
        try:
            from .tenants import current_tenant  # type: ignore[import]
        except ImportError:
            try:
                from forge.tenants import current_tenant  # type: ignore[import]
            except ImportError:
                # Loaded as a top-level module (adapter runtime): the sibling
                # tenants.py — but NOT the 3-line compat stub at
                # operator/forge/tenants.py, which has no resolver.
                import tenants as _t  # type: ignore[import]
                current_tenant = getattr(_t, "current_tenant", None)
        if current_tenant is not None:
            return current_tenant()
        # Last resort: the same contract inline (env → _default, validated).
        env = os.environ.get("CORVIN_TENANT_ID", "")
        if not env:
            return "_default"
        if env.startswith("__") or not re.fullmatch(r"[a-z0-9_][a-z0-9_-]{0,62}", env):
            raise ValueError(f"invalid CORVIN_TENANT_ID {env!r}")
        return env
    except Exception as exc:  # noqa: BLE001
        raise AuditTenantMismatch(
            f"process tenant unresolvable ({type(exc).__name__}) — tenant-tagged "
            "audit record refused"
        ) from exc

# ADR-0153 M3 — when True, verify_chain() also verifies instance_sig on
# records that carry it. Set by voice-audit via set_verify_sigs(True).
_VERIFY_SIGS: bool = False


def set_verify_sigs(enabled: bool) -> None:
    """Enable/disable instance_sig verification in verify_chain (ADR-0153 M3)."""
    global _VERIFY_SIGS  # noqa: PLW0603
    _VERIFY_SIGS = bool(enabled)


# ── LSAD: active DNA seed (module-level, per-process) ─────────────────────────
# Default: free-tier seed.  Adapter calls set_chain_dna_seed() after loading
# a valid license to switch to the paid-tier seed for this process.
_active_dna_seed: str | None = None   # None = lazy-init to free-tier on first write
_pending_seed_reset: str | None = None  # set by set_chain_dna_seed(); consumed on next write

# ADR-0136: per-instance free-tier seed (not the public constant).
# Set at boot by set_instance_dna_seed(); used as the lazy-init value when
# no paid-tier seed is active.  None = fall back to public constant (legacy chains).
_instance_dna_seed: str | None = None


def set_chain_dna_seed(seed: str) -> None:
    """Set the active DNA seed for this process (called by adapter at license load).

    The NEXT write_event() call will use this seed as the chain_dna directly
    (not evolved from the previous event), creating a visible "seam" in the chain
    that marks the exact point where the paid license became active. All subsequent
    events evolve from this seam value.
    """
    global _active_dna_seed, _pending_seed_reset
    with _write_lock:
        _active_dna_seed = seed
        _pending_seed_reset = seed  # force-set the DNA value on the very next write


def set_instance_dna_seed(seed: str) -> None:
    """Set the per-instance DNA seed for free-tier chains (ADR-0136).

    Unlike set_chain_dna_seed() (paid-tier upgrade), this does NOT create a
    visible seam — the instance seed is the baseline for free-tier chains,
    not a tier switch.  Only applied when no paid-tier seed is already active.
    """
    global _instance_dna_seed  # noqa: PLW0603
    with _write_lock:
        _instance_dna_seed = seed


def get_active_seed() -> str | None:
    """Return the currently active LSAD DNA seed for this process.

    ``None`` means the adapter has not loaded a license yet; the next
    ``write_event()`` call will lazy-initialise to the instance-seeded
    free-tier seed (ADR-0136) or the legacy public constant as a fallback.

    Used by ``clag.gate()`` to auto-populate ``dna_seed`` for tier-coupled
    CIT derivation without requiring every call site to import and pass the
    seed explicitly.
    """
    return _active_dna_seed


def get_audit_chain_tail(path: Path) -> str | None:
    """Return the ``hash`` field of the last chain record, or None.

    ADR-0116 M4: used to compute sender_chain_tail / receiver_chain_tail for
    the A2A wire protocol.  Best-effort — returns None on I/O error or empty
    chain.  Only a 16-hex prefix of the result should appear in audit details
    (never the full 64-hex hash — see ADR-0116 allow-list).

    Delegates to :func:`_last_hash`, which has the SAME semantics (last record
    carrying a non-empty ``hash``; blank, unparseable and pre-chain records
    skipped) and reads BACKWARDS from the end of the file. This function was the
    forward-walking twin that ``_last_hash`` was written to replace in 2026-07-27
    and it was never redirected: ``clag.gate()`` calls it on every consent check,
    so the boot tripwire ``consent_gate_denies_by_default`` json.loads()-ed all
    588 964 records of the maintainer's chain — 2.8 s of the 13 s boot, more than
    the chain verification itself (ADR-0640 R4).
    """
    return _last_hash(path) or None


_ANCHOR_KEY: bytes | None = None
_ANCHOR_KEY_LOADED = False
#: The ``CORVIN_AUDIT_ANCHOR_KEY`` value the cached key was loaded under. The cache
#: is valid for THAT key location only: a process whose variable changes (a test
#: that points it at its own key, then restores it) otherwise kept MAC-ing with the
#: old key while every other ``security_events`` instance in the process used the
#: new one - their records then failed ``verify_chain`` as ``mac_tampered``.
_ANCHOR_KEY_ENV: str | None = None
#: Reason a PRESENT key file was refused (e.g. "insecure_mode:0o644"), else None.
_ANCHOR_KEY_REFUSED: str | None = None


def _anchor_key_path() -> Path:
    env = os.environ.get("CORVIN_AUDIT_ANCHOR_KEY", "").strip()
    return (Path(env).expanduser() if env
            else Path(os.path.expanduser("~/.config/corvin-voice/audit_anchor.key")))


def _anchor_key_env_relative() -> str | None:
    """The ``CORVIN_AUDIT_ANCHOR_KEY`` value when it is a RELATIVE path, else None.

    A relative value resolves against whatever directory the process happens
    to run in: a test run from the repo root minted a 32-byte anchor key (plus
    ``chain_ids/``, ``chain_tails/``, ``mac_active_chains/`` and the MAC
    sentinel) in the repository itself, and two processes with different cwds
    would MAC one chain with two different keys. It is refused exactly like an
    insecure-mode key: no key is created or read, no out-of-tree marker is
    written, a CRITICAL log names the fix, and ``verify_chain`` reports
    ``anchor_key_relative_path`` so the boot tripwire fails closed."""
    env = os.environ.get("CORVIN_AUDIT_ANCHOR_KEY", "").strip()
    if env and not Path(env).expanduser().is_absolute():
        return env
    return None


def _anchor_key() -> bytes | None:
    """ADR-0137 M2: load/create the audit-chain MAC key, stored OUTSIDE the
    audit directory (``~/.config/corvin-voice/audit_anchor.key``, mode 0600, or
    ``CORVIN_AUDIT_ANCHOR_KEY``). A writer who can edit ``audit.jsonl`` cannot
    read this key, so it cannot forge the per-record HMAC after rewriting +
    rehashing a record — ``verify_chain`` then detects the tamper. Returns None
    when the key can't be created/read (graceful: records carry no ``mac`` and
    verify falls back to hash-only, preserving the legacy contract)."""
    global _ANCHOR_KEY, _ANCHOR_KEY_LOADED, _ANCHOR_KEY_REFUSED, _ANCHOR_KEY_ENV
    _env_now = os.environ.get("CORVIN_AUDIT_ANCHOR_KEY", "").strip()
    if _ANCHOR_KEY_LOADED and _ANCHOR_KEY_ENV == _env_now:
        return _ANCHOR_KEY
    _ANCHOR_KEY_LOADED = False
    _ANCHOR_KEY_ENV = _env_now
    key: bytes | None = None
    rel = _anchor_key_env_relative()
    if rel is not None:
        reason = "relative_path"
        if _ANCHOR_KEY_REFUSED != reason:
            try:
                import logging as _lg
                _lg.getLogger("corvin.audit").critical(
                    "audit anchor key refused: CORVIN_AUDIT_ANCHOR_KEY=%r is a "
                    "relative path (it would resolve against the working "
                    "directory) — set an absolute path", rel,
                )
            except Exception:  # noqa: BLE001
                pass
        _ANCHOR_KEY_REFUSED = reason
        _ANCHOR_KEY = None
        return None
    try:
        kp = _anchor_key_path()
        if not kp.exists():
            kp.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(kp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(os.urandom(32))
            except FileExistsError:
                pass  # created concurrently by another process
        # F-A14: a MAC key readable by group/other is no anchor at all — an
        # attacker who can read it forges every mac. Refuse it (records carry
        # no mac; verify_chain reports ``anchor_key_insecure_mode`` so the
        # tripwire fails the boot) instead of silently trusting it. POSIX
        # mode bits are meaningless on Windows, where the check is skipped.
        if os.name != "nt":
            mode = kp.stat().st_mode & 0o777
            if mode & 0o077:
                reason = f"insecure_mode:{oct(mode)}"
                if _ANCHOR_KEY_REFUSED != reason:
                    try:
                        import logging as _lg
                        _lg.getLogger("corvin.audit").critical(
                            "audit anchor key refused: mode %s allows group/other "
                            "access — run: chmod 600 %s", oct(mode), kp,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                _ANCHOR_KEY_REFUSED = reason
                _ANCHOR_KEY = None
                return None
        data = kp.read_bytes()
        key = data if len(data) >= 16 else None
        _ANCHOR_KEY_REFUSED = None
    except Exception:  # noqa: BLE001 — key unavailable → graceful hash-only
        key = None
    # Cache ONLY a successful load. Caching None permanently means a process
    # that called this before the key file existed (e.g. a long-running adapter
    # that started ahead of the first key-creating writer) would emit EVERY
    # record without a mac for its whole lifetime — producing the mac-missing
    # gaps that break verify_chain's MAC-epoch enforcement on a multi-process
    # chain. Leaving _ANCHOR_KEY_LOADED False on miss lets the next write retry
    # and pick the key up once it exists. (Incident 2026-06-17.)
    _ANCHOR_KEY = key
    if key is not None:
        _ANCHOR_KEY_LOADED = True
    return _ANCHOR_KEY


def _mac_sentinel_path() -> Path:
    """R2-FND-04: out-of-tree marker recording that this host has enabled the
    per-record MAC. Lives NEXT TO the anchor key (same dir, same protection),
    NOT in the audit dir — so a filesystem attacker who can rewrite
    ``audit.jsonl`` cannot also delete the proof that MACs were expected.

    The `hash` is computed over the record WITHOUT the `mac` field, so simply
    deleting `mac` from every record leaves both the per-record hash and the
    chain tail (and thus the chain_anchor) intact — a silent downgrade to
    hash-only. The sentinel lets verify_chain detect a fully-stripped chain
    (sentinel present + key available + chained records + zero macs)."""
    env = os.environ.get("CORVIN_AUDIT_ANCHOR_KEY", "").strip()
    base = (Path(env).expanduser().parent if env
            else Path(os.path.expanduser("~/.config/corvin-voice")))
    return base / "audit_mac_active"


def _is_tmp_path(p: Path) -> bool:
    """True when *p* lives under a temp directory (tests, throwaway chains)."""
    try:
        # normcase: identity on POSIX; on Windows %TEMP% and the chain path may
        # differ only in case (NTFS is case-insensitive) - that miss stamped
        # markers beside the operator's real anchor key (F-A14).
        s = os.path.normcase(os.path.abspath(str(p)))
    except Exception:  # noqa: BLE001
        return False
    roots = {os.path.normcase(tempfile.gettempdir()), "/tmp", "/var/tmp"}
    if any(s == r or s.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
        return True
    return "pytest-of-" in s


def _skip_out_of_tree_markers(chain_path: Path) -> bool:
    """F-A14: a throwaway (tmp) chain must never stamp markers beside the
    operator's REAL anchor key — that is how ``mac_active_chains/`` grew to
    267k files / 1.1 GB. Markers are still written when the anchor key itself
    is in a tmp dir (a test that redirected CORVIN_AUDIT_ANCHOR_KEY), because
    then nothing real is littered and the strip detector stays testable."""
    if _anchor_key_env_relative() is not None:
        # The marker directory would be the process's cwd — never write there.
        return True
    return _is_tmp_path(chain_path) and not _is_tmp_path(_anchor_key_path().parent)


#: (abspath, inode) → (genesis, legacy_prefix, genesis_prev, genesis_has_mac,
#: byte offset of the genesis line, the genesis line's bytes). The last two
#: VALIDATE the cache: an in-place rewrite of the file keeps the inode, so an
#: inode-keyed cache alone kept answering the OLD genesis for a file whose
#: first chained record had been replaced (R2-A1: the reviewer's whole-file
#: rewrite passed verify in the same process that had cached the genesis).
_GENESIS_CACHE: dict[tuple[str, int], tuple[str, int, str, bool, int, bytes]] = {}
_GENESIS_SCAN_LIMIT = 20000


def _chain_identity_ex(chain_path: Path) -> tuple[str | None, int, str, bool]:
    """``(genesis, legacy_prefix, genesis_prev, genesis_has_mac)`` of a chain.

    ``genesis`` is the ``hash`` of the first hash-bearing record (``None`` for
    an absent/empty/hash-less file); ``legacy_prefix`` counts the hash-less
    records BEFORE it (the pre-chain prefix the verifier tolerates, R2-A2);
    ``genesis_prev`` is that record's ``prev_hash`` (non-empty after a Layer 37
    rotation); ``genesis_has_mac`` says whether the chain started under the
    MAC epoch — a chain that did can never legitimately grow a hash-less
    prefix.

    Keyed by content rather than path (F-A14) so a chain keeps its
    genesis-keyed markers when the install moves. The (path, inode) cache is
    validated by re-reading the genesis line at its recorded offset, so an
    in-place rewrite invalidates it instead of being masked by it."""
    try:
        st = chain_path.stat()
    except OSError:
        return None, 0, "", False
    key = (os.path.abspath(str(chain_path)), st.st_ino)
    cached = _GENESIS_CACHE.get(key)
    if cached:
        g, prefix, gprev, gmac, off, line = cached
        try:
            with chain_path.open("rb") as fh:
                fh.seek(off)
                if fh.readline() == line:
                    return g, prefix, gprev, gmac
        except OSError:
            pass
        _GENESIS_CACHE.pop(key, None)
    prefix = 0
    try:
        with chain_path.open("rb") as fh:
            off = 0
            for i, raw in enumerate(fh):
                line_off, off = off, off + len(raw)
                if i > _GENESIS_SCAN_LIMIT:
                    break
                s = raw.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                h = rec.get("hash") if isinstance(rec, dict) else None
                if isinstance(h, str) and h:
                    gprev = rec.get("prev_hash")
                    gprev = gprev if isinstance(gprev, str) else ""
                    gmac = "mac" in rec
                    _GENESIS_CACHE[key] = (h, prefix, gprev, gmac, line_off, raw)
                    return h, prefix, gprev, gmac
                prefix += 1
    except OSError:
        return None, 0, "", False
    return None, prefix, "", False


def _chain_identity(chain_path: Path) -> str | None:
    """Stable identity of a chain: the ``hash`` of its first hash-bearing record."""
    return _chain_identity_ex(chain_path)[0]


def _marker_name(genesis: str) -> str:
    return "g-" + hashlib.sha256(genesis.encode("utf-8")).hexdigest()[:32]


def _legacy_mac_chain_marker_path(chain_path: Path) -> Path:
    """Pre-2026-09-07 marker location (keyed by absolute PATH). Read-only
    fallback so chains stamped under the old scheme stay strip-protected."""
    base = _mac_sentinel_path().parent / "mac_active_chains"
    digest = hashlib.sha256(os.path.abspath(str(chain_path)).encode("utf-8")).hexdigest()[:32]
    return base / digest


def _chain_tail_anchor_path(chain_path: Path, *, genesis: str | None = None) -> Path | None:
    """F-A12: out-of-tree record of the chain's CURRENT tail hash, beside the
    anchor key. Deleting the last N records leaves a chain that self-verifies;
    only an external copy of the tail can expose the truncation."""
    g = genesis or _chain_identity(chain_path)
    if not g:
        return None
    return _mac_sentinel_path().parent / "chain_tails" / _marker_name(g)


def _chain_tail_path_sha(chain_path: Path) -> str:
    """sha256 of the chain file's resolved path, as stored in a tail record."""
    try:
        resolved = os.path.realpath(str(chain_path))
    except OSError:
        resolved = os.path.abspath(str(chain_path))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()


def chain_tail_records_for_path(chain_path: Path) -> int:
    """Number of out-of-tree tail records that name *chain_path* (R3-SEC-5).

    Records written before ``path_sha`` existed carry no path and are not
    counted: they cannot be attributed to one chain of the host.
    """
    want = _chain_tail_path_sha(chain_path)
    found = 0
    try:
        entries = list((_mac_sentinel_path().parent / "chain_tails").iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.name.endswith(".tmp"):
            continue
        try:
            doc = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("path_sha") == want:
            found += 1
    return found


def _record_chain_tail(chain_path: Path, tail_hash: str, *, genesis: str | None = None) -> None:
    """Persist the tail hash atomically (tmp + os.replace). Best-effort: a
    failure must never break an audit write. Called under the chain lock."""
    if not tail_hash or _skip_out_of_tree_markers(chain_path):
        return
    try:
        tp = _chain_tail_anchor_path(chain_path, genesis=genesis)
        if tp is None:
            return
        tp.parent.mkdir(parents=True, exist_ok=True)
        tmp = tp.with_name(tp.name + f".{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            # R3-SEC-5: the record is genesis-keyed, so on its own it cannot be
            # tied to a path. ``path_sha`` names the chain file it belongs to;
            # the boot tripwire reads it as proof that a chain lived there.
            fh.write(json.dumps({"tail": tail_hash, "ts": time.time(),
                                 "path_sha": _chain_tail_path_sha(chain_path)}))
        os.replace(tmp, tp)
    except Exception:  # noqa: BLE001
        pass


def _hash_in_recent_tail(chain_path: Path, h: str, *, window_bytes: int = 512 * 1024) -> bool:
    """True when the 16-hex ``h`` appears as a record hash in the file's last bytes."""
    try:
        size = chain_path.stat().st_size
        with chain_path.open("rb") as fh:
            fh.seek(max(0, size - window_bytes))
            return (b'"hash": "%s"' % h.encode("ascii")) in fh.read()
    except Exception:  # noqa: BLE001
        return False


def _read_chain_tail(chain_path: Path) -> str | None:
    try:
        tp = _chain_tail_anchor_path(chain_path)
        if tp is None or not tp.exists():
            return None
        t = json.loads(tp.read_text(encoding="utf-8")).get("tail")
        return t if isinstance(t, str) and t else None
    except Exception:  # noqa: BLE001
        return None


# ── R2-A1/R2-A2: PATH-keyed chain identity record ───────────────────────────
#
# The genesis-keyed markers above (tail anchor, per-chain mac marker) answer
# "what do we know about the chain whose first record hashes to G?". They are
# silent about a file whose first record was REPLACED: a whole-file rewrite
# with a fresh genesis (recomputed hashes, every mac stripped) simply has no
# markers, verifies hash-only, and the tripwire boots on it. The path-keyed
# record below answers the other question — "which chain is supposed to live
# at this path?" — and is written beside the anchor key, where an in-tree
# attacker cannot reach it:
#
#     <key dir>/chain_ids/<sha256(abspath)[:32]> =
#         {"genesis": G, "tail": T, "legacy_prefix": N, "mac": bool,
#          "ts": ..., "rotated_from": [...]}
#
# * ``genesis`` is set the first time this process chains a record onto the
#   file and NEVER changed by the writer. A file at that path whose genesis
#   differs is ``chain_replaced`` (verify fails, the boot tripwire refuses;
#   the writer also stamps ``_chain_replaced_from`` into its next record so
#   the fact survives in-tree). The one legitimate genesis change — a Layer 37
#   rotation — updates the record through :func:`note_chain_rotation`, called
#   by the sealer under the rotation lock right after it wrote the link.
# * ``tail`` is the path-keyed tail anchor (same tolerance window as the
#   genesis-keyed one).
# * ``legacy_prefix`` is the number of hash-less records before the genesis
#   when the chain was first anchored; a prefix that has GROWN was prepended.
# * ``mac`` records that this chain has carried a mac — the path-keyed
#   strip marker, independent of the genesis.
#
# Like every other marker, never written for a throwaway (tmp) chain unless
# the anchor key itself is in tmp (``_skip_out_of_tree_markers``).


def _chain_path_record_path(chain_path: Path) -> Path:
    """R3-A3: keyed on the RESOLVED path, matching ``tripwire._current_chain_key``.

    ``os.path.abspath`` does not follow symlinks, so ONE physical chain reached
    through the documented compat symlink (``<corvin_home>/global`` →
    ``tenants/_default/global``) hashed to a DIFFERENT key than the same chain
    reached through the real path — and the aliasing reader silently saw no
    identity record at all: no ``chain_replaced``, no ``records_prepended``, no
    path-keyed tail. Resolving makes the two readers agree.

    Records written before this change still live at the abspath location;
    :func:`_read_chain_path_record` falls back to it READ-ONLY (never written to
    again, so the two locations cannot diverge)."""
    try:
        real = str(Path(chain_path).resolve())
    except OSError:  # pragma: no cover - resolve() is non-strict on 3.6+
        real = os.path.abspath(str(chain_path))
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:32]
    return _mac_sentinel_path().parent / "chain_ids" / digest


def _legacy_chain_path_record_path(chain_path: Path) -> Path:
    """Pre-R3-A3 (abspath-keyed) location — read-only compatibility."""
    digest = hashlib.sha256(os.path.abspath(str(chain_path)).encode("utf-8")).hexdigest()[:32]
    return _mac_sentinel_path().parent / "chain_ids" / digest


def _read_chain_path_record(chain_path: Path) -> dict | None:
    try:
        candidates = [_chain_path_record_path(chain_path)]
        legacy = _legacy_chain_path_record_path(chain_path)
        if legacy != candidates[0]:
            candidates.append(legacy)
        for rp in candidates:
            if not rp.exists():
                continue
            d = json.loads(rp.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not isinstance(d.get("genesis"), str) or not d["genesis"]:
                continue
            return d
        return None
    except Exception:  # noqa: BLE001
        return None


def _write_chain_path_record(chain_path: Path, rec: dict) -> None:
    """Atomic (tmp + os.replace), 0600. Best-effort: never breaks an audit write."""
    try:
        rp = _chain_path_record_path(chain_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        tmp = rp.with_name(rp.name + f".{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec))
        os.replace(tmp, rp)
    except Exception:  # noqa: BLE001
        pass


def _record_chain_path_state(chain_path: Path, *, genesis: str, tail: str,
                             legacy_prefix: int, mac: bool) -> None:
    """Writer side, under the chain lock, after every chained write.

    Creates the record on first sight; afterwards only ``tail`` and ``mac``
    move. A genesis mismatch is NOT reconciled here — the record keeps naming
    the chain that was anchored, so every later verify reports
    ``chain_replaced`` until the operator restores the chain (or, for a
    legitimate rotation, the sealer called :func:`note_chain_rotation`)."""
    if not genesis or not tail or _skip_out_of_tree_markers(chain_path):
        return
    existing = _read_chain_path_record(chain_path)
    if existing is None:
        _write_chain_path_record(chain_path, {
            "genesis": genesis, "tail": tail, "legacy_prefix": int(legacy_prefix),
            "mac": bool(mac), "ts": time.time(),
        })
        return
    if existing.get("genesis") != genesis:
        return  # chain_replaced — leave the anchored identity untouched
    existing["tail"] = tail
    existing["mac"] = bool(existing.get("mac")) or bool(mac)
    existing["ts"] = time.time()
    _write_chain_path_record(chain_path, existing)


# ── R4 — chain-convergence seams: make a SPLIT reachable, never merged ───────
#
# Six chain files held one tenant's GDPR Art. 30 trail on the maintainer install
# (see ``forge/paths.py::tenant_audit_chain`` for the measured breakdown). The
# forward fix is that every writer now resolves ONE path. That leaves the
# historical files: append-only and hash-chained, so merging, reordering or
# deleting them would destroy the exact integrity property the trail exists for.
#
# What is admissible is a POINTER. When a writer converges onto the canonical
# chain and a sibling chain for the same scope exists, we
#   (a) append ONE chained ``audit.chain_supersedes`` record to the CANONICAL
#       chain naming the sibling's path key, genesis, final tail hash, byte size
#       and record count — so an auditor reading the canonical chain learns the
#       sibling exists and can verify it end-to-end against the recorded tail;
#   (b) write the reverse pointer (``superseded_by``) into the SIBLING's
#       out-of-tree chain-identity record — so an auditor who starts from the
#       sibling is led forward. The reverse pointer is deliberately NOT appended
#       to the sibling file: the seam must not itself extend a chain that is
#       being frozen, and the identity record already lives outside the audit
#       tree next to the anchor key, where a filesystem attacker who can rewrite
#       audit.jsonl cannot reach it.
#
# Both halves are idempotent — a seam is recorded once per (canonical, sibling)
# pair, keyed on the sibling's tail at the moment of convergence.

CHAIN_SEAM_EVENT = "audit.chain_supersedes"


def chain_path_key(chain_path: Path) -> str:
    """Stable, host-independent handle for a chain FILE: sha256(realpath)[:32].

    The same digest ``_chain_path_record_path`` indexes identity records by, so a
    seam record's ``superseded_key`` names a record an auditor can actually open.
    """
    try:
        real = str(Path(chain_path).resolve())
    except OSError:
        real = os.path.abspath(str(chain_path))
    return hashlib.sha256(real.encode("utf-8")).hexdigest()[:32]


def _chain_stats(chain_path: Path) -> tuple[int, int]:
    """``(size_bytes, record_count)``; ``(0, 0)`` when the file is absent."""
    try:
        size = chain_path.stat().st_size
    except OSError:
        return 0, 0
    n = 0
    try:
        with chain_path.open("rb") as fh:
            for _ in fh:
                n += 1
    except OSError:
        return size, 0
    return size, n


def record_chain_supersession(
    canonical: Path, superseded: Path, *, reason: str = "chain_convergence",
    tenant_id: str | None = None,
) -> dict[str, Any] | None:
    """Link a live canonical chain to a sibling chain it supersedes.

    Returns the written seam record, or ``None`` when there is nothing to link
    (the sibling is absent/empty, is the same file, or the seam already exists).
    Never merges, rewrites, reorders or truncates either chain.
    """
    try:
        canonical = Path(canonical)
        superseded = Path(superseded)
        if not superseded.is_file():
            return None
        try:
            if canonical.resolve() == superseded.resolve():
                return None  # one file, two names (the ADR-0007 compat symlink)
        except OSError:
            pass
        try:
            if superseded.stat().st_size == 0:
                return None
        except OSError:
            return None
        tail = _read_chain_tail(superseded) or ""
        sup_key = chain_path_key(superseded)
        can_key = chain_path_key(canonical)

        # Idempotence FIRST, and deliberately before any O(n) work. The sibling's
        # identity record remembers the seam we wrote for it; re-seam only when
        # its tail has MOVED since (a writer we have not converged yet is still
        # appending there — worth recording again).
        #
        # ``_chain_stats`` counts records by reading the whole file. On the
        # maintainer install the largest sibling is 315 MB, and this runs from
        # the BOOT tripwire — computing it before the idempotence check would
        # add a 315 MB read to every single boot, forever, to re-derive a number
        # that has not changed. That is exactly the unbounded O(n) boot cost the
        # ADR-0640 R4 prefix witness exists to remove; do not reintroduce it.
        existing = _read_chain_path_record(superseded) or {}
        prior = existing.get("superseded_by")
        if isinstance(prior, dict) and prior.get("canonical_key") == can_key \
                and prior.get("tail") == tail:
            return None

        size, records = _chain_stats(superseded)
        if size == 0 or records == 0:
            return None
        genesis = _chain_identity(superseded) or ""

        rec = write_event(
            canonical, CHAIN_SEAM_EVENT, severity="WARNING",
            details={
                "seam": "chain_convergence",
                "seam_reason": str(reason)[:64],
                "superseded_key": sup_key,
                "superseded_genesis": genesis[:32],
                "superseded_tail": tail[:32],
                "superseded_size_bytes": size,
                "superseded_records": records,
                "canonical_key": can_key,
            },
        )
        # (b) reverse pointer, out-of-tree, next to the anchor key.
        if not _skip_out_of_tree_markers(superseded):
            merged = dict(existing)
            if not merged.get("genesis"):
                merged["genesis"] = genesis
            merged["tail"] = tail or merged.get("tail", "")
            merged["superseded_by"] = {
                "canonical_key": can_key,
                "canonical_path": _resolved_str(canonical),
                "tail": tail,
                "seam_hash": str(rec.get("hash", "")),
                "ts": time.time(),
            }
            _write_chain_path_record(superseded, merged)
        return rec
    except Exception:  # noqa: BLE001 — a seam must never break an audit write
        return None


def chain_seam_links(chain_path: Path) -> list[dict[str, Any]]:
    """Every sibling chain reachable from *chain_path*, in either direction.

    Traversal for an auditor (and for ``tests/security/test_audit_chain_seam.py``):

    * FORWARD — reading the canonical chain, every ``audit.chain_supersedes``
      record yields ``{"direction": "supersedes", "key", "genesis", "tail",
      "records", "size_bytes"}``: enough to locate the sibling's identity record
      and verify the sibling against the tail hash recorded here.
    * BACKWARD — reading a superseded chain, its out-of-tree identity record
      yields ``{"direction": "superseded_by", "key", "path", "tail", "seam_hash"}``,
      pointing at the chain that took over.

    Returns ``[]`` when the chain stands alone.
    """
    out: list[dict[str, Any]] = []
    try:
        with Path(chain_path).open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if CHAIN_SEAM_EVENT not in line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if r.get("event_type") != CHAIN_SEAM_EVENT:
                    continue
                d = r.get("details") or {}
                out.append({
                    "direction":  "supersedes",
                    "key":        d.get("superseded_key", ""),
                    "genesis":    d.get("superseded_genesis", ""),
                    "tail":       d.get("superseded_tail", ""),
                    "records":    d.get("superseded_records", 0),
                    "size_bytes": d.get("superseded_size_bytes", 0),
                    "seam_hash":  r.get("hash", ""),
                })
    except OSError:
        pass
    rec = _read_chain_path_record(chain_path) or {}
    back = rec.get("superseded_by")
    if isinstance(back, dict):
        out.append({
            "direction": "superseded_by",
            "key":       back.get("canonical_key", ""),
            "path":      back.get("canonical_path", ""),
            "tail":      back.get("tail", ""),
            "seam_hash": back.get("seam_hash", ""),
        })
    return out


# ── ADR-2058: console READERS traverse seam-linked history ─────────────────
#
# After a chain loss (ADR-2058) or a convergence (ADR-0650) the canonical file
# is young and its past lives in sibling files it links to by a forward
# ``audit.chain_supersedes`` seam. Those files are append-only history: never
# merged, rewritten, reordered or deleted. A console reader that aggregates
# (usage, cost, learning, maturity) must see them or the operator's console
# shows no history at all; a VERIFIER must not — the tripwire, the daily verify
# and every compliance check read the canonical chain alone, exactly as before.
#
# Resolution is by ``chain_path_key`` (sha256 of the resolved path): a seam
# names its sibling by key, never by path, so the candidates are the regular
# files next to the canonical chain and in its ``recovered/`` subdirectory.
# A file whose name contains ``.corrupt-`` stays linked for auditors but never
# feeds a dashboard — a known-corrupt fragment would count garbage as history.

CHAIN_HISTORY_SUBDIR = "recovered"
_CORRUPT_MARKER = ".corrupt-"

_history_cache: dict[str, tuple[tuple, list[Path]]] = {}
_history_cache_lock = threading.Lock()


def _stat_sig(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


#: resolved path → (inode, bytes scanned, forward seam keys found so far).
#: Chains are append-only, so a seam scan resumes where the last one stopped:
#: a reader polling a 315 MB history file (or a canonical chain that grows on
#: every request) pays for the new bytes only. A new inode or a file shorter
#: than the scanned offset (rotation, truncation) restarts the scan.
_seam_scan_cache: dict[str, tuple[int, int, list[str]]] = {}
#: resolved path → (inode, ts of its first parseable record or None).
_first_ts_cache: dict[str, tuple[int, float | None]] = {}


def _forward_seam_keys(chain_path: Path) -> list[str]:
    """``superseded_key`` of every forward seam record in *chain_path*."""
    try:
        real = str(chain_path.resolve())
        st = chain_path.stat()
    except OSError:
        return []
    with _history_cache_lock:
        hit = _seam_scan_cache.get(real)
    offset, keys = 0, []
    if hit is not None and hit[0] == st.st_ino and hit[1] <= st.st_size:
        offset, keys = hit[1], list(hit[2])
    needle = CHAIN_SEAM_EVENT.encode("utf-8")
    try:
        with chain_path.open("rb") as fh:
            fh.seek(offset)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break  # a torn / still-being-written last line: next time
                offset += len(raw)
                if needle not in raw:
                    continue
                try:
                    r = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(r, dict) or r.get("event_type") != CHAIN_SEAM_EVENT:
                    continue
                key = (r.get("details") or {}).get("superseded_key")
                if isinstance(key, str) and key:
                    keys.append(key)
    except OSError:
        return keys
    with _history_cache_lock:
        _seam_scan_cache[real] = (st.st_ino, offset, list(keys))
    return keys


def _record_epoch(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str) and raw:
        try:
            return float(raw)
        except ValueError:
            pass
        try:
            from datetime import datetime, timezone  # noqa: PLC0415
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _first_record_ts(path: Path, *, max_lines: int = 1000) -> float | None:
    """ts of the first parseable record of *path* (``None`` when there is none
    within the first ``max_lines`` lines). Cached per inode: the first record
    of an append-only file does not change."""
    try:
        real = str(path.resolve())
        ino = path.stat().st_ino
    except OSError:
        return None
    with _history_cache_lock:
        hit = _first_ts_cache.get(real)
    if hit is not None and hit[0] == ino:
        return hit[1]
    found: float | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(rec, dict):
                    continue
                ts = _record_epoch(rec.get("ts", rec.get("timestamp")))
                if ts is not None:
                    found = ts
                    break
    except OSError:
        return None
    with _history_cache_lock:
        _first_ts_cache[real] = (ino, found)
    return found


def chain_history_files(chain_path: Path) -> list[Path]:
    """The seam-linked HISTORY files of *chain_path*, oldest first.

    Follows every forward ``audit.chain_supersedes`` seam of the canonical
    chain — and, transitively, the seams inside those history files — to a real
    file among the regular files in ``chain_path.parent`` and
    ``chain_path.parent / "recovered"`` whose ``chain_path_key`` equals the
    seam's ``superseded_key``. Files whose name contains ``.corrupt-`` are
    skipped (and not traversed). The canonical file itself is never returned.

    Ordered by the ts of each file's first parseable record (a file with none
    sorts last among the history). For READERS only — a verifier must keep
    reading the canonical chain alone. Never raises; ``[]`` when the chain has
    no seams, when no seam resolves, or on any error.

    Cached per (canonical path, canonical size+mtime, both directories'
    size+mtime): history files are immutable, a new seam changes the canonical
    file, and a file restored into either directory changes that directory.
    """
    try:
        chain_path = Path(chain_path)
        try:
            real = str(chain_path.resolve())
        except OSError:
            real = os.path.abspath(str(chain_path))
        dirs = [chain_path.parent, chain_path.parent / CHAIN_HISTORY_SUBDIR]
        sig = (_stat_sig(chain_path), *(_stat_sig(d) for d in dirs))
        if sig[0] is None:
            return []
        with _history_cache_lock:
            hit = _history_cache.get(real)
            if hit is not None and hit[0] == sig:
                return list(hit[1])

        canonical_key = chain_path_key(chain_path)
        pending = _forward_seam_keys(chain_path)
        found: dict[str, Path] = {}
        if pending:
            candidates: dict[str, Path] = {}
            for d in dirs:
                try:
                    entries = sorted(d.iterdir())
                except OSError:
                    continue
                for cand in entries:
                    try:
                        if not cand.is_file():
                            continue
                    except OSError:
                        continue
                    key = chain_path_key(cand)
                    if key == canonical_key:
                        continue
                    candidates.setdefault(key, cand)
            seen: set[str] = {canonical_key}
            while pending:
                key = pending.pop(0)
                if key in seen:
                    continue
                seen.add(key)
                cand = candidates.get(key)
                if cand is None or _CORRUPT_MARKER in cand.name:
                    continue
                found[key] = cand
                pending.extend(_forward_seam_keys(cand))

        def _order(p: Path) -> tuple[int, float, str]:
            ts = _first_record_ts(p)
            return (1, 0.0, p.name) if ts is None else (0, ts, p.name)

        ordered = sorted(found.values(), key=_order)
        with _history_cache_lock:
            _history_cache[real] = (sig, list(ordered))
        return ordered
    except Exception:  # noqa: BLE001 — a reader aid must never break a reader
        return []


def iter_chain_records(
    chain_path: Path, *, include_history: bool = True,
    needles: tuple[str, ...] | None = None,
) -> Iterator[dict[str, Any]]:
    """Parsed records of the seam-linked history files (oldest first), then of
    the canonical *chain_path*. Tolerant of blank, torn and non-JSON lines and
    of unreadable files; never raises.

    ``needles``: when given, a line is JSON-decoded only if it contains one of
    these substrings — the cheap pre-filter every large-chain reader wants.

    For console READERS that aggregate history. Verifiers, the boot tripwire
    and compliance checks read the canonical chain alone and must not use this.
    """
    files: list[Path] = list(chain_history_files(chain_path)) if include_history else []
    files.append(Path(chain_path))
    for path in files:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if needles is not None and not any(n in line for n in needles):
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001 — a torn line is normal
                        continue
                    if isinstance(rec, dict):
                        yield rec
        except OSError:
            continue


#: Read granularity of the backward reader. A last-N view touches roughly
#: ``max_records`` lines, so one chunk covers the common case.
_REVERSE_CHUNK = 64 * 1024
#: Default byte budget of ``last_chain_records`` (mirrored by the forwarder).
LAST_N_DEFAULT_MAX_BYTES = 1 << 20
#: Lines per file that are re-sorted by ts before they enter the merge.
#: ``write_event`` stamps ``ts`` before it takes the chain lock, so concurrent
#: writers leave small inversions in file order; a window absorbs those and
#: lets an isolated low-ts record sink below the older lines around it.
_REORDER_WINDOW = 256


def _iter_lines_newest_first(
    path: Path, max_scan_bytes: int | None = None,
) -> Iterator[bytes]:
    """Raw lines of *path*, last line first, read backwards in chunks.

    I/O is lazy: a chunk is read only when the consumer asks for a line beyond
    the ones already read. That bounds I/O by what the caller CONSUMES, which
    is not the same as what it returns: lines a caller skips (a needle filter,
    a torn line) are read too. ``max_scan_bytes`` caps the bytes read from the
    end of this file; the line cut at that boundary is yielded only if it is
    complete (the byte before it is a newline).

    A missing or unreadable file yields nothing. A line split across two chunks
    is reassembled. If a read returns fewer bytes than requested (the file
    shrank under the reader), iteration stops: joining a short block to the
    carried tail would yield a line that was never written.
    """
    try:
        fh = path.open("rb")
    except OSError:
        return
    with fh:
        try:
            pos = fh.seek(0, os.SEEK_END)
        except OSError:
            return
        carry = b""
        scanned = 0
        while pos > 0:
            step = min(_REVERSE_CHUNK, pos)
            if max_scan_bytes is not None:
                step = min(step, max_scan_bytes - scanned)
                if step <= 0:
                    break
            pos -= step
            try:
                fh.seek(pos)
                block = fh.read(step)
            except OSError:
                return
            if len(block) != step:
                return  # the file shrank: stop rather than glue the wrong bytes
            scanned += step
            parts = (block + carry).split(b"\n")
            carry = parts[0]  # may continue in the previous chunk
            for part in reversed(parts[1:]):
                yield part
        if pos == 0:
            yield carry  # the first line of the file
            return
        # Stopped at the scan limit: the carried piece is a whole line only if
        # the byte before it ends the previous line.
        try:
            fh.seek(pos - 1)
            if fh.read(1) == b"\n":
                yield carry
        except OSError:
            return


def _newest_first_entries(
    path: Path, needles: tuple[bytes, ...] | None,
    max_scan_bytes: int | None = None,
) -> Iterator[tuple[float, int, dict[str, Any]]]:
    """``(key, bytes, record)`` of one file, newest first, with ``key``
    non-increasing — the precondition of the k-way merge.

    File order is not strictly ts order (see ``_REORDER_WINDOW``), and a
    record may carry no ts. So: records pass through a heap of
    ``_REORDER_WINDOW`` lines that releases the largest ts first (equal ts:
    newer file position first); the released key is clamped to the running
    minimum of the keys released before it, so one stream can never stall
    behind the others. A record without a parseable, finite ts takes the ts
    of the record read just before it (its newer neighbour); untimed lines at
    the very end of a file take the ts of the first timed line below them. A
    file with no timed record at all sorts after every timed record.

    A torn, blank or non-object line is skipped.
    """
    window = max(0, int(_REORDER_WINDOW))
    heap: list[tuple[float, int, int, dict[str, Any]]] = []
    seq = 0
    prev_ts: float | None = None
    head_untimed: list[tuple[int, dict[str, Any]]] = []
    floor = math.inf

    def _release() -> tuple[float, int, dict[str, Any]]:
        nonlocal floor
        neg_key, _seq, nbytes, rec = heapq.heappop(heap)
        key = min(-neg_key, floor)
        floor = key
        return (key, nbytes, rec)

    for raw in _iter_lines_newest_first(path, max_scan_bytes):
        if needles is not None and not any(n in raw for n in needles):
            continue
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 — a torn line is normal
            continue
        if not isinstance(rec, dict):
            continue
        nbytes = len(raw) + 1
        ts = _record_epoch(rec.get("ts", rec.get("timestamp")))
        if ts is not None and not math.isfinite(ts):
            ts = None  # NaN / inf would break the ordering
        if ts is None:
            if prev_ts is None:
                head_untimed.append((nbytes, rec))
                continue
            key = prev_ts
        else:
            key = ts
            prev_ts = ts
            for h_nbytes, h_rec in head_untimed:  # newer position: pushed first
                heapq.heappush(heap, (-key, seq, h_nbytes, h_rec))
                seq += 1
            head_untimed.clear()
        heapq.heappush(heap, (-key, seq, nbytes, rec))
        seq += 1
        while len(heap) > window:
            yield _release()
    for h_nbytes, h_rec in head_untimed:  # the file has no timed record at all
        heapq.heappush(heap, (math.inf, seq, h_nbytes, h_rec))  # key -inf
        seq += 1
    while heap:
        yield _release()


def _merged_newest_first(
    chain_path: Path, *, include_history: bool, needles: tuple[str, ...] | None,
    max_scan_bytes: int | None = None,
) -> Iterator[tuple[float, int, dict[str, Any]]]:
    """The canonical chain and its seam-linked history, merged on the per-file
    keys of ``_newest_first_entries`` (newest first). Each file is read lazily
    from its end, so the merge pulls roughly what its caller consumes plus
    ``_REORDER_WINDOW`` lines per file."""
    paths: list[Path] = list(chain_history_files(chain_path)) if include_history else []
    paths.append(Path(chain_path))
    nd = None if needles is None else tuple(n.encode("utf-8") for n in needles)
    streams = [_newest_first_entries(p, nd, max_scan_bytes) for p in paths]
    return heapq.merge(*streams, key=lambda e: e[0], reverse=True)


def last_chain_records(
    chain_path: Path, *, max_records: int,
    max_bytes: int | None = LAST_N_DEFAULT_MAX_BYTES,
    include_history: bool = True, needles: tuple[str, ...] | None = None,
    max_scan_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """The newest records of *chain_path* and its seam-linked history, newest
    first, for a LAST-N VIEW.

    The caps apply AFTER the k-way merge on record ``ts``: ``max_records`` is
    the number of globally newest records, and ``max_bytes`` (raw line bytes
    plus one newline each) cuts the merged order as a prefix, never skipping
    ahead. The newest record is returned even when it alone exceeds
    ``max_bytes``, so ``[]`` always means "no matching record", never "cap
    reached". A legacy history file that still receives appends can hold
    records newer than the canonical tail, so the canonical file alone is not
    "the last N". Ordering within one file: see ``_newest_first_entries``.

    ``needles``: as in ``iter_chain_records``, a line is JSON-decoded only if it
    contains one of them. Skipped lines do not count against ``max_records``,
    so with a rare needle the reader keeps reading; ``max_scan_bytes`` bounds
    the bytes read from the end of EACH file (canonical and every history
    file), at the cost of not seeing anything older than that.

    NOT for aggregates. A total over a window (ADR-0760 usage, cost, counts)
    must read the whole window with the forward readers; capping it silently
    under-counts. Blocking file I/O: call it off the event loop. Never raises
    on a torn, shrinking or missing file.
    """
    if max_records < 0:
        raise ValueError("max_records must be >= 0")
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes must be >= 0")
    if max_scan_bytes is not None and max_scan_bytes < 0:
        raise ValueError("max_scan_bytes must be >= 0")
    if max_records == 0:
        return []
    out: list[dict[str, Any]] = []
    used = 0
    merged = _merged_newest_first(
        Path(chain_path), include_history=include_history, needles=needles,
        max_scan_bytes=max_scan_bytes,
    )
    for _key, nbytes, rec in merged:
        if len(out) >= max_records:
            break
        if max_bytes is not None and out and used + nbytes > max_bytes:
            break
        out.append(rec)
        used += nbytes
    return out


def note_chain_rotation(chain_path: Path, *, link_hash: str) -> None:
    """Layer 37 rotation hook: the sealer just replaced ``chain_path`` with a
    fresh live file whose only record is the ``audit.rotation_link`` hashing
    to ``link_hash``. Re-anchor the path-keyed identity to that genesis and
    remember where it came from. Called under the rotation lock; best-effort."""
    if not link_hash or _skip_out_of_tree_markers(chain_path):
        return
    existing = _read_chain_path_record(chain_path) or {}
    history = list(existing.get("rotated_from") or [])
    if existing.get("genesis"):
        history.append(str(existing["genesis"])[:16])
    _write_chain_path_record(chain_path, {
        "genesis": link_hash, "tail": link_hash, "legacy_prefix": 0,
        "mac": bool(existing.get("mac")), "ts": time.time(),
        "rotated_from": history[-32:],
        # R3-A1: the OUT-OF-TREE fact that this genesis is a rotation link the
        # sealer minted. Nothing inside audit.jsonl can produce it, so it — not
        # the shape of a record in the file — is what later verifies consult.
        "rotation_genesis": str(link_hash),
    })


# ── ADR-0640 R4: durable PREFIX WITNESS (boot-path memoisation) ─────────────
#
# ``audit_chain_history_clean`` walks the WHOLE chain on every boot. On the
# maintainer install that is 315 MB / 588 827 records / ~5.7 s, and the cost is
# O(n) in a file that only ever grows — so boot time (and every test that boots
# the console app) rises without bound. Skipping history verification is not an
# option: a break anywhere in an append-only file is permanent and must stay
# visible.
#
# The chain is append-only, so a prefix that verified once and is PROVABLY
# unchanged need not be re-walked. "Provably unchanged" is a SHA-256 over the
# prefix bytes — not the record count, not the tail hash, not an mtime. That
# distinction is the whole security argument:
#
#   * a tail-hash-at-offset witness would be forgeable — edit a record in the
#     middle of the prefix and rehash forward is caught, but edit it WITHOUT
#     rehashing (which is exactly the "tampered"/"mac_tampered" class this
#     verifier exists to find) leaves the hash at the offset untouched;
#   * a byte digest is invalidated by ANY change to ANY byte of the prefix —
#     an in-place edit, a truncation, a whole-file replacement, a prepend, a
#     re-encoded line — and any mismatch falls back to a FULL walk.
#
# What is memoised is therefore only the LINE-NUMBERED problems and the
# loop-carried state (chain position, MAC epoch, tail window) of a byte range
# that has been re-proven identical this very boot. Detecting an arbitrary
# silent byte change in an n-byte file cannot cost less than reading n bytes;
# what the witness removes is the per-record JSON parse + canonicalisation +
# two SHA-256s + HMAC, which is ~30x the cost of the raw read.
#
# The witness lives beside the anchor key (``chain_witness/<sha256(realpath)>``,
# 0600), keyed by the resolved path exactly like the chain-identity record, and
# is itself MAC'd under the anchor key. Missing, unreadable, version-mismatched,
# MAC-invalid, path-mismatched, key-rotated, shorter-than-claimed or
# digest-mismatched → FULL walk. There is no path from a bad witness to trust.

_CHAIN_WITNESS_VERSION = 1
#: A witness stores the prefix's line-numbered problems verbatim. A chain with
#: more than this many is pathological; refuse to memoise it rather than write
#: a multi-megabyte witness (correctness is unaffected — it just walks fully).
_CHAIN_WITNESS_MAX_PROBLEMS = 20000


def _verify_no_key_ok() -> bool:
    """The witness's ``no_key_ok`` flag — always ``False`` (review 2026-11-05, SEC-12).

    ``CORVIN_AUDIT_VERIFY_NO_KEY_OK`` used to be read HERE, inside the library,
    so the variable set in a service environment relaxed every verifier in that
    process — including the boot tripwire's (``verify_chain_incremental``) — and
    a missing or emptied anchor key passed the chain on hashes alone. The
    relaxation is now an explicit ``verify_chain(..., allow_missing_key=True)``
    argument that only the ``voice-audit`` cross-host CLI passes; the witness
    path (tripwire / integrity monitor) never relaxes, and a witness written
    under the old relaxed mode no longer matches and forces a full walk.
    """
    return False


def _resolved_str(path: Path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:  # pragma: no cover - resolve() is non-strict
        return os.path.abspath(str(path))


def _chain_witness_path(chain_path: Path) -> Path:
    """Beside the anchor key, keyed on the RESOLVED path (R3-A3 rationale)."""
    digest = hashlib.sha256(_resolved_str(chain_path).encode("utf-8")).hexdigest()[:32]
    return _mac_sentinel_path().parent / "chain_witness" / digest


def _witness_anchor_fp() -> str:
    """Identity of the key the memoised MAC verdicts were produced under.

    A rotated, removed or newly-refused anchor key changes every ``mac_*``
    verdict in the prefix, so the witness must not survive it."""
    ak = _anchor_key()
    if ak is None:
        return "none:" + (_ANCHOR_KEY_REFUSED or "absent")
    return "key:" + hashlib.sha256(b"corvin.chain.witness\n" + ak).hexdigest()[:32]


def _witness_mac(payload: str) -> str | None:
    ak = _anchor_key()
    if ak is None:
        return None
    return hmac.new(ak, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _prefix_hasher(path: Path, nbytes: int):
    """SHA-256 over the first *nbytes* bytes, or ``None`` if the file is shorter.

    Returns the live hasher so the caller can keep feeding it the suffix and get
    the NEXT witness's digest without a second pass over the prefix."""
    h = hashlib.sha256()
    remaining = int(nbytes)
    try:
        with Path(path).open("rb") as fh:
            while remaining > 0:
                chunk = fh.read(min(1 << 20, remaining))
                if not chunk:
                    return None
                remaining -= len(chunk)
                h.update(chunk)
    except OSError:
        return None
    return h


def _read_chain_witness(chain_path: Path, *, initial_prev: str):
    """``(state, hasher)`` when a witness is valid for *chain_path* right now.

    Fail-closed in every branch: any doubt returns ``(None, None)`` and the
    caller does a full walk."""
    if _skip_out_of_tree_markers(chain_path) or _VERIFY_SIGS:
        return None, None
    try:
        wp = _chain_witness_path(chain_path)
        if not wp.exists():
            return None, None
        doc = json.loads(wp.read_text(encoding="utf-8"))
        body = doc.get("body") if isinstance(doc, dict) else None
        if not isinstance(body, dict) or int(body.get("v", 0)) != _CHAIN_WITNESS_VERSION:
            return None, None
        expected_mac = _witness_mac(_canonical(body))
        got_mac = doc.get("mac")
        if expected_mac is None:
            # No anchor key: nothing can authenticate the witness, so only a
            # witness that was itself written key-less is admissible — and the
            # anchor fingerprint below pins that it was the same key-less state.
            if got_mac is not None:
                return None, None
        elif not isinstance(got_mac, str) or not hmac.compare_digest(got_mac, expected_mac):
            return None, None
        if body.get("path") != _resolved_str(chain_path):
            return None, None
        if body.get("anchor") != _witness_anchor_fp():
            return None, None
        if body.get("initial_prev") != initial_prev:
            return None, None
        if bool(body.get("no_key_ok")) != _verify_no_key_ok():
            return None, None
        nbytes = int(body.get("bytes", 0))
        digest = body.get("digest")
        if nbytes <= 0 or not isinstance(digest, str) or not digest:
            return None, None
        if not isinstance(body.get("problems"), list) or not isinstance(
                body.get("recent_hashes"), list):
            return None, None
        st = Path(chain_path).stat()
        if st.st_size < nbytes:
            # Truncated / replaced by something shorter — the full walk (and its
            # tail-anchor + chain-identity checks) is what must report that.
            return None, None
        hasher = _prefix_hasher(Path(chain_path), nbytes)
        if hasher is None or not hmac.compare_digest(hasher.hexdigest(), digest):
            return None, None
        return body, hasher
    except Exception:  # noqa: BLE001 - a bad witness is never a reason to trust
        return None, None


def _write_chain_witness(chain_path: Path, state: dict, *, initial_prev: str,
                         hasher=None) -> None:
    """Persist the walk's end state. Best-effort: never breaks a verify."""
    if _skip_out_of_tree_markers(chain_path) or _VERIFY_SIGS:
        return
    if not state or not state.get("complete"):
        return  # the file ends mid-line: the byte range is not a record boundary
    nbytes = int(state.get("bytes", 0))
    if nbytes <= 0:
        return
    problems = list(state.get("problems") or [])
    if len(problems) > _CHAIN_WITNESS_MAX_PROBLEMS:
        return
    try:
        if hasher is None:
            hasher = _prefix_hasher(Path(chain_path), nbytes)
            if hasher is None:
                return
        body = {
            "v": _CHAIN_WITNESS_VERSION,
            "path": _resolved_str(chain_path),
            "initial_prev": initial_prev,
            "anchor": _witness_anchor_fp(),
            "no_key_ok": _verify_no_key_ok(),
            "bytes": nbytes,
            "lines": int(state.get("lines", 0)),
            "digest": hasher.hexdigest(),
            "prev": str(state.get("prev", "")),
            "chain_started": bool(state.get("chain_started")),
            "mac_required": bool(state.get("mac_required")),
            "mac_seen_count": int(state.get("mac_seen_count", 0)),
            "nonlink_chained": int(state.get("nonlink_chained", 0)),
            "recent_hashes": list(state.get("recent_hashes") or []),
            "problems": problems,
            "ts": time.time(),
        }
        doc = {"body": body, "mac": _witness_mac(_canonical(body))}
        wp = _chain_witness_path(chain_path)
        wp.parent.mkdir(parents=True, exist_ok=True)
        tmp = wp.with_name(wp.name + f".{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc))
        os.replace(tmp, wp)
    except Exception:  # noqa: BLE001
        pass


def _first_chained_record(chain_path: Path) -> dict | None:
    """The first hash-bearing record of a chain file, or ``None``."""
    try:
        with Path(chain_path).open("rb") as fh:
            for raw in fh:
                st = raw.strip()
                if not st:
                    continue
                try:
                    rec = json.loads(st)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(rec, dict) and rec.get("hash"):
                    return rec
    except OSError:
        return None
    return None


def _rotation_link_authenticated(chain_path: Path, pathrec: dict | None,
                                 genesis: str | None) -> bool:
    """True only when an OUT-OF-TREE fact says this genesis is a Layer 37 link.

    R3-A1 (2026-09-07). Round 2 recognised a rotation by the SHAPE of the first
    record in ``audit.jsonl``: event_type ``audit.rotation_link`` whose
    ``prev_hash`` equalled the tail in the path record. The in-code argument
    ("a rewriter cannot read the path record") was false — ``_record_chain_path_state``
    sets that tail to the hash of the last chained record on every write, so the
    recorded tail is byte-identical to the last ``hash`` IN THE FILE the attacker
    is rewriting. Forging a rotation_link genesis that borrows the file's own tail
    therefore suppressed ``chain_replaced`` + ``tail_truncated`` + ``mac_stripped_chain``
    in one move, and the only residue was a LINE-NUMBERED ``broken_chain`` at line 1
    which ``audit_chain_intact`` treats as historical once the file exceeds
    ``TAIL_RECORDS`` — a length the attacker chooses.

    Rotation is now recognised by facts an in-tree rewriter cannot mint:

    * ``pathrec["rotation_genesis"]`` — written by :func:`note_chain_rotation`,
      which ``audit_sealer.rotate_and_seal()`` calls under the rotation lock right
      after it wrote the link. It lives beside the anchor key.
    * the link's own ``mac``, an HMAC under the anchor key. The sealer has the key;
      an attacker who can only edit ``audit.jsonl`` does not.

    Neither present → not a rotation. Fail-closed: no key and no record means the
    answer is "no", never "probably"."""
    if not genesis:
        return False
    if isinstance(pathrec, dict):
        recorded = pathrec.get("rotation_genesis")
        if isinstance(recorded, str) and recorded and hmac.compare_digest(recorded, genesis):
            return True
    ak = _anchor_key()
    if ak is None:
        return False
    rec = _first_chained_record(chain_path)
    if not isinstance(rec, dict):
        return False
    if str(rec.get("event_type", "")) != "audit.rotation_link":
        return False
    mac = rec.get("mac")
    if not isinstance(mac, str) or not mac:
        return False
    canon = _canonical({k: v for k, v in rec.items()
                        if k not in CHAIN_HASH_EXCLUDED_FIELDS}).encode("utf-8")
    expected = hmac.new(ak, str(rec.get("prev_hash", "")).encode("utf-8") + b"\n" + canon,
                        hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(mac, expected)


def _is_legitimate_rotation(chain_path: Path, pathrec: dict,
                            genesis: str | None, genesis_prev: str) -> bool:
    """True when a changed genesis is a Layer 37 rotation or a seam-based chain convergence.

    A seam-based convergence (R4) has already been reconciled: the old chain was
    redirected to the canonical one via a ``superseded_by`` marker in the
    out-of-tree record. R4 convergence seams are permanent, so a pathrec
    that carries ``superseded_by`` is definitionally legitimate, not a
    replacement attack (R3-A1).

    Three conditions for L37 rotation, ALL required: the link binds to the tail this path record
    remembers, the genesis really is that link, and the rotation is
    AUTHENTICATED out of tree (:func:`_rotation_link_authenticated`). The last
    one is the load-bearing half — the first two are shape, and shape is exactly
    what an attacker rewriting the file controls (R3-A1)."""
    # R4 seam: chain was legitimately converged to a canonical path
    if isinstance(pathrec, dict) and pathrec.get("superseded_by"):
        return True

    if not genesis or not genesis_prev:
        return False
    recorded_tail = pathrec.get("tail")
    if not isinstance(recorded_tail, str) or not recorded_tail:
        return False
    if genesis_prev != recorded_tail:
        return False
    return _rotation_link_authenticated(chain_path, pathrec, genesis)


def _is_primary_live_layout(chain_path: Path) -> bool:
    """True for ``<root>/global/forge/audit.jsonl`` — the chain every
    ``write_event`` default resolver and the boot tripwire point at (repo
    ``.corvin``, ``~/.corvin`` and every ``tenants/<id>/global/forge``). The
    host-wide ``audit_mac_active`` sentinel is consulted ONLY for this layout:
    per-session / per-tenant-root chains that legitimately never carried a mac
    (incident 2026-06-17) are not under ``global/forge``."""
    try:
        p = Path(chain_path)
        return (p.name == "audit.jsonl" and p.parent.name == "forge"
                and p.parent.parent.name == "global")
    except Exception:  # noqa: BLE001
        return False


def _mac_chain_marker_path(chain_path: Path, *, genesis: str | None = None) -> Path:
    """Out-of-tree per-CHAIN marker recording that THIS chain has carried a mac.

    The host-global sentinel (``audit_mac_active``) cannot distinguish a chain
    that was fully mac-stripped from one that legitimately never carried a mac
    (a session that ran no mac-writing tool): once ANY chain on the host stamps
    the host sentinel, the full-strip detector would false-positive on every
    other zero-mac chain (incident 2026-06-17: 20+ legacy/session chains broke
    ``voice-audit verify --all``). A per-chain marker, keyed by the chain's
    absolute path and kept beside the anchor key (so a filesystem attacker who
    strips macs cannot also delete the proof), makes the detector sound: a chain
    that never had a mac has no marker and is exempt; a chain that had a mac and
    now carries none has its marker but zero macs → genuine strip.

    Keyed by the chain's GENESIS hash (F-A14) — content identity, not path —
    with the legacy path-keyed location as read-only fallback."""
    g = genesis or _chain_identity(chain_path)
    if g:
        return _mac_sentinel_path().parent / "mac_active_chains" / _marker_name(g)
    return _legacy_mac_chain_marker_path(chain_path)


def _chain_had_mac(chain_path: Path) -> bool:
    """True iff THIS chain has ever written a mac (per-chain marker present,
    under the genesis-keyed or the legacy path-keyed scheme)."""
    try:
        return (_mac_chain_marker_path(chain_path).exists()
                or _legacy_mac_chain_marker_path(chain_path).exists())
    except Exception:  # noqa: BLE001
        return False


def _mark_mac_active(now: float | None = None, chain_path: Path | None = None,
                     *, genesis: str | None = None) -> None:
    """Idempotently record that MAC writing is active — both host-wide and (when
    ``chain_path`` is given) per chain. Best-effort: a failure here must never
    break an audit write."""
    stamp = json.dumps({"since": now if now is not None else time.time()})
    try:
        sp = _mac_sentinel_path()
        if not sp.exists():
            sp.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(sp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(stamp)
            except FileExistsError:
                pass
    except Exception:  # noqa: BLE001
        pass
    if chain_path is not None and not _skip_out_of_tree_markers(chain_path):
        try:
            mp = _mac_chain_marker_path(chain_path, genesis=genesis)
            if not mp.exists():
                mp.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(str(mp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(stamp)
                except FileExistsError:
                    pass
        except Exception:  # noqa: BLE001
            pass


def _mac_active_since() -> float | None:
    """Return the timestamp MAC was first enabled on this host, or None when the
    sentinel is absent/unreadable. A legacy sentinel without a timestamp returns
    0.0 (treat all chains as post-MAC — conservative)."""
    try:
        sp = _mac_sentinel_path()
        if not sp.exists():
            return None
        raw = sp.read_text(encoding="utf-8").strip()
        if not raw:
            return 0.0
        try:
            return float(json.loads(raw).get("since", 0.0))
        except (ValueError, AttributeError, TypeError):
            return 0.0
    except Exception:  # noqa: BLE001
        return None


def _canonical(rec: dict[str, Any]) -> str:
    """Stable JSON serialization for hashing — sorted keys, no whitespace.

    allow_nan=False so a non-finite float can never produce a non-RFC-8259
    chain line (the floor already drops them; this is defence-in-depth)."""
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), allow_nan=False)


# ── Chain-integrity hash exclusion set (single source of truth) ─────────────
#
# Fields that ``write_event`` appends to a record AFTER computing ``hash`` and
# are therefore NOT part of the chain-integrity hash. Any verifier that
# recomputes the hash-link MUST exclude exactly this set — including CLAG's
# fast-path ``_verify_hash_link``. Drift between this set and a verifier's
# exclusion list manifests as a fail-closed false positive on every record
# that carries the missing field:
#   · ``mac``          — ADR-0137 M2 keyed MAC (added when an anchor key exists).
#   · ``hash``         — the field being recomputed itself.
#   · ``instance_id`` / ``instance_sig`` — ADR-0153 M3 additive per-event
#     attestation (out-of-band, NOT chain state). Adding these without updating
#     CLAG's verifier tripped the L22 engine-spawn gate on every signed
#     ``session.reset``.
CHAIN_HASH_EXCLUDED_FIELDS: tuple[str, ...] = (
    "hash", "mac", "instance_id", "instance_sig",
)


# ── ADR-0129 M1 — structural audit-detail allowlist (the floor) ─────────────
#
# The audit chain is permanent and tamper-evident; anything written here can
# never be redacted. This floor — enforced at the single chain-writer
# chokepoint — guarantees no emitter (guarded or not) can leak content / PII /
# secrets into a chain event's `details`, regardless of which layer wrote it.
#
# Design notes (false-positive avoidance is load-bearing):
#  * Content-ish names use EXACT key match so legit metadata survives:
#    "text" is forbidden but "text_len" is kept; "output"→drop but
#    "output_hash"→keep; "instruction"→drop but "instruction_hash"→keep;
#    "rows"→drop but "rows_sampled"→keep; "token"→drop but "tokens_used"/
#    "input_tokens"→keep.
#  * Only UNAMBIGUOUS secret tokens use substring match (db_password,
#    client_secret, …). "token" is deliberately NOT a substring (token counts
#    are legit metadata).
#  * Oversize string/blob values are dropped (content/transcripts are long;
#    metadata is short). Generous cap to avoid dropping legit reason strings.
#
# Never RAISES (audit is best-effort) and never logs the dropped VALUE — only
# the key name, inline under `_dropped_fields`.

_AUDIT_FORBIDDEN_EXACT: frozenset[str] = frozenset({
    "prompt", "output", "text", "transcript", "message", "content", "body",
    "instruction", "payload", "sample", "rows", "raw", "stdout", "stderr",
    "query", "token", "api_key", "apikey", "access_token", "refresh_token",
    "email", "password", "secret",
    # Writer-only markers — deny on INPUT so a caller can't forge them; the
    # writer re-injects the genuine ones after filtering (review HIGH #2/#3).
    "_dropped_fields", "_unfiltered", "_tail_truncated_since",
    "_chain_replaced_from", "_pii_fingerprinted",
})
_AUDIT_FORBIDDEN_SUBSTR: tuple[str, ...] = (
    "password", "passphrase", "secret", "credential", "private_key",
    "authorization", "cookie", "csrf", "api_key",
)
_AUDIT_MAX_DETAIL_VALUE_LEN = 2048

# High-precision SECRET shapes scanned in string VALUES (not just keys) —
# review MEDIUM #4. Deliberately ONLY unambiguous credential tokens: the
# surroundings review (2026-06) showed a broad email pattern here is a
# false-positive magnet — it matched WhatsApp JIDs (`…@s.whatsapp.net`),
# ActivityPub actor ids, email-channel chat_keys, and URL userinfo
# (`https://user@host/…`), silently dropping the payload of security events
# (path_gate.denied target/command), sender attribution, and error reasons.
# Those `@`-bearing values are pseudonymous IDs / URLs, NOT free-text PII.
# Email-as-PII is still caught by the `email` KEY denylist; a raw email under
# a benign key is a low-frequency residual risk we accept to keep the floor
# from corrupting the forensic trail. Credential tokens stay — they are
# unambiguous and high-value.
# Round 3 (R3-SEC-4 / R3-SEC-11). Building blocks of the key rules below.
#  * ``_KEY_BODY_GUARD``: a key body is NOT slug-shaped. A slug is at most 25
#    lower-case words (each up to 16 letters plus an optional short number, or
#    a short number alone) joined by ``-`` / ``_`` -
#    ``learn-model-cache-directory-v2``. (A digit alone does not tell a key
#    from a slug: that one ends in ``v2``.) That body rule is what
#    keeps ``/tmp/sk-learn-model-cache-directory-v2/x`` out, so the lookbehind
#    can go back to ``(?<![A-Za-z0-9])``: round 2 widened it to ``/ _ . -`` and
#    thereby let through every key behind a path, an env-style name or a dotted
#    config key (``/v1/keys/sk-...``, ``OPENAI_API_KEY_sk-...``,
#    ``cfg.key.sk-...``).
#  * Every unbounded scan is anchored or bounded: each alternative is linear
#    on a 100k-character adversarial value (pinned by
#    ``tests/security/test_r3_secret_regex.py``).
_SLUG_SEG = r"(?:[a-z]{1,16}\d{0,4}|\d{1,4})"
_KEY_BODY_GUARD = (
    r"(?!" + _SLUG_SEG + r"(?:[-_]" + _SLUG_SEG + r"){0,24}(?![A-Za-z0-9_-]))"
)
_AUDIT_SECRET_VALUE_RE = re.compile(
    # OpenAI / Anthropic / OpenRouter key. Not preceded by a letter or digit
    # (``task-...``, ``risk-...`` are words, not keys) - except directly after
    # an ESCAPED line break (``\nsk-...`` inside a JSON-encoded string).
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))sk-" + _KEY_BODY_GUARD + r"[A-Za-z0-9_-]{20,}"
    # ``sk-ant-`` is unambiguous: matched behind any prefix
    # (``x-api-key-sk-ant-api03-...``).
    r"|sk-ant-" + _KEY_BODY_GUARD + r"[A-Za-z0-9_-]{20,}"
    # A letter-glued legacy key (``tokensk-...``): only a pure alphanumeric
    # body mixing upper case, lower case and digits, so ``task-<hex id>`` and
    # ``task-<uuid>`` stay readable.
    r"|sk-(?=[A-Za-z0-9]{0,64}[A-Z])(?=[A-Za-z0-9]{0,64}[a-z])(?=[A-Za-z0-9]{0,64}\d)[A-Za-z0-9]{20,}"
    r"|(?<![A-Za-z0-9])xai-" + _KEY_BODY_GUARD + r"[A-Za-z0-9_-]{20,}"   # xAI key
    r"|AIza[0-9A-Za-z_-]{30,}"                          # Google API key
    r"|(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}"             # Hugging Face token
    r"|(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}"             # npm access token
    r"|glpat-[A-Za-z0-9_-]{20,}"                        # GitLab personal access token
    r"|github_pat_[A-Za-z0-9_]{20,}"                    # GitHub fine-grained PAT
    r"|(?<![A-Za-z0-9])[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"   # Stripe secret / restricted key
    # Telegram bot token: <bot id>:<35 url-safe chars>.
    r"|(?<![A-Za-z0-9:])\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"
    # Discord bot token: base64(user id) . timestamp . hmac.
    r"|(?<![A-Za-z0-9_.-])[MNO][A-Za-z0-9_-]{23,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}"
    # URL userinfo WITH a password. Scheme, user and password are length-bounded
    # (R3-SEC-11): the unbounded scheme made this alternative quadratic - 5.5 s
    # on 100k letters.
    r"|[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s/:@]{0,256}:[^\s/@]{1,512}@"
    # Authorization header value, any case: a token68-shaped value with at
    # least one digit. ``\S{20,}`` matched prose ("the bearer
    # authentication_is_not_configured...").
    r"|(?i:bearer)\s{1,8}(?=[A-Za-z0-9._~+/=-]{0,200}\d)[A-Za-z0-9._~+/=-]{20,}"
    r"|AKIA[0-9A-Z]{16}"                                # AWS access key id
    # AWS secret access key: 40 base64 characters after its name (a bare
    # 40-character string is indistinguishable from a SHA-1).
    r"|(?i:aws_secret_access_key)[\"'\s:=]{1,8}[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
    # JWT. Anchored at the start of its run so a long ``eyJeyJ...`` value is
    # scanned once, not once per ``eyJ``.
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"             # PEM private key
    r"|gh[pousr]_[A-Za-z0-9]{20,}"                      # GitHub token
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"                    # Slack token
)

# ADR-0129 M2 — optional per-event POSITIVE allowlist (tightening on top of
# the M1 denylist floor). For a registered event type, ONLY these keys (plus
# the structural ``_dropped_fields`` / ``tenant_id`` reserved keys) survive;
# unknown keys are dropped + flagged. Unregistered events fall back to the
# denylist-only floor. Registered conservatively: only event families whose
# exact field set is known + tested (start with the audit events this floor's
# authors own — the previously-UNGUARDED sensitive ones). Other layers keep
# their own pre-write allowlists (console/compute) as defence-in-depth.
# Structural forensic spine — these survive a positive allowlist regardless of
# which event registers (review MEDIUM #5: prevents silently dropping the
# cross-event context when a bridge event that goes through audit_event —
# which injects channel/chat_key/user/persona — is later allowlisted).
#: Structural spine. These keys survive both the M2 positive allowlist and the
#: F-A4 vocabulary floor for EVERY event type, because they are what makes a
#: record attributable (GDPR Art. 30). The exemption is from the KEY filters
#: only — since 2026-09-07 their VALUES are PII-scanned like any other, and a
#: value with an email/phone shape is replaced by its sha256[:8] fingerprint
#: rather than dropped (see :func:`filter_audit_details`). Adding a key here
#: means "this names WHO/WHERE, never WHAT" — never a message, reason or title.
_AUDIT_RESERVED_KEYS: frozenset[str] = frozenset({
    "tenant_id", "channel", "chat_key", "user", "persona",
})
# F-A4 (2026-09-07) — the floor is DEFAULT-DENY for keys. An event type with a
# registered positive allowlist admits only its own keys; every OTHER event
# type admits only keys from this universal metadata vocabulary. Anything else
# is dropped and named in ``_dropped_fields`` — never widened back to
# allow-all. The vocabulary was built from a static scan of every emitter in
# the repo (details={...} literals and audit_event(**kw) forwards) minus the
# content/PII-shaped names ("snippet", "line_excerpt", "userName", "request",
# …). Adding a key here is a maintainer decision: it must be metadata — an id,
# a count, a code, a hash prefix — never free text, never a raw identifier of
# a natural person. The values under these keys are additionally scanned for
# email/phone shapes (``_audit_value_pii``) on non-allowlisted event types.
#
# HOW A WRITER GETS ITS KEYS THROUGH (read this before adding to the set):
#   1. Preferred — register a per-event positive allowlist once at import time:
#          from forge.security_events import register_event_allowlist
#          register_event_allowlist("my.event", {"run_id", "outcome", "count"})
#      Only those keys (plus the reserved structural spine channel/chat_key/
#      user/persona/tenant_id) survive for that event type; the universal
#      vocabulary below is then NOT consulted for it.
#   2. Otherwise the top-level keys of ``details`` must be in
#      ``_AUDIT_KNOWN_KEYS``. Unknown keys are dropped — never written — and
#      their NAMES (never values) are listed under ``details._dropped_fields``,
#      so a writer whose keys vanish can see exactly which ones to register.
#   3. Nested dict keys are not vocabulary-checked; they pass the denylist
#      floor (``_AUDIT_FORBIDDEN_*``), the oversize cap and the PII value scan.
# A record's chain reference (``audit_ref``), identifiers (``*_id``), counts,
# codes, hashes and outcomes are the shape this vocabulary admits.
_AUDIT_KNOWN_KEYS: frozenset[str] = frozenset({
    "acs_id", "action", "action_id", "action_type", "activated", "actor_id", "actor_id_prefix",
    "adapter", "adaptive_n", "age_s", "agent_prefix", "aggregate_score", "allowed",
    "allowed_engines", "approver_count", "artifact_count", "asst_chars", "attachment_count",
    "attempt", "attempts", "attention_budget", "audio_s", "audit_ref", "audit_retained",
    "average_latency_ms", "base_hash", "base_n", "before_ts", "blocked", "boot_layer",
    "break_lines", "breaker_state", "broken_count", "broken_records", "budget_s",
    "budget_status", "buffer_lines", "bullet_id", "cache_hit", "cache_creation_input_tokens",
    "cache_read_input_tokens", "bundle", "by_tool", "caller_persona",
    "can_delegate", "cap_tokens", "capability", "capability_count", "capacity", "category",
    "cause", "chain_dna", "changed_by_hash", "changes", "channel", "channel_id", "chars",
    "chat_id", "chat_key", "chat_key_hash", "choice", "chosen", "cit_fp", "claimed_plugin_id",
    "classes", "classification", "cleared_by", "cluster_id", "columns", "confidence",
    "configured", "consecutive_failures", "consent_granted_by", "consent_reason",
    "conservative_mode", "content_hash", "context_id", "conv_rate", "corvin_home", "count",
    "daily_tokens_limit", "daily_tokens_used", "data_classification", "data_handle",
    "datasource", "decision", "decision_hash", "decision_type", "decisions_count",
    "declared_boot_layer", "dedup_key_hash", "delegation_id", "delegation_target", "deleted",
    "deleted_bases", "deleted_layers", "delivered", "dependents", "depth", "detail", "details",
    "dna_prefix", "domain", "dropped", "dropped_count", "dropped_event_type", "dropped_oldest",
    "dropped_severity", "duration_hours", "duration_ms", "effective", "endorsement_id",
    "endpoint_id", "engine", "engine_attestation", "engine_id", "engine_zone", "entity_id",
    "entity_type", "entries", "env_keys", "epoch", "error", "error_class", "error_code",
    "error_count", "error_message", "error_strategy", "error_type", "estimated_tokens",
    "event", "event_count", "event_id", "event_type", "execution_strategy", "existing_uid",
    "exit_code", "expected_path", "expected_type", "expires_at", "extra", "fail_count",
    "failed", "failed_branches", "failed_count", "failed_runs", "failure_count", "fallback",
    "fallback_engine", "fallback_to", "feature", "field", "file", "file_size_bytes",
    "files_deleted", "fingerprint", "first_break_line", "first_failures", "first_problems",
    "first_ts", "fixed", "forbid_engines", "forced", "format", "found", "free_bytes", "from",
    "from_line", "from_role", "from_uid", "from_uids", "gate_count", "goal_revision_rate",
    "grant_id", "granted_by_hash", "granted_via", "grantee_prefix", "grantee_type", "grantor",
    "grantor_role", "has_audio", "has_signature", "hash", "healing_action", "hook",
    "hook_registered", "host", "ibc_jti", "id", "incident_id", "input_keys", "input_tokens",
    "installed_by", "instance_id_match", "instruction_hash", "instruction_len", "interval_s",
    "issue", "issuer", "iteration", "iterations", "job_id", "converge", "jti", "k_max",
    "keypair_path_prefix", "keys_after",
    "keys_before", "killed", "kind", "lang", "last_break_line", "last_error", "last_status",
    "last_ts", "latency_ms", "layer", "layer_count", "layer_id", "layer_name", "len", "level",
    "levels", "limit", "limit_msgs", "limit_tokens", "limit_value", "lint_errors",
    "llm_confidence", "locality", "lockout_s", "lom", "lom_audit_write", "lom_bound",
    "lom_hash", "loop_id",
    "loss_delta", "loss_gap", "loss_total", "manifest", "manifest_age_days",
    "matched_pattern_count", "matched_rule", "matcher", "max_attempts", "max_bytes",
    "max_depth", "max_loops", "member_prefix", "messages_total", "method", "metric", "mime",
    "min_seal_version", "mismatch_count", "missing", "mode", "model", "model_id", "msg_id",
    "n_subtasks", "name", "negative_ratio", "network_egress", "new_id_prefix", "new_status",
    "node_id", "node_type", "nodes", "nonce_epoch", "ok", "old_id_prefix", "old_status",
    "one_shot_share", "operations", "operator_initiated", "org_handle", "origin", "origin_id",
    "outcome", "output_hash", "output_tokens", "overwrite", "owner_prefix", "owner_text_len",
    "p50_ms", "p99_ms", "package_id", "parent_span_id", "parent_worker_id",
    "participant_count", "passed", "path", "payload_sha256", "payload_size", "persona",
    "phase", "pii_risk", "pipeline_id", "plugin_id", "plugin_type", "point", "policy",
    "policy_path", "post_id", "post_id_prefix", "post_type", "prev_epoch_tail_prefix",
    "prev_hash", "prev_run_id", "primitive", "prior", "prior_action", "prior_bundle",
    "priority", "probe_set_sha256", "problem_count", "problem_lines", "prompt_length",
    "protocol_version", "provider", "public_key_hex_prefix", "publisher", "purged_envelopes",
    "query_chars", "query_count", "query_latency_ms", "queue_depth", "queued", "quorum_size",
    "quota", "reason", "reason_code", "recipient_count", "recommended_model",
    "records_deleted", "redacted_class_count", "redacted_classes", "removed_by", "request_id",
    "request_id_prefix", "requested_tenant_id", "requested_value", "requires_consent",
    "reset_by", "reset_mode", "resolved_model", "result", "result_count", "retry_after_s",
    "returned_type", "revoked_tenant_id", "revoker", "revoker_role", "risk", "role",
    "rowcount", "rows_deleted", "rows_sampled", "run_id", "runs_per_minute", "sandbox", "samples",
    "saved_from_scope", "scope", "scope_label", "scope_root", "score", "seam", "seam_reason",
    "secret_ref", "secrets_used", "sender_hash", "sender_instance_id", "seq", "session_id",
    "set_by", "settings_path", "severity", "sha", "sha256", "sha256_prefix", "sid_fingerprint",
    "signal", "since", "site", "size", "size_b", "size_bytes", "skill_id", "skill_name",
    "skill_version", "skills", "skipped", "snapshot_bytes", "snapshot_id", "snapshot_taken",
    "solicited", "source", "span_id", "spawn_nonce", "spawned", "stack_size", "stage",
    "started_at", "state", "state_purged", "status", "step", "strategy",
    "strategy_correction_rate", "subdir_count", "subdirs", "subject", "subtask_count",
    "succeeded", "success_rate", "success_rate_percent", "successful_runs",
    "superseded_key", "superseded_genesis", "superseded_tail", "superseded_size_bytes",
    "superseded_records", "canonical_key", "tag_count",
    "tail_hash_prefix", "target", "target_engine", "target_instance_id_prefix", "target_role",
    "task_id", "task_type", "tenant_check", "tenant_count", "tenant_id", "tenant_zone",
    "text_len", "threshold_bytes", "throttled_count", "tier", "timed_out", "timeout_s", "to",
    "to_line", "toctou_max_s", "token_type", "tokens", "tokens_available", "tokens_remaining",
    "tokens_requested", "tokens_total", "tokens_used", "tool", "tool_call_count", "tool_id",
    "tool_name", "tool_names", "tools_called", "total", "total_layers", "total_probes",
    "total_records", "total_runs", "total_tokens_used", "trace_available",
    "trigger_chain_hash", "trigger_event", "triggered_by", "tripwire", "truncated",
    "truncated_at_line", "trust_level", "ttl", "ttl_s", "turn_id", "uid", "uid_hash", "ulo_id",
    "unparseable", "unpinned_count", "until", "update_count", "used", "user", "user_chars",
    "user_id", "validation_type", "verdict", "verification_complete", "version", "via",
    "voice", "wait_time_ms", "wall_clock_s", "wall_ms", "want_voice", "why", "window_end",
    "window_s", "window_start", "withheld_sensitive", "worker_id", "workers_spawned",
    "workflow", "workflow_id", "zone",
})

# High-precision PII VALUE shapes for non-allowlisted event types. Deliberately
# excludes the pseudonymous "@"-bearing ids the 2026-06 surroundings review
# found (WhatsApp JIDs ``…@s.whatsapp.net`` / ``…@g.us`` / ``…@lid``, URL
# userinfo ``https://user@host/``) — those are channel identities, not PII.
_AUDIT_EMAIL_VALUE_RE = re.compile(
    r"(?<![\w/:@.+-])[A-Za-z0-9._%+-]+@"
    r"(?!s\.whatsapp\.net\b|g\.us\b|lid\b|broadcast\b)"
    r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])"
)
# International (+CC …) or trunk-prefixed (0…) phone numbers with 8–15 digits.
# Requires a leading "+" or a separator so hashes, snowflake ids, timestamps
# and version strings (no "+", no separator, or too few/many digits) never match.
_AUDIT_PHONE_VALUE_RE = re.compile(
    r"(?<![\w.:/-])(?:\+\d{1,3}|0\d{1,4})(?:[\s./()-]{0,3}\d){6,13}(?![\w-])"
)


def _audit_value_pii(v: str) -> bool:
    """True when a string VALUE carries an email or phone shape (F-A4)."""
    if _AUDIT_EMAIL_VALUE_RE.search(v):
        return True
    for m in _AUDIT_PHONE_VALUE_RE.finditer(v):
        tok = m.group(0)
        digits = sum(c.isdigit() for c in tok)
        if 8 <= digits <= 15 and (tok.startswith("+") or any(c in " ./()-" for c in tok)):
            return True
    return False


#: Round 2 (R2-SEC-7): a messenger JID - ``4915112345678@s.whatsapp.net``,
#: ``4915112345678:12@s.whatsapp.net``, ``4915112345678@c.us``. The e-mail shape
#: above excludes these on purpose (under a free-text key a JID is a channel
#: address, and dropping it corrupted the forensic trail). Under an IDENTIFIER
#: key it is a different matter: the local part IS the person's phone number,
#: and ``erasure.requested`` wrote it verbatim into the append-only record of
#: that person's erasure.
_AUDIT_JID_VALUE_RE = re.compile(
    r"(?<![\w.+-])\+?\d{7,15}(?::\d{1,4})?@(?:s\.whatsapp\.net|c\.us|lid)(?![\w.-])"
)
_AUDIT_BARE_PHONE_RE = re.compile(r"\+\d{8,15}")


def audit_identifier_is_pii(v: str) -> bool:
    """True when an IDENTIFIER value (``subject_id``, ``requester`` ...) carries a
    personal shape: an e-mail, a phone number, a messenger JID whose local part is
    a phone number, or a bare ``+<digits>`` number. Wider than
    :func:`_audit_value_pii`, which stays as it is for free-text keys."""
    if not isinstance(v, str) or not v:
        return False
    return bool(_audit_value_pii(v) or _AUDIT_JID_VALUE_RE.search(v)
                or _AUDIT_BARE_PHONE_RE.fullmatch(v))


def pseudonymise_identifier(v: str) -> str:
    """``sha256(value)[:8]`` for a personal-shaped identifier, the value itself
    otherwise - the one transform the chain floor, ``adapter._pii_fp`` and the
    erasure trail share, so a pseudonym correlates across all three."""
    if audit_identifier_is_pii(v):
        return hashlib.sha256(v.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return v


# ADR-2247 R2b: every terminal video-job record (completed / failed / cancelled) carries these.
# "reason" is a closed vocabulary (interrupted|cancelled|child_exit|budget|job_error|start_failed),
# "error_class" an exception CLASS name read from the job's report (never its message).
_VP_JOB_END_FIELDS: frozenset[str] = frozenset({
    "tenant_id", "job_id", "runner", "status", "reason", "duration_s", "observed_by", "plugin_version",
    "scene_count", "web_scenes", "pillow_scenes", "tts_tiers", "degradation_count", "degraded_scenes",
    "verdict", "failed_stage", "error_class",
})

# ADR-2292: the scalars of a signed A2A usage block (a2a_usage.AUDIT_FIELDS). Integers and a
# pattern-checked model id — never a price, never free text.
_A2A_USAGE_FIELDS: frozenset[str] = frozenset({
    "model_id", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
})

_EVENT_ALLOWLIST: dict[str, frozenset[str]] = {
    "plugin.disable_denied": frozenset({"plugin_id", "reason", "dependents", "tenant_id"}),
    "plugin.uninstall_denied": frozenset({"plugin_id", "reason", "tenant_id"}),
    # Mail & Calendar (core/mail/audit.py): ids and counts, never addresses or text
    "mail.account_added": frozenset({"account_id", "added_by", "provider", "tenant_id"}),
    "mail.account_removed": frozenset({"account_id", "added_by", "tenant_id"}),
    "mail.agent_searched": frozenset({"account_id", "added_by", "result_count", "tenant_id"}),
    "mail.agent_read": frozenset({"account_id", "added_by", "tenant_id"}),
    "mail.message_moved": frozenset({"account_id", "added_by", "tenant_id"}),
    "mail.attachment_saved": frozenset({"account_id", "added_by", "item_id", "tenant_id"}),
    "mail.draft_saved": frozenset({"added_by", "draft_id", "tenant_id", "version"}),
    "mail.draft_deleted": frozenset({"added_by", "draft_id", "tenant_id"}),
    "mail.send_requested": frozenset({"account_id", "added_by", "attachment_count", "draft_id", "recipient_count", "sha256", "tenant_id", "version"}),
    "mail.sent": frozenset({"account_id", "added_by", "draft_id", "tenant_id"}),
    "mail.send_failed": frozenset({"account_id", "added_by", "draft_id", "tenant_id"}),
    "mail.send_refused": frozenset({"added_by", "draft_id", "tenant_id"}),
    "mail.event_saved": frozenset({"added_by", "event_id", "tenant_id"}),
    "mail.event_deleted": frozenset({"added_by", "event_id", "tenant_id"}),
    "mail.calendar_subscribed": frozenset({"added_by", "subscription_id", "tenant_id"}),
    "mail.calendar_unsubscribed": frozenset({"added_by", "subscription_id", "tenant_id"}),
    # ── Slides (core/slides/audit.py): ids, counts, versions and hashes, never titles, text or paths ──
    "slides.deck_created": frozenset({"tenant_id", "deck_id", "added_by"}),
    "slides.deck_deleted": frozenset({"tenant_id", "deck_id", "added_by"}),
    "slides.deck_imported": frozenset({"tenant_id", "deck_id", "added_by"}),
    "slides.ops_applied": frozenset({"tenant_id", "deck_id", "added_by", "version", "op_count"}),
    "slides.op_refused": frozenset({"tenant_id", "deck_id", "added_by"}),
    "slides.undone": frozenset({"tenant_id", "deck_id", "added_by", "version"}),
    "slides.exported": frozenset({"tenant_id", "deck_id", "added_by", "sha256", "bytes", "slide_count"}),
    "slides.narration_requested": frozenset({"tenant_id", "deck_id", "added_by", "slide_count"}),
    "slides.narration_refused": frozenset({"tenant_id", "deck_id", "added_by"}),
    # ADR-2092 — L5 routing loop. Engines/surfaces/reasons are closed enums,
    # counts and rates are numbers, turn_id is an opaque random id. NEVER text.
    "routing.phase2_decision": frozenset({
        "tenant_id", "turn_id", "surface", "bundled_engine", "used_engine",
        "skill_confidence", "threshold",
    }),
    "routing.phase2_refused": frozenset({
        "tenant_id", "surface", "phase_requested", "reason",
    }),
    # ADR-0251 D2 refusals. point: the extension-point id; operator_mode / bundled: engine
    # or route ids (closed enums); refused: the rejected value, already folded by the
    # emitter to an engine id or "<not-an-engine>" / "<not-a-route>". NEVER the request.
    "plugin.extension_engine_refused": frozenset({
        "tenant_id", "point", "operator_mode", "bundled", "refused",
    }),
    "plugin.extension_route_refused": frozenset({
        "tenant_id", "point", "bundled", "refused",
    }),
    # One record per stage of a Plugin-Builder development run. ``stage`` is a closed identifier
    # (development_started, phase_<step>_started|completed|failed, development_completed);
    # nothing here is free text — no plan, description, author or exception message.
    # Scaffold generator (scaffold_started | scaffold_generated | lifecycle_hooks_created |
    # scaffold_generation_failed):
    # no scaffold directory, no exception text - the error class and a hook count only.
    "plugin_builder.scaffold": frozenset({
        "tenant_id", "stage", "plugin_id", "plugin_type", "config_hash", "hooks_n", "error_class",
    }),
    # PackageBuilder (build_started | build_failed | build_completed): closed identifiers and counts.
    "plugin_builder.build": frozenset({
        "tenant_id", "skill_id", "event_id", "stage", "audit_id", "manifest_id", "version",
        "reason", "wheel_hash", "wheel_size", "issue_count",
    }),
    "plugin_builder.development": frozenset({
        "tenant_id", "development_id", "plugin_id", "stage", "phase", "success",
        "scaffold_preserved", "error_class",
    }),
    "routing.rollback_triggered": frozenset({
        "tenant_id", "skill_n", "bundled_n", "skill_success_rate", "bundled_success_rate",
    }),
    "routing.rollback_reset": frozenset({"tenant_id"}),
    "routing.rollback_reset_not_applied": frozenset({"tenant_id"}),
    # cause: closed enum ("lock_unavailable")
    "routing.rollback_unverified": frozenset({"tenant_id", "cause"}),
    # cause: closed enum ("lock_unavailable" | "marker_torn" — an empty/torn marker, review
    # c120 r7b-4 — the only holds that are ever released: a marker unreadable inside the
    # lock holds without judging); skill_n / bundled_n: counts
    "routing.rollback_hold_released": frozenset({"tenant_id", "cause", "skill_n", "bundled_n"}),
    # ADR-2253: closed enums, an opaque run id, a count and a flag. NEVER: the request, a file name, a message.
    "forge_run.started": frozenset({"tenant_id", "run_id", "run_kind"}),
    # ADR-2254: closed enums, an opaque id, counts and a hash prefix. NEVER: a file name or any cell value.
    "forge_intake.item_admitted": frozenset({
        "tenant_id", "item_id", "run_id", "kind", "format", "data_class", "size_bytes", "sha256_prefix",
        "pii_kinds_count", "columns", "reason_code",
    }),
    "forge_intake.item_redacted": frozenset({
        "tenant_id", "item_id", "run_id", "kind", "format", "data_class", "size_bytes", "sha256_prefix",
        "pii_kinds_count", "columns", "reason_code",
    }),
    "forge_intake.item_refused": frozenset({
        "tenant_id", "item_id", "run_id", "kind", "format", "data_class", "size_bytes", "sha256_prefix",
        "pii_kinds_count", "columns", "reason_code",
    }),
    # CONCEPT-0115 / ADR-2270: ids, a count, a closed mime shape and a hash prefix. NEVER: a file name or any content.
    "workflow.attachment_uploaded": frozenset({
        "tenant_id", "wid", "att_id", "size_bytes", "mime", "sha256_prefix", "sid_fingerprint",
    }),
    "workflow.attachment_deleted": frozenset({"tenant_id", "wid", "att_id", "sid_fingerprint", "reason_code"}),
    "workflow.attachment_snapshot": frozenset({"tenant_id", "wid", "rid", "att_id", "size_bytes", "sha256_prefix",
                                               "method"}),
    "workflow.attachment_refused": frozenset({"tenant_id", "wid", "att_id", "reason_code", "sid_fingerprint"}),
    "workflow.spawn_refused": frozenset({"tenant_id", "engine_id", "reason_code"}),
    # ADR-2308: which model a workflow node resolved to and from where. Ids and closed enums only -
    # NEVER a prompt, an agent name or free text (node_class is type|tools|ctx-bucket|contract).
    "workflow.node_model_resolved": frozenset({
        "tenant_id", "wid", "rid", "node_id", "node_class", "model_id", "source", "gate_status",
        "escalated", "span_id", "item_index", "shadow_model_id",
    }),
    "workflow.readiness_checked": frozenset({
        "tenant_id", "wid", "ready", "failing", "unmeasured", "elapsed_ms", "synthetic", "sid_fingerprint",
    }),
    "workflow.design_repaired": frozenset({"tenant_id", "wid", "code", "count"}),
    "workflow.peer_delegated": frozenset({
        "tenant_id", "wid", "rid", "node_id", "endpoint_id", "peer_instance_id", "agent_id", "data_class",
    }),
    "workflow.peer_completed": frozenset({
        "tenant_id", "wid", "rid", "node_id", "endpoint_id", "peer_instance_id", "agent_id", "status",
        "duration_ms", "reason_code",
    }),
    "workflow.peer_refused": frozenset({
        "tenant_id", "wid", "rid", "node_id", "endpoint_id", "agent_id", "data_class", "reason_code",
    }),
    "workflow.peer_outcome_unknown": frozenset({
        "tenant_id", "wid", "rid", "node_id", "endpoint_id", "peer_instance_id", "agent_id", "status",
        "reason_code",
    }),
    "workflow.ready_overridden": frozenset({"tenant_id", "wid", "reason_len", "failing", "sid_fingerprint"}),
    "forge_run.finished": frozenset({
        "tenant_id", "run_id", "run_kind", "status", "artifact_kind", "artifact_id", "event_count", "truncated",
    }),
    # ADR-0171 M1 — universal engine-span audit (engine-agnostic, every path).
    # Canonical here so the allowlist is load-bearing regardless of import order;
    # engine_span._register_allowlists() unions the same set (idempotent).
    # NEVER: prompt/output/transcript text, raw uid/email (GDPR Art. 5).
    # ADR-2056 — Task-Tracking SSOT. NEVER: title, description, assignee,
    # owner, run_ref (a chat run's ref names a conversation) — they stay in the
    # tenant's local store. Emitted by core/task_tracking/service.py::_record.
    **{
        _et: frozenset({
            "item_id", "kind", "parent_id", "status", "priority", "category", "source",
            "fields", "old_status", "new_status", "old_priority", "new_priority",
            "version", "cascade_count", "decision", "previous", "depends_on_id",
            "dep_type", "run_type", "count", "actor_kind", "sid_fingerprint", "tenant_id",
            "old_approval", "new_approval", "error_class",
        })
        for _et in (
            "task_item.created", "task_item.updated", "task_item.deleted",
            "task_item.restored", "task_item.decision_recorded",
            "task_item.dependency_added", "task_item.dependency_removed",
            "task_item.run_linked", "task_item.run_unlinked", "task_item.imported",
            "task_item.rolled_back",
        )
    },
    **{
        _et: frozenset({
            "namespace", "sha", "created", "updated", "archived", "restored", "unchanged",
            "drift_healed", "blocking", "item_id", "kind", "from_status", "to_status",
            "outcome", "actor_kind", "sid_fingerprint", "tenant_id",
            # ADR-2316: the project scope of a projection (a project id, never a path)
            "scope",
        })
        for _et in ("task_item.projection_applied", "task_item.projection_blocked",
                    "task_item.kb_transition")
    },
    # ADR-2337: ids and enums only (member_id is the KB's opaque M-NNNN, never a login)
    "task_item.kb_assign": frozenset({"item_id", "kind", "outcome", "actor_kind", "sid_fingerprint",
                                      "tenant_id", "scope"}),
    "team.member_changed": frozenset({"change", "member_id", "outcome", "reason_class", "actor_kind",
                                      "sid_fingerprint", "tenant_id", "scope"}),
    **{
        _et: frozenset({"project_id", "feature", "to", "template", "files", "reason_class", "outcome", "tenant_id",
                        "role", "classification", "access",
                        # ADR-2321: the storage kind of the project (managed|own) - never its path
                        "storage"})
        for _et in ("project.plan_created", "project.created", "project.adopted", "project.opened",
                    "project.feature_toggled", "project.repaired", "project.registry_removed",
                    "project.video_created", "project.renamed", "project.moved", "project.attached",
                    "project.detached", "project.settings_changed", "project.root_changed")
    },
    # REVIEW-0063 m7: a refusal is recorded once per session, reason class and minute; coalesced = how many identical refusals
    # of that session were not recorded since its previous record (a count, never a path)
    "project.blocked": frozenset({"project_id", "feature", "to", "template", "files", "reason_class", "outcome", "tenant_id",
                                  "role", "classification", "access", "storage", "coalesced"}),
    # ADR-2321 Decision 14: never a path, never a workspace key
    "project.storage_changed": frozenset({"to", "outcome", "tenant_id"}),
    # Daily Start: the entry's kind, where it came from and a count - its title is personal and never recorded. The
    # tagesstart.* names are the same events under the plugin's name until 1.0.0 (legacy, kept for existing chains).
    **{
        _et: frozenset({"outcome", "kind", "source", "via", "count", "to", "tenant_id"})
        for _et in ("daily_start.entry_created", "daily_start.entry_changed", "daily_start.entry_deleted",
                    "daily_start.examples_seeded", "daily_start.examples_removed", "daily_start.welcome_video",
                    "tagesstart.entry_created", "tagesstart.entry_changed", "tagesstart.entry_deleted",
                    "tagesstart.examples_seeded", "tagesstart.examples_removed", "tagesstart.welcome_video")
    },
    # the earlier Tagesstart store carried over once: how many entries and which KB their task ids live in (an enum)
    "daily_start.store_migrated": frozenset({"outcome", "count", "kb", "tenant_id"}),
    "project.relocated": frozenset({"project_id", "outcome", "tenant_id"}),
    "project.deleted": frozenset({"project_id", "outcome", "tenant_id"}),
    "project.trash_quarantined": frozenset({"entries", "outcome", "tenant_id"}),
    "project.restored": frozenset({"project_id", "outcome", "tenant_id"}),
    # ADR-2322 Decision 11: never a path, never a name
    "project.browse_refused": frozenset({"reason_class", "tenant_id"}),
    # ADR-2323 Decision 15: parts = comma-joined closed part vocabulary; never a path, a title, a file name or a match
    "project.exported": frozenset({"project_id", "files", "parts", "outcome", "tenant_id"}),
    "project.export_refused": frozenset({"reason_class", "project_id", "tenant_id"}),
    # ADR-2323 Decision 13: files = total entries of the bundle; reason_class = the stage or staging_full; never a file name
    "project.import_validated": frozenset({"files", "outcome", "tenant_id"}),
    "project.import_rejected": frozenset({"reason_class", "tenant_id"}),
    # ADR-2323 Decisions 13/14: project_id = the NEW id; reason_class on an error (a closed step/conflict vocabulary)
    "project.imported": frozenset({"project_id", "files", "parts", "outcome", "reason_class", "tenant_id"}),
    "project.duplicated": frozenset({"project_id", "files", "parts", "outcome", "reason_class", "tenant_id"}),
    **{_et: frozenset({"project_id", "files", "outcome", "reason_class", "tenant_id"})
       for _et in ("project.saved", "project.synced", "project.joined")},
    # a file COUNT and what triggered the commit (chat / adopt / operation) - never a path or a file name
    "project.autosaved": frozenset({"project_id", "files", "trigger", "outcome", "tenant_id"}),
    "task_item.kb_create": frozenset({
        "kind", "outcome", "kb_id", "actor_kind", "sid_fingerprint", "tenant_id",
        "scope",   # ADR-2316: the project scope (a project id, never a path)
    }),
    "engine.span.start": frozenset({
        "span_id", "parent_span_id", "role", "engine_id", "model_id",
        "run_id", "turn_id", "started_at",
    }),
    "engine.span.end": frozenset({
        "span_id", "parent_span_id", "role", "engine_id", "model_id",
        "run_id", "turn_id", "status", "duration_ms", "tokens_used", "tool_call_count",
        "trace_available",  # ADR-0172 M1: signals a worker-trace.jsonl exists
        # ADR-0759 — the four-way token split (four integers, no text). They
        # were registered ONLY through engine_span._register_allowlists(), a
        # best-effort union at import time; a writer process that reached this
        # floor first dropped all four (`_dropped_fields`) from 25 of 40 worker
        # spans on 2026-09-18, and an unpriceable span reads as $0.00. The
        # static set is the floor; the union is a convenience.
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    }),
    # Layer 38 — A2A connectivity manager (see EVENT_SEVERITY block). The
    # writer additionally passes remote_trigger_sender._assert_audit_details_safe.
    "A2A.connection_state": frozenset({"endpoint_id", "reason", "source", "reachable"}),
    "A2A.ingress_state": frozenset({"reason", "source"}),
    "A2A.relay_listener_state": frozenset({"reason", "source"}),
    "A2A.my_url_updated": frozenset({"reason", "source"}),
    "A2A.feed_cleared": frozenset({"messages_removed", "blobs_removed", "reason"}),
    "A2A.chat_staged_send_confirmed": frozenset({"peer_id", "pending_id"}),
    "A2A.chat_staged_send_discarded": frozenset({"peer_id", "pending_id"}),
    "A2A.bash_denied_without_network": frozenset({"task_id", "origin_id", "reason"}),
    "a2a.group_message_received": frozenset({"task_id", "origin_id", "group_id", "status", "duration_ms"}),
    "A2A.reconnect_applied": frozenset({"task_id", "origin_id", "reason", "status", "duration_ms"}),
    "A2A.reconnect_rejected": frozenset({"task_id", "origin_id", "reason", "status", "duration_ms"}),
    "A2A.reconnect_failed": frozenset({"task_id", "origin_id", "reason", "status", "duration_ms"}),
    "A2A.subagents_force_restricted": frozenset({"task_id", "origin_id", "reason"}),
    # Review DLG-25 (a2a_worker.spawn_a2a_worker): a platform host (Bedrock/Vertex/Foundry)
    # refused an A2A worker whose origin may read files or run a shell. `platform` is the
    # registry provider id; `reason` is the closed code `origin_can_read_environment`.
    "A2A.worker_platform_credentials_refused": frozenset(
        {"task_id", "origin_id", "platform", "reason", "tenant_id"}),
    # Refutation RD-4: `auth_kind` is a closed enum (api_key | oauth_token |
    # api_key+oauth_token — never a value); `reason` the closed code
    # `origin_can_read_environment`.
    "A2A.worker_engine_credential_refused": frozenset(
        {"task_id", "origin_id", "auth_kind", "reason", "tenant_id"}),
    # Refutation RD-1: `names` = comma-joined variable NAMES the operator keeps (never a
    # value), `count`, `rejected` = entries that were not valid names.
    "worker_env.keep_loaded": frozenset({"names", "count", "rejected", "tenant_id"}),
    # Refutation RD-8: closed field sets of the workflow runner's records (run_id travels
    # at the top level of the record, not in details). `error` is the node failure's
    # exception text — a free-text key, PII-scanned by the floor like every `error`.
    "workflow.run.started": frozenset(
        {"workflow", "engine", "input_keys", "levels", "nodes", "tenant_id"}),
    "workflow.run.resumed": frozenset(
        {"workflow", "engine", "input_keys", "levels", "nodes", "tenant_id"}),
    "workflow.run.level": frozenset({"level", "nodes", "tenant_id"}),
    "workflow.run.paused": frozenset({"node_id", "channel", "chat_id", "tenant_id"}),
    "workflow.run.terminal": frozenset(
        {"state", "node_id", "nodes", "failed_branches", "skipped", "tenant_id"}),
    "workflow.run.resume_refused": frozenset({"node_id", "tenant_id"}),
    # RS-13: the workflow id and the octal mode found - no path, no chat content.
    "workflow.chat_log_mode_repaired": frozenset({"workflow_id", "prior_mode", "tenant_id"}),
    "workflow.node.started": frozenset({"node_id", "node_type", "tenant_id"}),
    "workflow.node.completed": frozenset(
        {"node_id", "node_type", "wall_ms", "attempts", "tenant_id"}),
    "workflow.node.skipped": frozenset({"node_id", "node_type", "tenant_id"}),
    "workflow.node.cancelled": frozenset({"node_id", "node_type", "tenant_id"}),
    "workflow.node.branch_skipped": frozenset({"node_id", "chosen", "skipped", "tenant_id"}),
    "workflow.node.attempt_failed": frozenset(
        {"node_id", "node_type", "attempt", "error", "tenant_id"}),
    "workflow.node.failed": frozenset(
        {"node_id", "node_type", "error", "attempts", "error_strategy", "tenant_id"}),
    "workflow.node.branch_failed": frozenset({"node_id", "skipped", "tenant_id"}),
    "workflow.completed": frozenset({"workflow_id", "status", "duration_ms", "tenant_id"}),
    "A2A.attestation_disabled_bypass": frozenset({"origin_id", "reason"}),
    "a2a.manifest_required_unavailable": frozenset({"origin_id", "reason"}),
    # CLI pairing events (corvin_a2a.py, round 7: their fields were dropped).
    "a2a.friendship.imported": frozenset({"endpoint_id", "reason", "source"}),
    "a2a.relay.enabled_for_pairing": frozenset({"reason", "source"}),
    # 2026-09-25 A2A adversarial review: every A2A.* event carried fields the
    # vocabulary floor dropped (attachment digests, purpose, error taxonomy,
    # ping reachability, anchoring prefixes) — so the chain could not show
    # which files crossed the boundary or why a send failed. Each allowlist
    # lists EVERY field its emitter sends (an allowlist replaces the floor).
    # Content-free only: ids, enums, counts, 16-char hash prefixes. Never
    # instruction text, file names, URLs or full digests.
    **{_et: frozenset({"task_id", "origin_id", "endpoint_id", "status", "reason",
                       "duration_ms", "source", "via"} | _extra)
       for _et, _extra in (
        ("A2A.envelope_received", {"nonce_prefix", "purpose_id", "sender_instance_id",
                                   "instance_id_match", "ttl_s", "attachments_count",
                                   "attachments_total_bytes", "attachment_sha_prefixes",
                                   "attachment_validation_error",
                                   # ADR-2295: "attested_out_of_band" for a confirmed offline pair
                                   "attestation"}),
        ("A2A.envelope_sent", {"nonce_prefix", "ttl_s", "attachments_count"}),
        # ADR-2292: the engine-attested usage scalars of the signed usage block — on the
        # receiver's signing record and on the requester's receipt.
        ("A2A.response_signed", {"attachments_count", "attachments_total_bytes",
                                 "attachment_sha_prefixes", *_A2A_USAGE_FIELDS}),
        ("A2A.response_received", {"instance_id_match", "attachments_count", *_A2A_USAGE_FIELDS}),
        ("A2A.response_rejected", {"http_status", "error_category", "error_detail",
                                   "instance_id_match"}),
        ("A2A.result_filtered", {"filter_pass_count", "filter_reject_count",
                                 "attachments_out_count", "attachments_dropped_count"}),
        ("A2A.request_rejected", {"nonce_prefix"}),
        ("A2A.engine_spawned", {"persona", "engine_id"}),
        ("A2A.chain_anchor_sent", {"nonce_prefix", "our_chain_tail"}),
        ("A2A.chain_anchor_received", {"nonce_prefix", "peer_chain_tail"}),
        ("A2A.chain_anchor_verified", {"peer_chain_tail", "match"}),
        ("A2A.chain_tail_unavailable", set()),
        ("A2A.chain_dna_mismatch", {"nonce_prefix", "peer_genesis_hash_prefix", "expected_prefix"}),
        ("A2A.chain_dna_verified", {"nonce_prefix", "peer_genesis_hash_prefix"}),
        ("A2A.chain_dna_genesis_absent", {"nonce_prefix"}),
        ("A2A.relay_fallback_used", set()),
        ("A2A.relay_expired_dropped", {"late_s"}),
        ("A2A.outbox_enqueued", {"deadline_s"}),
        # ADR-2294: a send refused locally before anything left (closed reason + payload grade)
        ("A2A.outbound_refused", {"data_class"}),
        ("A2A.outbox_retried", {"attempts"}),
        ("A2A.outbox_closed", {"state", "attempts"}),
        ("A2A.ping_result", {"reachable", "error_category"}),
        ("A2A.task_stage_changed", {"stage", "prev_stage"}),
        ("A2A.task_status_queried", {"stage"}),
        # ADR-2287: prefixes, sizes, classification and closed codes only — never names or bytes.
        ("A2A.object_issued", {"ref_prefix", "size", "sha_prefix", "classification", "ttl_s",
                               "max_pulls"}),
        ("A2A.object_pulled", {"ref_prefix", "size", "sha_prefix", "classification", "offset",
                               "length", "served_bytes", "stage", "chunks"}),
        ("A2A.object_expired", {"ref_prefix", "size", "sha_prefix", "classification"}),
        ("A2A.object_refused", {"ref_prefix", "size", "sha_prefix", "classification", "stage"}),
        ("A2A.object_fetched", {"ref_prefix", "size", "sha_prefix"}),
        ("A2A.reconnect_sent", set()),
        ("A2A.reconnect_send_failed", set()),
        ("A2A.instance_pinned", set()),
        ("A2A.nonce_store_fallback", {"impact"}),
        ("a2a.attestation_failed", {"sest_fp_prefix"}),
        ("A2A.friendship_paired", {"pairing", "url_changed", "peer_bound"}),
        ("A2A.friendship_url_updated", {"pairing", "url_changed", "peer_bound"}),
        ("A2A.friendship_peer_revoked", {"pairing", "url_changed", "peer_bound"}),
    )},
    # ADR-0104 ACS core events — explicit allowlists for every emitted event.
    # Metadata only; comment at EVENT_SEVERITY block lists the intent.
    # NEVER: prompt/output, manager JSON, worker result, goal/task text (GDPR Art. 5).
    "acs.run_start": frozenset({"run_id", "workflow_id", "max_loops", "max_depth"}),
    "acs.run_error": frozenset({"run_id"}),
    "acs.workflow_complete": frozenset({
        "run_id", "iteration", "workers_spawned", "artifact_count",
    }),
    "acs.workflow_failed": frozenset({"run_id", "iteration", "reason"}),
    "acs.budget_exhausted": frozenset({"run_id", "reason", "iteration"}),
    "acs.manager_call": frozenset({"run_id", "iteration"}),
    "acs.manager_error": frozenset({"run_id", "reason"}),
    "acs.manager_parse_error": frozenset({"run_id", "iteration"}),
    "acs.manager_decided": frozenset({
        "run_id", "iteration", "decision_type", "decision_hash",
        "n_subtasks", "model_id", "spawn_nonce",
    }),
    "acs.delegation": frozenset({
        "run_id", "depth", "parent_worker_id", "subtask_count",
    }),
    "acs.worker_spawned": frozenset({
        "run_id", "worker_id", "iteration", "depth", "engine_id", "model_id",
        "instruction_hash", "spawn_nonce", "parent_worker_id", "can_delegate",
    }),
    # Metadata only: skill NAMES and a count, never a skill body (ADR-0279 text-only).
    "acs.worker_skills_injected": frozenset({
        "run_id", "worker_id", "iteration", "depth", "skill_count", "skills",
        "instruction_hash",
    }),
    # Runtime forging (acs_forge.py). Identifiers, hashes, sizes and REASON CODES only: never source
    # code, never a skill body, never free text produced by the manager.
    "acs.tool_forged": frozenset({
        "run_id", "iteration", "name", "sha256", "impl_bytes", "self_test_ms", "sandbox",
    }),
    "acs.tool_forge_rejected": frozenset({"run_id", "iteration", "name", "reason"}),
    "acs.tool_published": frozenset({"run_id", "iteration", "name", "sha256"}),
    "acs.tool_publish_rejected": frozenset({"run_id", "iteration", "name", "reason"}),
    "acs.skill_forged": frozenset({"run_id", "iteration", "name", "body_bytes", "persisted"}),
    "acs.skill_forge_rejected": frozenset({"run_id", "iteration", "name", "reason"}),
    "acs.skill_persist_failed": frozenset({"run_id", "iteration", "name", "reason"}),
    # engine_attestation is a nested dict {engine_id, model_id, locality} —
    # top-level key must be allowlisted so it passes the M2 gate; _audit_scrub
    # recursively cleans its contents via the denylist floor.
    "acs.worker_traced": frozenset({
        "run_id", "worker_id", "status", "confidence", "output_hash",
        "duration_ms", "tokens_used", "spawn_nonce", "engine_attestation",
    }),
    "acs.worker_error": frozenset({"run_id", "worker_id", "reason"}),
    "acs.engine_started": frozenset({
        "run_id", "worker_id", "engine_id", "model_id", "locality",
    }),
    "acs.engine_completed": frozenset({
        "run_id", "worker_id", "engine_id", "model_id", "locality",
        "duration_ms", "tokens_used", "exit_code",
        # The four-way token split acs_runtime has EMITTED since ADR-0696.
        # Absent from this allowlist until 2026-09-15, so the field floor
        # dropped all four on every write and the only thing that reached the
        # chain was the undifferentiated `tokens_used` total — which cannot be
        # priced, because input, output, cache-write and cache-read bill at
        # four different rates. Result: every ACS-delegated worker turn was
        # reported at $0.00 in the cost dashboard while still being counted as
        # a turn. Four integers, no text — the L34/PII posture is unchanged.
        "input_tokens", "output_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
        # Review 2026-11-19 round 2 (R2-A2A-2): acs_runtime stamps the worker
        # span (``spn-<run_id>-<worker_id>``, an opaque identifier) on this
        # record so the cost reader can join it to its ``engine.span.end`` and
        # price the run ONCE. Unlisted, the floor dropped it on every write and
        # the join the emitter was changed for could not happen.
        "span_id",
    }),
    "acs.engine_error": frozenset({
        "run_id", "worker_id", "engine_id", "model_id", "duration_ms",
    }),
    "acs.worker_l34_blocked": frozenset({"run_id", "worker_id", "engine"}),
    "acs.gate_chain_evaluated": frozenset({
        "run_id", "iteration", "passed", "aggregate_score",
        "gate_count", "loss_total", "loss_delta",
    }),
    "acs.gate_abort": frozenset({"run_id", "reason"}),
    "acs.max_rejections_reached": frozenset({"run_id", "count"}),
    # Manager-level gate blocks (parallel to worker_l34_blocked/worker_l35_blocked).
    "acs.manager_l34_blocked": frozenset({"run_id", "engine"}),
    "acs.manager_l35_blocked": frozenset({"run_id", "engine"}),
    "acs.manager_gates_unavailable": frozenset({"run_id", "engine", "reason"}),
    "acs.worker_gates_unavailable": frozenset({"run_id", "worker_id", "engine", "reason"}),
    # ADR-0105 M4 adaptive + convergence diagnostics.
    "acs.m4_adaptive_workers": frozenset({
        "run_id", "iteration", "adaptive_n", "base_n", "loss_gap",
    }),
    "acs.loss_plateau": frozenset({"run_id", "iteration", "loss_total"}),
    "acs.loss_regression": frozenset({"run_id", "iteration", "loss_delta"}),
    # ADR-0127 datasource binding (were audit-silent before; now positively
    # constrained — never a connection string, secret value, or DB row).
    "tool.datasource_env_injected": frozenset({"persona", "env_keys"}),
    "acs.datasource_snapshot": frozenset({
        "run_id", "datasource", "adapter", "classification",
        "snapshot_taken", "snapshot_bytes", "withheld_sensitive", "withheld_residency",
    }),
    "acs.l34_unavailable": frozenset({"engine_id"}),
    "acs.worker_l35_blocked": frozenset({"worker_id", "engine"}),
    # L44 acceptable-use markers — run_id + workflow_id only, NEVER goal text.
    "acs.run_blocked_house_rules":      frozenset({"run_id", "workflow_id"}),
    "acs.house_rules_gate_unavailable": frozenset({"run_id", "workflow_id", "reason"}),
    # ACS-X (ADR-0155)
    "acs_x.classified":          frozenset({"primitive", "confidence", "path",
                                             "channel", "chat_key"}),
    "acs_x.directive_injected":  frozenset({"primitive", "channel", "chat_key"}),
    "acs_x.fallback_llm":        frozenset({"primitive", "llm_confidence", "model"}),
    "acs_x.classify_failed":     frozenset({"error_class", "channel", "chat_key"}),
    "acs_x.persona_suppressed":  frozenset({"primitive", "persona", "channel", "chat_key"}),
    # ATO — Autonomous Task Orchestration (ADR-0164 M3/M4)
    "task_orchestrator.plan_generated":     frozenset({"task_type", "execution_strategy",
                                                        "k_max", "channel", "chat_key", "tenant_id"}),
    "task_orchestrator.convergence_low":    frozenset({"task_type", "conv_rate",
                                                        "samples", "tenant_id"}),
    "task_orchestrator.goal_template_weak": frozenset({"task_type", "goal_revision_rate",
                                                        "samples", "tenant_id"}),
    "task_orchestrator.strategy_drift":     frozenset({"task_type", "strategy_correction_rate",
                                                        "samples", "tenant_id"}),
    # ATO — Dispatch integration (ADR-0165 M5/M6/M7) — engine_id in all entries
    # *_hint: advisory (no actual routing); *_routed: actual dispatch occurred.
    "task_orchestrator.delegation_hint":    frozenset({"task_type", "delegation_target",
                                                        "engine_id", "channel", "chat_key", "tenant_id"}),
    "task_orchestrator.delegation_routed":  frozenset({"task_type", "delegation_target",
                                                        "data_classification", "confidence",
                                                        "engine_id", "channel", "chat_key", "tenant_id"}),
    "task_orchestrator.model_selected":     frozenset({"task_type", "recommended_model",
                                                        "resolved_model", "engine_id",
                                                        "channel", "tenant_id"}),
    "task_orchestrator.compute_hint":       frozenset({"task_type", "strategy",
                                                        "engine_id",
                                                        "channel", "chat_key", "tenant_id"}),
    "task_orchestrator.compute_routed":     frozenset({"task_type", "strategy",
                                                        "confidence", "engine_id",
                                                        "channel", "chat_key", "tenant_id"}),
    # CCC — Chat Command Center (ADR-0168).
    # PII exclusion: no prompt text, no slot values, no entity names in details.
    "ccc.entity_extracted":  frozenset({"entity_type", "confidence", "forced",
                                         "action_id", "channel", "chat_key", "tenant_id"}),
    "ccc.action_dispatched": frozenset({"entity_type", "action_id", "entity_id",
                                         "status", "channel", "chat_key", "tenant_id"}),
    "ccc.action_error":      frozenset({"entity_type", "action_id",
                                         "channel", "chat_key", "tenant_id"}),
    # Vault access mirror — KEY NAMES only, never the secret value.
    "vault.get": frozenset({"name", "source", "ok"}),
    "vault.set": frozenset({"name", "source", "ok"}),
    "vault.unlock": frozenset({"name", "source", "ok"}),
    "vault.forget": frozenset({"name", "source", "ok"}),
    # Secret injection into bwrap env — secret NAMES only (values never in chain).
    # "secrets_used" would be dropped by the _AUDIT_FORBIDDEN_SUBSTR "secret"
    # match; the positive allowlist here overrides the denylist floor for this
    # event so the forensic record of which keys were injected is preserved.
    "tool.secrets_injected": frozenset({"persona", "secrets_used"}),
    # ADR-0142 — Layer Extension API. Strictly metadata: extension identity +
    # which hook + a reason code. NEVER hook input/output content. The
    # extension_api._filter_ext_details gate enforces the same set client-side;
    # this is the writer-side defence-in-depth.
    "ext.installed": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.removed": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.enabled": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.disabled": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.hook_denied": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.load_failed": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    "ext.core_namespace_rejected": frozenset({"name", "version", "scope", "event_type", "hook", "reason"}),
    # ADR-0156 M7 — Custom Layer Registry (custom_layer.*).
    # Strictly metadata: identity + tier + a reason code.
    # NEVER manifest contents, tool code, secret values, or file paths.
    "custom_layer.installed":           frozenset({"layer_name", "tier", "reason"}),
    "custom_layer.enabled":             frozenset({"layer_name", "tier"}),
    "custom_layer.disabled":            frozenset({"layer_name", "tier"}),
    "custom_layer.removed":             frozenset({"layer_name", "tier", "reason"}),
    "custom_layer.boot_limit_exceeded":           frozenset({"layer_name", "tier", "reason"}),
    "custom_layer.boot_limit_enforcement_failed": frozenset({"reason"}),
    # ADR-0157 — L44 Resilient Classifier (house_rules.*).
    # Strictly metadata: provider identity, counts, window size. NEVER task text.
    "house_rules.provider_fallback":    frozenset({"provider", "cause", "fallback_to"}),
    "house_rules.classifier_degraded":  frozenset({"error_count", "window_s"}),
    # ADR-2091 — same metadata as the house_rules.{denied,escalated} decision
    # records plus tenant_id. NEVER task text, never a free-text reason.
    "house_rules.floor_only": frozenset({
        "tenant_id", "rule_id", "action", "reason", "persona", "channel",
        "chat_key", "engine_id", "confidence", "matched_pattern_count",
    }),
    # Refutation RS-10: the L44 decision records, closed - the same set
    # house_rules.py registers at import (its _AUDIT_ALLOWED + error_type +
    # audit_ref + tenant_id), now static so the record keeps its fields even
    # when the gate module was never imported in this process. NEVER task text.
    **{_hr_evt: frozenset({
        "rule_id", "action", "persona", "channel", "chat_key", "engine_id",
        "reason", "confidence", "matched_pattern_count", "error_type",
        "audit_ref", "tenant_id",
    }) for _hr_evt in ("house_rules.denied", "house_rules.escalated",
                       "house_rules.warned", "house_rules.allowed")},
    # ADR-0141 — Layer Integrity Protocol. Strictly metadata: a reason code,
    # which layers / counts, and network-attestation match flags. NEVER file
    # paths, file content, or modification timestamps.
    "security.capability_missing": frozenset({"reason", "missing"}),
    "layer_integrity.verified": frozenset({"reason", "layer_count"}),
    "layer_integrity.manifest_invalid": frozenset({"reason"}),
    "layer_integrity.manifest_absent": frozenset({"reason"}),
    "layer_integrity.mismatch": frozenset({"reason", "mismatch_count"}),
    "a2a.layer_integrity_mismatch": frozenset(
        {"reason", "origin_id", "endpoint_id", "protocol_version", "channel", "chat_key"}
    ),
    "a2a.peer_audit_anomaly": frozenset(
        {"reason", "endpoint_id", "instance_id_match", "channel", "chat_key"}
    ),
    # ADR-0145 — IBC lifecycle. Strictly metadata: JTI prefix (16 hex chars,
    # non-reversible), reason codes, origin_id. NEVER email, license_id, pubkey
    # material, or full JWT content.
    "instance.ibc_issued":            frozenset({"ibc_jti"}),
    "instance.crl_refreshed":         frozenset({"revoked_count"}),
    "instance.crl_refresh_failed":    frozenset({"reason"}),
    "instance.ibc_renew_failed":      frozenset({"reason"}),
    "instance.ibc_verified":          frozenset({"origin_id", "ibc_jti", "sender_instance_id"}),
    "instance.ibc_expired":           frozenset(set()),
    "instance.ibc_revoked":           frozenset({"origin_id", "reason", "ibc_jti"}),
    "instance.key_rotated":           frozenset(set()),
    "credential_rotation.baseline_documented": frozenset({
        "inventory_count", "accessible_count", "test_passed_count", "inventory_sha256",
    }),
    "credential_rotation.rotated":    frozenset({"rotated_count", "backup_created"}),
    "instance.ibc_sig_failed":        frozenset({"origin_id", "reason", "ibc_jti"}),
    "instance.ibc_hardware_mismatch": frozenset({"reason"}),
    "instance.hardware_bound":        frozenset({"ibc_jti"}),
    "instance.attestation_verified":  frozenset({"origin_id", "trust_level", "ibc_jti", "task_id",
                                                 "attestation_present", "tier", "corvin_version"}),
    "instance.attestation_failed":    frozenset({"origin_id", "trust_level", "ibc_jti", "reason",
                                                 "task_id", "attestation_present", "tier",
                                                 "corvin_version"}),
    # ADR-0153 M4 — CorvinID cert lifecycle. Metadata-only: 8-char instance_id
    # prefix, request_id. NEVER email, full UUID, subject_id, or cert content.
    "identity.certificate_revoked":  frozenset({"request_id"}),
    "identity.resolution_requested": frozenset({"target_instance_id_prefix"}),
    # ADR-0152 — Layer 24 PII-detection metric/ROPA forensic spine. ``classes``
    # is a count-map of PII CLASS LABELS → integer counts (counts only, never
    # values, never column names). The label "email" collides with the M1 key
    # denylist; the positive allowlist + count-map preservation (below) keep the
    # label→count map intact so corvin_data_pii_detected_total and the GDPR ROPA
    # report do not silently under-report email-class detections.
    "data.pii_detected": frozenset({"data_handle", "classes"}),
    # Gateway webhook secret-resolution failure. ``secret_ref`` is the vault key
    # NAME (never the secret value); it collides with the "secret" substring
    # denylist, so the positive allowlist overrides the floor for this event —
    # same pattern as tool.secrets_injected / vault.* (names only).
    "gateway.webhook_secret_missing": frozenset({"run_id", "secret_ref", "host"}),
    # Gateway run dispatch policy denials. Engine/zone ids are registry enums,
    # allowed/forbid_engines the tenant policy's engine id lists, reason a
    # fixed code ("tenant-config-malformed"), error_class an exception CLASS
    # name — never the run's input.
    "gateway.engine_denied": frozenset({
        "run_id", "engine", "reason", "error_class",
        "allowed_engines", "forbid_engines",
    }),
    "gateway.zone_denied": frozenset({
        "run_id", "engine", "engine_zone", "tenant_zone",
    }),
    # Gateway worker-model routing (RunDispatcher._resolve_worker_model). Closed
    # fields only: the router's free-text ``reasoning`` is deliberately NOT here
    # (it paraphrases the tenant's prompt). No ``tenant_id`` field: the record
    # lands on the RUN tenant's own chain, and in the multi-tenant gateway a
    # tenant-tagged record for any tenant but the process tenant is refused at
    # the chokepoint (AuditTenantMismatch) — the chain IS the tenant, like the
    # gateway's engine spans and policy denials.
    "intelligent_routing_decision": frozenset({
        "model", "tier", "confidence", "engine", "run_id",
    }),
    # a2a_worker._emit_worker_session_audit (ADR-0049, review DLG-16) — the closed field
    # sets of the three emitters; scope_label is the pinning scope id, never content.
    "worker_session.created":       frozenset({"scope_label", "persona"}),
    "worker_session.resumed":       frozenset({"scope_label", "persona", "resume_count"}),
    "worker_session.stale_evicted": frozenset({"scope_label", "persona"}),
    # ADR-0166 — Session Participation Gate (SPG).
    # Strictly metadata — uid_hash/changed_by_hash/granted_by_hash/sender_hash
    # are sha256 prefixes (never raw UIDs). msg_id is an opaque message handle.
    # NEVER raw UID, username, message content, or file paths.
    "spg.mode_changed":    frozenset({"mode", "changed_by_hash", "channel", "chat_key", "tenant_id"}),
    "spg.guest_invited":   frozenset({"uid_hash", "ttl_s", "granted_by_hash", "channel", "chat_key", "tenant_id"}),
    "spg.guest_removed":   frozenset({"uid_hash", "channel", "chat_key", "tenant_id"}),
    "spg.message_dropped": frozenset({"msg_id", "sender_hash", "mode", "reason", "channel", "chat_key", "tenant_id"}),
    "channel_binding.claimed": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.activated": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.refused": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.suspended": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.released": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.routed": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    "channel_binding.dropped": frozenset({"tenant_id", "binding_id", "plugin_id", "channel", "chat_key", "reason", "text_len", "kind", "ok"}),
    # ADR-0163 — ULO store corruption event; chat_key_hash is sha256 prefix (never raw key).
    "ulo.store_corrupted":    frozenset({"channel", "chat_key_hash"}),
    # ADR-0163 — ULO CRUD events. ulo_id is an opaque UUID; action is a controlled vocab string.
    # NEVER: raw objective text, user input, or raw chat_key.
    "ulo.objective_created":  frozenset({"ulo_id", "priority", "scope", "channel"}),
    "ulo.objective_updated":  frozenset({"ulo_id", "action", "channel"}),
    "ulo.objective_deleted":  frozenset({"ulo_id", "channel"}),
    # ADR-0030/0243 — plugin lifecycle (structural identity only, never manifest
    # content, settings values or error text).
    "plugin.loaded": frozenset({
        "plugin_id", "plugin_type", "boot_layer", "version", "tenant_id", "origin", "source",
    }),
    "plugin.unloaded": frozenset({
        "plugin_id", "plugin_type", "boot_layer", "version", "tenant_id", "origin", "source",
        "reason", "operator_initiated",
    }),
    "plugin.load_failed": frozenset({
        "plugin_id", "plugin_type", "boot_layer", "version", "tenant_id", "origin", "source",
        "reason", "error_class", "error_type",
    }),
    # ADR-2228 — boot-time marketplace GitHub-tarball auto-sync (bootstrap_builtin)
    # found no usable local source even after trying: never a plugin_id, there is
    # no plugin to name yet.
    "plugin.marketplace_sync_failed": frozenset({
        "tenant_id", "reason", "error_type",
    }),
    # ADR-0017 Phase II — compliance reports: report identity + counters + the
    # chain anchor hash; report CONTENT never enters the chain.
    "compliance.report_generated": frozenset({
        "report_type", "tenant_id", "period_start_ts", "period_end_ts", "total_events",
        "chain_intact", "anchor_hash", "page_count_estimate", "output_path", "duration_ms",
    }),
    "compliance.report_failed": frozenset({
        "report_type", "tenant_id", "reason", "error_class", "error_type",
    }),
    "plugin.disabled": frozenset({
        "plugin_id", "plugin_type", "boot_layer", "version", "tenant_id", "origin", "source", "reason",
    }),
    "plugin.boot_layer_rejected": frozenset({"plugin_id", "tenant_id", "declared_boot_layer", "reason"}),
    # plugin_cmd.install_plugin (version/origin/boot_layer) + PluginLifecycle.install
    # (plugin_type/origin/pii_risk/requires_consent/installed_by - a role, never a name).
    "plugin.installed": frozenset({
        "plugin_id", "tenant_id", "version", "origin", "boot_layer", "plugin_type",
        "pii_risk", "requires_consent", "installed_by",
    }),
    "plugin.ide_surface.registered": frozenset({"plugin_id", "tenant_id", "places", "content_kind", "protocol"}),
    "plugin.ide_surface.rejected": frozenset({"plugin_id", "tenant_id", "reason", "origin"}),
    "plugin.ide_surface.enabled": frozenset({"plugin_id", "tenant_id"}),
    "plugin.ide_surface.disabled": frozenset({"plugin_id", "tenant_id"}),
    "plugin.ide_surface.unregistered": frozenset({"plugin_id", "tenant_id"}),
    "plugin.ide_surface.imported": frozenset({"plugin_id", "tenant_id", "sha256", "source"}),
    "plugin.ide_surface.import_refused": frozenset({"tenant_id", "reason", "source"}),
    "plugin.ide_surface.exported": frozenset({"plugin_id", "tenant_id", "sha256"}),
    "plugin.already_present": frozenset({"plugin_id", "tenant_id"}),
    "plugin.install_cancelled": frozenset({"plugin_id", "tenant_id"}),
    "plugin.install_failed": frozenset({"plugin_id", "tenant_id", "stage"}),
    # reason: verify_plugin_signature's code-level verdict (free text, PII-scanned).
    "plugin.signature_verification_failed": frozenset({"plugin_id", "tenant_id", "origin", "reason"}),
    "plugin.updated": frozenset({
        "plugin_id", "tenant_id", "from_version", "to_version", "was_enabled",
        "escalations", "settings_dropped", "updated_by",
    }),
    "plugin.update_denied": frozenset({"plugin_id", "tenant_id", "to_version", "reason", "escalations"}),
    "plugin.update_failed": frozenset({"plugin_id", "tenant_id", "to_version", "reason"}),
    "plugin.health_check_failed": frozenset({
        "plugin_id", "error_type", "tenant_id",
    }),
    # Layer 18 — read-only member drop: counts/prefixes only, never the text.
    "bridge.read_only_drop": frozenset({
        "first_drop", "text_len", "tenant_id", "channel", "chat_id_prefix", "chat_key", "user", "persona",
    }),
    # ADR-0015 — console actions: target identity + outcome code, never the request body.
    "console.action_performed": frozenset({
        "action", "target_id", "target_type", "tenant_id", "sid_fingerprint", "ok", "reason_code", "reason",
    }),
    "console.action_failed": frozenset({
        "action", "target_id", "target_type", "tenant_id", "sid_fingerprint", "ok", "reason_code", "reason",
    }),
    "console.action_denied": frozenset({
        "action", "target_id", "target_type", "tenant_id", "sid_fingerprint", "ok", "reason_code", "reason",
    }),
    # ── R4-A: GDPR Art. 17 erasure (L36, ADR-0045) ──────────────────────────
    # The orchestrator (operator/bridges/shared/erasure_orchestrator.py) built a
    # careful metadata-only vocabulary — a closed ``ReasonCode`` enum, a
    # fail-closed ``_assert_safe_audit_value`` that refuses any value carrying a
    # path separator or exception shape — and then had NO allowlist here, so the
    # ADR-0640 default-deny floor threw away exactly the fields that design
    # exists to carry. Measured 2026-09-07: ``erasure.requested`` reached the
    # chain as ``{"request_id": ..., "scope": ..., "_dropped_fields":
    # ["requester", "subject_id"]}`` and ``erasure.completed`` lost
    # ``subject_id``, ``overall_status`` AND ``applied_count`` while
    # ``failed_count`` survived — an asymmetry nobody could see by eye. The
    # immutable Art. 30 trail recorded that AN erasure happened and not who was
    # erased, who asked, or whether it worked.
    #
    # ``subject_id`` / ``requester`` are IDENTIFIERS, and on a bridge install
    # they can be an e-mail or a phone number. Writing one verbatim into an
    # append-only never-redactable chain — as the record of that subject's
    # ERASURE — would be its own Art. 17 defect, so both are listed in
    # ``_AUDIT_PSEUDONYM_KEYS`` below: a PII-shaped value is fingerprinted to
    # the same sha256[:8] pseudonym the reserved spine uses, never dropped.
    "erasure.requested": frozenset({
        "request_id", "subject_id", "requester", "scope", "tenant_id",
    }),
    "erasure.applied": frozenset({
        "request_id", "subject_id", "layer_id", "status", "count", "code",
        "duration_ms", "tenant_id",
    }),
    "erasure.skipped": frozenset({
        "request_id", "subject_id", "layer_id", "status", "count", "code",
        "duration_ms", "tenant_id",
    }),
    "erasure.failed": frozenset({
        "request_id", "subject_id", "layer_id", "status", "count", "code",
        "duration_ms", "tenant_id",
    }),
    "erasure.completed": frozenset({
        "request_id", "subject_id", "overall_status", "applied_count",
        "failed_count", "tenant_id",
    }),
    "erasure.trail_failed": frozenset({
        "request_id", "subject_id", "error_type", "tenant_id",
    }),
    # ── R4-B: L37 / ADR-0044 audit-at-rest sealing ──────────────────────────
    # Same root cause. Reproduced through the real ``rotate_and_seal``:
    # ``audit.segment_sealed`` landed as ``{"_dropped_fields": [...],
    # "chain_dna": ...}`` — the record carried nothing but the list of what was
    # thrown away. ``audit.unseal_requested`` lost BOTH ``requester`` and
    # ``sealed_segment``, so a decryption of an encrypted segment was
    # unattributable. All values are file NAMES (never paths — the emitters pass
    # ``.name``), an operator-config sealer kind, and counters.
    "audit.segment_sealed": frozenset({
        "sealed_segment", "sealer_cmd", "rotated_size_bytes",
    }),
    "audit.segment_timestamped": frozenset({
        "sealed_segment", "timestamp_token_name", "tsa_success",
    }),
    "audit.segment_retired": frozenset({"sealed_segment", "age_days"}),
    "audit.unseal_requested": frozenset({
        "sealed_segment", "requester", "sealer_cmd",
    }),
    # ── R4-B: supply-chain verifier (operator/voice/scripts/supply_chain_verify.py)
    # It carries its own ``_ALLOWED_FIELDS`` map and never registered it here, so
    # ``supply_chain.cve_detected`` reached the chain without ``cve_id`` or
    # ``package_name`` and ``capability_drift`` landed empty. Mirrored verbatim.
    "supply_chain.cve_detected": frozenset({
        "plugin_name", "package_name", "package_version", "cve_id", "severity",
        "fix_available", "cadence",
    }),
    "supply_chain.cve_check_skipped": frozenset({"plugin_name", "reason"}),
    "supply_chain.capability_drift": frozenset({
        "plugin_name", "undeclared_imports", "unused_declared",
    }),
    # ── Data-security audit 2026-10-05: L16 consent gate + L37 audit
    # self-monitoring. ``channel``/``chat_key``/``uid_hash`` are on every
    # consent.* event (consent.py's shared ``_audit()`` wrapper always adds
    # them; raw ``uid`` is hashed before it reaches this dict, never listed
    # here or in any allowlist). ────────────────────────────────────────────
    "consent.granted": frozenset({
        "channel", "chat_key", "uid_hash", "mode", "ttl_s", "granted_via",
    }),
    "consent.revoked": frozenset({"channel", "chat_key", "uid_hash", "granted_via"}),
    "consent.expired": frozenset({"channel", "chat_key", "uid_hash", "reason"}),
    "consent.store_corrupted": frozenset({
        "channel", "chat_key", "uid_hash", "reason", "action",
    }),
    "consent.observer_dropped": frozenset({
        "channel", "chat_key", "uid_hash", "msg_id", "text_len", "reason",
    }),
    "consent.share_admitted": frozenset({
        "channel", "chat_key", "uid_hash", "msg_id", "text_len", "via",
    }),
    "consent.consume_drift": frozenset({
        "channel", "chat_key", "uid_hash", "text_len", "reason",
    }),
    "audit.chain_anchor_stale": frozenset({
        "anchored_tail", "current_tail", "anchored_count", "current_count",
    }),
    "audit.chain_gap_detected": frozenset({
        "problem_count", "issue", "reason", "first_problems",
    }),
    # ── R4-B: HAC coordinator (L25 compute), console setup, A2A manifest ─────
    # Numeric/identifier telemetry that landed with an empty body.
    "compute.hac_started": frozenset({
        "hac_id", "manager_count", "budget", "backprop_gate",
    }),
    "compute.hac_round_started": frozenset({"hac_id", "round", "managers_to_run"}),
    "compute.hac_root_loss_computed": frozenset({
        "hac_id", "round", "root_loss", "sub_losses",
    }),
    "compute.backprop_gate_opened": frozenset({
        "hac_id", "round", "attributions", "budget_remaining",
    }),
    "compute.hac_budget_reallocated": frozenset({
        "hac_id", "from_manager", "to_manager", "fraction", "trigger",
    }),
    "setup.onboarding_complete": frozenset({"default_engine", "engine_count"}),
    "setup.engine_probe_run": frozenset({"engine_ids", "found_count"}),
    "a2a.manifest_fetched": frozenset({"age_days", "revoked_count", "sig_verified"}),
    "a2a.manifest_stale": frozenset({"age_days", "sig_verified", "reason"}),
    "a2a.manifest_cache_sig_invalid": frozenset({"age_days"}),
    # ── R4-B: L25 compute (ADR-0013) — mirror of
    # ``core/compute/corvin_compute/audit.py::_ALLOWED_FIELDS``. That dict was
    # enforced on the way IN and unknown to this floor on the way OUT.
    # Mirrored here (not registered at import time from there) so the floor is
    # import-order independent; guarded against drift by
    # tests/security/test_audit_detail_floor_coverage.py.
    "compute.batch_api_error": frozenset({
        "batch_id_prefix", "error_class", "run_id", "tenant_id"
    }),
    "compute.batch_cancelled": frozenset({
        "batch_id_prefix", "reason", "run_id", "tenant_id"
    }),
    "compute.batch_completed": frozenset({
        "batch_id_prefix", "candidate_count", "duration_ms", "run_id", "tenant_id"
    }),
    "compute.batch_fallback": frozenset({
        "candidate_count", "reason", "run_id", "tenant_id"
    }),
    "compute.batch_gate_blocked": frozenset({
        "reason", "run_id", "tenant_id"
    }),
    "compute.batch_partial": frozenset({
        "batch_id_prefix", "candidate_count", "failed_candidate_count", "run_id",
        "tenant_id"
    }),
    "compute.batch_submitted": frozenset({
        "batch_id_prefix", "candidate_count", "run_id", "tenant_id"
    }),
    "compute.iteration_completed": frozenset({
        "cache_hit", "iter", "loss", "param_fingerprint", "run_id", "strategy",
        "tenant_id", "wall_ms"
    }),
    "compute.run_aborted": frozenset({
        "engine_id", "iterations_done", "run_id", "tenant_id"
    }),
    "compute.run_failed": frozenset({
        "error_class", "error_message", "iter", "run_id", "tenant_id"
    }),
    "compute.run_recovering": frozenset({
        "history_size", "resume_from_iter", "run_id", "tenant_id"
    }),
    "compute.run_started": frozenset({
        "budget", "run_id", "strategy", "tenant_id", "tool_name"
    }),
    "compute.run_terminal": frozenset({
        "best_loss", "convergence_reason", "run_id", "state", "tenant_id",
        "total_iterations", "total_wall_s"
    }),
    "compute.worker_unreachable": frozenset({
        "attempted_socket", "tenant_id"
    }),
    # ── R4-B: ADR-0026 compute fabric — mirror of
    # ``core/compute/corvin_compute/fabric/audit_events.py::FABRIC_AUDIT_EVENTS``
    # (hashes and counts only: ``checkpoint_path_hash`` never a path,
    # ``steering_keys`` never a magnitude, never a model weight or a param value).
    "compute.aggregation_completed": frozenset({
        "final_metric", "n_shards", "run_id", "strategy", "tenant_id"
    }),
    "compute.artifact_registered": frozenset({
        "artifact_path_hash", "artifact_size_b", "backend", "run_id", "tenant_id"
    }),
    "compute.backend_plugin_disabled": frozenset({
        "plugin_name", "tenant_id"
    }),
    "compute.backend_plugin_enabled": frozenset({
        "plugin_name", "plugin_version", "tenant_id"
    }),
    "compute.backend_session_started": frozenset({
        "backend", "backend_version", "run_id", "shard_index", "tenant_id"
    }),
    "compute.checkpoint_written": frozenset({
        "checkpoint_path_hash", "epoch", "run_id", "tenant_id",
        # A SECOND emitter, operator/bridges/shared/compute_awp_importer.py:732
        # (awpkg watermark restore), carries the checkpoint's file NAME and a
        # controlled provenance token instead of a run/epoch. The floor is the
        # UNION of what every legitimate emitter needs — an allowlist narrower
        # than its emitters is how a record lands with an empty body.
        "checkpoint_name", "source"
    }),
    "compute.epoch_completed": frozenset({
        "epoch", "metric_value", "primary_metric", "run_id", "shard_index",
        "tenant_id", "wall_ms"
    }),
    "compute.oracle_steer_applied": frozenset({
        "divergence_detected", "epoch", "run_id", "steering_keys", "tenant_id"
    }),
    "compute.oracle_subprocess_failed": frozenset({
        "epoch", "failure_reason", "run_id", "tenant_id"
    }),
    "compute.resource_slot_denied": frozenset({
        "available_slots", "backend", "requested_slots", "run_id", "tenant_id"
    }),
    "compute.shard_completed": frozenset({
        "final_metric", "run_id", "shard_index", "tenant_id", "total_shards"
    }),
    # ── R4-B: ADR-0026 DataSourceAdapter — mirror of
    # ``fabric/datasources/audit_events.py::DATASOURCE_AUDIT_EVENTS``
    # (secret key NAMES only, watermark HASHES only, PII class COUNTS only).
    "datasource.adapter_disabled": frozenset({
        "adapter_name", "tenant_id"
    }),
    "datasource.adapter_enabled": frozenset({
        "adapter_name", "adapter_version", "tenant_id"
    }),
    "datasource.connection_failed": frozenset({
        "adapter", "error_class", "name"
    }),
    "datasource.connection_tested": frozenset({
        "adapter", "latency_ms", "name", "ok"
    }),
    "datasource.pii_detected": frozenset({
        "name", "pii_class_counts"
    }),
    "datasource.preview_generated": frozenset({
        "n_rows_requested", "n_rows_returned", "name", "pii_columns_redacted"
    }),
    "rag.provider_created": frozenset({
        "tenant_id", "action", "target_kind", "target_id", "status", "reason"
    }),
    "rag.provider_failed": frozenset({
        "tenant_id", "action", "target_kind", "target_id", "status", "reason"
    }),
    "rag.query_executed": frozenset({
        "tenant_id", "provider_count", "result_count", "latency_ms",
        "cache_hit", "classification"
    }),
    "rag.query_blocked": frozenset({
        "tenant_id", "reason", "classification"
    }),
    "datasource.registered": frozenset({
        "adapter", "auth_secret_key_names", "estimated_rows", "name",
        "pii_columns_detected", "region"
    }),
    "datasource.residency_violation": frozenset({
        "datasource_name", "declared_region", "tenant_zone"
    }),
    "datasource.schema_refreshed": frozenset({
        "adapter", "columns", "name", "pii_tagged_columns"
    }),
    "datasource.unregistered": frozenset({
        "adapter", "had_checkpoint", "name"
    }),
    "datasource.watermark_advanced": frozenset({
        "name", "new_watermark_hash", "previous_watermark_hash", "rows_read"
    }),
    # R4 — chain-convergence seam (see EVENT_SEVERITY above). Content-free by
    # construction: a label from a closed set, two sha256 path keys, the
    # superseded chain's genesis + final tail hash, its size and record count.
    # The absolute PATH is deliberately NOT here — it is host-specific and lives
    # in the out-of-tree chain-identity record, which the path key indexes.
    "audit.chain_supersedes": frozenset({
        "seam", "seam_reason", "superseded_key", "superseded_genesis",
        "superseded_tail", "superseded_size_bytes", "superseded_records",
        "canonical_key", "tenant_id",
    }),
    # ADR-2058 — chain-loss acknowledgement (see EVENT_SEVERITY). Hashes, a
    # path KEY, booleans/counts and the operator's short cause text. The
    # absolute path of the frozen file lives in its identity record, not here.
    "audit.chain_loss_acknowledged": frozenset({
        "lost_genesis", "lost_tail", "lost_anchor_ts", "lost_chain_key", "cause",
        "retired_identity", "retired_witness", "postloss_frozen", "backups_linked",
        "tenant_id",
    }),
    # PHASE 1: Critical Audit 100% Completeness (2026-09-24)
    # ──────────────────────────────────────────────────────
    # Layer 10 — Context Engineering. Metadata only: snapshot_id, user_id,
    # tenant_id, field counts. NEVER: field values, context state, PII.
    "context.snapshot_created": frozenset({
        "snapshot_id", "user_id", "tenant_id", "preserved_fields_count",
        "added_fields_count",
    }),
    "context.snapshot_restored": frozenset({
        "snapshot_id", "restoration_success", "tenant_id",
    }),
    "context.field_preserved": frozenset({
        "snapshot_id", "field_name", "reason", "tenant_id",
    }),
    "context.field_added": frozenset({
        "snapshot_id", "field_name", "source", "tenant_id",
    }),
    # Phase 3 GAP-1: New Layer 10 Context Events
    "context.snapshot_taken": frozenset({
        "context_id", "tenant_id", "preserved_fields_count", "added_fields_count",
        "timestamp",
    }),
    "context.adapted": frozenset({
        "context_id", "tenant_id", "adaptation_type", "delta_summary",
        "user_model_updated",
    }),
    "context.duplicate_memory_merged": frozenset({
        "context_id", "tenant_id", "topic_key", "kept_filename", "merged_count",
    }),
    "goal_drift.alert_raised": frozenset({
        "tenant_id", "session_key_fingerprint", "similarity_score", "consecutive_low_count",
    }),
    "context_bridge.snapshot_created": frozenset({
        "tenant_id", "task_id", "session_id",
    }),
    "context_bridge.restored": frozenset({
        "tenant_id", "task_id", "session_id",
    }),
    "context_bridge.restore_failed": frozenset({
        "tenant_id", "task_id", "reason",
    }),
    "context.cache_flushed": frozenset({
        "context_id", "tenant_id", "reason", "retention_days_before_flush",
    }),
    "context.audit_validated": frozenset({
        "context_id", "tenant_id", "validation_result", "gaps_found",
    }),
    # Phase 3 GAP-1: Existing Layer 10 Context Events (missing allowlists)
    "context.snapshot_generated": frozenset({
        "snapshot_id", "tenant_id", "size_bytes", "field_count",
    }),
    "context.edited": frozenset({
        "snapshot_id", "tenant_id", "field_name", "edit_hash_prefix",
    }),
    "context.overflow": frozenset({
        "snapshot_id", "tenant_id", "current_size_bytes", "limit_bytes", "overflow_bytes",
    }),
    "context.prompt_injection_detected": frozenset({
        "snapshot_id", "tenant_id", "field_name", "pattern_detected", "remediation_applied",
    }),
    # Layer 22 — Compute Safety. Metadata only: job_id, sanitized error message,
    # recovery_attempted, timeout_ms, loss deltas. NEVER: computation params,
    # intermediate results, user instructions.
    "compute.checkpoint_corrupted": frozenset({
        "run_id", "tenant_id", "job_id", "error_message", "recovery_attempted",
    }),
    "compute.deadlock_detected": frozenset({
        "run_id", "tenant_id", "job_id", "component", "timeout_ms",
    }),
    "compute.iteration_diverged": frozenset({
        "run_id", "tenant_id", "job_id", "prev_loss", "new_loss", "delta_pct",
    }),
    # Phase 3 GAP-2: Missing Layer 22 Compute Safety Audit Events
    "compute.checkpoint_corruption": frozenset({
        "run_id", "tenant_id", "job_id", "error_message", "recovery_attempted",
    }),
    "compute.gradient_nan_detected": frozenset({
        "run_id", "tenant_id", "epoch", "shard_id", "nan_count", "process_id",
    }),
    "compute.resource_deadlock": frozenset({
        "run_id", "tenant_id", "job_id", "component", "timeout_ms", "wait_duration_ms",
    }),
    # + the field set corvin_operator/license/compute_quota.py actually emits
    # (feature = a quota key such as ``compute_units_per_day``, tier = free /
    # member, two integers). Missing until round 5, so the writer floor
    # dropped every field of the bridge's quota denial.
    "compute.quota_exceeded": frozenset({
        "tenant_id", "resource_type", "requested", "limit", "current_usage",
        "feature", "requested_value", "limit_value", "tier",
    }),
    # Layer 25 — ACS L34 Flow Guard. Metadata only: acs_id, classification
    # labels, gate_enforcement flag, bypassed boolean. NEVER: input data,
    # output, classified content.
    "acs.l34_gate_passed": frozenset({
        "run_id", "tenant_id", "acs_id", "input_classification",
        "output_classification", "gate_enforcement", "bypassed",
    }),
    # Phase 3 GAP-3: Missing ACS/L34 Data Flow Events
    "acs.l34_gate_unavailable": frozenset({
        "run_id", "tenant_id", "worker_id", "gate_id", "reason",
    }),
    "acs.worker_l34_bypass_attempt": frozenset({
        "run_id", "tenant_id", "worker_id", "gate_id", "reason", "attempted_bypass",
    }),
    "acs.worker_l35_unavailable": frozenset({
        "run_id", "tenant_id", "worker_id", "gate_id", "reason",
    }),
    # Layer 36 — GDPR Art. 17 Erasure. Metadata only: erasure_id, tenant_id,
    # isolation_valid boolean. NEVER: subject_id (pseudonymised in chain as-is),
    # PII, identity mappings.
    "erasure.tenant_boundary_checked": frozenset({
        "erasure_id", "tenant_id", "isolation_valid",
    }),
    "erasure.cross_tenant_detected": frozenset({
        "erasure_id", "source_tenant", "target_tenant", "tenant_id",
    }),
    # Phase 3 GAP-3: ACS L34 Data Flow Classification (ADR-0613)
    "data_flow.classification_acs": frozenset({
        "run_id", "tenant_id", "acs_id", "input_class", "engine", "destination",
        "approval_verdict",
    }),
    # Phase 3 GAP-4: Missing Layer 36 Erasure Cross-Tenant Isolation Events
    "erasure.cross_tenant_check_failed": frozenset({
        "erasure_id", "tenant_id", "job_id", "source_tenant", "target_tenant",
        "deleted_count", "total_count",
    }),
    "erasure.partial_failure": frozenset({
        "erasure_id", "tenant_id", "job_id", "deleted_count", "failed_count",
        "total_count", "retry_scheduled",
    }),
    "erasure.record_delete_failed": frozenset({
        "erasure_id", "tenant_id", "record_id_hash", "error_class", "deletion_attempted",
    }),
    "erasure.cross_tenant_isolation_check": frozenset({
        "erasure_id", "tenant_id", "isolation_check_passed", "other_tenant_ids_found",
    }),
    # Layer 22 — Extended Worker Lifecycle (Phase 2).
    # Metadata only: worker_id, worker_type, cpu_cores, memory_mb, current_loss.
    # NEVER: execution parameters, task data, model outputs.
    "compute.worker_spawn_initiated": frozenset({
        "run_id", "tenant_id", "worker_id", "worker_type", "cpu_cores", "memory_mb",
    }),
    "compute.worker_heartbeat": frozenset({
        "run_id", "tenant_id", "worker_id", "iteration", "current_loss",
    }),
    "compute.worker_terminated": frozenset({
        "run_id", "tenant_id", "worker_id", "termination_reason",
    }),
    # Phase 3 GAP-2: Layer 22 Worker Model & Safety (ADR-0759)
    "worker.model_resolved": frozenset({
        "worker_id", "tenant_id", "model_id", "provider", "cost_per_1m_tokens",
    }),
    "worker.span_end_fields": frozenset({
        "worker_id", "tenant_id", "input_tokens", "output_tokens", "cache_read", "cache_write",
    }),
    "worker.admission_checked": frozenset({
        "worker_id", "tenant_id", "model_id", "credential_auth_mode", "verdict",
    }),
    "worker.secret_stripped": frozenset({
        "worker_id", "tenant_id", "credential_names_removed", "restore_gate_check_passed",
    }),
    # Layer 38 — A2A Nonce Block & Offline Pairing (Phase 2).
    # Metadata only: nonce_prefix (first 8 hex chars), peer_id, task_id, epoch.
    # NEVER: full nonce, payload content, private keys.
    "a2a.genesis_block_created": frozenset({
        "tenant_id", "instance_id", "network_id", "nonce_prefix", "epoch",
    }),
    "a2a.offline_pair_initiated": frozenset({
        "tenant_id", "task_id", "peer_id", "pairing_id", "ttl_s", "side",
    }),
    # ADR-2295 — mirrored by core/a2a/a2a_audit.py::_ALLOWED_FIELDS. One shape for
    # an online and an offline pair; offline adds the 8-char fingerprint prefix.
    "a2a.pairing_authorized": frozenset({
        "tenant_id", "peer_id", "pairing_id", "ttl_s", "side", "pairing_mode",
        "attestation", "fingerprint_prefix",
    }),
    "a2a.offline_pair_confirmed": frozenset({
        "tenant_id", "peer_id", "pairing_id", "side", "actor", "fingerprint_prefix",
    }),
    "a2a.offline_pair_refused": frozenset({
        "tenant_id", "peer_id", "pairing_id", "side", "reason",
    }),
    "a2a.nonce_collision_detected": frozenset({
        "tenant_id", "nonce_prefix", "epoch", "collision_count",
    }),
    # Child Safety / Guardian layer: ids, counts, codes - never a password, text or path.
    "childsafety.setup": frozenset({"tenant_id", "profile"}),
    "childsafety.auth_ok": frozenset({"tenant_id"}),
    "childsafety.auth_failed": frozenset({"tenant_id", "failures"}),
    "childsafety.auth_lockout": frozenset({"tenant_id", "failures", "locked_s"}),
    "childsafety.config_changed": frozenset({"tenant_id", "profile", "enabled", "window_count", "timezone"}),
    "childsafety.access_set": frozenset({"tenant_id", "mode", "minutes"}),
    "childsafety.grant_created": frozenset({"tenant_id", "kind", "target", "minutes"}),
    "childsafety.request_denied": frozenset({"tenant_id", "kind", "target"}),
    "childsafety.password_changed": frozenset({"tenant_id"}),
    "childsafety.recovery_used": frozenset({"tenant_id"}),
    "childsafety.disabled": frozenset({"tenant_id"}),
    "childsafety.notify_changed": frozenset({"tenant_id", "enabled", "channel", "detail"}),
    "childsafety.child_added": frozenset({"tenant_id", "child", "profile"}),
    "childsafety.child_updated": frozenset({"tenant_id", "child", "profile"}),
    "childsafety.child_removed": frozenset({"tenant_id", "child"}),
    "childsafety.pin_viewed": frozenset({"tenant_id", "child"}),
    "childsafety.pin_changed": frozenset({"tenant_id", "child"}),
    "childsafety.child_entered": frozenset({"tenant_id", "child"}),
    "childsafety.child_left": frozenset({"tenant_id", "child"}),
    "childsafety.pin_failed": frozenset({"tenant_id", "failures", "locked_s"}),
    "guardian.access_blocked": frozenset({"tenant_id", "profile", "reason"}),
    "guardian.report_queued": frozenset({"tenant_id", "channel", "reason"}),
    # CONCEPT-0112 P3 - mirrored by corvin_core/failure_classes.py (no prompt, no ids).
    "turn.failure_classified": frozenset({
        "tenant_id", "failure_class", "reason_code", "source", "exit_code",
    }),
    # Layer 4 — Plugin Lifecycle (Phase 2).
    # Metadata only: plugin_id, error_class (name only). NEVER: error messages
    # with stack traces, plugin state, configuration.
    "plugin.initialization_failed": frozenset({
        "plugin_id", "boot_layer", "error_class", "tenant_id",
    }),
    "plugin.execution_timeout": frozenset({
        "plugin_id", "boot_layer", "timeout_ms", "tenant_id",
    }),
    # ADR-2285 — mod-reported action. Metadata only; the mod's own words are never stored.
    "mod.command_executed": frozenset({
        "mod", "command", "skill", "score", "tenant_id",
    }),
    # Layer Forge (ADR-2222) — mirrored in core/orchestration/layer_forge/audit.py::ALLOWED_FIELDS.
    "layer_forge.definition_proposed": frozenset({
        "entry_id", "version", "target_layers", "gate_count", "rule_count",
        "gates_skipped", "actor", "tenant_id",
    }),
    "layer_forge.definition_rejected": frozenset({
        "entry_id", "version", "phase", "error_class", "failing_gates", "actor", "tenant_id",
    }),
    "layer_forge.quality_gate_evaluated": frozenset({
        "entry_id", "version", "gate_id", "status", "tenant_id",
    }),
    "layer_forge.enforcement_evaluated": frozenset({
        "entry_id", "version", "rule_id", "status", "tenant_id",
    }),
    "layer_forge.definition_transitioned": frozenset({
        "entry_id", "version", "from_status", "to_status", "actor", "tenant_id",
    }),
    # ... remaining Layer Forge events (generated from audit.py's tables; test_module_allowlist_matches_the_central_registry pins parity)
    "layer_forge.review_evaluated": frozenset({
        "entry_id", "flags", "prompt_version", "tenant_id", "verdict", "version"
    }),
    "layer_forge.review_override_applied": frozenset({
        "actor", "entry_id", "overridden_flags", "override_reason", "tenant_id", "version"
    }),
    "layer_forge.definition_outcome_feedback": frozenset({
        "actor", "entry_id", "outcome", "phase", "tenant_id", "version"
    }),
    "layer_forge.gate_threshold_suggested": frozenset({
        "actor", "gate_id", "new_threshold", "old_threshold", "override_success_rate", "reason", "signal", "tenant_id", "total_overrides"
    }),
    "layer_forge.gate_threshold_applied": frozenset({
        "actor", "gate_id", "new_threshold", "old_threshold", "reason", "tenant_id"
    }),
    "layer_forge.canary_rollout_assigned": frozenset({
        "entry_id", "prompt_version", "rollout_percentage", "tenant_id", "version"
    }),
    "layer_forge.canary_rollback": frozenset({
        "canary_success_rate", "canary_version", "parent_success_rate", "parent_version", "reason", "tenant_id"
    }),
    "layer_forge.plan_generated": frozenset({
        "actor", "intent_len", "intent_sha256", "layer_id", "manifest_id", "manifest_version", "tenant_id"
    }),
    "layer_forge.plan_failed": frozenset({
        "actor", "error_class", "intent_len", "intent_sha256", "layer_id", "tenant_id"
    }),
    "layer_forge.optimizer_config_updated": frozenset({
        "new_version", "old_version", "reason", "signal", "success_rate", "tenant_id", "total_overrides"
    }),
    # Forge Bundle (ADR-2229 + Phase 4 per-item export) — mirrored in core/forge_bundle/audit.py::ALLOWED_FIELDS.
    # Personal knowledge base (ADR-2325/2326/2327): owner_hash, ids, counts; never text, handles or uids.
    "personal_kb.owner_created": frozenset({"owner_hash", "schema", "tenant_id", "unlock_mode"}),
    "personal_kb.unlocked": frozenset({"mode", "owner_hash", "surface", "tenant_id"}),
    "personal_kb.unlock_failed": frozenset({"attempt_bucket", "surface", "tenant_id"}),
    "personal_kb.locked": frozenset({"owner_hash", "reason", "tenant_id"}),
    "personal_kb.passphrase_changed": frozenset({"key_epoch", "owner_hash", "tenant_id"}),
    "personal_kb.recovery_used": frozenset({"key_epoch", "owner_hash", "tenant_id"}),
    "personal_kb.key_rotated": frozenset({"key_epoch", "owner_hash", "tenant_id"}),
    # ADR-2352 - counts and closed codes only (mirrors core/console/corvin_console/audit.py _ALLOWED_FIELDS).
    "kb.nav_index_built": frozenset({"anchors", "duration_ms", "entities", "kb_key", "outcome", "skipped", "tenant_id"}),
    "kb.nav_repo_map_changed": frozenset({"entries", "outcome", "tenant_id"}),
    "personal_kb.pair_issued": frozenset({"channel", "owner_hash", "tenant_id"}),
    "personal_kb.pair_confirmed": frozenset({"channel", "owner_hash", "tenant_id"}),
    "personal_kb.pair_failed": frozenset({"channel", "reason_code", "tenant_id"}),
    "personal_kb.identity_unbound": frozenset({"channel", "owner_hash", "tenant_id"}),
    "personal_kb.entity_written": frozenset({"origin", "owner_hash", "tenant_id", "type", "uid", "version"}),
    "personal_kb.write_failed": frozenset({"owner_hash", "reason_code", "tenant_id", "uid"}),
    "personal_kb.entity_forgotten": frozenset({"owner_hash", "tenant_id", "type", "uid"}),
    "personal_kb.captured": frozenset({"confidence_bucket", "owner_hash", "policy_version", "tenant_id", "type", "uid"}),
    "personal_kb.capture_dropped": frozenset({"owner_hash", "reason_code", "tenant_id"}),
    "personal_kb.context_injected": frozenset({"entry_count", "owner_hash", "surface", "tenant_id"}),
    "personal_kb.context_withheld": frozenset({"entry_count", "owner_hash", "surface", "tenant_id"}),
    "personal_kb.expired": frozenset({"count", "owner_hash", "tenant_id"}),
    "personal_kb.migrated": frozenset({"count", "owner_hash", "tenant_id"}),
    "personal_kb.promoted": frozenset({"owner_hash", "project_uid", "tenant_id", "uid"}),
    "personal_kb.exported": frozenset({"entity_count", "owner_hash", "tenant_id"}),
    "personal_kb.policy_updated": frozenset({"cause_code", "deltas", "owner_hash", "params", "policy_version", "tenant_id"}),
    "personal_kb.policy_rolled_back": frozenset({"cause_code", "deltas", "owner_hash", "params", "policy_version", "tenant_id"}),
    "personal_kb.policy_refused": frozenset({"cause_code", "owner_hash", "params", "policy_version", "tenant_id"}),
    "personal_kb.policy_confirmed": frozenset({"cause_code", "deltas", "owner_hash", "params", "policy_version", "tenant_id"}),
    "personal_kb.policy_unfrozen": frozenset({"cause_code", "owner_hash", "policy_version", "tenant_id"}),
    "personal_kb.learning_frozen": frozenset({"owner_hash", "reason_code", "tenant_id"}),
    "personal_kb.decoder_stage": frozenset({"gate", "iteration", "loss_bucket", "owner_hash", "stage", "tenant_id", "uid"}),
    "personal_kb.decoder_objection": frozenset({"count", "owner_hash", "resolved", "stage", "tenant_id", "uid"}),
    "personal_kb.decoder_swept": frozenset({"auto_left", "healed", "owner_hash", "review", "tenant_id"}),
    "personal_kb.decoder_proposal": frozenset({"cause_code", "outcome", "owner_hash", "params", "tenant_id"}),
    "personal_kb.erasure_started": frozenset({"owner_hash", "tenant_id"}),
    "erasure.personal_kb_deleted": frozenset({"layer", "objects_deleted", "owner_hash", "tenant_id"}),
    "forge_bundle.exported": frozenset({
        "bundle_id", "bundle_version", "artifact_count", "total_bytes", "tenant_id",
    }),
    "forge_bundle.item_exported": frozenset({
        "artifact_type", "artifact_id", "artifact_version", "size_bytes", "sha256", "tenant_id",
    }),
    "forge_bundle.import_validated": frozenset({
        "bundle_id", "bundle_version", "artifact_count", "total_uncompressed_bytes",
        "actor", "tenant_id",
    }),
    "forge_bundle.import_rejected": frozenset({
        "rejected_stage", "actor", "tenant_id",
    }),
    "forge_bundle.artifact_intake_started": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "status",
        "actor", "tenant_id",
    }),
    "forge_bundle.artifact_staged": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "status",
        "actor", "tenant_id",
    }),
    "forge_bundle.artifact_failed": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "phase",
        "error_class", "actor", "tenant_id",
    }),
    "forge_bundle.quarantine_accepted": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "quarantine_id",
        "actor", "tenant_id",
    }),
    "forge_bundle.quarantine_rejected": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "quarantine_id",
        "actor", "tenant_id",
    }),
    "forge_bundle.artifact_created": frozenset({
        "bundle_id", "artifact_kind", "artifact_id", "artifact_version", "quarantine_id",
        "actor", "tenant_id",
    }),
    # Federation Local Agent Registry (CONCEPT-0097 Phase 1) — mirrored in
    # core/federation/audit.py::ALLOWED_FIELDS.
    "federation.local_agent_registered": frozenset({
        "agent_id", "engine_type", "capabilities", "model", "federable", "tenant_id",
    }),
    "federation.local_agent_deregistered": frozenset({
        "agent_id", "tenant_id",
    }),
    "federation.local_agent_registration_rejected": frozenset({
        "reason", "tenant_id",
    }),
    # Federation cross-peer (ADR-2232) — metadata only: ids, counts, status,
    # chain-anchor hashes. Never instructions, prompts or worker output.
    "federation.catalog_served": frozenset({
        "task_id", "origin_id", "agent_count", "tenant_id",
    }),
    "federation.catalog_refused": frozenset({
        "task_id", "origin_id", "reason", "tenant_id",
    }),
    "federation.catalog_fetched": frozenset({
        "endpoint_id", "peer_instance_id", "agent_count", "status", "tenant_id",
    }),
    "federation.task_received": frozenset({
        "task_id", "origin_id", "agent_id", "capability", "hop",
        "parent_task_id", "tenant_id",
    }),
    "federation.task_rejected": frozenset({
        "task_id", "origin_id", "reason", "tenant_id",
    }),
    "federation.task_completed": frozenset({
        "task_id", "origin_id", "agent_id", "status", "duration_ms", "tenant_id",
        *_A2A_USAGE_FIELDS,  # ADR-2292: the usage block this instance signed
    }),
    "federation.task_delegated": frozenset({
        "task_id", "endpoint_id", "peer_instance_id", "agent_id", "capability",
        "hop", "parent_task_id", "tenant_id",
    }),
    "federation.task_result_received": frozenset({
        "task_id", "endpoint_id", "peer_instance_id", "agent_id", "status",
        "duration_ms", "our_chain_tail", "peer_chain_tail", "tenant_id",
        *_A2A_USAGE_FIELDS,  # ADR-2292: the peer's signed usage block, as scalars
    }),
    "federation.conversation_started": frozenset({
        "conversation_id", "local_agent_id", "endpoint_id", "peer_instance_id",
        "peer_agent_id", "max_turns", "tenant_id",
    }),
    "federation.conversation_turn": frozenset({
        "conversation_id", "seq", "speaker", "agent_id", "task_id", "status",
        "duration_ms", "text_chars", "tenant_id",
    }),
    "federation.conversation_ended": frozenset({
        "conversation_id", "status", "reason", "turns", "tenant_id",
    }),
    # Operator participation in a running conversation (agent_conversations plugin).
    # Metadata only — the interjection TEXT lives in the transcript, never in the chain.
    "federation.conversation_operator_message": frozenset({
        "conversation_id", "seq", "target", "text_chars", "tenant_id",
    }),
    "federation.conversation_settings_changed": frozenset({
        "conversation_id", "seq", "changed", "tenant_id",
    }),
    "federation.conversation_paused": frozenset({"conversation_id", "seq", "tenant_id"}),
    "federation.conversation_resumed": frozenset({"conversation_id", "seq", "tenant_id"}),
    "federation.local_ask": frozenset({
        "conversation_id", "agent_id", "endpoint_id", "status", "duration_ms",
        "task_id", "tenant_id",
    }),
    "federation.endpoint_role_set": frozenset({
        "endpoint_id", "gdpr_role", "actor", "tenant_id",
    }),
    # Blender render path of the removed legacy video pipeline (field allowlists kept so
    # records already on a chain stay readable).
    "blender.render_start": frozenset({
        "blend_file", "input_video", "resolution", "fps", "frame_count",
        "output_codec", "bitrate_kbps", "timeout_sec", "tenant_id",
    }),
    "blender.bpy_script_generated": frozenset({
        "script_lines", "tenant_id",
    }),
    "blender.render_complete": frozenset({
        "output_file", "frame_count", "duration_sec", "tenant_id",
    }),
    "blender.render_validation_failed": frozenset({
        "output_file", "tenant_id",
    }),
    "blender.render_error": frozenset({
        "error_class", "tenant_id",
    }),
    # Discovery relay (ADR-2061) — without these the vocabulary floor dropped
    # org_id / instance_id / every count. NEVER: endpoint URL, kid, tier_enc.
    "discovery.instance_registered": frozenset({
        "org_id", "instance_id", "latency_ms", "tenant_id",
    }),
    "discovery.instance_heartbeat": frozenset({
        "org_id", "instance_id", "latency_ms", "tenant_id",
    }),
    "discovery.catalog_queried": frozenset({"org_id", "count", "tenant_id"}),
    "discovery.housekeeping_complete": frozenset({
        "retired_count", "deleted_count", "tenant_id",
    }),
    # Licence DNA seam (validator.py boot + reload). The seed itself travels as
    # the record's top-level chain_dna; a ``seed_prefix`` detail (64 bits of the
    # secret-derived seed) is deliberately NOT admitted.
    "license.chain_dna_seeded": frozenset({"tier", "tenant_id"}),
    # Plugin drift remediation (core/plugins/registry_sync.py). Never the message.
    "plugin.remediation_attempted": frozenset({
        "plugin_id", "action", "success", "instance_id", "tenant_id",
    }),
    # Config manager events: ids + a reason code only. NEVER old_config /
    # new_config / expected / actual / exception text (content).
    "config.fetch_failed": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    "config.fetch_error": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    "config.set_rejected": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    "config.set_success": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    "config.set_error": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    "config.drift_detected": frozenset({"tenant_id", "instance_id", "reason", "is_override", "key"}),
    # Plugin execution outcome (ADR-0923). error_type is the exception CLASS name.
    "plugin.executed": frozenset({
        "plugin_id", "latency_ms", "success", "error_type", "tenant_id",
    }),
    # learning.<EventType.value> audit-chain records for video_producer worker
    # milestones -- these carry ONLY the content-free details built by
    # EventStore._audit_chain_first (event_id, event_type, skill_id,
    # skill_version, lom), never the LearningEvent.signal payload.
    "learning.scene_rendered": frozenset({
        "event_id", "event_type", "skill_id", "skill_version", "lom", "tenant_id",
    }),
    "learning.quality_feedback": frozenset({
        "event_id", "event_type", "skill_id", "skill_version", "lom", "tenant_id",
    }),
    "learning.upload_progress": frozenset({
        "event_id", "event_type", "skill_id", "skill_version", "lom", "tenant_id",
    }),
    "learning.production_complete": frozenset({
        "event_id", "event_type", "skill_id", "skill_version", "lom", "tenant_id",
    }),
    # ── Adversarial review round 2 (2026-09-27) ─────────────────────────────
    # Ids, codes, numbers and hashes only. NEVER: free-text error/reason
    # prose, filesystem paths, source URLs, payloads.
    # L5 dual-write — mirrors dual_write._DUAL_WRITE_AUDIT_ALLOWLISTS exactly.
    "l5_routing_dual_write": frozenset({
        "request_id", "decision_source", "used_engine", "skill_engine",
        "bundled_engine", "skill_confidence", "threshold", "task_type",
        "agreement", "tenant_id",
    }),
    "l5_routing_rollback_active": frozenset({
        "request_id", "used_engine", "task_type", "reason_code", "tenant_id",
    }),
    "l5_routing_metrics": frozenset({
        "request_id", "agreement", "threshold_met", "skill_confidence",
        "threshold", "task_type", "used_engine", "tenant_id",
    }),
    # Drift alert: the alert's free-text message never enters the chain.
    "deployment.drift_alert": frozenset({"instance_id", "drift_type", "severity", "tenant_id"}),
    # Plugin lifecycle queue → chain (core.audit.event_queue.CHAIN_FIELDS).
    # input_hash/output_hash/error_message_hash are sha256 digests, never text.
    "plugin.lifecycle_loaded": frozenset({
        "plugin_id", "tenant_id", "version", "method_name", "input_hash",
        "output_hash", "error_type", "error_message_hash", "latency_ms", "reason",
        "load_count", "queued_at", "lom",
    }),
    "plugin.lifecycle_executed": frozenset({
        "plugin_id", "tenant_id", "version", "method_name", "input_hash",
        "output_hash", "error_type", "error_message_hash", "latency_ms", "reason",
        "load_count", "queued_at", "lom",
    }),
    "plugin.lifecycle_error": frozenset({
        "plugin_id", "tenant_id", "version", "method_name", "input_hash",
        "output_hash", "error_type", "error_message_hash", "latency_ms", "reason",
        "load_count", "queued_at", "lom",
    }),
    "plugin.lifecycle_disabled": frozenset({
        "plugin_id", "tenant_id", "version", "method_name", "input_hash",
        "output_hash", "error_type", "error_message_hash", "latency_ms", "reason",
        "load_count", "queued_at", "lom",
    }),
    "plugin.replaced": frozenset({"plugin_id", "replaces", "tenant_id"}),
    "plugin.replace_failed": frozenset({"plugin_id", "replaces", "tenant_id", "error_type"}),
    "learning.outcome_processed": frozenset({
        "avg_confidence", "bucket_audit_ref", "outcome_count", "outcome_ref",
        "skill_id", "tenant_id",
    }),
    "infinite_session.bridge_created": frozenset({
        "task_id", "content_hash", "prev_snapshot_hash", "bridge_hash",
        "source_session_fp", "dest_session_fp", "audit_ref", "tenant_id",
    }),
    "infinite_session.context_restored": frozenset({
        "task_id", "content_hash", "audit_ref", "tenant_id",
    }),
    "task.started": frozenset({"task_id", "engine_id", "tenant_id"}),
    "task.completed": frozenset({"task_id", "duration_ms", "exit_code", "tenant_id"}),
    "task.failed": frozenset({"task_id", "exit_code", "timed_out", "tenant_id"}),
    "task.interrupted": frozenset({"task_id", "exit_code", "tenant_id"}),
    "task.notice_sent": frozenset({"task_id", "notice_kind", "channel", "tenant_id"}),
    "task.retry_classified": frozenset({
        "task_id", "attempt", "failure_class", "reason_code", "next_attempt_in_s", "tenant_id",
    }),
    # Background-child scope (ADR-2236): structured scalars only — never a child's
    # description, a sub-agent prompt or output text.
    "bgscope.child_started": frozenset({
        "scope_id", "child_id", "kind", "children_open", "tenant_id",
    }),
    "bgscope.child_finished": frozenset({
        "scope_id", "child_id", "kind", "state", "exit_code", "duration_ms",
        "healed", "children_open", "tenant_id",
    }),
    "bgscope.waiting": frozenset({
        "scope_id", "children_open", "wakeups", "tenant_id",
    }),
    "bgscope.completed": frozenset({
        "scope_id", "children_total", "wakeups", "duration_ms", "end_reason", "tenant_id",
    }),
    "bgscope.child_cap_exceeded": frozenset({
        "scope_id", "children_open", "limit_s", "age_s", "tenant_id", "oldest_kind",
    }),
    "bgscope.wakeup_cap_exceeded": frozenset({
        "scope_id", "children_open", "wakeups", "limit", "tenant_id",
    }),
    "bgscope.cancelled": frozenset({
        "scope_id", "children_open", "reason_code", "tenant_id",
    }),
    "ab_experiment_created": frozenset({
        "experiment_id", "skill_id", "baseline_version", "variant_version",
        "sample_size", "significance_threshold", "tenant_id",
    }),
    "ab_analysis_started": frozenset({
        "experiment_id", "skill_id", "sample_size_control", "sample_size_variant", "tenant_id",
    }),
    "ab_analysis_completed": frozenset({
        "experiment_id", "skill_id", "winner", "confidence", "effect_size", "pvalue", "tenant_id",
    }),
    "ab_auto_rollout_promoted": frozenset({
        "experiment_id", "skill_id", "variant_version", "confidence", "tenant_id",
    }),
    "ab_auto_rollout_reverted": frozenset({
        "experiment_id", "skill_id", "variant_version", "regression", "threshold", "tenant_id",
    }),
    "marketplace_discovery_failed": frozenset({"tier", "error_type", "tenant_id"}),
    "skill_discovery_error": frozenset({"error_type", "tenant_id"}),
    "skill_install_initiated": frozenset({
        "install_id", "skill_id", "version", "deployment_stage", "tenant_scopes", "tenant_id",
    }),
    "skill_installed": frozenset({
        "install_id", "skill_id", "version", "deployment_stage", "tenant_id",
    }),
    "skill_install_failed": frozenset({
        "install_id", "skill_id", "error_type", "tenant_id",
    }),
    "skill_verification_failed": frozenset({
        "install_id", "skill_id", "error_type", "tenant_id",
    }),
    "skill_canary_promotion_failed": frozenset({
        "install_id", "skill_id", "error_type", "tenant_id",
    }),
    "skill_rollback_failed": frozenset({
        "install_id", "skill_id", "error_type", "tenant_id",
    }),
    "skill_registration_failed": frozenset({"skill_id", "version", "error_type", "tenant_id"}),
    "skill_registry_save": frozenset({"skill_count", "tenant_id"}),
    "skill_registry_saved": frozenset({"skill_count", "tenant_id"}),
    "skill_registry_save_failed": frozenset({"error_type", "tenant_id"}),
    "skill_canary_promotion_initiated": frozenset({
        "install_id", "skill_id", "from_stage", "to_stage", "tenant_id",
    }),
    "skill_canary_promoted": frozenset({
        "install_id", "skill_id", "from_stage", "to_stage", "tenant_id",
    }),
    "skill_rollback_initiated": frozenset({
        "install_id", "skill_id", "version", "reason_code", "tenant_id",
    }),
    "skill_rolled_back": frozenset({
        "install_id", "skill_id", "version", "reason_code", "tenant_id",
    }),
    # Operator approval gate: ids + decision; the operator rides in the
    # reserved ``user`` key (pseudonymised when PII-shaped). NEVER the reason
    # text or the metrics snapshot.
    "operator_approval.requested": frozenset({
        "request_id", "phase_name", "expires_at", "tenant_id", "lom",
    }),
    "operator_approval.decided": frozenset({
        "request_id", "decision_id", "decision", "phase_name", "consent_basis",
        "tenant_id", "lom",
    }),
    "operator_approval.expired": frozenset({"request_id", "phase_name", "tenant_id", "lom"}),
    "video_producer.timeline_event": frozenset({
        "action", "task_id", "frame_id", "status", "progress", "tenant_id",
    }),
    "video_producer.grounding_released": frozenset({
        "tenant_id", "job_id", "entity_ids", "dropped_ids", "pack_sha256", "chars", "engines",
    }),
    "video_producer.grounding_refused": frozenset({
        "tenant_id", "job_id", "entity_ids", "pack_sha256", "chars", "engines", "gate",
    }),
    "video_producer.style_imported": frozenset({
        "tenant_id", "bytes", "warning_count", "sha256_prefix", "outcome", "format",
    }),
    "video_producer.style_saved": frozenset({
        "tenant_id", "style_id", "source_kind", "has_plate", "has_mark",
    }),
    "video_producer.style_deleted": frozenset({"tenant_id", "style_id"}),
    "video_producer.style_applied": frozenset({"tenant_id", "job_id", "style_id"}),
    "video_producer.job_started": frozenset({
        "tenant_id", "job_id", "runner", "tts_engine", "storyboard_backend", "is_revision", "grounded",
        "styled", "max_duration_minutes", "mode", "video_template",
    }),
    "video_producer.job_completed": _VP_JOB_END_FIELDS,
    "video_producer.job_failed": _VP_JOB_END_FIELDS,
    "video_producer.job_cancelled": _VP_JOB_END_FIELDS | {"outcome"},
    "video_producer.job_degraded": frozenset({
        "tenant_id", "job_id", "degradation_count", "degraded_scenes", "scene_count", "degradation_kinds",
        "verdict",
    }),
    "video_producer.job_deleted": frozenset({
        "tenant_id", "job_id", "status", "files_removed", "bytes_freed",
    }),
    "video_producer.web_slides_install_requested": frozenset({"tenant_id", "outcome", "host"}),
    "video_producer.web_slides_install_finished": frozenset({
        "tenant_id", "outcome", "duration_s", "error_class",
    }),
    "video_producer.measure_started": frozenset({
        "tenant_id", "job_id", "signal", "engine", "classification", "scenes",
    }),
    "video_producer.measure_refused": frozenset({
        "tenant_id", "job_id", "signal", "gate", "stored",
    }),
    "video_producer.measure_completed": frozenset({
        "tenant_id", "job_id", "signal", "verdict", "matched", "items", "median_ms", "p90_ms", "stored",
    }),
    "video_producer.asset_uploaded": frozenset({
        "tenant_id", "asset_id", "outcome", "refusal", "upload_bytes", "bytes", "width", "height",
        "hotspot_count", "has_source", "sha256_prefix", "format",
    }),
    "video_producer.asset_deleted": frozenset({"tenant_id", "asset_id", "bytes"}),
    "video_producer.asset_accessed": frozenset({"tenant_id", "asset_id", "purpose"}),
    "video_producer.asset_updated": frozenset({"tenant_id", "asset_id", "hotspot_count", "caption_changed",
                                               "step_count"}),  # ADR-2260: board reveal steps assigned
    "video_producer.capture_setting_changed": frozenset({"tenant_id", "enabled"}),
    "video_producer.settings_changed": frozenset({
        "tenant_id", "changed", "tts_engine", "previous_tts_engine",
        "max_duration_minutes", "previous_max_duration_minutes",
    }),
    "video_producer.style_default_changed": frozenset({"tenant_id", "style_id", "previous_style_id"}),
    "video_producer.template_default_changed": frozenset({"tenant_id", "template_id", "previous_template_id"}),
    "video_producer.capture_started": frozenset({"tenant_id", "host", "url_sha256_prefix", "viewport"}),
    "video_producer.capture_finished": frozenset({
        "tenant_id", "host", "url_sha256_prefix", "viewport", "outcome", "refusal", "asset_id", "bytes",
        "width", "height", "elapsed_ms",
        # T-0194: the host of the document finally shown (a same-site redirect, e.g. www.) and how many
        # distinct hosts the proxy connected to / refused for this capture - counts, never their names
        "final_host", "hosts_connected", "hosts_refused",
    }),
    # "violations" holds "ADR-NNNN/check_name" codes, never free text.
    "deployment.adr_violation_detected": frozenset({
        "week", "violation_count", "violations", "tenant_id", "lom", "component",
    }),
    "deployment.weekly_compliance_report": frozenset({
        "week", "overall_status", "total_checks", "passed_checks", "failed_checks",
        "tenant_id", "lom", "component",
    }),
    "deployment.compliance_approved_for_transition": frozenset({
        "week", "tenant_id", "lom", "component",
    }),
    # AuditChainWriter callers. NEVER free-text rejection reasons.
    "intent_classified_skill_gen": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "intent_classified_autonomy": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "intent_classified_feedback": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "intent_classified_ambiguous": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "intent_classified_error": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "intent_denied_ambiguous": frozenset({"classifier_stage", "confidence", "event_id", "intent_type", "latency_ms", "tenant_id"}),
    "override_requested": frozenset({"approved_at", "created_at", "event_id", "original_status", "override_id", "override_type", "previous_status", "reason", "status", "target_id", "tenant_id"}),
    "override_approve_denied": frozenset({"approved_at", "created_at", "event_id", "original_status", "override_id", "override_type", "previous_status", "reason", "status", "target_id", "tenant_id"}),
    "override_approved": frozenset({"approved_at", "created_at", "event_id", "original_status", "override_id", "override_type", "previous_status", "reason", "status", "target_id", "tenant_id"}),
    "override_rejected": frozenset({"approved_at", "created_at", "event_id", "original_status", "override_id", "override_type", "previous_status", "reason", "status", "target_id", "tenant_id"}),
    "override_interrupted": frozenset({"approved_at", "created_at", "event_id", "original_status", "override_id", "override_type", "previous_status", "reason", "status", "target_id", "tenant_id"}),
    "subsystem_registered": frozenset({"dependencies", "event_id", "health_status", "last_check", "status", "subsystem_id", "subsystem_type", "tenant_id", "version"}),
    "subsystem_unregistered": frozenset({"dependencies", "event_id", "health_status", "last_check", "status", "subsystem_id", "subsystem_type", "tenant_id", "version"}),
    "subsystem_health_checked": frozenset({"dependencies", "event_id", "health_status", "last_check", "status", "subsystem_id", "subsystem_type", "tenant_id", "version"}),
    "safety_violation": frozenset({"event_id", "reason", "strategy", "task_id", "tenant_id"}),
    # core/deployment/audit_sink declarations (mirrored; see EVENT_SEVERITY).
    "deployment.canary.decision": frozenset({"component", "decision", "from_traffic_percent", "lom", "skill_id", "status", "tenant_id", "traffic_percent"}),
    "deployment.incident_detected": frozenset({"actual_value", "component", "incident_id", "incident_severity", "incident_type", "lom", "metric_name", "tenant_id", "threshold"}),
    "deployment.master.approval_escalated_to_admin": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.automatic_transition": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.day_advanced": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.operator_approval_granted": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.operator_approval_rejected": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.operator_approval_requested": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.master.premature_phase_2a_reverted": frozenset({"agreement_rate", "approval_id", "component", "confidence", "day", "decision", "feedback_count", "gate", "latency_p99_ms", "lom", "lom_hash", "operator_ref", "phase", "sequence_number", "tenant_id", "traffic_pct", "transition", "week"}),
    "deployment.phase_unlocked": frozenset({"component", "is_critical_unlock", "lom", "operator_ref", "phase", "tenant_id"}),
    "deployment.rollback_executed": frozenset({"actions_taken", "component", "lockdown_until", "lom", "operator_ref", "phase", "rollback_event_id", "skill_id", "tenant_id", "trigger"}),
    "deployment.rollback_execution_failed": frozenset({"component", "error_type", "lom", "rollback_event_id", "tenant_id"}),
    "discovery.handshake_retry_scheduled": frozenset({"attempt", "component", "kid_hash", "lom", "next_retry_in_s", "tenant_id"}),
    "discovery.pairing_failed": frozenset({"component", "lom", "reason", "tenant_id"}),
    "discovery.pairing_token_created": frozenset({"component", "kid_hash", "label_present", "lom", "relay_used", "tenant_id", "ttl_seconds"}),
    "discovery.peer_paired": frozenset({"attempts", "component", "kid_hash", "lom", "relay_used", "tenant_id"}),
    "discovery.peer_pairing_failed": frozenset({"attempts", "component", "kid_hash", "lom", "reason", "tenant_id"}),
    "discovery.peer_pairing_initiated": frozenset({"component", "kid_hash", "label_present", "lom", "peer_url_present", "relay_used", "tenant_id"}),
    "marketplace.ecosystem_alert_raised": frozenset({"alert_id", "category", "component", "lom", "severity", "skill_id", "tenant_id"}),
    "marketplace.index_loaded": frozenset({"buildin_count", "component", "contributor_count", "invalid_count", "lom", "tenant_id", "total_skills"}),
    "marketplace.manifest_invalid": frozenset({"component", "lom", "reason", "tenant_id", "tier"}),
    "marketplace.plugin_capability_denied": frozenset({"capability", "component", "lom", "plugin_id", "reason", "tenant_id", "tier"}),
    "marketplace.plugin_deploy_refused": frozenset({"component", "lom", "plugin_id", "reason", "strategy", "tenant_id", "version"}),
    "marketplace.plugin_deployed": frozenset({"component", "lom", "plugin_id", "strategy", "tenant_id", "user_count", "version"}),
    "marketplace.plugin_rolled_back": frozenset({"component", "from_version", "lom", "plugin_id", "reason", "strategy", "tenant_id", "version"}),
    "marketplace.plugin_signature_checked": frozenset({"cert_type", "component", "lom", "plugin_id", "signature_key_id", "status", "tenant_id"}),
    "marketplace.plugin_version_disabled": frozenset({"component", "confidence", "lom", "plugin_id", "tenant_id", "threshold", "version"}),
    "marketplace.signing_certificate_revoked": frozenset({"cert_type", "component", "lom", "signature_key_id", "tenant_id"}),
    "marketplace.skill_installation_completed": frozenset({"component", "installation_id", "lom", "skill_id", "tenant_id", "version"}),
    "marketplace.skill_installation_failed": frozenset({"component", "lom", "reason", "skill_id", "tenant_id"}),
    "marketplace.skill_installation_started": frozenset({"component", "lom", "skill_id", "tenant_id", "version"}),
    "marketplace.skill_rated": frozenset({"component", "lom", "rating", "skill_id", "tenant_id"}),
    "marketplace.skill_uninstalled": frozenset({"component", "lom", "skill_id", "tenant_id"}),
    "vibe.loss_signal": frozenset({"signal_type", "signal_severity", "metric_name", "current_value", "threshold", "deviation_pct", "recommendation", "tenant_id"}),
    "vibe.convergence_point": frozenset({"confidence", "sample_count", "slope_7d", "tenant_id"}),
    "vibe.loop_cycle": frozenset({"cycle_id", "cycle_time_minutes", "feedback_count", "confidence_delta", "tenant_id"}),
    # core/learning + task_tracking runtime allowlists (mirrored; see EVENT_SEVERITY).
    "hybrid_context_merge": frozenset({"attention_budget", "audit_ref", "base_hash", "component", "decisions_count", "deleted_bases", "deleted_layers", "error_count", "failed_count", "field", "hash", "layer_name", "lom", "lom_audit_write", "prev_hash", "reason", "session_id", "stage", "total_layers", "verification_complete", "version"}),
    "hybrid_context_request_enriched": frozenset({"audit_ref", "component", "confidence", "layer_names", "layers_injected", "lom", "quality_mode", "selected_adr_count", "selected_memory_count", "session_id", "tier1_present", "tier1_sources"}),
    "learning.attention": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.attention.consumed": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.attention.refunded": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.confidence": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.confidence.score": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.confidence_scored": frozenset({"audit_ref", "confidence_delta", "escalation_count", "outcome_count", "skill_id", "source_audit_ref", "success_count", "tenant_id", "trend"}),
    "learning.config_updated": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.decision": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.decision.record": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.enriched_outcome_event": frozenset({"a2_audit_ref", "a3_audit_ref", "audit_ref", "confidence_delta", "outcome_count", "skill_id", "tenant_id", "trend"}),
    "learning.erasure": frozenset({"audit_ref", "erased_count", "erasure_id", "partitions_rewritten"}),
    "learning.feedback": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.feedback.user_provided": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    # ADR-0534 feedback trust gate — ids, counts, closed-enum reasons only.
    "learning.feedback_accepted": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "trust_weight", "executions_in_window"}),
    "learning.feedback_not_stored": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "stage", "error_type", "voided_files"}),
    # voided_files: 0..2 of the 3 ledger files; reason: lock_busy | ledger_append_failed
    "learning.feedback_void_failed": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "stage", "error_type", "voided_files", "reason"}),
    "learning.feedback_throttled": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "reason", "signals_in_window", "max_allowed", "window_sec"}),
    "learning.feedback_rejected": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "reason", "executions_in_window"}),
    "learning.feedback_reality_mismatch": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "reason", "executions_in_window"}),
    "learning.adversarial_feedback_detected": frozenset({"audit_ref", "tenant_id", "skill_id", "feedback_event_id", "source_key", "reason", "trust_weight", "rejection_count", "accepted_count"}),
    # ADR-2304 learning brake — ids and closed enums only (reason = the anomaly event name).
    # attempt = the learning host's try number in one anomaly episode (an int); cause a closed enum.
    "learning.frozen": frozenset({"tenant_id", "skill_id", "reason", "version_id", "attempt", "lom", "component"}),
    "learning.unfrozen": frozenset({"tenant_id", "skill_id", "reason", "version_id", "lom", "component"}),
    "learning.freeze_refused_write": frozenset({"tenant_id", "skill_id", "reason", "version_id", "target", "lom", "component"}),
    "learning.freeze_not_applied": frozenset({"tenant_id", "skill_id", "reason", "version_id", "attempt", "lom", "component"}),
    "learning.unfreeze_not_applied": frozenset({"tenant_id", "skill_id", "reason", "version_id", "lom", "component"}),
    "learning.freeze_failed": frozenset({"tenant_id", "skill_id", "reason", "cause", "attempt", "lom", "component"}),
    "learning.geo_mismatch": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.hyperparameter_changed": frozenset({"audit_ref", "changes", "conservative_mode", "loop_id", "reason", "update_count"}),
    "learning.method.discovered": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.method.observation": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.metric": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.metric.aggregated": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.operator.rated_skill": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.operator.rated_tool": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.optimizer_config_updated": frozenset({"audit_ref", "confidence_after", "confidence_before", "config_delta", "skill_id", "source_audit_ref", "tenant_id"}),
    "learning.outcome": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.outcome.observed": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.outcome_aggregated": frozenset({"audit_ref", "avg_confidence", "feedback_count", "outcome_count", "skill_id", "tenant_id", "window_ts"}),
    "learning.parameter_update_recorded": frozenset({"audit_ref", "model_id", "parameter_names", "pattern_key", "tenant_id", "trend_id", "update_count", "update_id"}),
    "learning.phase2b.confidence_trend_recorded": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.convergence_detected": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.divergence_detected": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.false_convergence_detected": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.optimization_triggered": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.phase_transition_recorded": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase2b.threshold_adjusted": frozenset({"audit_ref", "confidence", "confidence_at_transition", "confidence_boost", "current_confidence", "decline_percent", "delta", "feedback_signal_strength", "from_phase", "n_samples", "n_samples_at_transition", "new_threshold", "new_value", "old_threshold", "old_value", "param_name", "phase_2b_eligible", "plateau_confidence", "plateau_days", "reason", "recommended_action", "resume_improvement_percent", "resumed_confidence", "rolling_avg_7day", "severity", "skill_id", "tenant_id", "to_phase", "trend_direction", "variance_7day"}),
    "learning.phase7_config_updated": frozenset({"audit_ref", "event_id", "event_id_ref", "latency_ms", "lom", "param", "signal", "skill_id", "skill_version", "tenant_id"}),
    "learning.phase7_feedback": frozenset({"audit_ref", "event_id", "event_id_ref", "latency_ms", "lom", "param", "signal", "skill_id", "skill_version", "tenant_id"}),
    "learning.phase7_skill_executed": frozenset({"audit_ref", "event_id", "event_id_ref", "latency_ms", "lom", "param", "signal", "skill_id", "skill_version", "tenant_id"}),
    "learning.plugin_confidence_updated": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.plugin_error_recovered": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.preference": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.preference.set": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.retention": frozenset({"audit_ref", "deleted_count", "partitions_rewritten", "retention_days",
                                     "contaminated_partitions"}),
    # file: the partition's date-named file; foreign_tenants: validated tenant ids (system ids)
    "learning.cross_tenant_contamination_detected": frozenset({
        "tenant_id", "file", "cross_tenant_count", "foreign_tenants"}),
    # foreign_tenants: only ids that passed validate_tenant_id (system ids)
    "learning.cross_tenant_records_repaired": frozenset({
        "audit_ref", "tenant_id", "file", "moved_count", "removed_count", "foreign_tenants"}),
    "learning.skill_executed": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.token.metrics": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "learning.tool.executed": frozenset({"audit_ref", "event_id", "event_type", "lom", "session_id", "skill_id", "skill_name", "skill_version", "tags", "tenant_id"}),
    "task_item.rollback_executed": frozenset({"actor_kind", "fields", "from_version", "item_id", "sid_fingerprint", "tenant_id", "to_version", "undone_events", "version"}),
    "user_context_cascade_deleted": frozenset({"attention_budget", "audit_ref", "base_hash", "component", "decisions_count", "deleted_bases", "deleted_layers", "error_count", "failed_count", "field", "hash", "layer_name", "lom", "lom_audit_write", "prev_hash", "reason", "session_id", "stage", "total_layers", "verification_complete", "version"}),
    "user_context_erasure_cascade_complete": frozenset({"audit_ref", "cache_invalidated", "complete", "component", "error_count", "reason", "requestor_id", "skipped", "tier1_count", "tier1_deleted", "tier2_count", "tier2_deleted"}),
    "l5_rollback_triggered": frozenset({"baseline_correctness", "correctness", "reason_code", "tenant_id", "total_count"}),
    "remediation.approval_decided": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.approval_escalated": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.approval_expired": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.approval_requested": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.executed": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.lifecycle": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "remediation.remediation_cancelled": frozenset({"audit_ref", "decided_by", "decision", "drift_id", "drift_type", "error_code", "event", "has_reason", "instance_id", "plan_id", "remediation_type", "request_id", "state", "status", "status_detail", "tenant_id"}),
    "skill_validation_not_performed": frozenset({"phase", "reason_code", "skill_count", "tenant_id"}),
    "checkpoint_written": frozenset({"checkpoint_file", "checkpoint_id", "event_id", "operation", "reason", "task_id", "tenant_id"}),
    "checkpoint_integrity_failed": frozenset({"checkpoint_file", "checkpoint_id", "event_id", "operation", "reason", "task_id", "tenant_id"}),
    "learning.plugin_executed": frozenset({
        "event_id", "event_type", "skill_id", "skill_version", "lom", "tenant_id",
        "audit_ref",
    }),
    "learning.optimizer_epoch": frozenset({
        "batch_id", "baseline_loss", "hypotheses_tested", "hypotheses_accepted",
        "improvement_pct", "tenant_id",
    }),
    # ─────────────────────────────────────────────────────────────────────────
    # Adversarial review round 2 (2026-09-27), static mirror of every emitter
    # that had an EVENT_SEVERITY entry but no allowlist (the ~230-entry gap),
    # plus every event a module registers only at runtime. Field sets were
    # derived from the emitters' own detail keys and are content-free: no
    # free-text ``error`` / ``error_message``, no paths, no raw user ids (a
    # positive allowlist also switches OFF the floor's PII value scan for
    # non-free-text keys, so an identifier key such as ``uid`` must never be
    # listed — those events stay on the scanned vocabulary floor instead).
    # An empty set is deliberate: the emitter writes no detail fields.
    "acl.persona_denied": frozenset({"reason"}),
    "acl.persona_secret_denied": frozenset({"persona"}),
    "aco.boot_heal": frozenset({"sessions_repaired", "sessions_scanned", "tenant_id", "total_delta_loss"}),
    "console.client_error": frozenset({"auto_reloaded", "build", "code", "os_family", "route", "tenant_id"}),
    "aco.engine_heal": frozenset({"engine_action", "engine_id", "engine_ok", "stt_ok", "stt_provider", "tenant_id", "tts_action", "tts_ok", "tts_provider"}),
    "aco.integrity_alert": frozenset({"checks_failed", "critical_count", "tenant_id"}),
    "aco.integrity_scan": frozenset({"checks_failed", "critical_count", "high_count", "tenant_id"}),
    "aco.nerve_signal": frozenset({"fiber_id", "message_digest8", "message_len", "severity", "signal_type", "tenant_id"}),
    "agent.charter_created": frozenset({"agent_id", "kind", "scope", "sid_fingerprint", "tenant_id"}),
    "agent.charter_renewed": frozenset({"agent_id", "prior_version", "sid_fingerprint", "tenant_id"}),
    "agent.charter_single_owner_exception": frozenset({"agent_id", "tenant_id"}),
    "agent.compliance_check_failed": frozenset({"agent_id", "check_id", "tenant_id"}),
    "agent.orphan_detected": frozenset({"agent_id", "missing_role", "tenant_id"}),
    "agent.pending_sunset": frozenset({"agent_id", "days_until_sunset", "tenant_id"}),
    "agent.review_overdue": frozenset({"agent_id", "days_overdue", "tenant_id"}),
    "agent.review_pending": frozenset({"agent_id", "days_until_review", "tenant_id"}),
    "agent.session_start_blocked": frozenset({"agent_id", "reason", "sid_fingerprint", "tenant_id"}),
    "agent.sign_off": frozenset({"agent_id", "scope_target", "sid_fingerprint", "signer_role", "tenant_id"}),
    "agent.sign_off_revoked": frozenset({"agent_id", "prior_scope", "sid_fingerprint", "signer_role", "tenant_id"}),
    "agent.sunset": frozenset({"agent_id", "final_scope", "kind", "tenant_id"}),
    "audit.chain_anchor_absent": frozenset({}),
    "audit.chain_anchor_verified": frozenset({"tail_hash_prefix"}),
    "audit.chain_anchor_written": frozenset({"event_count", "tail_hash_prefix"}),
    "audit.chain_continuity_break": frozenset({"anchored_count", "anchored_tail", "current_count", "current_tail", "reason"}),
    "audit.cit_issued": frozenset({"cit_fp", "dna_prefix", "epoch", "layer_id", "tail_hash_prefix", "ttl"}),
    "audit.disk_full_blocked": frozenset({"free_bytes", "threshold_bytes"}),
    "audit.disk_headroom_low": frozenset({"free_bytes", "threshold_bytes"}),
    "audit.epoch_anchor": frozenset({"epoch", "prev_epoch_tail_prefix", "tail_hash_prefix"}),
    "audit.instance_seed_rotated": frozenset({}),
    "audit.rotation_failed": frozenset({"reason", "rotated_segment"}),
    "audit.rotation_link": frozenset({"rotated_segment"}),
    "audit.tsa_request_failed": frozenset({"reason", "sealed_segment"}),
    "audit.worker_event_rejected": frozenset({"event_type", "reason"}),
    "audit.worker_event_written": frozenset({"event_type"}),
    "auth.elevation_grant": frozenset({"channel", "chat_key", "ttl_s"}),
    "auth.elevation_required": frozenset({"channel", "chat_key", "reason", "tool"}),
    "auth.elevation_revoke": frozenset({"channel", "chat_key"}),
    "bridge.budget_rejected": frozenset({"channel", "chat_key", "policy", "quota", "used", "user"}),
    "bridge.engine_policy_denied": frozenset({"channel", "chat_key", "reason", "zone"}),
    # model_selector Tier 2.7 / 2.8 — the closed field set each emitter sends
    # (channel/chat_key/user/persona are the reserved spine).
    "bridge.workload_model_selection": frozenset({
        "confidence", "engine", "selected_model", "tier", "workload_type"}),
    "bridge.ato_model_selection": frozenset({
        "confidence", "engine", "recommended_model", "selected_model", "task_type", "tier"}),
    "bridge.reset_prewarned": frozenset({"channel", "chat_key", "unpinned_count", "user"}),
    "bridges.path_migrated": frozenset({"stage"}),
    "chain.genesis": frozenset({"instance_id", "network_id", "network_pubkey_fp", "ts"}),
    "chain.integrity_failed": frozenset({"layer_id", "reason_code"}),
    "circuit_breaker.closed": frozenset({"transition"}),
    "circuit_breaker.half_open": frozenset({"probe_attempt"}),
    "circuit_breaker.opened": frozenset({"failures", "reset_timeout_s", "transition"}),
    "circuit_breaker.rejected": frozenset({"consecutive_failures", "reason", "state"}),
    "code.exec_attempt": frozenset({"blocked_reason", "caller_persona", "channel_id", "language", "outcome"}),
    "code.exec_blocked": frozenset({"blocked_reason", "caller_persona", "channel_id", "language", "outcome"}),
    "compliance_assertion.violated": frozenset({"action_type", "predicate_count", "reason"}),
    "confidence_updated": frozenset({"model", "n_samples", "new_confidence", "old_confidence", "quality_observed", "task_type"}),
    "console.execution_context": frozenset({"acs_run_id", "completed_at", "delegation_mode", "duration_ms", "engine_id", "exit_code", "model_name", "model_source", "session_id", "started_at", "tde_router_decision", "tenant_id", "tokens_input", "tokens_output", "tool_calls_count", "turn_id", "turn_number"}),
    "console.panel_created": frozenset({"created_by", "icon", "nav_group", "panel_id", "sid_fingerprint", "tenant_id"}),
    "console.panel_deleted": frozenset({"deleted_by", "panel_id", "sid_fingerprint", "tenant_id"}),
    "vault.secret_deleted": frozenset({"key_name", "tenant_id"}),
    "console.session_denied": frozenset({"reason", "tenant_id", "token_fingerprint", "user_agent_class"}),
    "http.host_rejected": frozenset({"channel", "host_fp", "origin_fp", "path_class", "reason", "scope_type", "suppressed_count", "surface", "tenant_id"}),
    "console.session_ended": frozenset({"reason", "sid_fingerprint", "tenant_id"}),
    "console.session_started": frozenset({"sid_fingerprint", "tenant_id", "token_fingerprint", "user_agent_class"}),
    "cost.optimize_capped": frozenset({"cap", "counterfactual_usd", "month", "ratio", "reason", "tenant_id", "tier"}),
    "cost.optimize_config_changed": frozenset({"cap_ratio_after", "cap_ratio_before", "clamped", "effective_ratio", "floor_usd_after", "floor_usd_before", "tenant_id", "tier"}),
    "cost.optimize_resumed": frozenset({"cap", "counterfactual_usd", "month", "ratio", "reason", "tenant_id", "tier"}),
    "cost_variance_updated": frozenset({"cost_variance_observed", "is_converged", "n_samples", "new_threshold", "old_threshold", "quality_observed", "subsystem", "task_type"}),
    "data.anonymisation_rejected_pii_leak": frozenset({"advisory", "data_handle", "match_count", "reason"}),
    "data.policy_violated": frozenset({"format_hint", "reason"}),
    "data.registered": frozenset({"data_handle", "format", "rowcount", "rowcount_exact", "size_b"}),
    "data.snapshot_generated": frozenset({"columns", "data_handle", "redacted", "resnapshot"}),
    "data.snapshot_oversized": frozenset({"cap_tokens", "columns", "data_handle", "estimated_tokens"}),
    "data.strict_anonymisation_applied": frozenset({"columns", "data_handle", "dropped_keys"}),
    "data.unregistered": frozenset({"data_handle", "found"}),
    "data_flow.approved": frozenset({"channel", "chat_key", "classification", "engine_id", "matched_rule", "persona", "reason"}),
    "orchestration.batch_completed": frozenset({"batch_id", "task_count", "success_count", "failed_count", "incomplete_count", "outcome", "tenant_id"}),
    "data_flow.blocked": frozenset({"channel", "chat_key", "classification", "engine_id", "matched_rule", "persona", "reason"}),
    # Ids and the offending field/value only — never prompt text (T-0226).
    "data_flow.relabel_rejected": frozenset({"engine_id", "field", "tenant_id", "value"}),
    # Ids and codes only; never the prompt, the model's output or a credential (T-0221).
    "data_flow.rerouted": frozenset({"channel", "chat_key", "classification", "engine_id", "model_id",
                                     "persona", "provider", "reason"}),
    "data_flow.reroute_refused": frozenset({"channel", "chat_key", "classification", "engine_id",
                                            "persona", "provider", "reason"}),
    "delegate.completed": frozenset({"duration_ms", "engine", "output_chars", "persona"}),
    "delegate.engine_policy_denied": frozenset({"engine", "persona", "reason", "tenant_id"}),
    "delegate.failed": frozenset({"duration_ms", "engine", "persona", "reason"}),
    "delegate.invoked": frozenset({"budget_s", "engine", "model", "persona", "prompt_chars"}),
    "delegate.mcp_wired": frozenset({"engine", "mcp_servers", "persona"}),
    "delegate.output_judged": frozenset({"engine", "latency_ms", "mode", "persona", "replaced", "verdict"}),
    "delegate.prompt_classified": frozenset({"blocked", "engine", "latency_ms", "mode", "persona", "verdict"}),
    "delegate.sandbox_unavailable": frozenset({"engine", "mode", "persona", "reason"}),
    "delegate.sandboxed": frozenset({"decision", "engine", "mode", "persona"}),
    "delegate.skill_injected": frozenset({"engine", "persona", "skill_chars", "skill_count"}),
    "delegate.zone_policy_denied": frozenset({"engine", "engine_zone", "persona", "reason", "tenant_id", "tenant_zone"}),
    "delegation.ended": frozenset({"channel", "chat_key", "delegation_id", "duration_ms", "persona", "status", "task_id", "ts", "turn_id"}),
    "delegation.started": frozenset({"channel", "chat_key", "delegation_id", "persona", "target_engine", "task_id", "ts", "turn_id"}),
    "egress.approved": frozenset({"channel", "chat_key", "engine_id", "host", "matched_rule", "persona", "reason"}),
    "egress.blocked": frozenset({"channel", "chat_key", "engine_id", "host", "matched_rule", "persona", "reason"}),
    "egress.policy_disabled": frozenset({"channel", "chat_key", "engine_id", "host", "matched_rule", "persona", "reason"}),
    "egress.ratchet_decision": frozenset({"channel", "chat_key", "engine_id", "host", "matched_rule", "persona", "reason"}),
    "engine.binary_hash_mismatch": frozenset({"actual_tier", "effective_tier", "engine_id", "evaluated_at", "expected_sha256", "min_tier", "observed_sha256", "reason", "valid_until"}),
    "engine.canary_drift_detected": frozenset({"baseline_score", "current_score", "delta_pct_points", "engine_id", "window_days"}),
    "engine.canary_probes_updated": frozenset({"count", "probe_set_sha256"}),
    "engine.refusal_probe_completed": frozenset({"engine_id", "failed", "passed", "score", "total_probes", "unparseable", "wall_clock_s"}),
    "engine.refusal_probe_failed": frozenset({"engine_id", "reason", "wall_clock_s"}),
    "engine.sentinel_blocked": frozenset({"engine_id", "output_chars", "persona", "reason", "verdict_raw_chars", "wall_clock_s"}),
    "engine.sentinel_passed": frozenset({"engine_id", "output_chars", "persona", "reason", "verdict_raw_chars", "wall_clock_s"}),
    "engine.sentinel_unparseable": frozenset({"engine_id", "output_chars", "persona", "reason", "verdict_raw_chars", "wall_clock_s"}),
    "engine.trust_manifest_expired": frozenset({"actual_tier", "effective_tier", "engine_id", "evaluated_at", "expected_sha256", "min_tier", "observed_sha256", "reason", "valid_until"}),
    "engine.trust_manifest_missing": frozenset({"actual_tier", "effective_tier", "engine_id", "evaluated_at", "expected_sha256", "min_tier", "observed_sha256", "reason", "valid_until"}),
    "engine.trust_tier_violated": frozenset({"actual_tier", "effective_tier", "engine_id", "evaluated_at", "expected_sha256", "min_tier", "observed_sha256", "reason", "valid_until"}),
    "forge.secrets_no_sandbox": frozenset({}),
    "forge.tool_executed": frozenset({"cache_hit", "decision", "duration_ms", "exit_code", "run_id", "sandbox", "status", "tool_name", "ts", "worker_id"}),
    "forge.tool_rejected": frozenset({"advisory_findings", "blocking_findings", "code", "phase", "review_attempts", "tests_passed", "tests_total"}),
    "hermes.ollama_unavailable": frozenset({"channel", "chat_key", "engine_id", "error_class"}),
    "hermes.stream_timeout": frozenset({"engine_id", "error_class"}),
    "hermes.turn_end": frozenset({"channel", "chat_key", "engine_id"}),
    "hermes.turn_error": frozenset({"engine_id", "error_class"}),
    "hermes.turn_start": frozenset({"channel", "chat_key", "engine_id", "persona"}),
    "human_oversight.override": frozenset({"channel_id", "override_source", "persona", "site"}),
    "infinite_session.snapshot_archived": frozenset({"audit_ref", "content_hash", "phase_id", "prev_snapshot_hash", "seq", "size_bytes", "snapshot_id", "snapshot_type", "task_id"}),
    "infinite_session.snapshot_created": frozenset({"audit_ref", "content_hash", "phase_id", "prev_snapshot_hash", "seq", "size_bytes", "snapshot_id", "snapshot_type", "task_id"}),
    "instance_identity.missing": frozenset({}),
    "instance_identity.rotated": frozenset({"new_id_prefix", "old_id_prefix"}),
    "l5_routing_phase_refused": frozenset({"effective_phase", "reason_code", "requested_phase", "tenant_id"}),
    "learned_threshold_updated": frozenset({"is_converged", "new_threshold", "old_threshold", "sample_count", "subsystem", "task_type", "timestamp"}),
    "license.expired": frozenset({"jti", "tier"}),
    "license.gate_bypassed": frozenset({"reason"}),
    "license.gate_error": frozenset({"channel", "chat_key", "reason"}),
    "license.instance_id_mismatch": frozenset({"jti", "tier", "token_type"}),
    "license.instance_id_mode_error": frozenset({}),
    "license.limit_exceeded": frozenset({"capability", "channel", "chat_key", "current", "feature", "limit", "limit_value", "requested_value", "tier", "user"}),
    "license.module_unavailable": frozenset({"reason"}),
    "license.revoked": frozenset({}),
    "license.crl_stale": frozenset({"age_seconds", "threshold_seconds"}),
    "license.crl_updated": frozenset({"num_pages"}),
    "license.token_source": frozenset({"source"}),
    "marketplace.discover": frozenset({"indexed_count", "sid_fingerprint", "tenant_id", "visible_tiers"}),
    "marketplace.skills.discover": frozenset({"category", "count", "installed_only", "layer", "sid_fingerprint", "tenant_id"}),
    "marketplace.skills.install": frozenset({"job_id", "sid_fingerprint", "skill_id", "tenant_id", "version"}),
    "marketplace.skills.rate": frozenset({"has_comment", "rating", "sid_fingerprint", "skill_id", "tenant_id"}),
    "marketplace.skills.search": frozenset({"query_len", "results", "sid_fingerprint", "tenant_id"}),
    "marketplace.skills.uninstall": frozenset({"sid_fingerprint", "skill_id", "tenant_id", "version"}),
    "marketplace.slo_check": frozenset({"breached", "circuit_breaker_open", "error_rate_pct", "p99_latency_ms", "sample_count", "sid_fingerprint", "status", "tenant_id", "timestamp"}),
    "mcp_plugin.activated": frozenset({"scope", "tenant_id", "tool_id"}),
    "mcp_plugin.deactivated": frozenset({"scope", "tenant_id", "tool_id"}),
    "mcp_plugin.installed": frozenset({"source", "tenant_id", "tool_id"}),
    "mcp_plugin.removed": frozenset({"tenant_id", "tool_id"}),
    "mcp_plugin.spawn_blocked": frozenset({"reason", "tenant_id", "tool_id"}),
    "memory.indexing_failed": frozenset({"channel", "chat_key", "msg_id", "reason"}),
    "memory.recall_purged": frozenset({"count", "layer", "status"}),
    "memory.recall_query": frozenset({"caller_persona", "channel", "chat_key", "query_chars", "result_count", "since", "until"}),
    "memory.turn_indexed": frozenset({"asst_chars", "channel", "chat_key", "msg_id", "persona", "redacted_class_count", "redacted_classes", "user_chars"}),
    "session_ledger.boundary": frozenset({"boundary", "channel", "chat_key", "pre_tokens", "reason", "turns_recorded"}),
    "session_ledger.context_resupplied": frozenset({"before_manual_reset", "channel", "chat_key", "chars", "indexed", "omitted", "turns_resupplied", "turns_total", "verbatim"}),
    "session_ledger.append_failed": frozenset({"channel", "chat_key", "reason", "record_kind"}),
    "memory.turns_forgotten": frozenset({"before_ts", "channel", "chat_key", "rows_deleted"}),
    "memory.user_model_distill_failed": frozenset({"channel", "chat_key", "error_type", "raw_chars", "reason"}),
    "memory.user_model_distilled": frozenset({"changed_fields", "channel", "chat_key", "distill_count", "judge_wall_clock_s", "previous_distill_count"}),
    "memory.user_model_forgotten": frozenset({"channel", "chat_key"}),
    "mesh_flow.budget_exceeded": frozenset({"reason", "step_id"}),
    "mesh_flow.checkpoint_paused": frozenset({"step_id"}),
    "mesh_flow.run_completed": frozenset({"run_id", "status", "steps_done", "tokens_used", "wall_time_elapsed_s"}),
    "mesh_flow.run_paused": frozenset({"run_id", "status", "steps_done"}),
    "mesh_flow.run_started": frozenset({"budget_allocated", "flow_id", "flow_version", "step_count"}),
    "mesh_flow.step_dispatched": frozenset({"budget_before", "node_type", "step_id", "target_node"}),
    "opencode.stream_timeout": frozenset({"engine_id", "error_class"}),
    "opencode.turn_end": frozenset({"channel", "chat_key", "engine_id"}),
    "opencode.turn_error": frozenset({"engine_id", "error_class"}),
    "opencode.turn_start": frozenset({"channel", "chat_key", "engine_id", "persona"}),
    "os_model.escalated": frozenset({"channel", "from", "persona", "reason", "to"}),
    "os_model.selected": frozenset({"channel", "chosen", "estimate_chars", "persona", "reason"}),
    "os_turn.completed": frozenset({"cache_creation_input_tokens", "cache_read_input_tokens", "duration_ms", "exit_code", "input_tokens", "model", "output_tokens", "timed_out", "tools_called", "turn_id"}),
    "os_turn.started": frozenset({"model", "turn_id"}),
    "os_turn.tool_called": frozenset({"chat_key", "engine", "persona", "seq", "tool_name", "ts", "turn_id"}),
    "package.install_denied": frozenset({"kind", "violation_count"}),
    "package.installed": frozenset({"id", "kind", "name", "provider_id", "publisher", "scope", "source", "tenant_id", "version"}),
    "package.removed": frozenset({"id", "scope", "tenant_id"}),
    "policy.import_denied": frozenset({}),
    "policy.namespace_denied": frozenset({"phase", "reason"}),
    "policy.reload_failed": frozenset({"kept_old_policy"}),
    "policy.reloaded": frozenset({"audit_hash_chain", "audit_hash_chain_after", "mtime"}),
    "rate_limit.exceeded": frozenset({"capacity_per_minute"}),
    "secret.vault_missing": frozenset({"missing", "persona"}),
    "session.reset": frozenset({"chan_id", "purge_slot", "reason", "reset_mode"}),
    "session.timeout": frozenset({"chan_id", "reason"}),
    "skill.auto.disabled": frozenset({"failures", "skill_id", "tenant_id", "timestamp"}),
    "skill.disable.refused": frozenset({"failures", "operation", "skill_id", "tenant_id", "tier", "timestamp"}),
    "skill.injection.gated": frozenset({"allowed", "budget_exceeded", "budget_ms", "candidates", "elapsed_ms", "errors", "pin_unavailable", "pinned", "tenant_id", "timestamp", "ungated", "withheld"}),
    "skill.migrated": frozenset({"action", "content_hash", "skill_id", "skill_version", "source", "tenant_id", "timestamp"}),
    "skill.executed": frozenset({"decision", "error_class", "exc_type", "execution_time_ms", "latency_ms", "lom", "lom_hash", "phase_completed", "run_id", "skill_id", "skill_version", "status", "tenant_id", "timeout_ms", "timestamp"}),
    "skill.manually.disabled": frozenset({"skill_id", "tenant_id", "timestamp"}),
    "skill.manually.enabled": frozenset({"skill_id", "tenant_id", "timestamp"}),
    "skill.namespace_denied": frozenset({"allowed_prefix", "caller_persona", "operation", "reason", "requested_scope", "skill_name"}),
    "skill_forge.content_drift": frozenset({"scope", "skill_name"}),
    "skill_forge.content_rehash": frozenset({"scope", "skill_name"}),
    "skill_forge.injection_suspended": frozenset({"lint_errors", "scope", "skill_name"}),
    "social.post_deleted": frozenset({"actor_id_prefix", "post_id_prefix"}),
    "supply_chain.dep_hash_mismatch": frozenset({"package_name", "plugin_name"}),
    "supply_chain.dep_hashes_updated": frozenset({"dep_count", "plugin_name", "requirements_sha256"}),
    "supply_chain.sbom_missing": frozenset({"bundle_sha256"}),
    "supply_chain.sbom_verified": frozenset({"bundle_sha256", "cdx_version", "dep_count"}),
    "supply_chain.signature_chain_break": frozenset({"bundle_sha256", "reason"}),
    "supply_chain.signature_rekor_verified": frozenset({"bundle_sha256", "rekor_log_index"}),
    "task.spawn_denied": frozenset({"reason", "task_id", "tenant_id"}),
    "task.spawn_started": frozenset({"chat_key_prefix", "engine", "task_id", "tenant_id"}),
    "task.spawn_terminal": frozenset({"duration_ms", "exit_code", "state", "task_id", "tenant_id"}),
    "tool.namespace_denied": frozenset({"allowed_prefix", "caller_persona", "reason"}),
    "tool.network_share": frozenset({"deny_loopback", "persona", "sandbox"}),
    "user_style.bullet_promoted": frozenset({"bullet_id", "cluster_id", "skill_name"}),
    "user_style.bullet_rolled_back": frozenset({"bullet_id", "cluster_id", "skill_name"}),
    "user_style.candidate_proposed": frozenset({"bullet_id", "cluster_id", "negative_ratio", "skill_name", "total"}),
    "user_style.candidate_rejected": frozenset({"bullet_id", "cluster_id", "reason", "skill_name"}),
    "voice.transcribe_failed": frozenset({"channel", "chat_key", "msg_id", "reason", "user", "wall_clock_s"}),
    "voice.transcribed": frozenset({"action", "audio_s", "channel", "chars", "chat_key", "lang", "msg_id", "provider", "sid_fingerprint", "target_id", "target_kind", "tenant_id", "user", "wall_clock_s"}),
    "worker_memory.path_escape": frozenset({}),
    "workflow_config_updated": frozenset({"complexity", "confidence", "config_keys", "decision_id", "lom", "model", "tenant_id"}),
    "workflow_routing_decision": frozenset({"complexity", "confidence", "config_keys", "decision_id", "lom", "model", "tenant_id"}),
    "os_turn.engine_substituted": frozenset({"configured", "effective", "reason"}),
    "skill.create": frozenset({"caller_persona", "capped", "force", "from_scope", "mean_score", "n_grades", "organic", "persona", "reason", "run_id", "scope", "score", "sha", "to_scope", "type"}),
    "skill.create_forced_scope": frozenset({"caller_persona", "force", "scope", "sha"}),
    "skill.bootstrap_grade_failed": frozenset({"scope", "error"}),
    "skill.delete": frozenset({"caller_persona", "capped", "force", "from_scope", "mean_score", "n_grades", "organic", "persona", "reason", "run_id", "scope", "score", "sha", "to_scope", "type"}),
    "skill.grade": frozenset({"caller_persona", "capped", "force", "from_scope", "mean_score", "n_grades", "organic", "persona", "reason", "run_id", "scope", "score", "sha", "to_scope", "type"}),
    "skill.grade_not_persisted": frozenset({"caller_persona", "persona", "run_id", "scope", "sha", "type", "error_type"}),
    "skill.promote": frozenset({"caller_persona", "capped", "force", "from_scope", "mean_score", "n_grades", "organic", "persona", "reason", "run_id", "scope", "score", "sha", "to_scope", "type"}),
    "skill.scope_denied": frozenset({"caller_persona", "operation", "reason", "requested_scope"}),
    "tde.bench_snapshot": frozenset({"batch_count", "step_count"}),
    "tde.delegation_decision": frozenset({"delegate", "reason_code", "step_action", "step_num", "tde_run_id"}),
    "tde.engine_selected": frozenset({"complexity", "confidence", "engine", "override", "task_type", "tde_run_id", "trivial"}),
    "tde.l34_blocked": frozenset({"reason_code", "scope", "step_num", "tde_run_id", "variable_class"}),
    "tde.l34_prescan": frozenset({"l34_forced", "reason_code", "scope", "step_num", "tde_run_id", "variable_class"}),
    "tde.loss_recorded": frozenset({"engine", "loss_pct", "measured", "step_num", "task_type", "tde_run_id"}),
    "tde.plan_executed": frozenset({"batch_count", "delegated_count", "local_count", "step_count", "tde_run_id"}),
    "tde.step_delegated": frozenset({"duration_ms", "ipc", "step_action", "step_num", "success", "tde_run_id"}),
    "tde.step_executed_local": frozenset({"duration_ms", "step_action", "step_num", "success", "tde_run_id"}),
    # Registered lazily inside a function (not at import) by their modules —
    # core/deployment/phase3_rollout_orchestrator, core/plugins/plugin_panel_registry,
    # core/skills/skill_audit.emit_skill_audit callers, routes/consent.py,
    # core/telemetry/deprecated_api_calls, model_selector, task_tracking/audit,
    # workflow_background_runner — mirrored so the floor does not depend on it.
    "deployment.rollout.day_advanced": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.rollback_executed": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.phase_1_gate_passed": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.operator_approval": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.phase_2a_gate_passed": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.phase_2b_approval_requested": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "deployment.rollout.skill_activated_to_primary": frozenset({"approval_for", "approval_required", "component", "confidence", "day", "event", "lom", "mirror_hash", "operator_ref", "phase", "phase_transitioned_to", "prior_phase", "reason", "sequence_number", "skill_id", "tenant_id", "traffic_escalated_to", "week"}),
    "plugin.panel.panel_registered": frozenset({"audit_ref", "label", "panel_id", "plugin_id", "tenant_id"}),
    "plugin.panel.panel_enabled": frozenset({"audit_ref", "label", "panel_id", "plugin_id", "tenant_id"}),
    "plugin.panel.panel_disabled": frozenset({"audit_ref", "label", "panel_id", "plugin_id", "tenant_id"}),
    "plugin.panel.panel_unregistered": frozenset({"audit_ref", "label", "panel_id", "plugin_id", "tenant_id"}),
    "plugin.panel.panel_unregistered_on_plugin_uninstall": frozenset({"audit_ref", "label", "panel_id", "plugin_id", "tenant_id"}),
    "skill.path_refused": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.install_refused": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.installed": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.model_selector.invoked": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.model_selector.fallback_used": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.model_selector.route_failed": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.model_selector.all_providers_failed": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "skill.model_selector.classified": frozenset({"audit_ref", "code_blocks", "complexity", "confidence", "decision", "dependency_count", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "recommended_model", "recommended_provider", "run_id", "shadow", "skill_id", "skill_version", "status", "tenant_id", "tier", "token_estimate", "tool"}),
    "console.consent_granted": frozenset({"consent_scope", "expires_at", "sid_fingerprint", "surface", "tenant_id", "ttl_s"}),
    "console.consent_revoked": frozenset({"consent_scope", "expires_at", "sid_fingerprint", "surface", "tenant_id", "ttl_s"}),
    "deprecated_api_call": frozenset({"api_name", "audit_ref", "caller_file", "caller_func", "caller_line", "failed", "module", "task_id"}),
    "chat.model_pin_changed": frozenset({"tenant_id", "channel", "model", "scope"}),
    "os_model.classified": frozenset({"complexity","confidence", "engine", "outcome", "payload_chars", "selected_model", "tier"}),
    "task_item.approval_decided": frozenset({"actor_kind", "decision", "item_id", "tenant_id", "validator_count", "validator_ids", "validators_failed"}),
    "workflow.background_start": frozenset({"bridge_type", "reason_code", "run_id", "status", "tenant_id"}),
    # core/deployment/canary_validation.TenantChainAuditBackend (lazy register_events)
    "deployment.canary.canary_validation_run": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.canary_gate_evaluated": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.canary_decision_made": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.canary_escalation_allowed": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.canary_escalation_blocked": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.canary_rollback_triggered": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    "deployment.canary.skill_feedback": frozenset({"actual_outcome", "actual_value", "all_gates_pass", "component", "confidence_after", "confidence_before", "decision", "decision_recommendation", "gate_count", "gate_name", "gates_passed", "lom", "metric_type", "overall_status", "passed", "skill_id", "status", "tenant_id", "threshold_pass", "threshold_warn", "traffic_percent", "validation_result_hash"}),
    # core/control_plane/snapshot_manager.py (via AuditChainWriter; the actor
    # rides the reserved ``user`` key)
    "snapshot_created": frozenset({"calculated", "checksum", "event_id", "expected", "reason", "size_bytes", "snapshot_id", "tenant_id"}),
    "snapshot_deleted": frozenset({"calculated", "checksum", "event_id", "expected", "reason", "size_bytes", "snapshot_id", "tenant_id"}),
    "snapshot_restore_failed": frozenset({"calculated", "checksum", "event_id", "expected", "reason", "size_bytes", "snapshot_id", "tenant_id"}),
    # corvin_operator/bridges/shared/dialectic.py (registered at import)
    "decision.dialectical": frozenset({"audit_ref", "channel_id", "choice", "corrected", "decision_id", "heat", "mode", "persona", "reason", "site", "synthesis_len", "synthesis_sha256", "tenant_id", "why_len", "why_sha256"}),
    "dialectic.rate_limited": frozenset({"active_mode", "audit_ref", "cap", "channel_id", "persona", "site", "tenant_id", "window_s"}),
    # Adversarial review round 4 (2026-09-27) — see the EVENT_SEVERITY block of
    # the same date. Fields are exactly what the emitters pass: the compute
    # gate's ``ComputeAccess.as_audit_dict()`` (booleans, closed mode/tier
    # enums, a fixed reason string, a count); free-text ``error``/``reason``
    # stay PII-scanned on every event type (_AUDIT_FREETEXT_KEYS).
    **{
        _et: frozenset({"allowed", "mode", "tier", "reason", "fabric_allowed", "trial_remaining"})
        for _et in ("compute.license.checked", "compute.license.denied",
                    "compute.license.fabric_checked", "compute.license.fabric_denied")
    },
    "compute.license.gate_error": frozenset({"error", "surface"}),
    "compute.permit.server_error": frozenset({"error"}),
    "compute.permit.fail_closed": frozenset({"reason"}),
    # adapter is a closed adapter id; name is the manifest's connection name
    # (already allowlisted on datasource.registered).
    "datasource.connected": frozenset({"adapter", "name"}),
    "datasource.license_denied": frozenset({"adapter"}),
    "datasource.query_executed": frozenset({
        "name", "adapter", "row_count", "truncated", "elapsed_ms",
        "classification", "sql_sha256", "persona"
    }),
    "datasource.query_refused": frozenset({"name", "reason", "sql_sha256", "persona"}),
    "datasource.query_failed": frozenset({
        "name", "adapter", "reason", "sql_sha256", "persona"
    }),
    "rag.tool_query": frozenset({
        "result_count", "providers_queried", "blocked", "persona"
    }),
    # reason is the enforcement failure's exception CLASS name (mcp_server
    # forge_tool / forge_promote), never its message; capability is a key of
    # the closed CAPABILITIES matrix.
    "license.enforcement_unavailable": frozenset({"capability", "reason"}),
    # stage is a closed CEL stage id; lom a code location.
    "forge.stage_skipped_unlicensed": frozenset({"stage", "tenant_id", "lom"}),
    # core/skills/os_skills/audit_integration.py — metadata only: input/output
    # are SHA-256 digests, error_type an exception class name, feedback_type /
    # param_name / reason_code closed identifier codes, and signal / old_value /
    # new_value appear verbatim only as a number or bool (else as *_sha256).
    "skill_executed": frozenset({
        "skill_id", "tenant_id", "input_hash", "output_hash", "latency_ms",
        "lom", "error_type", "status",
    }),
    "skill_feedback": frozenset({
        "skill_id", "tenant_id", "feedback_type", "signal", "signal_sha256", "lom",
    }),
    # ADR-2284 decision 1 (DoD weight loop, routes/dod_verifier_dashboard.py): task_type is
    # a closed enum (DoD_WeightOptimizer.TASK_TYPES); old_weights / new_weights / confidence
    # are {weight_name: number} maps over the five fixed weight names — numbers only.
    "skill_config_updated": frozenset({
        "skill_id", "tenant_id", "param_name", "old_value", "old_value_sha256",
        "new_value", "new_value_sha256", "reason_code", "lom",
        "task_type", "old_weights", "new_weights", "confidence",
    }),
    # ADR-2283 — OperatorApprovalGate decisions (dotted by CoreAuditBackend). Metadata
    # only: ids, a metric NAME, a confidence number, closed reason codes, the TTL
    # timestamp, the record's own audit_ref, and the operator as ``operator_ref``
    # (sha256 prefix) — never the raw operator id, never a reason text.
    "skill.approval.requested": frozenset({
        "tenant_id", "approval_id", "skill_id", "metric_name", "confidence",
        "auto_approved", "reason_code", "ttl_expires", "audit_ref",
    }),
    "skill.approval.granted": frozenset({
        "tenant_id", "approval_id", "skill_id", "metric_name", "operator_ref", "audit_ref",
    }),
    "skill.approval.denied": frozenset({
        "tenant_id", "approval_id", "skill_id", "metric_name", "operator_ref",
        "reason_code", "has_reason", "audit_ref",
    }),
    "skill.approval.revoked": frozenset({
        "tenant_id", "approval_id", "skill_id", "metric_name", "operator_ref",
        "reason_code", "has_reason", "audit_ref",
    }),
    # ADR-2283 — flow-guard route feedback (core/skills/os_skills/flow_guard/
    # learning_integration.py), written audit-first. data_class / destination_engine are
    # identifiers the route validates against ^[A-Za-z0-9_.:/*-]{1,128}$; result /
    # feedback_type / rule_effect closed codes; confidence_before the DENY rule's real
    # confidence (absent when there is none). Never the operator's reasoning.
    "skill.feedback": frozenset({
        "tenant_id", "skill_id", "feedback_type", "data_class", "destination_engine",
        "result", "rule_effect", "confidence_before", "event_id", "lom", "audit_ref",
    }),
    # core/learning/anomaly_monitor.py (ADR-2284 §2) — a skill id, counts and loss ratios.
    "skill.convergence_stall": frozenset({
        "skill_id", "sample_count", "window_count", "loss_min", "loss_max", "loss_spread",
        "tenant_id", "lom", "component",
    }),
    # core/learning/anomaly_monitor.py (ADR-2284 §2) — p95 latencies (ms), counts, a ratio.
    "skill.latency_regression": frozenset({
        "skill_id", "p95_before_ms", "p95_after_ms", "samples_before", "samples_after", "ratio",
        "tenant_id", "lom", "component",
    }),
    # corvin_operator/license/capability_api.py::_audit_capability_decision —
    # reason is a closed code from _evaluate() (unknown_capability /
    # enforcement_unavailable / not_available_in_tier / quota_exceeded) or None.
    "license.capability_decision": frozenset({
        "capability", "tier", "decision", "reason", "requested", "allowed",
        "entry_point", "lom", "tenant_id",
    }),
    # reason is the TEB path-gate verdict: a protected leaf name or directory
    # segment from a fixed list, plus the tool name and argument KEY — never
    # the argument value (the denied path itself).
    "teb.path_gate.denied": frozenset({"reason", "engine_id"}),
    # The runner's TamperError text: tool name + two 16-hex sha prefixes.
    "tool.tamper_detected": frozenset({"error"}),
    # Fixed self-test vector LABELS (never the probed payloads) + a count.
    "path_gate.self_test_failed": frozenset({"failure_count", "first_failures"}),
    # ── Review 2026-11-05 (SEC-9 / SEC-7 / SEC-8) — closed sets read at each emitter.
    # adapter.py::_engine_trust_gate — reason is a closed code
    # (engine_name_missing / load_min_tier_error / evaluate_trust_error /
    # drift_check_error); error is exception text (free-text key, PII-scanned).
    "engine_trust.gate_fail_open": frozenset({"tenant_id", "reason", "engine", "error"}),
    # engine_trust.py::_audit_config_invalid — reason is a closed code
    # (yaml_unparseable / config_unreadable / *_not_mapping / unknown_key /
    # invalid_min_tier); enforced_tier is the fail-closed tier.
    "engine_trust.config_invalid": frozenset({"tenant_id", "reason", "enforced_tier"}),
    # adapter.py consent gate: reason consent_module_unavailable; uid / chat
    # are the pseudonymised spine fields.
    "consent.gate_unavailable_drop": frozenset({"tenant_id", "reason"}),
    "consent.group_chat_non_consenting_participants": frozenset({
        "tenant_id", "participant_count", "reason"}),
    # adapter.py boot self-test of the gate pipeline order.
    "gate_pipeline.self_test_failed": frozenset({"tenant_id", "reason"}),
    # adapter.py whitelist/read-only collision: reason whitelist_read_only_collision.
    "security.config_conflict": frozenset({"tenant_id", "reason"}),
    # adapter.py L44 escalated -> allowed after a low-confidence verdict; chat_key
    # is fingerprinted at the emitter (also registered at runtime by the adapter).
    "house_rules.allowed_after_lowconf": frozenset({
        "tenant_id", "rule_id", "reason_code", "confidence", "channel", "chat_key",
        "overrides"}),
    # core/plugins/corvin_plugins/security.py — the free-text ``details`` the
    # emitter also passes is deliberately NOT admitted (paths / hostnames).
    "plugin.security_violation": frozenset({
        "tenant_id", "plugin_id", "violation_type", "aspect", "lom", "violation_count"}),
    # core/plugins/corvin_plugins/trust.py — ``operator`` (a person identifier)
    # is deliberately NOT admitted; the emitter sends ``operator_ref``, a fixed
    # ``op:<12 hex>`` SHA-256 fingerprint (trust.operator_ref). The plugin digest
    # identifies what was trusted.
    "plugin.consent_granted": frozenset({"tenant_id", "plugin_id", "digest", "operator_ref"}),
    # core/plugins/corvin_plugins/state.py - counts and a changed-flag only; never key names or a digest of them
    # (a card's field names are the user's text; an unsalted digest of short names is reversible, review R2-9).
    "plugin.config_changed": frozenset({"tenant_id", "plugin_id", "keys_count_before", "keys_count_after",
                                        "keys_changed"}),
    # forge/tenant_migrate.py — fixed directory names, a count, the method.
    "tenant.path_migrated": frozenset({"tenant_id", "method", "subdirs", "subdir_count"}),
    # core/audit/durability.py — counts and the truncation offset; ``errors``
    # (free-text list) is deliberately NOT admitted.
    "compliance.crash_recovery": frozenset({
        "tenant_id", "records_recovered", "records_discarded", "truncation_point",
        "error_count", "result"}),
    # incident_tracker.py (EU AI Act Art. 73) — never the description.
    "incident.opened": frozenset({
        "tenant_id", "incident_id", "category", "severity", "trigger_event",
        "trigger_chain_hash"}),
    "incident.status_changed": frozenset({"tenant_id", "incident_id", "old_status", "new_status"}),
    "incident.closed": frozenset({"tenant_id", "incident_id", "duration_hours"}),
}

#: Adversarial review round 2 (2026-09-27): fields that a module registers at
#: runtime (``register_event_allowlist``) on top of an existing literal entry
#: above, mirrored here so the static registry agrees with the runtime one
#: regardless of import order. Merged by UNION — never narrows an entry.
_EVENT_ALLOWLIST_EXTENSIONS: dict[str, frozenset[str]] = {
    # core/skills/skill_audit.emit_skill_audit registers its fixed structural
    # field set for every event type it writes.
    # input_hash / output_hash: SHA-256 digests written by os_skills/audit_integration.py
    # (the same two names the legacy "skill_executed" entry already carries).
    "skill.executed": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "input_hash", "latency_ms", "lom", "lom_hash", "operation", "output_hash", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "cost_variance_updated": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "learned_threshold_updated": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "confidence_updated": frozenset({"audit_ref", "decision", "duration_ms", "enabled", "error_type", "flag_id", "latency_ms", "lom", "lom_hash", "operation", "reason_code", "run_id", "skill_id", "skill_version", "status", "tenant_id", "tier", "tool"}),
    "console.action_denied": frozenset({"run_id", "target_kind"}),
    "console.action_failed": frozenset({"target_kind"}),
    "console.action_performed": frozenset({"run_id", "step_id", "target_kind", "trigger", "mode", "bound"}),
    # ADR-2369 - autonomous IDE control: closed codes and ids only (corvin_console.audit.ide_autonomy*).
    "ide.autonomy.armed": frozenset({"tenant_id", "sid_fingerprint", "target_id", "level", "minutes", "window"}),
    "ide.autonomy.disarmed": frozenset({"tenant_id", "sid_fingerprint", "target_id", "level", "reason", "window"}),
    "ide.autonomy.refused": frozenset({"tenant_id", "sid_fingerprint", "target_id", "action", "bound"}),
    "learning.plugin_executed": frozenset({"session_id", "skill_name", "tags"}),
    "learning.production_complete": frozenset({"audit_ref", "session_id", "skill_name", "tags"}),
    "learning.quality_feedback": frozenset({"audit_ref", "session_id", "skill_name", "tags"}),
    "learning.scene_rendered": frozenset({"audit_ref", "session_id", "skill_name", "tags"}),
    "learning.upload_progress": frozenset({"audit_ref", "session_id", "skill_name", "tags"}),
    "skill_discovery_error": frozenset({"skill_dir_name"}),
    "skill_install_initiated": frozenset({"checksum_sha256", "source_scheme"}),
    "skill_installed": frozenset({"checksum_sha256"}),
}
for _et, _fields in _EVENT_ALLOWLIST_EXTENSIONS.items():
    _EVENT_ALLOWLIST[_et] = _EVENT_ALLOWLIST.get(_et, frozenset()) | _fields
del _et, _fields

#: Review 2026-11-19 (GOV-1): event names that were emitted with NO severity
#: entry (written at the default INFO with their details cut to the vocabulary
#: floor). One table per name: severity + the exact field set its emitter
#: passes - read from the emitter, never invented. Merged by UNION into
#: ``_EVENT_ALLOWLIST`` and by ``setdefault`` into ``EVENT_SEVERITY`` so an
#: older literal entry above is never narrowed or re-graded.
_LICENSE_COMMON: frozenset[str] = frozenset({"tenant_id", "cred_ref", "member_id", "license_tier"})
_REVIEW_20261119_EVENTS: dict[str, tuple[str, frozenset[str]]] = {
    # core/licensing/audit.py (EVENTS) - the A2A licensing gate. ``cred_ref`` is
    # the credential's ID (an identifier, never key material); the revocation
    # reason travels as a length only.
    "a2a.license_task_verified": ("INFO", _LICENSE_COMMON | {"task_id", "operation", "latency_ms"}),
    "a2a.license_task_denied": (
        "WARNING", _LICENSE_COMMON | {"task_id", "operation", "latency_ms", "reason_code"}),
    "a2a.license_credential_issued": (
        "INFO", _LICENSE_COMMON | {"issue_id", "status", "key_origin", "validity_days"}),
    "a2a.license_credential_renewed": ("INFO", _LICENSE_COMMON | {"previous_cred_ref"}),
    "a2a.license_credential_downgraded": ("WARNING", _LICENSE_COMMON | {"old_tier", "new_tier"}),
    "a2a.license_credential_revoked": ("WARNING", _LICENSE_COMMON | {"reason_len", "source"}),
    "a2a.license_delegation_recorded": (
        "INFO", _LICENSE_COMMON | {"task_id", "operation", "status"}),
    # core/compute/corvin_compute/audit.py (_ALLOWED_FIELDS) - pipeline and HAC
    # coordinators. Identifiers, counts, losses and numeric budget dicts only.
    "compute.run_started": ("INFO", frozenset({
        # ADR-0127: datasource connection NAMES bound to the run (operator
        # handles, never credentials).
        "run_id", "tenant_id", "tool_name", "strategy", "budget", "datasources"})),
    "compute.pipeline_started": ("INFO", frozenset({
        "pipeline_id", "tenant_id", "stage_count", "steering_gate", "budget"})),
    "compute.stage_completed": ("INFO", frozenset({
        "pipeline_id", "tenant_id", "stage_id", "best_loss", "total_iterations", "tool_name"})),
    "compute.pipeline_gate_opened": ("INFO", frozenset({
        "pipeline_id", "tenant_id", "gate_index", "next_stage_id", "budget_remaining"})),
    "compute.pipeline_terminal": ("INFO", frozenset({
        "pipeline_id", "tenant_id", "state", "stages_completed", "failed_stage_id",
        "error_class", "gate_index", "total_wall_s", "reason"})),
    "compute.pipeline_tool_forged": ("INFO", frozenset({
        "pipeline_id", "tenant_id", "gate_index", "tool_name", "forge_run_id"})),
    "compute.hac_started": ("INFO", frozenset({
        "hac_id", "tenant_id", "manager_count", "backprop_gate", "budget"})),
    "compute.hac_round_started": ("INFO", frozenset({
        "hac_id", "tenant_id", "round", "managers_to_run"})),
    "compute.hac_root_loss_computed": ("INFO", frozenset({
        "hac_id", "tenant_id", "round", "root_loss", "sub_losses"})),
    "compute.backprop_gate_opened": ("INFO", frozenset({
        "hac_id", "tenant_id", "round", "attributions", "budget_remaining"})),
    "compute.hac_budget_reallocated": ("INFO", frozenset({
        "hac_id", "tenant_id", "from_manager", "to_manager", "fraction", "trigger"})),
    "compute.hac_terminal": ("INFO", frozenset({
        "hac_id", "tenant_id", "state", "rounds_completed", "final_root_loss",
        "convergence_reason"})),
    # corvin_operator/bridges/shared/flow_runner.py - written to the flow
    # manifest after a step; ``budget_after`` is the numeric budget snapshot,
    # the step output travels as a sha256 prefix only.
    "mesh_flow.step_completed": ("INFO", frozenset({
        "tenant_id", "run_id", "step_id", "tokens_used", "output_sha256_prefix", "budget_after"})),
    "mesh_flow.budget_checkpoint": ("INFO", frozenset({
        "tenant_id", "run_id", "compute_used", "compute_remaining", "tokens_used",
        "tokens_remaining", "steps_done", "wall_time_elapsed_s"})),
    # adapter.py boot integrity check - the code handed to the notification
    # backend when ``audit_health_check`` finds problems (count only).
    "audit.chain_integrity_failure": ("CRITICAL", frozenset({"tenant_id", "problem_count"})),
    # tripwire._record_finding - a reporting-only boot finding (L10 hook missing).
    # ``detail`` is generated by the tripwire (counts, fixed remedy text).
    "compliance.tripwire_finding": ("WARNING", frozenset({"tenant_id", "tripwire", "detail"})),
    # core/vibe_engineering/task_orchestrator.py - a persisted task DAG resumed.
    "task.resumed": ("INFO", frozenset({"tenant_id", "task_id", "rearmed"})),
    # Bus names (core/brain/workflow_bridge.py, core/session_manager/lifecycle.py).
    # Today these are SUBSCRIPTIONS only - no chain writer emits them; they are
    # registered with the identifier fields their handlers read so a future
    # chain mirror lands on a contract instead of on the default floor. Never
    # the node ``output`` or free-text ``error`` the bus payload also carries.
    "workflow.node_started": ("INFO", frozenset({"tenant_id", "run_id", "node_id", "node_type"})),
    "workflow.node_completed": ("INFO", frozenset({"tenant_id", "run_id", "node_id"})),
    "workflow.node_failed": ("WARNING", frozenset({"tenant_id", "run_id", "node_id", "retry_count"})),
    "workflow.workflow_started": ("INFO", frozenset({"tenant_id", "run_id"})),
    "workflow.workflow_completed": ("INFO", frozenset({"tenant_id", "run_id"})),
    "health.stall_detected": ("WARNING", frozenset({"tenant_id", "session_id"})),
    # Round 2 (R2-SEC-1): both were hidden from the completeness scan by its
    # filters and written at the default severity with floored details.
    # corvin_operator/license/tamper_response.py - fail-closed degradation after a
    # licence integrity failure; ``reason`` is a controlled reason code (<= 64 chars).
    "license.tamper_response": ("CRITICAL", frozenset({"tenant_id", "reason"})),
    # corvin_operator/bridges/shared/operator_declaration.py (audit_dict) - the
    # operator's deployment declaration was read at boot. Version, a boolean, an
    # ISO date and the profile enum; never ``declared_by``.
    "operator.declaration_verified": ("INFO", frozenset({
        "tenant_id", "declaration_version", "dpia_completed", "dpia_date",
        "deployment_profile"})),
    # Round 3 (R3-SEC-3): emissions the completeness scan could not see - the
    # event name reaches the writer through a module constant, a conditional, a
    # local variable or as a third positional argument. Fields read from the
    # emitters named on each entry.
    #
    # tripwire.py (SEAM_EVENT): the seam record ``audit_chain_intact`` appends
    # after a broken tail, and the same name for a reporting-only chain finding
    # (``_record_finding``: tripwire + generated detail). The tripwire reads
    # ``seam`` and ``last_break_line`` back to decide whether the break is
    # already sealed - on the vocabulary floor both were dropped.
    "compliance.chain_discontinuity": ("CRITICAL", frozenset({
        "tenant_id", "tripwire", "seam", "broken_records", "first_break_line",
        "last_break_line", "total_records", "detail"})),
    # erasure_handlers._record_chain_seam: an Art. 17 erasure removed records
    # from a snapshot chain. Counts and sequence numbers; ``reason`` is the
    # fixed code ``gdpr_art17_erasure``. Never the subject id.
    "erasure.chain_seam": ("WARNING", frozenset({
        "tenant_id", "request_id", "task_id", "removed_count", "first_seq", "last_seq",
        "reason"})),
    # memory_bridge (_EVENT_WORKER_HARVEST, _HARVEST_ALLOWED_FIELDS).
    "memory.worker_harvest": ("INFO", frozenset({
        "tenant_id", "channel", "chat_key", "scope", "entry_count", "engine_id"})),
    # decision_registry.record_decision (EU AI Act Art. 14 register).
    "ai.decision_recorded": ("INFO", frozenset({
        "tenant_id", "decision_id", "channel", "chat_key", "risk_tier", "engine_id",
        "persona", "decision_class", "review_status"})),
    "ai.decision_pending": ("WARNING", frozenset({
        "tenant_id", "decision_id", "channel", "chat_key", "risk_tier", "engine_id",
        "persona", "decision_class", "review_status"})),
    # adapter.py Codex streaming path: engine id and an error CLASS name.
    "codex.stream_timeout": ("WARNING", frozenset({"tenant_id", "engine_id", "error_class"})),
    "codex.turn_error": ("WARNING", frozenset({"tenant_id", "engine_id", "error_class"})),
    # adapter.py: the audio file is removed right after STT (metadata only).
    "voice.audio_deleted": ("INFO", frozenset({
        "tenant_id", "msg_id", "file_size_bytes", "sha256_prefix", "deleted"})),
    "voice.audio_delete_failed": ("WARNING", frozenset({
        "tenant_id", "msg_id", "file_size_bytes", "sha256_prefix", "deleted"})),
    # proactive._audit_outcome / _audit_voice: content-free outcome records.
    # ``dedup_key_hash`` is a sha256, ``reason`` a reason code, ``chars`` a count.
    "proactive.emitted": ("INFO", frozenset({
        "tenant_id", "channel", "kind", "dedup_key_hash", "voice", "solicited", "decision",
        "reason", "lom"})),
    "proactive.denied": ("WARNING", frozenset({
        "tenant_id", "channel", "kind", "dedup_key_hash", "voice", "solicited", "decision",
        "reason", "lom"})),
    "proactive.rate_limited": ("WARNING", frozenset({
        "tenant_id", "channel", "kind", "dedup_key_hash", "voice", "solicited", "decision",
        "reason", "lom"})),
    "proactive.voice_synthesized": ("INFO", frozenset({
        "tenant_id", "channel", "kind", "mode", "chars", "backend", "decision", "reason",
        "lom"})),
    "proactive.voice_skipped": ("INFO", frozenset({
        "tenant_id", "channel", "kind", "mode", "chars", "backend", "decision", "reason",
        "lom"})),
    # chat_runtime.py (os_audit): the delegated run's result was synced into the
    # OS transcript (ADR-0213). ``turn_id`` is added by the writer closure.
    "os_turn.context_sync": ("INFO", frozenset({
        "tenant_id", "turn_id", "delegated_run_id", "synced"})),
    # console browser attach (attach_consent.py, confirm_mode.py) through
    # routes/browser._audit_fn -> console_audit._emit.
    "browser.attach.consent_granted": ("INFO", frozenset({"tenant_id", "ttl_s"})),
    "browser.attach.consent_revoked": ("INFO", frozenset({"tenant_id"})),
    "browser.attach.confirm_mode_each": ("INFO", frozenset({"tenant_id"})),
    "browser.attach.confirm_mode_watch": ("WARNING", frozenset({"tenant_id", "ttl_s"})),
    # aco/htrace_uploader._write_upload_audit_event: one per upload cycle
    # outcome (``sent`` / ``skipped`` / ``error``), a record count only.
    "htrace.upload.sent": ("INFO", frozenset({"tenant_id", "record_count"})),
    "htrace.upload.skipped": ("INFO", frozenset({"tenant_id", "record_count"})),
    "htrace.upload.error": ("WARNING", frozenset({"tenant_id", "record_count"})),
}
for _et, (_sev, _fields) in _REVIEW_20261119_EVENTS.items():
    EVENT_SEVERITY.setdefault(_et, _sev)
    _EVENT_ALLOWLIST[_et] = _EVENT_ALLOWLIST.get(_et, frozenset()) | _fields
del _et, _sev, _fields

#: R4-A: keys whose value is an IDENTIFIER that may legitimately carry a PII
#: SHAPE (an e-mail, a phone) on a bridge install. They are neither dropped
#: (a record of an erasure with no subject is useless) nor written verbatim
#: (an append-only chain can never be redacted): a PII-shaped value is replaced
#: by ``sha256(value)[:8]`` — the SAME transform ``adapter._pii_fp`` and the
#: reserved spine apply, so all three collide into one pseudonym namespace and
#: an operator can still correlate. Non-PII-shaped values (a uuid request id, an
#: opaque uid) pass through untouched.
_AUDIT_PSEUDONYM_KEYS: frozenset[str] = frozenset({
    "subject_id", "requester",
    # remediation approval gate: the operator who decided (2026-09-27)
    "decided_by",
    # Round 5: actor keys on allowlisted events. Now that the value scan runs
    # for allowlisted keys too, an e-mail-shaped actor would otherwise be
    # DROPPED — losing attribution (GDPR Art. 30) — rather than pseudonymised.
    "created_by", "deleted_by", "operator_ref",
})

# ADR-0152 — count-map fields: a registered (event_type, field) whose value is a
# {label: count} dict where KEYS are a controlled vocabulary of category labels
# (NOT PII values). _audit_scrub would otherwise drop labels that collide with
# the PII key denylist (e.g. "email"). Such a field is preserved VERBATIM only
# when it is registered here AND strictly shaped (see _is_safe_count_map):
# anything else falls through to the normal recursive scrub, so no PII value,
# oversize blob, or free-text key can ever ride along.
_EVENT_COUNTMAP_FIELDS: dict[str, frozenset[str]] = {
    "data.pii_detected": frozenset({"classes"}),
}
# Safe count-map LABEL shape: short, lowercase identifier, optionally wrapped in
# angle brackets for sentinel labels like "<no_pii>". Deliberately excludes "@",
# ".", "+", spaces and digits-leading — so an actual email/phone/free-text value
# can never masquerade as a label key.
_COUNTMAP_LABEL_RE = re.compile(r"^<?[a-z][a-z0-9_]*>?$")
_COUNTMAP_MAX_KEYS = 64


def _is_safe_count_map(v: Any) -> bool:
    """True iff *v* is a non-empty dict of safe-label → non-negative-int counts."""
    if not isinstance(v, dict) or not v or len(v) > _COUNTMAP_MAX_KEYS:
        return False
    for k, n in v.items():
        if not isinstance(k, str) or len(k) > 32 or not _COUNTMAP_LABEL_RE.match(k):
            return False
        # bool is an int subclass — reject it explicitly; counts are real ints.
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            return False
    return True


#: R2-A6: the two field names on a shipped allowlist that ARE denylisted and are
#: nevertheless permitted — each a maintainer decision recorded here, not a
#: property any caller can claim. Both carry NAMES only, never a value:
#: ``secrets_used`` is a list of vault KEY names, ``secret_ref`` is a config
#: pointer. Anything else that trips the denylist is refused, so a future
#: allowlist cannot quietly re-open the floor by naming a content field.
_VETTED_FORBIDDEN_ALLOWLIST_FIELDS: frozenset[tuple[str, str]] = frozenset({
    ("tool.secrets_injected", "secrets_used"),
    ("gateway.webhook_secret_missing", "secret_ref"),
    # R4-B (2026-09-07), same class as the two above: the ADR-0026 DataSource
    # manifest's ``auth.secret_keys`` is a list of vault key NAMES and its owning
    # module says so at the field ("list of key NAMES, never values",
    # fabric/datasources/audit_events.py). It trips the "secret" substring
    # denylist. Vetted, not claimable by a caller.
    ("datasource.registered", "auth_secret_key_names"),
    # Phase 3 GAP-2 (2026-09-23): worker events carry credential metadata only
    # (names/mode, never values). ADR-0759 § Worker-Engine Model Routing.
    ("worker.admission_checked", "credential_auth_mode"),
    ("worker.secret_stripped", "credential_names_removed"),
})


class AuditAllowlistRefused(ValueError):
    """An event allowlist named a field the M1 denylist forbids (R2-A6)."""


def register_event_allowlist(event_type: str, fields: "set[str] | frozenset[str]") -> None:
    """Register/extend the positive allowlist for an event type (ADR-0129 M2).
    Other modules (console, compute) may fold their allowlists in here.

    R2-A6: a registered allowlist EXEMPTS its keys from the M1 denylist floor,
    so registering ``prompt`` / ``text`` / ``email`` would turn the positive
    allowlist — the tightening mechanism — into the widest hole in the floor,
    from any importable module, with no maintainer in the loop. A denylisted
    name is therefore refused at registration (:class:`AuditAllowlistRefused`)
    rather than honoured; the caller renames the field to something
    content-free. The two shipped exceptions are enumerated above.
    """
    et = str(event_type)
    forbidden = sorted(
        f for f in fields
        if _audit_key_forbidden(str(f).lower())
        and (et, str(f)) not in _VETTED_FORBIDDEN_ALLOWLIST_FIELDS
    )
    if forbidden:
        raise AuditAllowlistRefused(
            f"event allowlist for {et!r} names denylisted field(s) {forbidden} — "
            "an allowlist may not re-admit content/PII/secret key names; rename "
            "the field to a content-free one (an id, a count, a code, a hash prefix)"
        )
    _EVENT_ALLOWLIST[et] = frozenset(fields) | _EVENT_ALLOWLIST.get(et, frozenset())


def _assert_shipped_allowlists_clean() -> None:
    """The literal ``_EVENT_ALLOWLIST`` above obeys the same rule as a runtime
    registration (R2-A6) — enforced at import so the module cannot ship a
    denylisted field name that ``register_event_allowlist`` would refuse."""
    bad = sorted(
        f"{et}.{f}"
        for et, fields in _EVENT_ALLOWLIST.items()
        for f in fields
        if _audit_key_forbidden(str(f).lower())
        and (et, str(f)) not in _VETTED_FORBIDDEN_ALLOWLIST_FIELDS
    )
    if bad:
        raise AuditAllowlistRefused(
            f"shipped event allowlists name denylisted field(s) {bad} — add a "
            "maintainer entry to _VETTED_FORBIDDEN_ALLOWLIST_FIELDS or rename them"
        )


#: R2-A6: keys whose VALUE is free text by nature. Their values are scanned for
#: e-mail / phone shapes on EVERY event type — including one with a registered
#: allowlist, which otherwise skipped the value scan entirely and wrote a
#: ``reason`` carrying an address or a number verbatim into the chain. The
#: vocabulary floor decides whether a key may be written at all; this decides
#: what may ride inside the ones that are, by design, prose.
_AUDIT_FREETEXT_KEYS: frozenset[str] = frozenset({
    "reason", "detail", "details", "summary", "description",
    "note", "notes", "message", "error_message", "error", "msg",
})


def _audit_key_forbidden(ks: str) -> bool:
    return ks in _AUDIT_FORBIDDEN_EXACT or any(tok in ks for tok in _AUDIT_FORBIDDEN_SUBSTR)


# Runs here, not at the definition above: the check needs _audit_key_forbidden,
# which this module defines after the allowlist literal.
_assert_shipped_allowlists_clean()


def _audit_value_leaks(v: Any) -> bool:
    """True if a scalar value should be dropped (oversize or matches a
    high-precision secret/PII shape). Fail-CLOSED on serialization error."""
    # Non-finite floats (NaN / Infinity) serialise to the bare tokens
    # NaN/Infinity, which are NOT valid RFC-8259 JSON. They poison the chain
    # line for every standards-compliant / cross-language verifier (jq, Go,
    # the out-of-band auditor) even though Python's json.loads tolerates them.
    # Drop them at the floor so they never reach _canonical / the on-disk line.
    if isinstance(v, float) and not math.isfinite(v):
        return True
    if isinstance(v, str):
        if len(v) > _AUDIT_MAX_DETAIL_VALUE_LEN:
            return True
        return bool(_AUDIT_SECRET_VALUE_RE.search(v))
    try:
        # Match the WRITER's serializer EXACTLY (no default= coercion). The
        # chain writer (_canonical / the on-disk json.dumps) has no default=
        # handler, so a value it cannot serialize (set, bytes, custom object)
        # must be dropped HERE — otherwise default=str would make it look
        # "short and fine", it passes the filter, and then either crashes
        # write_event (never-raise violation) or, for a set/bytes wrapping a
        # token, smuggles a secret the str-only regex never scanned.
        return len(json.dumps(v)) > _AUDIT_MAX_DETAIL_VALUE_LEN
    except Exception:  # noqa: BLE001 — unserialisable → drop (fail-closed, review #6)
        return True


_AUDIT_MAX_SCRUB_DEPTH = 6


def _audit_scrub(value: Any, _depth: int = 0, *, pii_scan: bool = False):
    """Recursively scrub a value (review CRITICAL #1 — nested bypass).

    Returns ``(scrubbed, drop)``. ``drop=True`` tells the caller to drop the
    KEY holding this value (scalar leak). Dict/list containers are cleaned
    in place (forbidden nested keys/values removed) so legit sibling metadata
    survives, and the container itself is kept (drop=False). A depth bound
    prevents unbounded recursion (and a circular ref): past the limit the
    value is treated as a scalar, whose serialization check fail-closes on
    a circular/oversize structure."""
    if _depth >= _AUDIT_MAX_SCRUB_DEPTH:
        # Fail CLOSED at the depth backstop: drop the over-deep subtree
        # wholesale. Legit audit metadata is never nested this deep; a
        # forbidden key with a short value must NOT survive just because it
        # sits past the recursion bound (review: depth fail-open).
        return (None, True)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        dropped: list[str] = []
        for k, v in value.items():
            ks = str(k).lower()
            if _audit_key_forbidden(ks):
                dropped.append(str(k))
                continue
            sv, drop = _audit_scrub(v, _depth + 1, pii_scan=pii_scan)
            if drop:
                dropped.append(str(k))
                continue
            # Coerce non-str keys: JSON object keys are strings anyway, but a
            # mixed-type or exotic key (int+str, tuple, bytes) makes the
            # writer's sort_keys json.dumps raise — fail-closed to a str key.
            out[k if isinstance(k, str) else str(k)] = sv
        if dropped:
            out["_dropped_fields"] = sorted(set(dropped))
        return out, False
    if isinstance(value, (list, tuple)):
        out_list = []
        for item in value:
            sv, drop = _audit_scrub(item, _depth + 1, pii_scan=pii_scan)
            if not drop:
                out_list.append(sv)
        return out_list, False
    if pii_scan and isinstance(value, str) and _audit_value_pii(value):
        return (None, True)
    return (None, True) if _audit_value_leaks(value) else (value, False)


def filter_audit_details(details: dict | None, *, event_type: str = "",
                         unfiltered: bool = False):
    """Return (filtered_details, dropped_keys). ADR-0129 floor + M2 allowlist.

    RECURSIVELY drops any field whose key names content/PII/secret (at any
    depth), whose value matches a secret/PII shape, or whose value is
    oversize. For an event type with a registered POSITIVE allowlist, also
    drops any top-level key not on that list. Dropped key names are recorded
    inline under ``_dropped_fields`` (never the values). ``unfiltered=True``
    bypasses everything (rare legit long allowlisted field).
    """
    if unfiltered or not isinstance(details, dict) or not details:
        return (details if isinstance(details, dict) else {}), []
    allow = _EVENT_ALLOWLIST.get(event_type)
    default_deny = allow is None  # F-A4: no per-event allowlist → vocabulary floor
    cleaned: dict[str, Any] = {}
    dropped: list[str] = []
    fingerprinted: list[str] = []
    for k, v in details.items():
        ks = str(k).lower()
        on_allowlist = allow is not None and ks in allow
        reserved = ks in _AUDIT_RESERVED_KEYS
        # M2 positive allowlist (top level): key must be allowed or reserved.
        if allow is not None and not on_allowlist and not reserved:
            dropped.append(str(k))
            continue
        # F-A4 universal vocabulary (top level) for every other event type.
        if default_deny and not reserved and ks not in _AUDIT_KNOWN_KEYS:
            dropped.append(str(k))
            continue
        # M1 denylist floor — skipped for keys explicitly on the M2 positive
        # allowlist (maintainer-vetted override, e.g. secrets_used carries
        # names only). Reserved keys are structural and never denylist-forbidden.
        if not on_allowlist and _audit_key_forbidden(ks):
            dropped.append(str(k))
            continue
        # ADR-0152 — preserve a registered count-map field verbatim. Gated on the
        # positive allowlist (on_allowlist) AND the strict shape check, so this
        # can never preserve an unregistered field or a dict carrying PII values.
        cmf = _EVENT_COUNTMAP_FIELDS.get(event_type)
        if on_allowlist and cmf and ks in cmf and _is_safe_count_map(v):
            cleaned[k if isinstance(k, str) else str(k)] = v
            continue
        # R2-A6: the PII value scan is not a property of the EVENT (registered
        # or not) — it is a property of the KEY. A free-text key is scanned
        # always; every other key keeps the vocabulary-floor behaviour.
        #
        # R3 follow-up (2026-09-07): the reserved structural spine
        # (``user`` / ``chat_key`` / ``channel`` / ``persona`` / ``tenant_id``)
        # used to skip the value scan entirely, on the reasoning that these keys
        # carry IDENTIFIERS, not free text. Measured against the live chains that
        # is false: 596 039 records held 2 962 ``user`` and 2 580 ``chat_key``
        # values with an email or phone shape — ``notifications@github.com``,
        # ``alice@company.com``, ``+491234567890``. The email/messenger bridges
        # pass the sender straight through, and ``adapter._pii_fp`` only covers
        # the adapter's OWN emitter, not ``core/learning/event_persistence.py``
        # or any other direct ``audit_event`` caller. Raw personal identifiers
        # were landing in a hash-chained, append-only, never-redactable file.
        #
        # They are now scanned like every other key — and FINGERPRINTED rather
        # than dropped. Dropping is the floor's usual answer, and it is the wrong
        # one here: ``user`` is what makes a record attributable (GDPR Art. 30)
        # and what an operator correlates on; a chain of records with the actor
        # removed is not a safer audit trail, it is a useless one. The
        # replacement is the SAME transform ``adapter._pii_fp`` applies
        # (sha256[:8] of the utf-8 bytes), so a value redacted here and one the
        # adapter already redacted collide into one pseudonym namespace. The
        # affected key names — never the values — are listed under
        # ``_pii_fingerprinted``.
        #
        # Round 5 (2026-09-28): the scan used to run only for events WITHOUT a
        # positive allowlist (``default_deny``) or for a free-text key. Every
        # allowlist registered in rounds 2–4 therefore switched the scan OFF for
        # its fields: ``package.installed name="Invoice bot for
        # jane.doe@acme.example"`` was dropped before and chained verbatim
        # after. An allowlist decides WHICH keys may appear; it never vouches
        # for their VALUES. So every non-reserved, non-pseudonym key is
        # value-scanned regardless of the event's allowlist. (Reserved and
        # pseudonym keys are fingerprinted below instead of dropped.)
        sv, drop = _audit_scrub(
            v,
            pii_scan=ks in _AUDIT_FREETEXT_KEYS
            or not (reserved or ks in _AUDIT_PSEUDONYM_KEYS),
        )
        if drop:
            dropped.append(str(k))
            continue
        if isinstance(sv, str) and sv and (
                (reserved and _audit_value_pii(sv))
                # R2-SEC-7: an identifier key also pseudonymises a JID / bare
                # ``+number``. The reserved spine keeps the narrower test: its
                # ``chat_key`` JIDs are what readers join on.
                or (ks in _AUDIT_PSEUDONYM_KEYS and audit_identifier_is_pii(sv))):
            sv = hashlib.sha256(sv.encode("utf-8", "surrogatepass")).hexdigest()[:8]
            fingerprinted.append(str(k))
        cleaned[k if isinstance(k, str) else str(k)] = sv
    if dropped:
        cleaned["_dropped_fields"] = sorted(set(dropped))
    if fingerprinted:
        cleaned["_pii_fingerprinted"] = sorted(set(fingerprinted))
    return cleaned, dropped


# ── ADR-0537 — LoM → source binding, applied at the writer (F-A17) ───────────

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


#: Path segments a LoM source may never live under — vendored interpreters,
#: runtime-writable tenant state, VCS internals. Mirrors
#: ``core/skills/skill_registry_phase1.py::_LOM_EXCLUDED_PARTS``.
_LOM_EXCLUDED_PARTS: frozenset[str] = frozenset({
    ".corvin", ".venv", "venv", "site-packages", "dist-packages",
    "node_modules", ".git",
    # ``.claude/worktrees/`` holds seventeen .py-bearing copies of the repo
    # INSIDE the repo root, rewritten by running agents. A LoM must never bind
    # to one: the "source" it names would change under the record.
    ".claude",
})
# NOTE — this is the SECOND copy of this list; the first is
# ``core/skills/skill_registry_phase1.py::_LOM_EXCLUDED_PARTS``. Two copies is
# exactly how the ``.claude`` fix failed to take effect everywhere the first
# time (it landed in the registry only, while THIS module is what stamps
# ``lom_hash`` for every non-skill emitter). They cannot be collapsed today —
# ``forge`` is importable from a bridge daemon that has no ``core/`` on
# sys.path, and ``core.skills`` imports nothing from ``forge.paths`` — so
# ``tests/security/test_lom_binding_contract.py::test_the_two_exclusion_lists_agree``
# fails the moment they drift again. See ADR-0654.
#: A 2 MB .py is not a LoM target — refuse rather than read+parse it.
_LOM_MAX_SOURCE_BYTES = 2 * 1024 * 1024

#: Memoised on (lom, resolved path, st_mtime_ns, st_size) exactly like the
#: registry's cache: an edit to the named file invalidates the entry, so the
#: hash always binds to the source as it is on disk NOW.
_LOM_HASH_CACHE: dict[tuple, str | None] = {}
_LOM_HASH_CACHE_LOCK = threading.Lock()
_LOM_HASH_CACHE_MAX = 1024


def _lom_source_path(file_part: str) -> Path | None:
    """The admissible source file a LoM names, or None (fail-closed).

    Byte-for-byte the registry's ``_resolve_lom_source`` rule: inside the repo
    root, a ``.py`` file that exists, not under a vendored/runtime-writable
    segment. Everything else is refused BEFORE the file is read, so this is
    never a hash oracle over arbitrary readable content (``/etc/passwd:root``).
    """
    if not file_part:
        return None
    src = Path(file_part)
    root = _repo_root()
    if not src.is_absolute():
        src = root / src
    try:
        src = src.resolve()
    except OSError:
        return None
    try:
        if not src.is_relative_to(root):
            return None
    except AttributeError:  # pragma: no cover - Python < 3.9
        if root not in src.parents:
            return None
    if src.suffix != ".py" or not src.is_file():
        return None
    if any(part in _LOM_EXCLUDED_PARTS for part in src.relative_to(root).parts):
        return None
    return src


def _lom_find_functions(tree: "Any", func_name: str) -> list:
    """Every ``def``/``async def`` a LoM's function part can name.

    ``Class.method`` binds to that method inside that class; a bare name binds
    to any def with that name. Mirrors the registry's ``_find_lom_function``.
    """
    import ast as _ast  # noqa: PLC0415
    cls_name, _, meth_name = func_name.rpartition(".")
    matches: list = []
    if cls_name:
        for cls in _ast.walk(tree):
            if isinstance(cls, _ast.ClassDef) and cls.name == cls_name:
                for node in cls.body:
                    if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and node.name == meth_name:
                        matches.append(node)
        return matches
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and node.name == func_name:
            matches.append(node)
    return matches


def lom_hash_for(lom: str) -> str | None:
    """SHA256 binding a Line-of-Moral-Responsibility label to the source it names.

    ``file:function`` hashes the named function's source segment (resolved with
    ``ast``, so it survives line drift above it); ``file:function:L<line>`` /
    ``file:function:<line>`` hashes that one source line, which **must fall
    inside the named function** (decorators included).

    Returns ``None`` when the LoM does not bind. That is the whole point, and it
    is what changed on 2026-09-07 (R4-C): this function used to fall back to
    ``sha256(lom)`` for an unresolvable label, so a fabricated LoM
    (``totally/made/up.py:fabricated``, ``/etc/passwd:root``,
    ``core/skills/boot.py:boot_skills:L1``) produced a hash indistinguishable
    from a real source binding — in a hash-chained, append-only file that
    CLAUDE.md cites as the anti-spoofing binding. Rounds 2 and 3 removed exactly
    that fallback from ``core/skills/skill_registry_phase1.py::_compute_lom_hash``
    and the fix never reached the writer, which is what stamps ``lom_hash`` for
    every NON-skill emitter.

    The caller (:func:`write_event`) still writes the record when this returns
    ``None`` — dropping a compliance record because its attribution label is
    wrong would be the worse failure — but it stamps ``lom_bound: false`` and no
    ``lom_hash``, so the two cases are distinguishable in the chain and
    :func:`verify_lom_binding` can re-derive the verdict later.

    Same contract as ``core/skills/skill_registry_phase1.py::_compute_lom_hash``;
    ``tests/security/test_lom_binding_contract.py`` pins the two together.
    """
    if not lom or not isinstance(lom, str):
        return None
    parts = lom.split(":")
    if len(parts) < 2:
        return None
    src_path = _lom_source_path(parts[0])
    if src_path is None:
        return None
    try:
        st = src_path.stat()
    except OSError:
        return None
    if st.st_size > _LOM_MAX_SOURCE_BYTES:
        return None
    key = (lom, str(src_path), st.st_mtime_ns, st.st_size)
    with _LOM_HASH_CACHE_LOCK:
        if key in _LOM_HASH_CACHE:
            return _LOM_HASH_CACHE[key]
    value = _lom_hash_uncached(lom, parts, src_path)
    with _LOM_HASH_CACHE_LOCK:
        if len(_LOM_HASH_CACHE) >= _LOM_HASH_CACHE_MAX:
            _LOM_HASH_CACHE.clear()
        _LOM_HASH_CACHE[key] = value
    return value


def _lom_hash_uncached(lom: str, parts: list[str], src_path: Path) -> str | None:
    """The read + ast-parse half of :func:`lom_hash_for` (memoised there)."""
    try:
        import ast as _ast  # noqa: PLC0415
        func_name = parts[1].strip()
        if not func_name:
            return None
        text = src_path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = _ast.parse(text)
        except SyntaxError:
            return None
        matches = _lom_find_functions(tree, func_name)
        if not matches:
            return None
        if len(parts) >= 3:
            line_str = parts[2].strip()
            if line_str[:1] in ("L", "l"):
                line_str = line_str[1:]
            try:
                line_num = int(line_str)
            except ValueError:
                return None
            lines = text.split("\n")
            if line_num < 1 or line_num > len(lines):
                return None
            # The line must lie INSIDE the named function (decorators included)
            # — otherwise the function part is decorative and any fabricated
            # name binds (R3-B1, never applied to this writer copy until R4).
            inside = any(
                min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])])
                <= line_num <= (n.end_lineno or n.lineno)
                for n in matches
            )
            if not inside:
                return None
            line = lines[line_num - 1]
            if not line.strip():
                # sha256("") is the same constant for every blank line in every
                # file — a hash that binds to nothing.
                return None
            return hashlib.sha256(line.encode("utf-8")).hexdigest()
        for node in matches:
            segment = _ast.get_source_segment(text, node)
            if segment:
                return hashlib.sha256(segment.encode("utf-8")).hexdigest()
        return None
    except Exception:  # noqa: BLE001 — never block a write on a binding lookup
        return None


def verify_lom_binding(lom: str, lom_hash: str | None) -> bool:
    """Re-derive a record's LoM binding and compare (ADR-0537's ``verify_lom_binding``).

    ADR-0537 specified this verifier and nothing in the tree implemented it, so
    ``lom_hash`` was computed on write and never checked on read — an auditor had
    no way to tell a source-bound hash from a label hash. Returns True iff *lom*
    still resolves to source and hashes to *lom_hash*.

    A False verdict is NOT proof of tampering on its own: the named source may
    have been legitimately edited since the record was written. It is proof that
    the record's attribution cannot be confirmed against the tree as it is now,
    which is exactly what an auditor needs to see.
    """
    if not lom_hash or not isinstance(lom_hash, str):
        return False
    expected = lom_hash_for(lom)
    return expected is not None and hmac.compare_digest(expected, lom_hash)


#: How much of the tail to read per step when looking for the last chain entry.
#: One record is a few hundred bytes, so the first block virtually always contains
#: it; the loop exists for correctness (a long run of unhashed pre-chain records),
#: not for the common case.
_TAIL_BLOCK = 8192

#: How many most-recent hashes verify_chain keeps to tell a lagging tail anchor
#: (benign write race) from a truncated tail (a hash that no longer exists).
_TAIL_ANCHOR_WINDOW = 2000


def _tail_unterminated(path: Path) -> bool:
    """True when ``path`` is non-empty and its last byte is not a newline.

    That is what a write cut short by a full disk (or a killed process) leaves
    behind. Read-only; any error reads as False, so a failure here can never
    block an audit write.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return False
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except OSError:
        return False


def _last_hash(path: Path) -> str:
    """Return the ``hash`` of the last chain entry, or "".

    Reads BACKWARDS from the end of the file. It used to walk the whole file
    forwards, json.loads()-ing every line, and it is called on every hash-chained
    write while holding the exclusive flock — so the cost of appending one audit
    event was O(chain length), serialised across every writer, and grew forever.

    Measured on the live chain (117 000 records) 2026-07-27: an authenticated console
    request took ~0.8 s, and eight concurrent ones took 1.3/2.1/3.1/4.1/5.2/6.0/7.1/
    7.9 s — perfectly linear, i.e. fully serialised behind this scan. /healthz, which
    writes no audit event, answered in 3.5 ms. It also made Playwright specs time out
    at 30 s under four workers, which read as "the UI is broken".

    Semantics are unchanged and that matters, because this feeds the GDPR Art. 30/32
    chain: return the hash of the LAST record that carries a non-empty ``hash``,
    skipping blank lines, unparseable lines, and legitimate pre-chain records that
    have no ``hash`` field at all. The only difference is the direction of travel.
    """
    if not path.exists():
        return ""
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size == 0:
        return ""

    with path.open("rb") as fh:
        pos = size
        tail = b""
        while pos > 0:
            step = min(_TAIL_BLOCK, pos)
            pos -= step
            fh.seek(pos)
            tail = fh.read(step) + tail
            # Every complete line in `tail` except possibly the first (which may be
            # a fragment when pos > 0). Walk them newest-first.
            lines = tail.split(b"\n")
            candidates = lines if pos == 0 else lines[1:]
            for raw in reversed(candidates):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                h = rec.get("hash") if isinstance(rec, dict) else None
                if isinstance(h, str) and h:
                    return h
            # Nothing hashed in this block — keep the (possibly partial) first line
            # so the next, earlier block can complete it.
            tail = lines[0] if pos > 0 else b""
    return ""


def _refuse_live_chain_from_test(path: Path) -> None:
    """Refuse an append that would land in the LIVE repo-local root from a test run.

    ``corvin_home()`` falls back to ``<repo>/.corvin`` when ``CORVIN_HOME`` is unset,
    and that directory holds the running services' chain. Every chain writer
    reaches this function with a path it composed itself, so the guard sits here,
    on the one append primitive, not in the callers. Only a pytest process with
    no ``CORVIN_HOME`` override is refused; reads and services are untouched.
    """
    if not os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CORVIN_HOME", "").strip():
        return
    live_root = (_repo_root() / ".corvin").resolve()
    if Path(path).resolve().is_relative_to(live_root):
        raise PermissionError(
            errno.EACCES,
            "write_event refused: a test run without CORVIN_HOME may not append to the "
            "live repo-local chain — set CORVIN_HOME to a sandbox",
            str(path),
        )


def _append_record_or_truncate(fd: int, data: bytes) -> None:
    """Append ``data`` to the chain file behind ``fd`` (opened O_APPEND, the
    caller holds the exclusive chain lock) and fsync it — all or nothing.

    A short write (full disk, file-size limit) used to leave a torn line that
    no later write could repair: the next record is written behind it, the
    fragment stays unparseable forever and only a seam record seals it (review
    c120 r2_s1-6). On ANY failure before the fsync returned, the file is cut
    back to its size before this append — under the same lock, so no other
    writer's bytes can be behind ours — and the error propagates unchanged.
    """
    start = os.fstat(fd).st_size
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError(errno.EIO, "audit append wrote 0 bytes")
            view = view[n:]
        os.fsync(fd)
    except BaseException:
        try:
            if os.fstat(fd).st_size > start:
                os.ftruncate(fd, start)
                os.fsync(fd)
        except OSError:
            pass  # the original error is what the caller must see
        raise


def write_event(
    path: Path,
    event_type: str,
    *,
    severity: str | None = None,
    tool: str = "",
    run_id: str = "",
    details: dict | None = None,
    hash_chain: bool = True,
    ts: float | None = None,
    unfiltered: bool = False,
) -> dict[str, Any]:
    """Append a security event. Returns the written record (incl. hash).

    ADR-0129: ``details`` passes the structural metadata-only floor before
    it is written — forbidden (content/PII/secret) or oversize fields are
    dropped and recorded under ``_dropped_fields``. ``unfiltered=True`` skips
    the floor for the rare legitimately-long allowlisted field.
    """
    _refuse_live_chain_from_test(path)
    # F-A1: a hash-less record is admissible for ONE event type only — the gap
    # marker — and even that one is bound to the tail below. Everything else
    # must chain; an unchained write is refused, not silently written into a
    # file whose verifier would then reject it.
    if not hash_chain and event_type != CHAIN_GAP_EVENT:
        raise ValueError(
            f"hash_chain=False is only permitted for {CHAIN_GAP_EVENT!r} "
            f"(got {event_type!r}) — every audit record must chain"
        )
    _filtered, _ = filter_audit_details(details or {}, event_type=event_type,
                                        unfiltered=unfiltered)
    # ADR-0129 M3 — make a floor bypass visible/auditable inline (a separate
    # event would re-enter write_event under the chain lock → deadlock).
    if unfiltered and isinstance(_filtered, dict):
        _filtered = {**_filtered, "_unfiltered": True}
    # ADR-0537 / F-A17: every record that carries a LoM carries its binding.
    if isinstance(_filtered, dict):
        _lom = _filtered.get("lom")
        if isinstance(_lom, str) and _lom and not _filtered.get("lom_hash"):
            _lh = lom_hash_for(_lom)
            # R4-C: an unresolvable LoM no longer gets a sha256(label) that reads
            # exactly like a source binding. The record is still written (an audit
            # record must never be lost over a bad attribution label) but it says
            # so: ``lom_bound: false`` and NO ``lom_hash``.
            _filtered = ({**_filtered, "lom_hash": _lh, "lom_bound": True} if _lh
                         else {**_filtered, "lom_bound": False})
    # F-A6 / ADR-0007: tenant isolation at the chokepoint. A record tagged with
    # another tenant's id is refused; the refusal itself is recorded (type +
    # count only, never the foreign details) under the CONTEXT tenant.
    _tid = _filtered.get("tenant_id") if isinstance(_filtered, dict) else None
    if _tid not in (None, "") and event_type != "audit.tenant_mismatch":
        _ctx = _current_tenant_id()
        if str(_tid) != _ctx:
            _sev = str(severity)[:64] if severity else EVENT_SEVERITY.get(event_type, "INFO")
            # ADR-0562 D2: the refusal belongs to the CONTEXT tenant's chain. A caller that resolved
            # the FOREIGN tenant's chain (``tenant_audit_chain(<record tenant>)``) must not get the
            # refusal appended there - that is one tenant writing into another's trail (review
            # 2026-10-12, AUD-2). Any other path (an explicit override, a legacy single chain) is
            # the process's own sink and keeps the record.
            _refusal_path = path
            try:
                try:
                    from .paths import tenant_audit_chain as _tac  # type: ignore[import]
                except ImportError:
                    from forge.paths import tenant_audit_chain as _tac  # type: ignore[import]
                # Anywhere under the foreign tenant's root counts, not only its canonical chain
                # file: a legacy/sibling chain of that tenant is still its trail (R2-AP-08).
                _foreign_root = Path(_tac(str(_tid))).resolve().parents[2]
                if Path(path).resolve().is_relative_to(_foreign_root):
                    _refusal_path = Path(_tac(_ctx))
                    _refusal_path.parent.mkdir(parents=True, exist_ok=True)
            except Exception:  # noqa: BLE001 - resolution failure keeps the given path
                _refusal_path = path
            try:
                write_event(
                    _refusal_path, "audit.tenant_mismatch", severity="ERROR",
                    details={
                        "dropped_event_type": event_type, "dropped_severity": _sev,
                        "dropped_count": 1, "reason": "AuditTenantMismatch",
                        "channel": "", "chat_key": "", "user": "", "persona": "",
                        "tenant_id": _ctx,
                    },
                )
            except OSError:
                pass
            raise AuditTenantMismatch(
                f"write_event({event_type}) refused: tenant_id does not match "
                f"the process tenant — event dropped"
            )
    # Symmetry with the details floor (review #5): clamp the top-level
    # rec fields too — they are structurally meant for ids/tool names, never
    # user content, but a buggy caller must not write an unbounded blob there.
    # R2-FND-07: a non-finite top-level `ts` (NaN/Inf) makes `_canonical`
    # (allow_nan=False) raise ValueError at hash time — a code path that
    # bypasses the FND-03b failed-write CRITICAL log and loses the event with
    # no chain marker. The details floor already drops non-finite floats; mirror
    # that for the top-level fields so a buggy/hostile caller can never produce
    # a non-serialisable record. ts → wall clock if not a finite number.
    _ts = ts if (isinstance(ts, (int, float)) and not isinstance(ts, bool)
                 and math.isfinite(ts)) else time.time()
    rec: dict[str, Any] = {
        "ts":         _ts,
        "event_type": str(event_type)[:128],
        "severity":   str(severity)[:64] if severity else EVENT_SEVERITY.get(event_type, "INFO"),
        "run_id":     str(run_id)[:128],
        "tool":       str(tool)[:128],
        "details":    _filtered,
    }
    # Two-layer lock: in-process threading lock (cheap, fast),
    # plus filesystem flock so cross-process writers don't interleave
    # — voice-adapter and forge-MCP-server are different processes
    # but write to the same chain.
    with _write_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Use os.open with O_CREAT so the file is always created 0600,
        # independent of umask. GDPR Art. 32 requires restricted permissions.
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        except PermissionError:
            # 2026-08-04, live report: LSAD (ADR-0132) and CLAG (ADR-0133) —
            # both callers of THIS function — logged "Permission denied" on
            # this exact audit.jsonl on a real Windows install that had
            # already survived several crash/reinstall incidents this
            # session. Windows' os.chmod cannot set POSIX mode bits (see
            # _validate_mode_strict's docstring above); a file left behind
            # with its READ-ONLY attribute set — by an interrupted prior
            # write, a different security context, or antivirus quarantine
            # touching it — makes every subsequent os.open(..., O_WRONLY)
            # fail with PermissionError forever, with no self-heal, even
            # though the file is otherwise perfectly fine to append to.
            # One targeted retry: clear the read-only attribute (Windows-
            # only; os.chmod is a no-op for this purpose elsewhere) and try
            # again exactly once. Never widens who can READ the file — only
            # clears a write BLOCK that should not have been there. If the
            # file doesn't exist yet, or the second attempt still fails
            # (a genuine permissions/ACL issue, not a stale attribute),
            # the original exception propagates unchanged to the caller,
            # which already treats this as non-fatal/best-effort.
            if msvcrt is not None and Path(path).exists():
                try:
                    os.chmod(str(path), 0o600)
                except OSError:
                    pass
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            else:
                raise
        with open(fd, "a", closefd=True, encoding="utf-8") as fh:
            _lock_chain(fh)
            try:
                # Identity of the chain BEFORE this write (None on a fresh file:
                # then this record's own hash becomes the genesis).
                _genesis, _legacy_prefix, _gen_prev, _gen_mac = _chain_identity_ex(path)
                if not hash_chain:
                    # F-A1: the gap marker binds to the tail it was written
                    # after — prev_hash + keyed mac, no hash — so verify_chain
                    # can tell a genuine health-check marker from a forged
                    # hash-less insertion anywhere else in the file.
                    prev = _last_hash(path)
                    rec["prev_hash"] = prev
                    _canon = _canonical(rec).encode("utf-8")
                    _ak = _anchor_key()
                    if _ak is not None:
                        rec["mac"] = hmac.new(
                            _ak, prev.encode("utf-8") + b"\n" + _canon, hashlib.sha256,
                        ).hexdigest()[:16]
                if hash_chain:
                    # Re-read prev hash *after* taking the lock — another
                    # process may have written between our last read and now.
                    prev = _last_hash(path)
                    rec["prev_hash"] = prev
                    # F-A12 (writer side): the out-of-tree tail anchor is updated
                    # under this same lock after every write, so at rest it MUST
                    # equal the file's tail. A recorded tail that is neither the
                    # tail nor anywhere in the recent file means records were
                    # deleted since the last write. Make that PERMANENT in the
                    # chain: this record carries a writer-only marker naming the
                    # vanished tail, which verify_chain reports as
                    # ``tail_truncated`` at this line forever (a later legitimate
                    # write would otherwise re-anchor over the deletion).
                    if _genesis and not _skip_out_of_tree_markers(path):
                        _recorded = _read_chain_tail(path)
                        if (_recorded and _recorded != prev
                                and not _hash_in_recent_tail(path, _recorded)):
                            rec["details"] = {**rec["details"], "_tail_truncated_since": _recorded}
                            try:
                                import logging as _lg
                                _lg.getLogger("corvin.audit").critical(
                                    "audit chain tail TRUNCATED since last write (recorded tail "
                                    "%s not found) — marker written into %s", _recorded, event_type,
                                )
                            except Exception:  # noqa: BLE001
                                pass
                        # R2-A1 (writer side): the PATH-keyed identity record
                        # says which chain belongs at this path. A file whose
                        # genesis differs from the anchored one was REPLACED —
                        # the whole-file-rewrite attack, which leaves no
                        # genesis-keyed marker behind to contradict it. Stamp
                        # the fact into the chain so it survives in-tree too,
                        # exactly like the truncation marker above; the
                        # verifier reports it from BOTH sides.
                        _pathrec = _read_chain_path_record(path)
                        if _pathrec is not None and _pathrec.get("genesis") != _genesis:
                            if _is_legitimate_rotation(path, _pathrec, _genesis, _gen_prev):
                                # Layer 37 rotation: the fresh live file starts
                                # with the rotation_link that binds to the tail
                                # we recorded out-of-tree. Re-anchor, don't accuse.
                                note_chain_rotation(path, link_hash=_genesis)
                            else:
                                rec["details"] = {
                                    **rec["details"],
                                    "_chain_replaced_from": str(_pathrec.get("genesis"))[:16],
                                }
                                try:
                                    import logging as _lg
                                    _lg.getLogger("corvin.audit").critical(
                                        "audit chain at this path was REPLACED (anchored genesis "
                                        "%s, file now starts at %s) — marker written into %s",
                                        str(_pathrec.get("genesis"))[:16], str(_genesis)[:16],
                                        event_type,
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                    # ADR-0232/0233: Store the initial tail hash to detect if the
                    # file was modified by another writer while we held the lock.
                    # This catches broken cross-process locks on Windows that allow
                    # concurrent writes, preventing hash-chain forks.
                    _prev_hash_at_lock_time = prev

                    # ADR-0132 LSAD: inject chain_dna BEFORE computing hash so
                    # the DNA is part of the hash-chain integrity guarantee.
                    try:
                        global _pending_seed_reset  # noqa: PLW0603
                        # Dual-context import: this module loads as the package
                        # `forge.forge.security_events` (tests) AND as a top-level
                        # `security_events` (adapter runtime — forge/forge on
                        # sys.path). A bare relative import raised ImportError in
                        # the top-level case, silently dropping DNA on a SEEDED
                        # chain → DNA-free records (FND-25 gap). Mirror the
                        # established try-relative-then-absolute pattern below.
                        try:
                            from .chain_dna import (  # type: ignore[import]
                                DNA_PREFIX_LEN,
                                derive_seed_free,
                                evolve as _dna_evolve,
                                last_dna_in_chain,
                            )
                        except ImportError:
                            from chain_dna import (  # type: ignore[import]
                                DNA_PREFIX_LEN,
                                derive_seed_free,
                                evolve as _dna_evolve,
                                last_dna_in_chain,
                            )
                        reset = _pending_seed_reset
                        _pending_seed_reset = None  # consume reset before any await
                        if reset is not None:
                            # License just loaded — create a visible seam by using
                            # the paid seed directly (not evolved from prior DNA).
                            new_dna = reset[:DNA_PREFIX_LEN]
                        else:
                            last_dna, _ = last_dna_in_chain(path)
                            if last_dna:
                                new_dna = _dna_evolve(last_dna, prev)[:DNA_PREFIX_LEN]
                            else:
                                # First LSAD event in an empty/legacy chain.
                                # Prefer: paid-tier > instance-seeded free-tier > public constant.
                                seed = _active_dna_seed or _instance_dna_seed or derive_seed_free()
                                new_dna = _dna_evolve(seed, prev)[:DNA_PREFIX_LEN] if prev else seed[:DNA_PREFIX_LEN]
                        rec["details"] = {**rec["details"], "chain_dna": new_dna}
                    except Exception as _dna_exc:  # noqa: BLE001
                        # DNA is best-effort and must NEVER block an audit write.
                        # BUT silently dropping it on a SEEDED (DNA-bearing) chain
                        # opens a DNA-free insertion lane (FND-25): an attacker who
                        # makes chain_dna unimportable on a fork could write
                        # DNA-less records that verify_chain_dna skips. So when DNA
                        # was expected, make the failure OBSERVABLE (the event is
                        # still written — availability over silence).
                        if _active_dna_seed or _instance_dna_seed:
                            try:
                                import logging as _lg
                                _lg.getLogger("corvin.audit").warning(
                                    "chain_dna injection failed on a seeded chain "
                                    "(%s) — record written WITHOUT DNA; a verify "
                                    "may report a DNA gap here", type(_dna_exc).__name__,
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    _canon = _canonical(rec).encode("utf-8")  # rec has no hash/mac yet
                    h = hashlib.sha256()
                    h.update(prev.encode("utf-8"))
                    h.update(b"\n")
                    h.update(_canon)
                    rec["hash"] = h.hexdigest()[:16]
                    # ADR-0137 M2: keyed MAC over the SAME canonical, under a key
                    # stored outside the audit dir. A writer who edits a record
                    # and recomputes `hash` cannot forge `mac` (no key) → the
                    # rehash is detected by verify_chain. Absent key → no mac
                    # (legacy hash-only behaviour preserved).
                    _ak = _anchor_key()
                    if _ak is not None:
                        rec["mac"] = hmac.new(
                            _ak, prev.encode("utf-8") + b"\n" + _canon,
                            hashlib.sha256,
                        ).hexdigest()[:16]
                        # R2-FND-04: record (out-of-tree) that MAC is active —
                        # host-wide AND per-chain — so a later full-strip of every
                        # `mac` field on THIS chain is detectable without
                        # false-positiving on chains that never carried a mac.
                        _mark_mac_active(chain_path=path, genesis=_genesis or rec["hash"])

                    # ADR-0153 M3 — additive instance attestation.
                    # Both fields are added AFTER hash/mac so they are NOT part of
                    # the chain integrity computation (they are out-of-band attestation,
                    # not chain state). Best-effort: any failure skips silently.
                    try:
                        # ADR-0215 F5: the dotted `from corvin_operator.bridges.shared
                        # import ...` primary attempt below can NEVER
                        # resolve (stdlib `operator` always shadows the
                        # repo's operator/ directory) — this whole block is
                        # best-effort already, so a self-contained
                        # sys.path insert (rather than relying on some
                        # other module having already done it) makes the
                        # bare import actually reliable instead of luck.
                        import sys as _sys
                        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
                        if _shared.is_dir() and str(_shared) not in _sys.path:
                            _sys.path.insert(0, str(_shared))
                        import instance_identity as _iid  # type: ignore[import]
                        _iid_str = _iid.get_instance_id()
                        _sig_payload = hashlib.sha256(
                            (
                                rec["event_type"]
                                + ":"
                                + str(int(rec["ts"]))
                                + ":"
                                + rec["hash"]
                            ).encode("utf-8")
                        ).digest()
                        _sig_b64 = _iid.sign_payload(_sig_payload)
                        rec["instance_id"] = _iid_str
                        rec["instance_sig"] = _sig_b64
                    except Exception:  # noqa: BLE001
                        # Signing is best-effort — never block the audit write.
                        try:
                            import logging as _lg
                            _lg.getLogger("corvin.audit").warning(
                                "instance_sig not added to %s — key unavailable or "
                                "instance_identity not importable", event_type,
                            )
                        except Exception:  # noqa: BLE001
                            pass

                try:
                    # ADR-0232/0233: Atomic fork-detection checkpoint — if the chain
                    # tail changed since we read it, the cross-process lock is broken
                    # and another writer appended while we held the lock. Re-read the
                    # actual latest hash and use it to avoid writing a fork. This is
                    # best-effort: a truly broken lock means both processes will fail,
                    # but at least one will use the correct prev_hash and restore chain
                    # continuity for subsequent writers.
                    if hash_chain:
                        current_tail = _last_hash(path)
                        if current_tail != _prev_hash_at_lock_time:
                            # File was modified while we held the lock — another
                            # writer broke the lock or the lock is non-functional.
                            # Update rec with the actual latest hash and continue
                            # (do not retry externally, keep this write atomic).
                            rec["prev_hash"] = current_tail
                            _canon = _canonical(rec).encode("utf-8")
                            h = hashlib.sha256()
                            h.update(current_tail.encode("utf-8"))
                            h.update(b"\n")
                            h.update(_canon)
                            rec["hash"] = h.hexdigest()[:16]
                            # Re-compute MAC if active (uses current_tail as seed)
                            _ak = _anchor_key()
                            if _ak is not None:
                                rec["mac"] = hmac.new(
                                    _ak, current_tail.encode("utf-8") + b"\n" + _canon,
                                    hashlib.sha256,
                                ).hexdigest()[:16]
                    # A previous writer that died mid-record (disk full: a short write
                    # leaves a partial line with no newline) must not swallow THIS
                    # record: appended behind it, both end up on one unparseable line
                    # and the new event is lost too (live chain, 2026-10-04: an
                    # aco.integrity_alert vanished behind a torn engine.span.end). We
                    # hold the exclusive lock, so an unterminated tail is a dead
                    # writer's. Start on a fresh line; the torn bytes stay untouched.
                    _lead = "\n" if _tail_unterminated(path) else ""
                    _line = _lead + json.dumps(rec, allow_nan=False) + "\n"
                    if os.name == "nt":
                        # Windows keeps the text-mode writer it always had
                        # (CRT newline handling); the truncate-on-failure
                        # append below is POSIX-only and untested there.
                        fh.write(_line)
                        fh.flush()
                        os.fsync(fh.fileno())
                    else:
                        _append_record_or_truncate(fh.fileno(), _line.encode("utf-8"))
                    if hash_chain:
                        # F-A12: the tail now lives out-of-tree too.
                        _record_chain_tail(path, rec["hash"], genesis=_genesis or rec["hash"])
                        # R2-A1/R2-A2: and so does the PATH-keyed identity of the
                        # chain that belongs here (genesis + tail + the length of
                        # the tolerated hash-less legacy prefix + whether this
                        # chain has ever carried a mac). Resolvable without the
                        # genesis, so a replaced/prepended file cannot hide by
                        # having no genesis-keyed marker.
                        _record_chain_path_state(
                            path,
                            genesis=_genesis or rec["hash"],
                            tail=rec["hash"],
                            legacy_prefix=_legacy_prefix,
                            mac="mac" in rec,
                        )
                except OSError as _werr:
                    # FND-03b: a failed audit write (full / read-only fs) was
                    # silently swallowed by best-effort callers, making lost
                    # evidence invisible — an attacker who induces a write
                    # failure could suppress a deny/block event undetected. Log
                    # it CRITICAL (logging only — NO recursion into write_event)
                    # then re-raise (contract preserved): the gated action /
                    # deny still happens, but the evidence-loss is now visible.
                    try:
                        import logging as _lg
                        _lg.getLogger("corvin.audit").critical(
                            "audit write FAILED for %s (%s) — event LOST, chain "
                            "evidence at risk", event_type, type(_werr).__name__,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    raise
            finally:
                _unlock_chain(fh)
    return rec


# ── ADR-0052 F3: audit_write_or_die + disk-headroom guard ────────────────

# Minimum free bytes required on the audit partition before a write is
# attempted. 50 MB is generous for daily log rotation but tight enough to
# catch a runaway flood before the FS fills completely.
AUDIT_HEADROOM_BYTES: int = 50 * 1024 * 1024   # 50 MB
AUDIT_HEADROOM_CRITICAL_BYTES: int = 25 * 1024 * 1024  # 25 MB — CRITICAL


class AuditChainFull(OSError):
    """Raised by ``audit_write_or_die`` when the audit partition is full.

    Callers MUST propagate this — they must NOT swallow it. CI static
    analysis enforces this: any ``except AuditChainFull`` that does not
    re-raise is a lint violation.
    """


def _check_disk_headroom(path: Path) -> None:
    """Raise ``AuditChainFull`` if the partition is below the headroom threshold.

    Also emits low-headroom WARNING / CRITICAL audit events (best-effort)
    so operators see the signal in ``voice-audit verify`` before the FS fills.
    """
    import shutil as _shutil

    try:
        free = _shutil.disk_usage(path.parent).free
    except OSError:
        return  # cannot stat the partition — do not block the write

    if free < AUDIT_HEADROOM_CRITICAL_BYTES:
        # Attempt a best-effort emit — if this fails too, we're truly full.
        try:
            write_event(
                path,
                "audit.disk_full_blocked",
                severity="CRITICAL",
                details={"free_bytes": free, "threshold_bytes": AUDIT_HEADROOM_CRITICAL_BYTES},
            )
        except OSError:
            pass
        raise AuditChainFull(
            f"audit partition critically low: {free} bytes free "
            f"(threshold {AUDIT_HEADROOM_CRITICAL_BYTES})"
        )

    if free < AUDIT_HEADROOM_BYTES:
        try:
            write_event(
                path,
                "audit.disk_headroom_low",
                severity="WARNING",
                details={"free_bytes": free, "threshold_bytes": AUDIT_HEADROOM_BYTES},
            )
        except OSError:
            pass


def audit_write_or_die(
    path: Path,
    event_type: str,
    *,
    severity: str | None = None,
    tool: str = "",
    run_id: str = "",
    details: dict | None = None,
    hash_chain: bool = True,
    ts: float | None = None,
) -> dict[str, Any]:
    """Write an audit event, raising ``AuditChainFull`` on disk failure.

    Drop-in replacement for ``write_event`` at callsites where the
    'audit-before-action' invariant must be enforced structurally.

    Contract: if this function returns without raising, the event is on
    disk and fsync'd. If it raises, the caller MUST abort the action.

    Callers MUST NOT catch ``AuditChainFull`` silently.
    """
    _check_disk_headroom(path)
    try:
        return write_event(
            path, event_type,
            severity=severity, tool=tool, run_id=run_id,
            details=details, hash_chain=hash_chain, ts=ts,
        )
    except OSError as exc:
        raise AuditChainFull(
            f"audit write failed for {event_type!r}: {exc}"
        ) from exc


def verify_chain(path: Path, *, initial_prev: str = "",
                 allow_missing_key: bool = False,
                 _resume: dict | None = None,
                 _state_out: dict | None = None) -> tuple[bool, list[dict]]:
    """Walk the audit file and verify hash-chain integrity.

    Returns ``(ok, problems)`` where ``problems`` is a list of dicts each
    naming the violation:

        {"line": 42, "issue": "tampered",
         "expected_hash": "...", "actual_hash": "..."}
        {"line": 43, "issue": "broken_chain",
         "expected_prev": "...", "actual_prev": "..."}
        {"line": 44, "issue": "invalid_json"}

    A record without a ``hash`` is admissible ONLY (F-A1) as a pre-chain legacy
    entry (before the first hash-bearing record) or as a
    ``audit.chain_gap_detected`` marker whose ``prev_hash`` equals the tail it
    was written after (and whose ``mac`` verifies when present / is required
    once the MAC epoch started). Any other hash-less record is reported as
    ``unchained_record``.

    Out-of-tree checks (beside the anchor key): ``tail_truncated`` when the
    recorded tail hash (F-A12) is neither the current tail nor a recent
    predecessor, and ``anchor_key_insecure_mode`` when a key file exists but
    was refused for group/other permission bits (F-A14).

    ``initial_prev`` (default ``""``) is the expected ``prev_hash`` of
    the first chain entry. Pass the previous segment's tail hash when
    verifying a rotated audit segment (ADR-0044 / Layer 37 cross-segment
    verification) so the first entry's ``prev_hash`` (typically that of
    an ``audit.rotation_link`` event) is checked against the cross-
    segment boundary rather than the legacy empty-string default.

    ``_resume`` / ``_state_out`` are the ADR-0640-R4 witness plumbing and are
    PRIVATE — every public caller (``voice-audit verify``, the daily
    ``verify --all`` unit, every test) gets an unconditional full walk. See
    :func:`verify_chain_incremental` for what a resume means and why it cannot
    hide a break. ``_state_out``, when given, is filled with the walk's end
    state (chain position, MAC-epoch flags, tail window, the LINE-NUMBERED
    problems found so far) — never with the current-state problems computed
    after the walk, which are recomputed on every verify.
    """
    if not path.exists():
        return True, []
    # ``allow_missing_key`` suppresses ONLY ``mac_unverifiable_key_absent`` (a
    # mac'd record checked on a host without the anchor key — legitimate for a
    # cross-host ``voice-audit verify``). It is an explicit argument, never an
    # environment read: the boot tripwire must not be relaxable by a service
    # environment variable (review 2026-11-05, SEC-12). A resumed walk (witness)
    # is always strict.
    _no_key_ok = bool(allow_missing_key) and _resume is None
    if _resume is None:
        problems: list[dict] = []
        prev = initial_prev
        chain_started = False
        # R2-FND-04/06: MAC-epoch + full-strip detection state.
        mac_required = False   # set once a mac'd record is seen under an available key
        mac_seen_count = 0     # total records carrying a mac field
        _nonlink_chained = 0   # chained records that are not a rotation link
        recent_hashes: collections.deque = collections.deque(maxlen=_TAIL_ANCHOR_WINDOW)
        line_no = 0
        start_off = 0
    else:
        # Resuming a walk whose PREFIX BYTES were just proven identical to the
        # ones that produced this state (``_read_chain_witness`` re-hashes them
        # before handing the state over). The restored values are exactly the
        # loop-carried state the prefix would have produced, so the suffix walk
        # below is bit-for-bit the continuation of a full walk.
        problems = [dict(pr) for pr in _resume["problems"]]
        prev = str(_resume["prev"])
        chain_started = bool(_resume["chain_started"])
        mac_required = bool(_resume["mac_required"])
        mac_seen_count = int(_resume["mac_seen_count"])
        _nonlink_chained = int(_resume["nonlink_chained"])
        recent_hashes = collections.deque(_resume["recent_hashes"],
                                          maxlen=_TAIL_ANCHOR_WINDOW)
        line_no = int(_resume["lines"])
        start_off = int(_resume["bytes"])
    consumed = start_off
    tail_complete = True   # False when the file ends mid-line (interrupted write)
    # Binary, not text: the resume seeks to a BYTE offset, which a TextIOWrapper
    # cookie cannot express. ``json.loads`` accepts bytes, and a line that is not
    # valid UTF-8 now reports ``invalid_json`` instead of raising out of verify.
    with path.open("rb") as fh:
        if start_off:
            fh.seek(start_off)
        for raw in fh:
            consumed += len(raw)
            tail_complete = raw.endswith(b"\n")
            line_no += 1
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                problems.append({"line": line_no, "issue": "invalid_json"})
                continue

            if not isinstance(rec, dict):
                # Syntactically valid JSON (json.loads succeeded) but not an
                # object — a bare number, null, bool, string, or list. Route
                # through the same "malformed line" reporting path as a
                # JSON decode error instead of falling through to `"hash"
                # not in rec`, which raises an uncaught TypeError for
                # int/None/bool (and silently mis-skips str/list, since
                # membership-testing a string or list never raises).
                problems.append({"line": line_no, "issue": "invalid_json"})
                continue

            if "hash" not in rec:
                if not chain_started and initial_prev == "":
                    # Legacy pre-chain prefix (written before hash chaining
                    # existed) — nothing to bind it to yet.
                    continue
                et = str(rec.get("event_type", ""))[:64]
                if et != CHAIN_GAP_EVENT:
                    problems.append({"line": line_no, "issue": "unchained_record",
                                     "event_type": et})
                    continue
                gap_prev = rec.get("prev_hash")
                if not isinstance(gap_prev, str) or gap_prev != prev:
                    problems.append({"line": line_no, "issue": "unchained_record",
                                     "event_type": et, "expected_prev": prev,
                                     "actual_prev": gap_prev if isinstance(gap_prev, str) else None})
                    continue
                _gap_canon = _canonical({k: v for k, v in rec.items()
                                         if k not in CHAIN_HASH_EXCLUDED_FIELDS}).encode("utf-8")
                _gak = _anchor_key()
                if "mac" in rec:
                    mac_seen_count += 1
                    if _gak is not None:
                        mac_required = True
                        _exp = hmac.new(_gak, prev.encode("utf-8") + b"\n" + _gap_canon,
                                        hashlib.sha256).hexdigest()[:16]
                        if not hmac.compare_digest(str(rec["mac"]), _exp):
                            problems.append({"line": line_no, "issue": "mac_tampered",
                                             "expected_mac": _exp, "actual_mac": rec["mac"]})
                    elif not _no_key_ok:
                        problems.append({"line": line_no, "issue": "mac_unverifiable_key_absent"})
                elif mac_required and _gak is not None:
                    problems.append({"line": line_no, "issue": "mac_missing"})
                continue  # a gap marker is not a link: prev stays

            chain_started = True
            recent_hashes.append(rec["hash"])
            if str(rec.get("event_type", "")) != "audit.rotation_link":
                _nonlink_chained += 1
            _d = rec.get("details")
            if isinstance(_d, dict) and _d.get("_tail_truncated_since"):
                # Writer-side truncation marker (F-A12): permanent, line-bound.
                problems.append({"line": line_no, "issue": "tail_truncated",
                                 "recorded_tail": str(_d["_tail_truncated_since"])[:16],
                                 "detail": "records deleted before this write"})
            if isinstance(_d, dict) and _d.get("_chain_replaced_from"):
                # Writer-side replacement marker (R2-A1): permanent, line-bound,
                # so the fact survives even if the out-of-tree record is later
                # re-anchored by a legitimate rotation.
                problems.append({"line": line_no, "issue": "chain_replaced",
                                 "anchored_genesis": str(_d["_chain_replaced_from"])[:16],
                                 "detail": "a chain replacement was recorded at this write"})
            actual_prev = rec.get("prev_hash", "")
            if actual_prev != prev:
                problems.append({
                    "line": line_no, "issue": "broken_chain",
                    "expected_prev": prev, "actual_prev": actual_prev,
                })

            # Recompute hash *with* the actual_prev so we localize tamper
            # to either the chain pointer or the record body. Exclusion set is
            # the single source of truth shared with CLAG (ADR-0137 M2 mac +
            # ADR-0153 M3 additive attestation, NOT part of chain integrity).
            check_rec = {k: v for k, v in rec.items()
                         if k not in CHAIN_HASH_EXCLUDED_FIELDS}
            _canon = _canonical(check_rec).encode("utf-8")
            h = hashlib.sha256()
            h.update(actual_prev.encode("utf-8"))
            h.update(b"\n")
            h.update(_canon)
            expected_hash = h.hexdigest()[:16]
            if rec["hash"] != expected_hash:
                problems.append({
                    "line": line_no, "issue": "tampered",
                    "expected_hash": expected_hash,
                    "actual_hash": rec["hash"],
                })
            # ADR-0137 M2 + R2-FND-04/06: external anchor with MANDATORY MAC
            # enforcement. `hash` is computed over the record WITHOUT `mac`, so
            # stripping `mac` leaves both the hash and the chain tail intact — a
            # silent downgrade to hash-only that defeats the anchor. Defences:
            #  * MAC-epoch: the first mac'd record (with key available) starts an
            #    epoch; EVERY later record must carry a mac (a stripped one →
            #    "mac_missing"). The legacy prefix before the first mac is exempt.
            #  * key-absent: a record that carries a mac but cannot be verified
            #    because the key is gone is a problem ("mac_unverifiable_key_absent")
            #    UNLESS the caller passed allow_missing_key=True (only the
            #    voice-audit cross-host CLI does; SEC-12).
            _ak = _anchor_key()
            if "mac" in rec:
                mac_seen_count += 1
                if _ak is not None:
                    mac_required = True  # epoch starts here
                    expected_mac = hmac.new(
                        _ak, actual_prev.encode("utf-8") + b"\n" + _canon,
                        hashlib.sha256,
                    ).hexdigest()[:16]
                    if not hmac.compare_digest(str(rec["mac"]), expected_mac):
                        problems.append({
                            "line": line_no, "issue": "mac_tampered",
                            "expected_mac": expected_mac,
                            "actual_mac": rec["mac"],
                        })
                elif not _no_key_ok:
                    problems.append({
                        "line": line_no, "issue": "mac_unverifiable_key_absent",
                    })
            else:
                # No mac on this record. If the epoch has started (a prior record
                # was mac'd under an available key), a missing mac here is a strip.
                if mac_required and _ak is not None:
                    problems.append({
                        "line": line_no, "issue": "mac_missing",
                    })
            # ADR-0153 M3 — optional Ed25519 instance_sig verification.
            # Only runs when _VERIFY_SIGS is True (set by voice-audit --verify-sigs).
            # Best-effort: import failures are surfaced as a problem entry so the
            # caller can report them without crashing the verification loop.
            if _VERIFY_SIGS and "instance_sig" in rec and "instance_id" in rec:
                try:
                    # ADR-0215 F5: same fix as the sibling block above — the
                    # dotted primary attempt can never resolve; use a
                    # self-contained sys.path insert instead of relying on
                    # another module to have already done it.
                    import sys as _sys
                    _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
                    if _shared.is_dir() and str(_shared) not in _sys.path:
                        _sys.path.insert(0, str(_shared))
                    import instance_identity as _iid  # type: ignore[import]
                    _sig_payload = hashlib.sha256(
                        (
                            str(rec.get("event_type", ""))
                            + ":"
                            + str(int(rec.get("ts", 0)))
                            + ":"
                            + str(rec["hash"])
                        ).encode("utf-8")
                    ).digest()
                    # Retrieve public key for the recorded instance_id. For the local
                    # instance we can load from instance_pubkey.pem; for foreign
                    # instance_ids (cross-host verify) we can't verify without their
                    # pubkey, so we skip with a note rather than failing closed.
                    local_iid = _iid.get_instance_id()
                    if rec["instance_id"] == local_iid:
                        _pubkey_b64 = _iid.get_instance_pubkey_b64()
                        _sig_ok = _iid.verify_instance_sig(
                            rec["instance_sig"], _sig_payload, _pubkey_b64
                        )
                        if not _sig_ok:
                            problems.append({
                                "line": line_no,
                                "issue": "instance_sig_invalid",
                                "instance_id_prefix": str(rec["instance_id"])[:8],
                            })
                    # else: foreign instance_id — pubkey not available locally, skip
                except Exception:  # noqa: BLE001
                    # Import or key-read failure — note it but don't break the loop
                    problems.append({
                        "line": line_no,
                        "issue": "instance_sig_verify_error",
                    })
            prev = rec["hash"]

    if _state_out is not None:
        # Snapshot BEFORE the current-state block below. Everything appended
        # from here on describes the chain as it is RIGHT NOW (an out-of-tree
        # anchor disagreeing with the file) and is recomputed on every verify;
        # baking it into a witness would let a stale fact outlive its cause.
        _state_out.update({
            "prev": prev,
            "chain_started": chain_started,
            "mac_required": mac_required,
            "mac_seen_count": mac_seen_count,
            "nonlink_chained": _nonlink_chained,
            "recent_hashes": list(recent_hashes),
            "lines": line_no,
            "bytes": consumed,
            "complete": tail_complete,
            "problems": [dict(pr) for pr in problems],
        })

    # R2-FND-04 + R3-02/R3-04 full-strip detection for the LIVE chain. The
    # earlier ts-gate (max_ts >= sentinel) was bypassable: the rehash-capable
    # attacker the MAC defends against can forge every record's `ts` to predate
    # the sentinel (ts is not MAC-covered), evading the detector. It is replaced
    # by a structural argument that needs no in-record signal:
    #   * The detector applies ONLY to the live chain (``audit.jsonl``). Sealed/
    #     rotated segments (``audit.<stamp>.jsonl``) are covered by the signed
    #     segment manifest's own full-strip detector (voice_audit, R3-03).
    #   * The gate is the PER-CHAIN marker, not the host-global sentinel. The
    #     host sentinel exists once ANY chain on the host wrote a mac, so gating
    #     on it false-positived on every other zero-mac chain — legacy chains AND
    #     fresh session chains that simply ran no mac-writing tool (incident
    #     2026-06-17: 20+ chains broke `verify --all`). `_chain_had_mac(path)` is
    #     true IFF THIS chain ever wrote a mac (out-of-tree marker beside the key,
    #     undeletable by an in-tree attacker), so a chain that never carried a mac
    #     is exempt while a chain that had a mac and now carries none is a genuine
    #     strip. No reliance on attacker-controlled in-record ts.
    # _no_key_ok is intentionally NOT consulted here (R3-04): it must suppress
    # ONLY the key-ABSENT diagnostic above, never the strip detector, which
    # already requires the key to be present.
    # R2-A1: the per-chain marker is keyed by the GENESIS, so a rewrite that
    # mints a NEW genesis has no marker and the detector above stayed silent —
    # which is precisely the whole-file-rewrite attack. Two genesis-independent
    # sources are consulted as well:
    #   * the PATH-keyed chain record (``chain_ids/<sha256(path)>``), which
    #     remembers that the chain living at this path carried a mac;
    #   * for the primary live layout (``<root>/global/forge/audit.jsonl``) the
    #     host sentinel ``audit_mac_active``. Restricted to that layout on
    #     purpose: gating every chain on the host-wide sentinel is what broke
    #     20+ legacy/session chains in incident 2026-06-17, and those chains are
    #     never at this path.
    _pathrec = None if _skip_out_of_tree_markers(path) else _read_chain_path_record(path)
    _genesis, _legacy_prefix, _gen_prev, _gen_mac = _chain_identity_ex(path)
    _rotated = bool(
        _pathrec is not None
        and _genesis
        and str(_pathrec.get("genesis") or "") != _genesis
        and _is_legitimate_rotation(path, _pathrec, _genesis, _gen_prev)
    )
    _is_live_chain = path.name == "audit.jsonl"
    _mac_expected = (
        _chain_had_mac(path)
        or bool(_pathrec and _pathrec.get("mac"))
        or (_is_primary_live_layout(path) and _mac_active_since() is not None)
    )
    # A chain that holds nothing but the ``audit.rotation_link`` a Layer 37
    # rotation just wrote is not a stripped chain: the sealer writes that record
    # by hand, without a mac, and the next real write_event re-establishes the
    # epoch. Requiring one non-link chained record (and skipping a recognised
    # rotation outright) keeps the widened detector off that legitimate window.
    if (_is_live_chain and chain_started and mac_seen_count == 0
            and _nonlink_chained > 0 and not _rotated
            and _anchor_key() is not None and _mac_expected):
        problems.append({"issue": "mac_stripped_chain",
                         "detail": "MAC active on this chain but it now carries no mac"})

    # R2-A1: a chain whose genesis is not the one anchored for this PATH was
    # replaced wholesale — recomputed hashes and stripped macs make such a file
    # self-consistent, so nothing INSIDE it can expose the swap. Only the
    # out-of-tree record can. A Layer 37 rotation is the one legitimate genesis
    # change and is recognised by its rotation_link binding to the recorded tail.
    if _pathrec is not None and chain_started:
        _anchored = str(_pathrec.get("genesis") or "")
        if _anchored and _genesis and _anchored != _genesis and not _rotated:
            problems.append({
                "issue": "chain_replaced", "anchored_genesis": _anchored[:16],
                "actual_genesis": str(_genesis)[:16],
                "detail": "the chain anchored at this path was replaced by a different one",
            })
        # R2-A2: records PREPENDED before the genesis. The pre-chain legacy
        # prefix is tolerated (chains predating hash chaining really have one),
        # but its length is a fact recorded when the chain was anchored — a
        # prefix that GREW was written by someone, and a hash-less record binds
        # to nothing, so it cannot be caught by the walk above.
        try:
            _anchored_prefix = int(_pathrec.get("legacy_prefix", 0))
        except (TypeError, ValueError):
            _anchored_prefix = 0
        if _legacy_prefix > _anchored_prefix:
            problems.append({
                "issue": "records_prepended", "expected_prefix": _anchored_prefix,
                "actual_prefix": _legacy_prefix,
                "detail": "hash-less records were inserted before the chain genesis",
            })

    # R3-A1: an UNANCHORED genesis is a LINE-LESS (current-state) problem.
    #
    # A chain's first chained record binds to ``initial_prev`` — "" for a live
    # chain, the previous segment's tail when a rotated segment is verified
    # cross-segment (ADR-0044). A genesis whose ``prev_hash`` is anything else
    # claims to continue a chain nobody vouched for. The ONE legitimate shape is
    # a Layer 37 rotation link, and that is now recognised by an out-of-tree fact
    # (``rotation_genesis`` written by note_chain_rotation under the rotation
    # lock, or the link's own anchor-key MAC), never by the record's shape.
    #
    # Reported WITHOUT a ``line`` on purpose. As a line-1 ``broken_chain`` this
    # was classified "historical" by ``tripwire.audit_chain_intact`` as soon as
    # the file grew past TAIL_RECORDS — a length the attacker chooses by padding
    # the forged file. Line-less problems describe the chain's CURRENT state and
    # block the boot regardless of file length.
    if (chain_started and _genesis and _gen_prev != initial_prev
            and not _skip_out_of_tree_markers(path)
            and not _rotation_link_authenticated(path, _pathrec, _genesis)):
        problems.append({
            "issue": "unanchored_genesis",
            "genesis": str(_genesis)[:16],
            "genesis_prev": str(_gen_prev)[:16],
            "detail": "the chain's first record continues a tail nothing vouches "
                      "for (no authenticated Layer 37 rotation link)",
        })
    # NOT a rule here: "the genesis carries a mac, therefore the chain can have
    # no legacy prefix". It reads well and is false — a legacy install really
    # does carry a hash-less prefix, and its FIRST chained record is written
    # today, hence mac'd (operator/forge/tests/test_tenant_migration_roundtrip.py
    # R5 is exactly that shape). The mac on the genesis dates the genesis, not
    # the prefix. The recorded prefix LENGTH above is the discriminator: it is
    # frozen when the chain is first anchored, and it lives beside the anchor
    # key where the in-tree attacker this defends against cannot reach it.

    # F-A12: compare the on-file tail against the out-of-tree tail anchor.
    # The anchor may lag the file by a few writes (a verify racing a writer)
    # or lead it (a write landed after our walk) — both benign. A recorded
    # tail that is neither the current tail, nor among the last
    # _TAIL_ANCHOR_WINDOW hashes, nor the file's tail right now, names a
    # record that is gone: the tail was truncated.
    if chain_started and not _skip_out_of_tree_markers(path):
        # Two recorded tails, same tolerance: the GENESIS-keyed anchor (F-A12)
        # and the PATH-keyed one (R2-A1). The second is what still answers when
        # the genesis itself was swapped, so truncation cannot be laundered by
        # rewriting the first record. Skipped right after a legitimate rotation,
        # where the recorded tail names the segment that was rotated away.
        _recorded_tails = {_read_chain_tail(path)}
        if _pathrec is not None and not _rotated:
            _recorded_tails.add(_pathrec.get("tail"))
        _file_tail = None
        for recorded in sorted(t for t in _recorded_tails if isinstance(t, str) and t):
            if recorded == prev or recorded in recent_hashes:
                continue
            if _file_tail is None:
                _file_tail = _last_hash(path)
            if recorded != _file_tail:
                problems.append({"issue": "tail_truncated",
                                 "recorded_tail": recorded, "actual_tail": prev})

    # F-A14: a present-but-refused anchor key is a broken anchor, not an
    # absent one — surface it so the boot tripwire fails closed.
    _rel_key = _anchor_key_env_relative()
    if _rel_key is not None:
        _anchor_key()  # emits the CRITICAL log once and records the refusal
        problems.append({"issue": "anchor_key_relative_path",
                         "detail": "CORVIN_AUDIT_ANCHOR_KEY is a relative path "
                                   f"({_rel_key!r}); set an absolute path"})
    elif _ANCHOR_KEY_REFUSED and _anchor_key_path().exists():
        problems.append({"issue": "anchor_key_insecure_mode",
                         "detail": f"anchor key refused ({_ANCHOR_KEY_REFUSED}); "
                                   f"chmod 600 {_anchor_key_path()}"})

    return len(problems) == 0, problems


def verify_chain_incremental(path: Path, *,
                             initial_prev: str = "") -> tuple[bool, list[dict], int]:
    """``(ok, problems, total_lines)`` — the SAME verdict as :func:`verify_chain`,
    with the already-proven prefix of an append-only chain not re-walked.

    ADR-0640 R4. Callers: the boot tripwire (``tripwire._verify_chain``) and,
    since ADR-2036, the recurring ACO integrity monitor
    (``integrity_monitor.check_audit_chain_integrity``), which re-parsed a
    187 MB chain up to 25x per heal cycle and stalled the console process.
    ``voice-audit verify`` / the daily ``verify --all`` unit keep calling
    :func:`verify_chain`, which is an unconditional full walk with no reliance on
    any witness — so a full, independent verification still happens on the
    operator's schedule regardless of what is on disk beside the anchor key.

    Why this cannot hide a break:

    * The witness is admitted only after the prefix bytes are re-hashed THIS
      CALL and match the recorded SHA-256. Any edit inside the prefix — with or
      without a rehash — changes the digest and forces a full walk.
    * A shorter file, a replaced file, a prepended file and a re-encoded file
      all fail the size or digest check the same way.
    * A missing, unreadable, malformed, version-mismatched or MAC-invalid
      witness, a rotated/absent/refused anchor key, a different ``initial_prev``
      or a witness written in the retired relaxed no-key mode all force a full
      walk. This path never relaxes ``mac_unverifiable_key_absent`` (SEC-12).
    * The memoised problems are the prefix's LINE-NUMBERED ones. Current-state
      problems (``tail_truncated``, ``chain_replaced``, ``records_prepended``,
      ``unanchored_genesis``, ``mac_stripped_chain``, ``anchor_key_insecure_mode``,
      ``anchor_key_relative_path``) are never memoised: :func:`verify_chain` recomputes them after every walk,
      resumed or not, from the out-of-tree anchors.
    """
    p = Path(path)
    if not p.exists():
        return True, [], 0
    witness, hasher = _read_chain_witness(p, initial_prev=initial_prev)
    state: dict = {}
    ok, problems = verify_chain(p, initial_prev=initial_prev,
                                _resume=witness, _state_out=state)
    if witness is not None and hasher is not None:
        # Extend the already-computed prefix digest with the suffix we just
        # walked, so the next witness costs no extra pass over the prefix.
        start = int(witness.get("bytes", 0))
        end = int(state.get("bytes", start))
        if end > start:
            try:
                with p.open("rb") as fh:
                    fh.seek(start)
                    remaining = end - start
                    while remaining > 0:
                        chunk = fh.read(min(1 << 20, remaining))
                        if not chunk:
                            hasher = None
                            break
                        remaining -= len(chunk)
                        hasher.update(chunk)
            except OSError:
                hasher = None
    else:
        hasher = None
    _write_chain_witness(p, state, initial_prev=initial_prev, hasher=hasher)
    return ok, problems, int(state.get("lines", 0))
