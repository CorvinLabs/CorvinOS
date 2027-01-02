"""Per-layer ErasureHandler implementations (Layer 36 follow-up).

Replaces the StubHandler chain shipped in M4 (ADR-0045) with real
purge logic per layer. Each handler interprets the L36 ``subject_id``
as its layer-native identifier:

* **L28 recall** — ``subject_id`` = ``chat_key`` (the recall.db key).
* **L33 artifacts** — ``subject_id`` = ``session_key`` (typically
  ``"<bridge>:<chat_key>"``); unpinned session artifacts are purged,
  pinned artifacts left in place pending operator ACK.
* **L7 skill-forge** — ``subject_id`` interpreted by the operator's
  identity-mapping (subject → workspace path). Stub for now;
  full implementation pending a documented user-scope-skill manifest.
* **L24 data-snapshot** — ``subject_id`` interpreted by the data-policy
  ``identity_field``; stub for now pending policy-schema extension.

Operators wire real handlers into the orchestrator via
``corvin_erasure.register_handler()`` (M4.5) so the CLI + console
route (M4.6) pick them up automatically.

Subject_id resolution policy:

  The handlers here treat ``subject_id`` as the layer-native key.
  When a deployment has a separate ``subject_id → chat_key`` mapping
  (e.g. via an operator-owned identity store), the operator builds
  a *bespoke* L16IdentityMappingHandler that converts subject_id to
  the layer-native form and re-registers each downstream handler
  with the resolved key. The DSB-checklist § 2.5 documents this.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import contextlib
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from erasure_orchestrator import (
    ErasureLayerResult,
    LayerStatus,
    ReasonCode,
)


# ── path resolution helpers ──────────────────────────────────────────


def _corvin_home() -> Path:
    env = os.environ.get("CORVIN_HOME") or os.environ.get("CORVIN_HOME")
    if env:
        return Path(env).expanduser()
    new = Path.home() / ".corvin"
    legacy = Path.home() / ".corvinOS"
    if new.is_dir():
        return new
    if legacy.is_dir():
        return legacy
    return new


def _tenant_global(tenant_id: str = "_default") -> Path:
    home = _corvin_home()
    new = home / "tenants" / tenant_id / "global"
    if new.is_dir() or not (home / "global").is_dir():
        return new
    return home / "global"  # legacy single-tenant layout


def _tenant_sessions(tenant_id: str = "_default") -> Path:
    home = _corvin_home()
    new = home / "tenants" / tenant_id / "sessions"
    if new.is_dir() or not (home / "sessions").is_dir():
        return new
    return home / "sessions"  # legacy single-tenant layout


def _session_subdir(tenant_id: str, subject_id: str) -> Path:
    """``<sessions>/<session_key>`` as the WRITER names it. POSIX: the raw key
    (unchanged). Windows: ':' is illegal in a path component, so the writer
    stores ``web:abc`` as ``web_abc`` - looking up the raw key would report a clean
    SKIPPED while the data survives an Art. 17 erasure."""
    base = _tenant_sessions(tenant_id)
    if os.name != "nt":
        return base / subject_id
    try:
        from corvin_operator.forge.forge.paths import safe_session_subdir  # noqa: PLC0415
        return safe_session_subdir(base, subject_id)
    except Exception:  # noqa: BLE001 - forge may not be importable here
        return base / subject_id.replace(":", "_")


def _tenant_workflow_runs(tenant_id: str = "_default") -> Path:
    """Resolve ``<tenant>/workflow_runs`` (ADR-0188 M5 paused-run checkpoints).

    Mirrors ``corvinOS.shared.paths.tenant_workflow_runs_dir`` (the resolver
    ``checkpoint.py`` itself uses) without importing across the repo-root
    boundary — same pattern as ``_tenant_global`` / ``_tenant_sessions``.
    """
    home = _corvin_home()
    new = home / "tenants" / tenant_id / "workflow_runs"
    if new.is_dir() or not (home / "workflow_runs").is_dir():
        return new
    return home / "workflow_runs"  # legacy single-tenant layout


# ── L28 recall handler ──────────────────────────────────────────────


@dataclass
class L28RecallHandler:
    """DELETE FROM turns WHERE chat_key = subject_id.

    The L28 recall.db indexes conversation turns by ``chat_key``;
    there is no separate user_id column. Operators with multiple
    pseudonymous identities per chat_key need to pre-resolve
    via an identity-mapping handler.

    Returns APPLIED when at least one row was deleted, SKIPPED when
    the chat_key wasn't in the table. Raises sqlite3.OperationalError
    on database failures (orchestrator captures + marks FAILED).
    """
    layer_id: str = "L28-recall"
    db_path: Path | None = None
    tenant_id: str = "_default"

    def _resolve_db(self) -> Path:
        if self.db_path is not None:
            return self.db_path
        return _tenant_global(self.tenant_id) / "memory" / "recall.db"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        db = self._resolve_db()
        if not db.exists():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason=f"recall.db not present at {db}",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        # closing(): ``with sqlite3.connect()`` only commits; an open handle
        # blocks deleting/replacing recall.db on Windows (WinError 32).
        with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
            # Two DELETEs: turns_fts is automatically updated by the
            # delete trigger declared in conversation_recall.py.
            cur = conn.execute(
                "DELETE FROM turns WHERE chat_key = ?",
                (subject_id,),
            )
            n = cur.rowcount
            conn.commit()

        # Emit per-layer audit confirmation (GDPR Art. 17 / Art. 30 evidence).
        # subject_id is NEVER logged — only the count and layer_id.
        # Best-effort: a failed audit write must not block the erasure result.
        try:
            _forge_root = Path(__file__).resolve().parent.parent.parent / "forge"
            import sys as _sys
            if str(_forge_root) not in _sys.path:
                _sys.path.insert(0, str(_forge_root))
            from forge.security_events import write_event as _w  # type: ignore
            _audit_path = _tenant_global(self.tenant_id) / "forge" / "audit.jsonl"
            _w(
                _audit_path,
                "memory.recall_purged",
                severity="WARNING",
                details={
                    "layer": "L28.1",
                    "count": max(n, 0),
                    "status": "applied" if n > 0 else "skipped",
                },
            )
        except Exception:  # noqa: BLE001
            pass  # audit is best-effort; never block erasure

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED if n > 0 else LayerStatus.SKIPPED,
            count=max(n, 0),
            reason=(f"deleted {n} turn(s) for chat_key={subject_id!r}"
                    if n > 0 else
                    f"no turns matched chat_key={subject_id!r}"),
            code=(ReasonCode.DELETED.value if n > 0
                  else ReasonCode.STORE_EMPTY.value),
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── L28.2 user-model handler ────────────────────────────────────────


@dataclass
class L28UserModelHandler:
    """Delete the user-model JSON file for each (channel, chat_key) pair
    that resolves from ``subject_id``.

    ``subject_id`` is treated as the bare ``chat_key`` (the same key used
    by ``L28RecallHandler``).  The handler walks every JSON file under
    ``<tenant>/global/memory/user_model/`` whose filename encodes a
    chat_key matching the subject.

    Returns APPLIED when at least one file was deleted, SKIPPED when no
    files matched, FAILED on an unhandled exception.

    Audit event: ``erasure.user_model_deleted`` (layer: L28.2) with
    ``subject_id`` and ``files_deleted`` count — no file paths, no model
    content.
    """
    layer_id: str = "L28.2-user-model"
    tenant_id: str = "_default"
    _audit_fn: Any = field(default=None, repr=False)

    def _user_model_dir(self) -> Path:
        return _tenant_global(self.tenant_id) / "memory" / "user_model"

    def _emit(self, subject_id: str, files_deleted: int) -> None:
        """Best-effort audit emit — never raises."""
        try:
            import sys as _sys
            import importlib as _il
            _shared = Path(__file__).resolve().parent
            if str(_shared) not in _sys.path:
                _sys.path.insert(0, str(_shared))
            _eo = _il.import_module("erasure_orchestrator")
            _audit = getattr(_eo, "_audit_writer", None)
            if _audit is None:
                # Try forge security_events directly
                _forge = Path(__file__).resolve().parent.parent.parent / "forge"
                if str(_forge) not in _sys.path:
                    _sys.path.insert(0, str(_forge))
                from forge.security_events import write_event as _w  # type: ignore
                _audit_path = _tenant_global(self.tenant_id) / "forge" / "audit.jsonl"
                # Pseudonymity: the subject is recorded as a sha256 prefix,
                # never raw (same rule as memory.recall_purged).
                import hashlib as _hl
                _w(_audit_path, "erasure.user_model_deleted",
                   details={"uid_hash": _hl.sha256(str(subject_id).encode("utf-8")).hexdigest()[:16],
                            "files_deleted": files_deleted, "layer": "L28.2"})
                return
            # If orchestrator has a writer injected use it; otherwise silent
        except Exception:  # noqa: BLE001
            pass

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        try:
            from user_model import forget as _um_forget  # local import avoids circular at module load  # noqa: E402
        except ImportError:
            try:
                import importlib as _il
                _um_forget = _il.import_module("user_model").forget
            except Exception:
                return ErasureLayerResult(
                    layer_id=self.layer_id,
                    status=LayerStatus.FAILED,
                    count=0,
                    reason="user_model module not importable",
                    code=ReasonCode.STORE_ERROR.value,
                    duration_ms=int((time.time() - t0) * 1000),
                )

        udir = self._user_model_dir()
        if not udir.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason=f"user_model dir not present at {udir}",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        # Walk every <channel>__<chat_key>.json; match on the chat_key component.
        # Filename encoding: _safe_token(channel) + "__" + _safe_token(chat_key)
        # subject_id = the raw chat_key (before safe-token); we compare both
        # the raw value and the safe-tokenised form.
        import re as _re
        _SAFE_RE = _re.compile(r"[^A-Za-z0-9._-]+")
        safe_subject = _SAFE_RE.sub("_", str(subject_id))[:128] or "_"

        files_deleted = 0
        try:
            for json_path in udir.glob("*.json"):
                stem = json_path.stem  # e.g. "discord__1234567890"
                if "__" not in stem:
                    continue
                # chat_key is everything after the last "__"
                _, chat_key_tok = stem.rsplit("__", 1)
                if chat_key_tok == safe_subject:
                    # Reconstruct channel from prefix
                    channel_tok = stem[: stem.rfind("__")]
                    # Call forget() to get audit + unlink
                    try:
                        _um_forget(channel_tok, subject_id,
                                   tenant_id=self.tenant_id)
                    except Exception:
                        # Fallback: direct unlink
                        try:
                            json_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    files_deleted += 1
        except Exception as exc:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.FAILED,
                count=files_deleted,
                reason=f"user_model purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        self._emit(subject_id, files_deleted)

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED if files_deleted > 0 else LayerStatus.SKIPPED,
            count=files_deleted,
            reason=(f"deleted {files_deleted} user-model file(s) for subject"
                    if files_deleted > 0
                    else f"no user-model files matched subject"),
            code=(ReasonCode.DELETED.value if files_deleted > 0
                  else ReasonCode.STORE_EMPTY.value),
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── L33 artifact handler ────────────────────────────────────────────


@dataclass
class L33ArtifactHandler:
    """Purge unpinned session artifacts for ``session_key=subject_id``.

    Session artifacts live under ``<tenant>/sessions/<session_key>/
    artifacts/``. Pinned artifacts (promoted to ``<global>/artifacts/``)
    are NOT touched — they require operator ACK because pin == "I
    deliberately wanted to preserve this".

    Returns:
      APPLIED  if any files were removed.
      SKIPPED  if the session dir doesn't exist OR was empty.
      FAILED   only on disk errors (orchestrator captures the raise).

    For the pinned-acknowledgement workflow, the operator runs
    ``corvin-erasure run <subject_id> --notes "pinned ack ok"`` and
    then deletes the pinned set manually via the console route;
    automating the pinned purge requires a separate ACK flow we
    deliberately leave out here.
    """
    layer_id: str = "L33-artifacts"
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        session_dir = _session_subdir(self.tenant_id, subject_id) / "artifacts"
        if not session_dir.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason=f"no session artifacts at {session_dir}",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        # Count + remove every file under the artifacts/ tree, then
        # remove the empty directories. The .manifest.jsonl + .manifest.lock
        # files are part of the artifact set and disappear with them.
        n_files = 0
        n_bytes = 0
        for path in session_dir.rglob("*"):
            if path.is_file():
                try:
                    n_bytes += path.stat().st_size
                except OSError:
                    pass
                path.unlink(missing_ok=True)
                n_files += 1
        # Remove empty directories bottom-up
        for path in sorted(session_dir.rglob("*"), reverse=True):
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass
        # Top-level artifacts/ dir itself
        try:
            session_dir.rmdir()
        except OSError:
            pass

        if n_files == 0:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason="session artifacts dir was empty",
                code=ReasonCode.STORE_EMPTY.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED,
            count=n_files,
            reason=f"removed {n_files} file(s) ({n_bytes} bytes); "
                   f"pinned artifacts under global/ untouched",
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── ACS / WDAT trace handler (ADR-0104/0109 + ADR-0127) ─────────────


@dataclass
class ACSTraceHandler:
    """Purge ACS run state + WDAT worker traces for ``session_key=subject_id``.

    GDPR Art. 17 + Art. 5 gap closure: ACS workers persist their instruction
    and output text (up to 8 KB each) to ``<tenant>/sessions/<session_key>/
    acs/runs/<run_id>/traces/<wid>.json[.enc]``, plus run state / manager
    decisions / datasource-context. With no ``CORVIN_WDAT_KEY`` these land in
    PLAINTEXT (mode 0600). They are real per-subject content and were not
    covered by any ErasureHandler — they survived ``corvin-erasure``. This
    handler deletes the entire ``acs/`` subtree for the subject's session.

    Returns APPLIED if anything was removed, SKIPPED if absent/empty.
    """
    layer_id: str = "ACS-traces"
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        acs_dir = _session_subdir(self.tenant_id, subject_id) / "acs"
        if not acs_dir.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason=f"no ACS traces at {acs_dir}",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        n_files = 0
        n_bytes = 0
        for path in acs_dir.rglob("*"):
            if path.is_file():
                try:
                    n_bytes += path.stat().st_size
                except OSError:
                    pass
                path.unlink(missing_ok=True)
                n_files += 1
        for path in sorted(acs_dir.rglob("*"), reverse=True):
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass
        try:
            acs_dir.rmdir()
        except OSError:
            pass
        if n_files == 0:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="ACS trace dir was empty",
                code=ReasonCode.STORE_EMPTY.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.APPLIED, count=n_files,
            reason=f"removed {n_files} ACS trace/run file(s) ({n_bytes} bytes)",
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


class ProjectsMetadataHandler:
    """L-projects (ADR-2321 Decision 13, REVIEW-0061 M10): the projects store has NO per-person key.

    ``<tenant_home>/projects/`` (registry, settings, picker history, import staging, export jobs) and the tenant's managed
    workspace belong to the tenant operator: console sessions carry no user identity, and project files are user-owned folders.
    An Art. 17 request therefore cannot select a subject's records out of it, so this handler deletes NOTHING and reports
    ``SKIPPED`` (never ``APPLIED``, which means "made changes"). It never deletes a project directory and never logs the subject
    id. Retiring a tenant is a documented manual list (docs/claude-ref/projects.md, "Retiring a tenant").
    """
    layer_id: str = "L-projects"
    tenant_id: str = "_default"
    NOTE = ("projects metadata carries no per-person key; project files are user-owned and outside Art. 17 automation "
            "\u2014 review them in the Projects panel")

    def __init__(self, tenant_id: str = "_default") -> None:
        self.tenant_id = tenant_id

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
            reason=self.NOTE, code=ReasonCode.NOT_ERASABLE.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── Web-chat handler (voice archive + turn log) ─────────────────────


@dataclass
class WebChatHandler:
    """Purge the web-chat session's voice archive and its turn log.

    ADR-0194 Phase 1 made the console keep the synthesised speech for every
    assistant reply at ``<tenant>/sessions/<session_key>/voice/<hash>.<ext>``
    (plus ``<hash>-fNN.<ext>`` read-aloud segments) so a turn keeps a replayable
    player. That audio is a spoken rendering of the whole conversation — the
    most directly re-identifiable form the reply takes — and NOTHING in the
    chain erased it: ``voice/`` is a SIBLING of ``artifacts/``, so
    L33ArtifactHandler never saw it, and ACSTraceHandler only owns ``acs/``. An
    Art. 17 run therefore reported APPLIED across every layer and wrote a
    successful erasure receipt into the hash-chained audit log while the audio
    survived untouched on disk. Two comments in the console asserted the
    opposite ("erased with the session"), which is true only of the
    delete-session route (which rmtree's the whole workdir), not of the
    orchestrator.

    The turn log ``<global>/web_chat/sessions/<sid>.turns.jsonl`` is orphaned by
    the exact same gap — it lives outside the session dir entirely — so it is
    purged here too rather than left for a second follow-up handler.

    The session META file ``<sid>.json`` in the SAME directory (written by
    chat_runtime._meta_path / _write_meta) is purged too: it carries the
    session ``title``, which the console derives from the user's FIRST chat
    message — i.e. verbatim user content, PII by construction. The first cut
    of this handler removed the turn log but left the meta file sitting right
    next to it, so an Art. 17 run reported APPLIED while the opening question
    survived on disk (found 2026-07-17). ``<sid>.json.tmp`` — _write_meta's
    atomic-rename staging name, left behind by a crash/ENOSPC mid-write — is
    swept for the same reason.

    Two more workdir siblings of ``voice/`` hold user content and are purged
    with the same pattern (adversarial round, 2026-07-17):

    * ``<workdir>/attachments/`` — raw user uploads (routes/chat.py
      ``upload_attachments``), the most literal PII in the whole session;
    * ``<workdir>/compute_inbox/`` — ``*_result.json`` notifications whose
      ``description`` field carries the user's task text verbatim (plus the
      ``processed/`` mirror _drain_compute_inbox moves them into).

    KNOWN GAP (deliberately NOT handled here): the engine's own conversation
    transcripts under ``~/.claude/projects/<slug>/*.jsonl`` also contain the
    session's content, but they belong to the engine installation, not the
    tenant store — erasing them needs a subject→slug mapping and an
    engine-agnostic contract, i.e. its own ADR. Do not silently widen this
    handler to reach into engine homes.

    ``subject_id`` is the session key as the console names it (``web:<sid>``);
    the turn log is keyed on the bare ``<sid>``.

    Returns APPLIED if anything was removed, SKIPPED if absent/empty.
    """
    layer_id: str = "web-chat"
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        targets: list[Path] = []

        # Ask the WRITER's own resolver where the dir is rather than re-deriving
        # the sanitising rule — a reader that disagrees with the writer is
        # exactly how audio gets orphaned, and this handler exists because of
        # that class of bug. (An earlier cut here guessed `.replace(":", "_")`,
        # which misses fs_safe_component's other rules: it also strips trailing
        # dots and guards Windows device names, so `web:abc.` is written to
        # `web_abc` and the guess would have looked for `web_abc.` and reported
        # a clean SKIPPED while the audio survived the erasure.)
        # Erasure must be THOROUGH, so try every plausible spelling rather than
        # the one this host would write today: the raw key, the writer's own
        # resolved name, and the ':'->'_' form. A dir can exist under a spelling
        # this host wouldn't produce — e.g. an archive written by a Windows
        # install and then read on POSIX (where safe_session_subdir is a no-op),
        # or a legacy dir. Missing one means a clean SKIPPED while the audio
        # survives an Art. 17 erasure, which is the bug this handler exists for.
        sessions = _tenant_sessions(self.tenant_id)
        names = {subject_id, subject_id.replace(":", "_")}
        try:
            from corvin_operator.forge.forge.paths import safe_session_subdir  # noqa: PLC0415
            names.add(safe_session_subdir(sessions, subject_id).name)
        except Exception:  # noqa: BLE001 — forge may not be importable here
            pass
        # voice/ (synthesised speech), attachments/ (raw user uploads),
        # compute_inbox/ (task-result notifications carrying the user's task
        # text in `description`, incl. the processed/ mirror), cel-briefs/
        # (ADR-0278 Layer B — full rendered context brief text, PII) — all
        # workdir siblings of artifacts/ that no other handler owns.
        purge_dirs: list[Path] = []
        for name in names:
            for sub in ("voice", "attachments", "compute_inbox", "cel-briefs"):
                d = sessions / name / sub
                if d.is_dir():
                    purge_dirs.append(d)
                    targets.extend(p for p in d.rglob("*") if p.is_file())

        # Turn log + session meta: `web:<sid>` -> `<sid>.turns.jsonl` /
        # `<sid>.json` under the global store. The meta file's `title` is
        # derived from the user's first message (PII); the `.json.tmp`
        # spelling is _write_meta's crash-orphaned staging file. Same
        # thoroughness rule as the voice dir above: try both the raw sid and
        # its ':'->'_' form in case a key ever carried a colon into the bare
        # sid (defensive — the console strips the `web:` prefix today).
        sid = subject_id.split(":", 1)[1] if ":" in subject_id else subject_id
        store = _tenant_global(self.tenant_id) / "web_chat" / "sessions"
        for sid_spelling in {sid, sid.replace(":", "_")}:
            for fname in (f"{sid_spelling}.turns.jsonl",
                          f"{sid_spelling}.json",
                          f"{sid_spelling}.json.tmp"):
                candidate = store / fname
                if candidate.is_file():
                    targets.append(candidate)

        if not targets:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason=(f"no web-chat user-content stores (voice/attachments/"
                        f"compute-inbox/turn-log/meta) for {subject_id}"),
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        n_files = 0
        n_bytes = 0
        for path in targets:
            try:
                n_bytes += path.stat().st_size
            except OSError:
                pass
            path.unlink(missing_ok=True)
            n_files += 1

        # Remove the emptied dirs, deepest-first so nested subdirs
        # (compute_inbox/processed/) fall before their parents.
        for d in purge_dirs:   # same dirs we purged from
            subdirs = sorted(
                (p for p in d.rglob("*") if p.is_dir()),
                key=lambda p: len(p.parts), reverse=True,
            )
            for sub in (*subdirs, d):
                try:
                    sub.rmdir()
                except OSError:
                    pass  # non-empty or absent — the files are what matter

        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.APPLIED, count=n_files,
            reason=(f"removed {n_files} web-chat file(s) (voice/attachments/"
                    f"compute-inbox/turn-log/meta, {n_bytes} bytes)"),
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── L7 skill-forge handler ──────────────────────────────────────────


@dataclass
class L7SkillForgeHandler:
    """GDPR Art. 17 erasure for user-scope skills (R4-F4).

    Until 2026-09-07 this returned ``SKIPPED / not_applicable`` without looking
    at the filesystem, while ``COVERED_DIRS`` claimed ``skill-forge`` and
    ``skills`` were covered — so a skill file named after the subject, or a
    registry entry naming them as its author, survived an erasure the
    orchestrator then reported as ``completed``. A claim backed by a permanent
    no-op is worse than no claim: it converts a documented gap into a passing
    coverage assertion.

    Roots: ``<tenant>/skill-forge``, ``<tenant>/skills``,
    ``<tenant>/global/skill-forge``, ``<tenant>/global/skills`` and
    ``<tenant>/_shared`` (the migrated ``~/.claude/skills`` copy). Attribution
    is the documented generic rule — see :func:`_purge_path`. ``skills_registry.json``
    and ``registry.yaml``-adjacent JSON registries are rewritten entry-wise, so
    one author's skills go without taking another's with them.
    """
    layer_id: str = "L7-skill-forge"
    tenant_id: str = "_default"

    def _roots(self) -> list[Path]:
        home = _tenant_home(self.tenant_id)
        # skills_packages (2026-11-05): the console's per-tenant packaged skills
        # (skill_forge_distribution_routes._packages_root) — same content as skills/.
        return [home / "skill-forge", home / "skills", home / "_shared",
                home / "skills_packages",
                _tenant_global(self.tenant_id) / "skill-forge",
                _tenant_global(self.tenant_id) / "skills"]

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        return _purge_roots(self.layer_id, self._roots(), subject_id,
                            store="user-scope skill", item="skill artefact")


# ── L24 data-snapshot handler ───────────────────────────────────────


@dataclass
class L24DataSnapshotHandler:
    """GDPR Art. 17 erasure for L24 large-data snapshots (R4-F4).

    Same defect as :class:`L7SkillForgeHandler`: ``COVERED_DIRS`` claimed
    ``global/data`` while this returned ``SKIPPED / not_applicable`` without a
    filesystem call, so a snapshot manifest naming the subject survived a
    ``completed`` erasure.

    Snapshots are PII-redacted at creation per the L24 design, so the leak
    vector is the manifest metadata — which is exactly what the generic
    attribution rule (:func:`_purge_path`) reaches: a manifest whose identity
    field is the subject, a snapshot directory named after them, or a registry
    entry keyed on them.
    """
    layer_id: str = "L24-data-snapshot"
    tenant_id: str = "_default"

    def _roots(self) -> list[Path]:
        return [_tenant_global(self.tenant_id) / "data"]

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        return _purge_roots(self.layer_id, self._roots(), subject_id,
                            store="data snapshot", item="snapshot record")


# ── Identity-mapping handler base class ──────────────────────────────


@dataclass
class IdentityMappingHandlerBase:
    """Base class for the operator's L16-identity-mapping handler.

    The corvin core does not own the subject_id → real-identity
    mapping — operators store it in their own DB / IAM / LDAP /
    spreadsheet. To plug it into L36, operators subclass this and
    implement ``purge``.

    The base class is registered by the orchestrator by default to
    record a visible TODO; operators override by registering their
    concrete handler via ``corvin_erasure.register_handler()``
    BEFORE the orchestrator picks it up.
    """
    layer_id: str = "L16-identity-mapping"
    reason: str = (
        "no concrete identity-mapping handler registered — audit chain "
        "pseudonyms cannot be unwound without this. Operators must "
        "subclass IdentityMappingHandlerBase and register the concrete "
        "handler via corvin_erasure.register_handler() before "
        "running corvin-erasure."
    )

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.SKIPPED,
            count=0,
            reason=self.reason,
            code=ReasonCode.NOT_APPLICABLE.value,
        )


def _unlink_with_sqlite_sidecars(path: "Path", *, wait_seconds: float = 2.0) -> None:
    """Delete ``path`` plus its SQLite ``-wal``/``-shm``/``-journal`` sidecars.

    The sidecars hold the not-yet-checkpointed copy of the very rows being
    erased (Art. 17), so leaving them behind after deleting the main file is a
    data leftover on every platform. On Windows an open connection (the social
    HTTP server keeps registry.db open for its lifetime) makes the unlink fail
    with WinError 32/5 where POSIX unlinks at once; a closing connection is
    waited for briefly, then the PermissionError propagates so the layer is
    reported FAILED rather than falsely APPLIED.
    """
    import time as _time  # noqa: PLC0415

    for suffix in ("-wal", "-shm", "-journal"):
        side = path.with_name(path.name + suffix)
        try:
            side.unlink(missing_ok=True)
        except PermissionError:
            pass  # still mapped by an open connection; removed with the db below
    deadline = _time.monotonic() + wait_seconds
    while True:
        try:
            path.unlink()
            break
        except PermissionError:
            if _time.monotonic() >= deadline:
                raise
            _time.sleep(0.05)
    for suffix in ("-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


# ── L39 social participation handler ────────────────────────────────


@dataclass
class L39SocialParticipationHandler:
    """GDPR Art. 17 erasure for L39 CorvinFed social data.

    Deletes ``posts.db`` (own + received posts), ``registry.db``
    (social graph), ``actor_keypair.json`` (Ed25519 private key),
    and ``actor.json`` (public actor document) for the given tenant.

    The ``subject_id`` is interpreted as the tenant_id. If the subject
    is leaving the federation, pass ``social.participation`` as the
    data class; the handler purges the entire social dir.

    Consent state (``consent.json``) is NOT deleted here — the
    ``social_consent.leave()`` call owns that before triggering erasure.
    """
    layer_id: str = "L39-social"
    tenant_id: str = "_default"

    def _social_dir(self) -> "Path":
        return _tenant_global(self.tenant_id) / "social"

    def purge(self, subject_id: str, request_id: str) -> "ErasureLayerResult":
        t0 = time.time()
        social_dir = self._social_dir()

        if not social_dir.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason="social dir not present",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        targets = [
            "posts.db",
            "registry.db",
            "actor_keypair.json",
            "actor.json",
        ]
        removed = 0
        for name in targets:
            p = social_dir / name
            if p.exists():
                _unlink_with_sqlite_sidecars(p)
                removed += 1

        # Remove empty social dir itself
        try:
            social_dir.rmdir()
        except OSError:
            pass

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED if removed > 0 else LayerStatus.SKIPPED,
            count=removed,
            reason=f"removed {removed} social artifact(s) for tenant {self.tenant_id!r}",
            code=(ReasonCode.DELETED.value if removed > 0
                  else ReasonCode.STORE_EMPTY.value),
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── L41 Grant handler ─────────────────────────────────────────────────


@dataclass
class L41GrantHandler:
    """GDPR Art. 17 erasure for L41 Social Capability Grants.

    On erasure of ``subject_id``:
    - Delete all grants where ``grantee_actor`` maps to the subject.
    - Delete all grants where ``grantor_actor`` maps to the subject
      (if the subject is the local tenant, this wipes the full grant store).

    ``subject_id`` is treated as the actor_id (e.g. ``@alice@other.instance``).
    For local-tenant erasure the caller must pass the tenant's actor_id.

    Grant audit events are NOT deleted — pseudonymisation via ``grant_id``
    is the ADR-0054 Art. 17 mechanism, consistent with L16 tamper-evidence.
    """

    layer_id: str = "L41-grants"
    tenant_id: str = "_default"

    def _grant_db_path(self) -> "Path":
        return _tenant_global(self.tenant_id) / "grants" / "grants.db"

    def purge(self, subject_id: str, request_id: str) -> "ErasureLayerResult":
        from grant_store import GrantStore  # local import avoids circular at module load

        t0 = time.time()
        db_path = self._grant_db_path()

        if not db_path.exists():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason="grant store not present",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        try:
            store = GrantStore(db_path)
            removed = store.purge_for_actor(subject_id)
        except Exception as exc:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.FAILED,
                count=0,
                reason=f"grant store purge failed: {type(exc).__name__}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED if removed > 0 else LayerStatus.SKIPPED,
            count=removed,
            reason=f"removed {removed} grant(s) for subject",
            code=(ReasonCode.DELETED.value if removed > 0
                  else ReasonCode.STORE_EMPTY.value),
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── L42 Org handler ──────────────────────────────────────────────────


@dataclass
class L42OrgHandler:
    """GDPR Art. 17 erasure for L42 CorvinOrg organisation data.

    On erasure of ``subject_id`` (treated as actor_id):

    * **As grantee / member**: remove the subject from all local orgs' member
      lists; revoke all endorsements where agent_actor_id == subject.
    * **As org itself** (subject_id == org handle or org actor_id): dissolve the
      entire org directory (hard delete). Emits ``org.dissolved`` audit event
      BEFORE rmtree (audit-first invariant, ADR-0055 §compliance).

    Org audit events are NOT deleted — pseudonymisation via ``org_handle``
    prefixes is the Art. 17 mechanism, consistent with L16 tamper-evidence.
    """

    layer_id: str = "L42-org"
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> "ErasureLayerResult":
        from org_store import OrgStore, list_org_handles, org_dir  # local import
        from audit import audit_event  # local import

        t0 = time.time()
        try:
            handles = list_org_handles(self.tenant_id)
        except Exception:
            handles = []

        if not handles:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason="no orgs present for tenant",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        total = 0
        failed = False

        for handle in handles:
            try:
                store = OrgStore(handle, self.tenant_id)
                actor_doc = store.get_actor() if store.actor_exists() else {}
                org_actor_id = actor_doc.get("id", "")

                # Case 1: subject IS this org (actor_id match or handle match)
                if subject_id in (handle, org_actor_id):
                    audit_event(
                        "org.dissolved",
                        details={
                            "org_handle": handle,
                            "reason": "erasure_request",
                            "request_id_prefix": request_id[:16],
                        },
                    )
                    total += store.dissolve()
                    continue

                # Case 2: subject is a member of this org
                if store.remove_member(subject_id):
                    total += 1

                # Case 3: subject is an affiliated agent — revoke endorsements
                for end in store.list_endorsements(include_revoked=False):
                    if end.get("agent_actor_id") == subject_id:
                        audit_event(
                            "org.agent_deaffiliated",
                            details={
                                "org_handle": handle,
                                "agent_prefix": subject_id[:16],
                                "endorsement_id": end.get("endorsement_id", ""),
                            },
                        )
                        store.revoke_endorsement(end["endorsement_id"])
                        total += 1

            except Exception:
                failed = True

        status = (
            LayerStatus.FAILED
            if failed and total == 0
            else LayerStatus.APPLIED
            if total > 0
            else LayerStatus.SKIPPED
        )
        code = (
            ReasonCode.STORE_ERROR.value
            if status == LayerStatus.FAILED
            else ReasonCode.DELETED.value
            if status == LayerStatus.APPLIED
            else ReasonCode.STORE_EMPTY.value
        )
        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=status,
            count=total,
            reason=f"org erasure: {total} record(s) removed across {len(handles)} org(s)",
            code=code,
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── workflow-checkpoint handler (ADR-0188 M5) ───────────────────────


@dataclass
class WorkflowCheckpointHandler:
    """GDPR Art. 17 erasure for paused Task-Engine workflow checkpoints.

    A human-in-the-loop workflow run (``ask_human``/``answer`` under
    ``orchestration.engine: chat``) is checkpointed to
    ``<tenant>/workflow_runs/<run_id>.json`` (see
    ``core/workflows/corvin_workflows/checkpoint.py::save()``) while it
    waits for a reply. That JSON file stores the raw ``chat_id`` /
    ``approver`` plus the *entire* ``inputs``/``state`` dict verbatim —
    arbitrary user-submitted content (e.g. an expense amount, an IT-ticket
    body). There is no TTL; the only prior removal path was the run
    reaching a terminal state (``checkpoint.delete()``, called by the
    runner on completion). A paused run can sit indefinitely, so without
    this handler an erasure request would silently miss it.

    ``subject_id`` is treated as the raw ``chat_id``/``approver`` string
    the bridge passed into ``checkpoint.save()`` — the same identifier
    ``L28RecallHandler`` matches against ``chat_key``.

    Matches and deletes both the canonical ``<run_id>.json`` checkpoint
    and any ``<run_id>.json.claimed`` sidecar left by an in-flight
    ``checkpoint.claim()`` (a resume racing the erasure request).
    """
    layer_id: str = "L-workflow-checkpoints"
    tenant_id: str = "_default"

    def _runs_dir(self) -> Path:
        return _tenant_workflow_runs(self.tenant_id)

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        runs_dir = self._runs_dir()
        if not runs_dir.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason=f"no workflow_runs dir at {runs_dir}",
                code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        removed = 0
        try:
            candidates = list(runs_dir.glob("*.json")) + list(
                runs_dir.glob("*.json.claimed")
            )
            for checkpoint_path in candidates:
                try:
                    payload = json.loads(
                        checkpoint_path.read_text(encoding="utf-8")
                    )
                except (json.JSONDecodeError, OSError):
                    continue
                if (
                    payload.get("chat_id") == subject_id
                    or payload.get("approver") == subject_id
                ):
                    checkpoint_path.unlink(missing_ok=True)
                    removed += 1
        except Exception as exc:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.FAILED,
                count=removed,
                reason=(
                    f"workflow checkpoint purge error: "
                    f"{type(exc).__name__}: {str(exc)[:200]}"
                ),
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        if removed == 0:
            return ErasureLayerResult(
                layer_id=self.layer_id,
                status=LayerStatus.SKIPPED,
                count=0,
                reason="no paused workflow checkpoints matched subject",
                code=ReasonCode.STORE_EMPTY.value,
                duration_ms=int((time.time() - t0) * 1000),
            )

        return ErasureLayerResult(
            layer_id=self.layer_id,
            status=LayerStatus.APPLIED,
            count=removed,
            reason=f"removed {removed} paused workflow checkpoint(s) for subject",
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


@dataclass
class PersonalKbHandler:
    """L-personal-kb (ADR-2326 item 9): the per-owner encrypted personal knowledge base.

    A thin bridge to ``core.personal_kb.erasure.PersonalKbHandler``, which resolves only a bound
    ``channel:uid`` or a bare uid (never an owner id, a handle or a ``pkb:`` value) and erases by
    crypto-shredding. A failed import is a FAILED result, never a silent skip.
    """
    layer_id: str = "L-personal-kb"
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        try:
            repo = Path(__file__).resolve().parents[3]
            if str(repo) not in sys.path:
                sys.path.insert(0, str(repo))
            from core.personal_kb.erasure import PersonalKbHandler as _Impl  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                                      reason=f"personal_kb import failed: {type(exc).__name__}",
                                      code=ReasonCode.STORE_ERROR.value,
                                      duration_ms=int((time.time() - t0) * 1000))
        return _Impl(tenant_id=self.tenant_id).purge(subject_id, request_id)


def _tenant_home(tenant_id: str = "_default") -> Path:
    return _corvin_home() / "tenants" / tenant_id


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


#: Keys under which a stored record names its data subject. A file/record is
#: attributed to ``subject_id`` when any of these equals it (exact match).
#:
#: R2-A7: this list IS the attribution rule, so a key missing from it is a
#: record that survives an Art. 17 erasure while the orchestrator reports
#: COMPLETED — the worst possible combination, because the operator has a
#: signed record saying the data is gone. The review found the subject sitting
#: under ``speaker`` in transcript-shaped stores and surviving. Widened to every
#: spelling the repo's writers actually use for "the person this is about";
#: adding a key here is cheap and the failure mode of omitting one is silent.
_SUBJECT_KEYS: tuple[str, ...] = (
    "user_id", "uid", "subject_id", "chat_key", "chat_id", "session_id",
    "source_session_id", "dest_session_id", "requester", "approver", "owner",
    # R2-A7 additions — transcript / authorship / actor spellings.
    "speaker", "author", "actor", "actor_id", "sender", "from_user",
    "created_by", "requested_by", "participant", "user", "username",
    "account_id", "owner_id", "session_key", "subject",
    # 2026-11-05: the feedback portal's only identity field (core/feedback).
    "user_email",
)


#: Filename of the infinite-session snapshot index (mirrors
#: ``core.infinite_session.event_store.INDEX_FILE`` without importing across the
#: repo-root boundary, the same way ``_tenant_global`` mirrors the resolver).
INDEX_FILE = "index.json"

#: Audit event marking a LAWFUL discontinuity in a snapshot chain: an Art. 17
#: erasure removed entries, so the ``seq`` sequence has a gap on purpose.
CHAIN_SEAM_EVENT = "erasure.chain_seam"


def _record_chain_seam(*, tenant_id: str, request_id: str, task_id: str,
                       dropped: list) -> None:
    """Record that an erasure created a seq gap in a snapshot chain (R2-A7).

    Without this the gap is reported by ``verify_snapshot_chain`` as
    "Chain gap at seq N" — the same message a tamper produces. Content-free:
    counts and sequence numbers only, never the subject id (that is exactly the
    identifier the erasure removed, so writing it into an append-only chain
    would undo the erasure).
    """
    try:
        from audit import audit_event  # type: ignore[import-not-found]
    except ImportError:
        return
    try:
        seqs = sorted(int(s) for s in dropped)
    except (TypeError, ValueError):
        seqs = []
    try:
        audit_event(
            CHAIN_SEAM_EVENT,
            details={
                "request_id": request_id,
                "task_id": str(task_id)[:128],
                "removed_count": len(dropped),
                "first_seq": seqs[0] if seqs else 0,
                "last_seq": seqs[-1] if seqs else 0,
                "reason": "gdpr_art17_erasure",
                "tenant_id": tenant_id,
            },
            tenant_id=tenant_id,
        )
    except Exception:  # noqa: BLE001 — the erasure must not fail on its own record
        pass


def _rewrite_held_in_place(fh: Any, text: str) -> None:
    """Windows: rewrite a file THROUGH the handle that holds its writer lock.

    ``os.replace`` (and ``unlink``) onto a file that is still open fails on
    Windows (WinError 5/32: Python opens without FILE_SHARE_DELETE), and the
    session-ledger purge must keep the writer's lock open across the rewrite.
    Truncate + write + fsync on the held fd instead; the writer's inode re-check
    sees the same file and appends after the rewritten content.
    """
    fh.flush()
    fd = fh.fileno()
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    data = text.encode("utf-8", "surrogateescape")
    while data:
        data = data[os.write(fd, data):]
    os.fsync(fd)


def _atomic_replace_text(target: Path, text: str) -> None:
    """Crash-atomic rewrite of ``target`` (R3 follow-up).

    Every entry-wise rewrite in this module (JSONL line filters, the
    infinite-session ``index.json``) was ``tmp.write_text(...)`` + ``os.replace``.
    ``os.replace`` makes the NAME swap atomic, but nothing had flushed the tmp
    file's bytes: a crash between the write and the writeback leaves the new name
    pointing at a truncated or zero-length file, and an erasure that half-rewrote
    a snapshot index is indistinguishable from tampering (``verify_snapshot_chain``
    reports a chain gap either way). The tmp name was also FIXED
    (``index.json.erasing``), so two erasures running at once clobbered each
    other's staging file.

    Sequence: unique tmp → write → ``fsync`` the file → ``os.replace`` → ``fsync``
    the DIRECTORY (so the rename itself is durable). The directory fsync is
    best-effort: it fails on filesystems that refuse an O_RDONLY fsync of a
    directory, and there the rename durability is the filesystem's own guarantee.
    """
    # A fresh, unpredictable temp (O_EXCL via mkstemp): a fixed name opened
    # with O_CREAT|O_TRUNC follows a planted symlink (review R6-1).
    import tempfile as _tempfile  # noqa: PLC0415
    _fd, _tmp_name = _tempfile.mkstemp(prefix=f".{target.name}.", suffix=".erasing",
                                       dir=str(target.parent))
    os.close(_fd)
    tmp = Path(_tmp_name)
    # Keep the target's mode: a private store (the session ledger is 0600)
    # must not come back at the process umask after an erasure (review R5-6).
    try:
        mode = target.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
        os.fchmod(fd, mode)
        with open(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        dfd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:  # pragma: no cover - platform dependent
        pass


#: Characters that separate an identifier from the rest of a filename. A subject
#: id may itself contain ``.``, ``:``, ``_`` and ``-`` (``_SUBJECT_ID_RE``), so a
#: bare substring test would let ``u1`` match ``u12``. The id must sit between
#: these separators — or be the whole stem — to count.
_NAME_SEPARATORS = "._-:@ "


def _name_names_subject(name: str, subject_id: str) -> bool:
    """True when a FILE OR DIRECTORY NAME attributes it to ``subject_id``.

    The follow-up this closes: erasure attributed a path either by a DIRECTORY
    named exactly after the subject or by a JSON/JSONL PAYLOAD naming it under a
    known identity key. A file whose only mention of the subject is its own NAME
    — ``<subject>.json``, ``snapshot_<subject>.jsonl``, ``<subject>-profile.json``
    — matched neither, so it survived an erasure the orchestrator then reported
    as COMPLETED. A filename is personal data exactly like a payload field.

    Token-bounded, never a bare substring: the id must be the whole name, the
    whole stem, or a run delimited by :data:`_NAME_SEPARATORS`. Over-matching
    here deletes ANOTHER subject's data, which is its own Art. 5 breach.
    """
    if not subject_id or not name:
        return False
    if name == subject_id:
        return True
    idx = 0
    while True:
        idx = name.find(subject_id, idx)
        if idx < 0:
            return False
        before_ok = idx == 0 or name[idx - 1] in _NAME_SEPARATORS
        after = idx + len(subject_id)
        after_ok = after == len(name) or name[after] in _NAME_SEPARATORS
        if before_ok and after_ok:
            return True
        idx += 1


def _subject_value_forms(subject_id: str) -> frozenset[str]:
    """The spellings under which a store can hold ``subject_id`` as a VALUE.

    Review 2026-11-19 (SEC-5): stores written by the adapter key a chat by its
    directory form (``session_state.safe_chat_key`` - every non-alphanumeric
    character replaced by ``_``, cut at 64), so a WhatsApp JID
    ``49151...@s.whatsapp.net`` is on disk as ``49151____s_whatsapp_net``. An
    exact-match comparison against the raw id found none of those records and
    the erasure reported COMPLETED. The directory form is added only when it
    differs from the raw id; an id that is already alphanumeric keeps exactly
    one form.

    The safe form is LOSSY (two different ids can share it), so
    :func:`_mentions_subject` compares it only under :data:`_SAFE_FORM_KEYS`.
    """
    forms = {subject_id}
    try:
        safe = _ledger_safe_key(subject_id)
    except Exception:  # noqa: BLE001
        safe = ""
    if safe and safe != "anon":
        forms.add(safe)
    return frozenset(forms)


#: Round 2 (R2-SEC-7): keys whose stored value is demonstrably the adapter's
#: DIRECTORY form of a chat id (``session_state.safe_chat_key``). Only under these
#: is the safe form of the subject compared. Under every other identity key
#: (``user``, ``owner``, ``author`` ...) the stores hold the id as the channel gave
#: it, and the safe form is lossy: ``john.doe`` and ``john_doe`` both fold to
#: ``john_doe``, so comparing it there erased ANOTHER person's records
#: (``{"user": "john_doe"}`` matched an erasure of ``john.doe``) - an Art. 5
#: breach committed by the Art. 17 path.
_SAFE_FORM_KEYS: frozenset[str] = frozenset({"chat_key", "session_key"})


#: R3-SEC-6: per-thread count of records that carried ONLY the lossy directory
#: form of the subject under a :data:`_SAFE_FORM_KEYS` key and were therefore
#: left in place. The orchestrator resets it before each handler and reports a
#: non-zero count as ``SKIPPED / not_erasable`` for that layer.
_SAFE_FORM_STATE = threading.local()


def reset_ambiguous_safe_form_count() -> None:
    _SAFE_FORM_STATE.count = 0


def ambiguous_safe_form_count() -> int:
    return int(getattr(_SAFE_FORM_STATE, "count", 0))


def _carries_raw_subject(obj: Any, subject_id: str, depth: int = 0) -> bool:
    """True when *subject_id* appears verbatim as a string value under ANY key."""
    if depth > 8:
        return False
    if isinstance(obj, str):
        return obj == subject_id
    if isinstance(obj, dict):
        return any(_carries_raw_subject(v, subject_id, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_carries_raw_subject(v, subject_id, depth + 1) for v in obj)
    return False


def _exact_or_safe_mention(obj: Any, subject_id: str, forms: "frozenset[str]",
                           depth: int = 0) -> "tuple[bool, bool]":
    """``(exact, safe_only)``: an identity key holds the raw id / only its
    directory form somewhere in *obj*."""
    if depth > 8:
        return False, False
    safe_only = False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _SUBJECT_KEYS and isinstance(v, str):
                if v == subject_id:
                    return True, safe_only
                if k in _SAFE_FORM_KEYS and v in forms:
                    safe_only = True
                    continue
            exact, safe = _exact_or_safe_mention(v, subject_id, forms, depth + 1)
            if exact:
                return True, safe_only
            safe_only = safe_only or safe
    elif isinstance(obj, list):
        for v in obj:
            exact, safe = _exact_or_safe_mention(v, subject_id, forms, depth + 1)
            if exact:
                return True, safe_only
            safe_only = safe_only or safe
    return False, safe_only


def _mentions_subject(obj: Any, subject_id: str, depth: int = 0,
                      _forms: "frozenset[str] | None" = None) -> bool:
    """True when the record *obj* is attributable to ``subject_id``.

    R3-SEC-6: restricting the directory form to :data:`_SAFE_FORM_KEYS` was
    not enough - under those very keys ``{"chat_key": "john_doe"}`` still
    matched an erasure of ``john.doe``, although it is just as likely the
    record of the person whose id IS ``john_doe``. A directory-form match is
    now accepted only when the same record also carries the raw id verbatim
    (under any key - ``jid``, ``raw_chat_id``, ``from`` ...), which is the one
    thing the folded form cannot fake. A record that has only the folded form
    is left in place and counted (:func:`ambiguous_safe_form_count`) so the
    layer reports ``not_erasable`` instead of deleting on a guess or claiming
    a clean result.
    """
    forms = _forms if _forms is not None else _subject_value_forms(subject_id)
    exact, safe_only = _exact_or_safe_mention(obj, subject_id, forms, depth)
    if exact:
        return True
    if safe_only:
        if _carries_raw_subject(obj, subject_id):
            return True
        _SAFE_FORM_STATE.count = ambiguous_safe_form_count() + 1
    return False


@dataclass
class LearningEventHandler:
    """GDPR Art. 17 erasure for the ADR-0314 learning layer (F-A9).

    Covers ``<tenant>/learning/`` — the date-partitioned learning event store
    (``EventStore.erase_user_events``: every partition is rewritten atomically
    and receives a counts-only tombstone; the erasure is audited on the core
    chain) plus any JSONL side store under ``learning/`` whose records name the
    subject. ``core/learning/erasure_handler.py`` /
    ``gdpr_erasure_coordinator.py`` existed but were reachable from NO erasure
    entry point (zero importers) — this handler is the bridge into the
    orchestrator's chain.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-learning"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "learning"
        if not root.is_dir():
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="learning store absent", code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        erased = 0
        try:
            import asyncio
            import sys as _sys
            _repo = Path(__file__).resolve().parents[3]
            if str(_repo) not in _sys.path:
                _sys.path.append(str(_repo))
            from core.learning.event_persistence import EventStore  # type: ignore

            store = EventStore(self.tenant_id)
            coro = store.erase_user_events(tenant_id=self.tenant_id, user_id=subject_id)
            try:
                asyncio.get_running_loop()
                running = True
            except RuntimeError:
                running = False
            if running:
                import concurrent.futures as _cf
                with _cf.ThreadPoolExecutor(max_workers=1) as ex:
                    erased += int(ex.submit(asyncio.run, coro).result())
            else:
                erased += int(asyncio.run(coro))
            # ADR-0534 gate ledgers (learning/feedback_gate/): their lines are keyed by
            # source_key = sha256(tenant, producer) - unsalted, so recomputable from the
            # subject's id and personal data. Removed under the gate's own locks
            # (review 2026-11-05, LRN-24).
            from core.learning.feedback_gate import erase_producer  # type: ignore

            erased += erase_producer(root.parent, self.tenant_id, subject_id)
            # Side stores (decisions / outcomes / profiles / live experiments):
            # JSONL records naming the subject are removed in place (atomic).
            events_dir = root / "events"
            for f in sorted(root.rglob("*.jsonl")):
                if events_dir in f.parents:
                    continue  # handled by EventStore above (tombstoned)
                kept: list[str] = []
                removed = 0
                for line in f.read_text(encoding="utf-8").splitlines():
                    rec = None
                    if line.strip():
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            rec = None
                    if rec is not None and _mentions_subject(rec, subject_id):
                        removed += 1
                        continue
                    kept.append(line)
                if removed:
                    _atomic_replace_text(f, "\n".join(kept) + ("\n" if kept else ""))
                    erased += removed
        except Exception as exc:  # noqa: BLE001 — genuine infra failure → FAILED
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=erased,
                reason=f"learning purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        if erased == 0:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="no learning records matched subject", code=ReasonCode.STORE_EMPTY.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.APPLIED, count=erased,
            reason=f"erased {erased} learning record(s) for subject",
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


@dataclass
class TokenMetricsHandler:
    """GDPR Art. 17 for the ADR-0365 token-metrics database
    (``<tenant>/learning/token_metrics.db``, review 2026-11-05 LRN-14).

    A SQLite table: the JSON/JSONL rules of :class:`LearningEventHandler` and the
    generic sweep never look inside it. Rows naming the subject as their user or
    their console session are deleted; ``subject_id == tenant_id`` deletes them all.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-token-metrics"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        db_file = _tenant_home(self.tenant_id) / "learning" / "token_metrics.db"
        if not db_file.is_file():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="token metrics store absent",
                           empty_reason="", applied_reason="")
        try:
            import sys as _sys
            _repo = Path(__file__).resolve().parents[3]
            if str(_repo) not in _sys.path:
                _sys.path.append(str(_repo))
            from core.learning.token_metrics_db import TokenMetricsDB  # type: ignore

            removed = TokenMetricsDB(db_file).erase_subject(self.tenant_id, subject_id)
        except Exception as exc:  # noqa: BLE001 — genuine infra failure → FAILED
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"token metrics purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no token metrics rows matched subject",
                       applied_reason="erased {n} token metrics row(s) for subject")


@dataclass
class InfiniteSessionHandler:
    """GDPR Art. 17 erasure for infinite-session state (F-A9).

    Covers ``<tenant>/infinite_session/`` (phase snapshots, rollback WAL/log,
    drift history, session bridges, verification logs) and ``<tenant>/sessions/
    <subject>/checkpoints``. State is keyed by ``task_id``, not by person, so a
    file is attributed to the subject when (a) its task/session directory is
    named after the subject, (b) its own FILENAME names the subject
    (:func:`_name_names_subject` — a file called ``<subject>.json`` or
    ``snapshot_<subject>.jsonl`` is that person's data even when its payload
    never repeats the id, and it used to survive a COMPLETED erasure), or (c) its
    JSON payload names the subject under a known identity key (``session_id``,
    ``user_id``, ``chat_key`` …).
    """
    tenant_id: str = "_default"
    layer_id: str = "L-infinite-session"

    def _roots(self) -> list[Path]:
        home = _tenant_home(self.tenant_id)
        return [home / "infinite_session", home / "sessions" / self.tenant_id / "checkpoints"]

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        home = _tenant_home(self.tenant_id)
        roots = [home / "infinite_session", home / "sessions"]
        if not any(r.is_dir() for r in roots):
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="infinite-session store absent", code=ReasonCode.STORE_ABSENT.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        removed = 0
        try:
            import shutil
            # (a) directories named after the subject (task_id / session_id == subject)
            for r in roots:
                if not r.is_dir():
                    continue
                for d in list(r.rglob("*")):
                    if not _name_names_subject(d.name, subject_id):
                        continue
                    if d.is_dir():
                        shutil.rmtree(d, ignore_errors=False)
                        removed += 1
                    elif d.is_file() and d.name != INDEX_FILE:
                        # A file whose NAME names the subject is that subject's
                        # data even when its payload does not repeat the id.
                        d.unlink()
                        removed += 1
            # (b) JSON/JSONL files under infinite_session/ whose payload names the subject
            isr = home / "infinite_session"
            if isr.is_dir():
                for f in sorted(isr.rglob("*")):
                    if not f.is_file() or f.suffix not in (".json", ".jsonl"):
                        continue
                    # The snapshot index names every snapshot of the task, so it
                    # mentions the subject and this sweep would DELETE it —
                    # taking the surviving subjects' entries with it. It has its
                    # own pass below, which rewrites it entry-wise and records
                    # the resulting seq seam.
                    if f.name == INDEX_FILE:
                        continue
                    if f.suffix == ".json":
                        if _mentions_subject(_load_json(f), subject_id):
                            f.unlink()
                            removed += 1
                        continue
                    kept: list[str] = []
                    hit = 0
                    for line in f.read_text(encoding="utf-8").splitlines():
                        rec = None
                        if line.strip():
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                rec = None
                        if rec is not None and _mentions_subject(rec, subject_id):
                            hit += 1
                            continue
                        kept.append(line)
                    if hit:
                        _atomic_replace_text(f, "\n".join(kept) + ("\n" if kept else ""))
                        removed += hit
                # R2-A7: index.json is the snapshot CHAIN's index — an ordered
                # list of SnapshotMetadata with a contiguous ``seq`` that
                # ``EventStore.verify_snapshot_chain`` checks. Two defects here:
                #
                #  * it filtered on ``m["path"]``, but the metadata key is
                #    ``file_path`` — so nothing was ever dropped and the index
                #    kept naming snapshots that had just been deleted. Every
                #    later read of that task failed on a missing file, and the
                #    subject's task/phase ids stayed on disk IN the index, which
                #    is itself personal data the erasure was meant to remove.
                #  * even done correctly, removing entries leaves a ``seq`` gap,
                #    which verify reports as "Chain gap" — indistinguishable
                #    from tampering. An erasure is a LAWFUL discontinuity, so it
                #    is recorded as a seam rather than left to look like damage.
                for idx in isr.rglob(INDEX_FILE):
                    data = _load_json(idx)
                    if not isinstance(data, list):
                        continue
                    live = []
                    dropped_seqs: list[int] = []
                    for m in data:
                        if not isinstance(m, dict):
                            live.append(m)
                            continue
                        fp = m.get("file_path") or m.get("path")
                        gone = isinstance(fp, str) and fp and not Path(fp).exists()
                        if gone or _mentions_subject(m, subject_id):
                            try:
                                dropped_seqs.append(int(m.get("seq", 0)))
                            except (TypeError, ValueError):
                                dropped_seqs.append(0)
                            continue
                        live.append(m)
                    if not dropped_seqs:
                        continue
                    _atomic_replace_text(idx, json.dumps(live))
                    removed += len(dropped_seqs)
                    _record_chain_seam(
                        tenant_id=self.tenant_id, request_id=request_id,
                        task_id=idx.parent.name, dropped=dropped_seqs,
                    )
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"infinite-session purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        if removed == 0:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="no infinite-session state matched subject", code=ReasonCode.STORE_EMPTY.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.APPLIED, count=removed,
            reason=f"removed {removed} infinite-session item(s) for subject",
            code=ReasonCode.DELETED.value,
            duration_ms=int((time.time() - t0) * 1000),
        )


# ── R2-A7: stores that had NO Art. 17 path at all ────────────────────────────
#
# Each of these is a live, writer-created directory under the tenant home that
# no handler claimed. The orchestrator therefore ran to COMPLETED — a signed
# statement that the subject's data is gone — with the data still on disk. That
# is worse than an outright failure, which at least tells the operator to act.


def _record_names_subject(rec: Any, subject_id: str) -> bool:
    """True when the record's OWN top-level identity field is the subject.

    Distinct from :func:`_mentions_subject`, which is true for a mention at any
    depth. The difference decides whether a stored document IS the subject's
    record (delete the whole file) or merely CONTAINS one among several
    (filter the container — deleting it would erase other people's data, which
    is its own Art. 5 breach).
    """
    if not isinstance(rec, dict):
        return False
    return any(k in _SUBJECT_KEYS and isinstance(v, str) and v == subject_id
               for k, v in rec.items())


def _purge_json_document(f: Path, subject_id: str) -> int:
    """Purge one ``.json`` file. Returns the number of records removed.

    Container-aware (R4-F1): a whole-file delete is only correct when the file
    IS the subject's record. An aggregate document — a list of runs, a
    ``{id: record}`` registry, a SCIM user directory — holds many subjects, and
    deleting it to erase one person destroys the others' data. Those are
    rewritten entry-wise instead, atomically.
    """
    data = _load_json(f)
    if isinstance(data, list):
        kept = [e for e in data if not _mentions_subject(e, subject_id)]
        n = len(data) - len(kept)
        if not n:
            return 0
        if kept:
            _atomic_replace_text(f, json.dumps(kept, ensure_ascii=False) + "\n")
        else:
            f.unlink()
        return n
    if isinstance(data, dict):
        if _record_names_subject(data, subject_id):
            f.unlink()
            return 1
        drop = [k for k, v in data.items()
                if isinstance(v, (dict, list)) and _mentions_subject(v, subject_id)]
        if drop:
            if len(drop) == len(data):
                f.unlink()
                return 1
            for k in drop:
                data.pop(k, None)
            _atomic_replace_text(f, json.dumps(data, ensure_ascii=False) + "\n")
            return len(drop)
        if _mentions_subject(data, subject_id):
            f.unlink()
            return 1
    return 0


def _purge_jsonl_file(f: Path, subject_id: str) -> int:
    """Drop every JSONL line naming the subject; keep the rest. Atomic."""
    kept: list[str] = []
    hit = 0
    # surrogateescape: a torn multi-byte character (crash / ENOSPC mid-write)
    # must not make the whole file unreadable and the purge silently match
    # nothing (review R4-4); undecodable bytes are written back unchanged.
    lines = f.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    for line in lines:
        rec = None
        if line.strip():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                # A torn line cannot be attributed by key. If it carries the
                # subject id at all it goes: it is garbage to every reader,
                # and keeping it would keep the subject's data (review R4-4).
                if subject_id and subject_id in line:
                    hit += 1
                    continue
                rec = None
        if rec is not None and _mentions_subject(rec, subject_id):
            hit += 1
            continue
        kept.append(line)
    if hit:
        _atomic_replace_text(f, "\n".join(kept) + ("\n" if kept else ""))
    return hit


def _purge_path(target: Path, subject_id: str, *, match_dir_name: bool = True) -> int:
    """Purge one tenant-home ENTRY — a directory tree or a single file.

    The three attribution routes are the documented Art. 17 rule for every
    generic store: a DIRECTORY named after the subject, a FILE named after the
    subject (:func:`_name_names_subject` — token-bounded, never a bare
    substring, and now for ANY suffix: ``<subject>.md`` and ``<subject>.db``
    are that person's data exactly as ``<subject>.json`` is), and a JSON/JSONL
    PAYLOAD naming the subject under a known identity key
    (:data:`_SUBJECT_KEYS`). Content that carries NONE of those is NOT guessed
    at — a substring hunt over free text deletes other people's records — and a
    store where no route can ever apply belongs in
    :data:`UNATTRIBUTABLE_DIRS`, where the orchestrator reports it as
    ``not_erasable`` instead of counting it silently as completed.
    """
    import shutil

    if target.is_file():
        if _name_names_subject(target.name, subject_id):
            target.unlink()
            return 1
        if target.suffix == ".json":
            return _purge_json_document(target, subject_id)
        if target.suffix == ".jsonl":
            return _purge_jsonl_file(target, subject_id)
        return 0
    if not target.is_dir():
        return 0

    removed = 0
    if match_dir_name:
        for d in list(target.rglob("*")):
            if d.is_dir() and _name_names_subject(d.name, subject_id):
                shutil.rmtree(d, ignore_errors=False)
                removed += 1
    for f in sorted(target.rglob("*")):
        if not f.is_file():
            continue
        if _name_names_subject(f.name, subject_id):
            f.unlink()
            removed += 1
            continue
        if f.suffix == ".json":
            removed += _purge_json_document(f, subject_id)
        elif f.suffix == ".jsonl":
            removed += _purge_jsonl_file(f, subject_id)
    return removed


def _purge_json_tree(root: Path, subject_id: str, *,
                     match_dir_name: bool = True) -> int:
    """Backwards-compatible alias of :func:`_purge_path` for a directory root."""
    return _purge_path(root, subject_id, match_dir_name=match_dir_name)


def _result(layer_id: str, t0: float, removed: int, *, absent: bool,
            absent_reason: str, empty_reason: str, applied_reason: str
            ) -> ErasureLayerResult:
    """The three-way SKIPPED/SKIPPED/APPLIED shape every handler here returns."""
    ms = int((time.time() - t0) * 1000)
    if absent:
        return ErasureLayerResult(
            layer_id=layer_id, status=LayerStatus.SKIPPED, count=0,
            reason=absent_reason, code=ReasonCode.STORE_ABSENT.value, duration_ms=ms,
        )
    if removed == 0:
        return ErasureLayerResult(
            layer_id=layer_id, status=LayerStatus.SKIPPED, count=0,
            reason=empty_reason, code=ReasonCode.STORE_EMPTY.value, duration_ms=ms,
        )
    return ErasureLayerResult(
        layer_id=layer_id, status=LayerStatus.APPLIED, count=removed,
        reason=applied_reason.format(n=removed), code=ReasonCode.DELETED.value,
        duration_ms=ms,
    )


def _entry_path(tenant_id: str, entry: str) -> Path:
    """Resolve a registry entry name (``"files"`` / ``"global/acs"``) to a path.

    The registries below name tenant-home ENTRIES, not absolute paths, because
    the coverage guard compares them against what the writers create under a
    throwaway home — the same vocabulary on both sides or the comparison is
    meaningless.
    """
    if entry.startswith("global/"):
        return _tenant_global(tenant_id) / entry[len("global/"):]
    return _tenant_home(tenant_id) / entry


def _purge_roots(layer_id: str, roots: "list[Path]", subject_id: str, *,
                 store: str, item: str, match_dir_name: bool = True
                 ) -> ErasureLayerResult:
    """Run the documented attribution rule over several roots as ONE layer."""
    t0 = time.time()
    present = [r for r in roots if r.exists()]
    if not present:
        return _result(layer_id, t0, 0, absent=True,
                       absent_reason=f"{store} store absent",
                       empty_reason="", applied_reason="")
    removed = 0
    try:
        for r in present:
            removed += _purge_path(r, subject_id, match_dir_name=match_dir_name)
    except Exception as exc:  # noqa: BLE001
        return ErasureLayerResult(
            layer_id=layer_id, status=LayerStatus.FAILED, count=removed,
            reason=f"{store} purge error: {type(exc).__name__}: {str(exc)[:200]}",
            code=ReasonCode.STORE_ERROR.value,
            duration_ms=int((time.time() - t0) * 1000),
        )
    return _result(layer_id, t0, removed, absent=False, absent_reason="",
                   empty_reason=f"no {item} matched subject",
                   applied_reason=f"removed {{n}} {item}(s) for subject")


@dataclass
class WorkflowChatHandler:
    """GDPR Art. 17 erasure for workflow authoring transcripts (R2-A7).

    ``core/console/corvin_console/routes/workflows.py`` appends every turn of
    the workflow-authoring conversation to
    ``<tenant>/workflows/<wid>.chat.jsonl`` verbatim — ``{role, content, ts}``,
    user-authored free text, no TTL, no erasure path. The run logs beside them
    (``<wid>/runs/<rid>.jsonl``) carry step output the same way.

    Attachments (CONCEPT-0115 / ADR-2270 s7) are removed per directory — store and per-run
    snapshots — when their ``meta.json`` names the subject under ``uploaded_by`` (the per-login
    session fingerprint), ``uploaded_by_subject`` (the login's durable key) or a shared identity
    key; the request may name the subject by ANY of them. A directory that cannot be removed is
    listed in the result's ``reason`` and makes the layer FAILED (the orchestrator reports the
    request PARTIAL) — but it never aborts the layer: the other directories and the transcript
    passes still run and ``count`` says what went (T-0241).

    Attribution is line-wise via :data:`_SUBJECT_KEYS` (which is why ``speaker``
    was added to it), plus whole-file removal when the workflow's own metadata
    names the subject as its author/owner. A transcript line carrying no
    identity key is NOT guessed at — the honest answer is to leave it and let
    the count say what was removed, rather than deleting another operator's
    workflow on a substring hunch.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-workflows"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "workflows"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="workflows store absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            # A workflow whose metadata names the subject goes whole: its
            # transcript, its runs and its YAML are that person's content.
            for meta in sorted(root.glob("*.meta.json")):
                if not _mentions_subject(_load_json(meta), subject_id):
                    continue
                wid = meta.name[: -len(".meta.json")]
                for extra in (root / f"{wid}.chat.jsonl", root / f"{wid}.awp.yaml", root / f"{wid}.awpkg",
                              meta):
                    if extra.exists():
                        extra.unlink()
                        removed += 1
                run_dir = root / wid
                if run_dir.is_dir():
                    import shutil
                    shutil.rmtree(run_dir, ignore_errors=True)
                    removed += 1
            # CONCEPT-0115: uploaded attachments (``<wid>/attachments/<att_id>/`` and the per-run
            # snapshots ``<wid>/runs/<rid>/attachments/<att_id>/``) are binary files beside a
            # ``meta.json`` that names the uploader. Remove the WHOLE attachment directory when the
            # record names the subject — before the generic JSON pass below, which would otherwise
            # delete only the record and strand the file it describes.
            attachments = _purge_workflow_attachment_dirs(root, subject_id)
            removed += len(attachments.erased)
            removed += _purge_json_tree(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"workflow purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        if attachments.failed:
            # Partial: what went is counted, what stayed is named (trail file only, never the
            # chain) — the operator must clear it by hand; never a signed "gone".
            left = "; ".join(f"{path} ({err})" for path, err in attachments.failed)
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=(f"removed {removed} workflow item(s) for subject; "
                        f"{len(attachments.failed)} attachment dir(s) could not be removed and "
                        f"still hold the subject's data: {left}"),
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no workflow content matched subject",
                       applied_reason="removed {n} workflow item(s) for subject")


@dataclass
class AttachmentPurgeOutcome:
    """What :func:`_purge_workflow_attachment_dirs` did: the directories it removed and the
    ones it could not, each with the error (operator-facing, trail file only)."""
    erased: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


#: The keys under which a workflow attachment record names its uploader (ADR-2270 s7):
#: the per-login console session fingerprint and the login's durable key. Both are matched
#: EXACTLY, beside the shared :data:`_SUBJECT_KEYS`; an empty stored value never matches.
_ATTACHMENT_UPLOADER_KEYS: tuple[str, ...] = ("uploaded_by", "uploaded_by_subject")


def _attachment_names_subject(meta: dict, subject_id: str) -> bool:
    if not subject_id:
        return False
    if any(meta.get(k) == subject_id for k in _ATTACHMENT_UPLOADER_KEYS):
        return True
    return _mentions_subject(meta, subject_id)


def _purge_workflow_attachment_dirs(root: Path, subject_id: str) -> AttachmentPurgeOutcome:
    """Remove every workflow attachment directory whose ``meta.json`` names the subject.

    ``uploaded_by`` (the per-login console session fingerprint), ``uploaded_by_subject`` (the
    login's durable key — a subject who logged in again has a new fingerprint but the same key)
    and the shared identity keys are matched exactly; the request may carry any one of them. A
    directory whose record is unreadable or names someone else is left alone — never guessed at.

    One directory that cannot be removed (a locked file, a permission) is recorded in
    ``failed`` and the loop goes on: it used to raise out of the layer and fail the WHOLE
    ``L-workflows`` purge, transcript included (PLG-09). The data file goes first and the
    record last, so a directory that stays keeps its ``meta.json`` and is still attributable
    on the retry."""
    import shutil
    out = AttachmentPurgeOutcome()
    candidates = list(root.glob("*/attachments/*")) + list(root.glob("*/runs/*/attachments/*"))
    for att_dir in sorted(candidates):
        if att_dir.is_symlink() or not att_dir.is_dir():
            continue
        meta = _load_json(att_dir / "meta.json")
        if not isinstance(meta, dict) or not _attachment_names_subject(meta, subject_id):
            continue
        try:
            data = att_dir / "data"
            if data.is_dir() and not data.is_symlink():
                shutil.rmtree(data, ignore_errors=False)
            shutil.rmtree(att_dir, ignore_errors=False)
        except OSError as exc:
            out.failed.append((str(att_dir), f"{type(exc).__name__}: {str(exc)[:160]}"))
            continue
        out.erased.append(str(att_dir))
    return out


@dataclass
class BrowserSessionHandler:
    """GDPR Art. 17 erasure for browser-automation profiles (R2-A7).

    ``BrowserSession`` gives each live session its own Chromium user-data dir at
    ``<tenant>/browser/sessions/<session_id>/`` — cookies, local storage, cached
    pages, saved credentials: among the most sensitive personal data the product
    ever writes, and it outlives the session (a console restart drops the live
    session, not the directory on disk).

    ``subject_id`` is the session id, so the directory NAME is the attribution —
    the same shape ``InfiniteSessionHandler`` uses.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-browser"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "browser"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="browser store absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            import shutil
            for d in list(root.rglob(subject_id)):
                if d.is_dir() and d.name == subject_id:
                    shutil.rmtree(d, ignore_errors=False)
                    removed += 1
            removed += _purge_json_tree(root, subject_id, match_dir_name=False)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"browser purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no browser session matched subject",
                       applied_reason="removed {n} browser session profile(s)")


@dataclass
class VibeCheckpointHandler:
    """GDPR Art. 17 erasure for Vibe task-graph checkpoints (R2-A7).

    ``core/vibe_engineering/checkpoint_manager.py`` writes
    ``<tenant>/vibe/checkpoints/<checkpoint_id>.json``, each carrying the
    ``session_id`` and ``task_id`` it was taken for plus the captured task
    state. Tenant-scoped since 2026-09-07, but with no erasure path: the
    checkpoints simply accumulated.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-vibe-checkpoints"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "vibe"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="vibe store absent",
                           empty_reason="", applied_reason="")
        try:
            removed = _purge_json_tree(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"vibe purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no vibe checkpoint matched subject",
                       applied_reason="removed {n} vibe checkpoint(s) for subject")


def _json_words(value: Any) -> str:
    """Every key and text of a JSON value, one per line - as written, not as escaped (``\\n`` before a name)."""
    out, todo = [], [value]
    while todo:
        at = todo.pop()
        if isinstance(at, dict):
            out.extend(map(str, at))
            todo.extend(at.values())
        elif isinstance(at, list):
            todo.extend(at)
        elif isinstance(at, str):
            out.append(at)
    return "\n".join(out)


class _Unsearchable(Exception):
    """The file's text cannot be read here (a PDF, an encrypted or damaged office file)."""


_MEDIA_HEADS = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"ID3", b"\xff\xfb", b"RIFF", b"OggS")


def _file_text(path: Path) -> str:
    """What a stored file says: JSON as its texts, plain text, or the text inside an office file."""
    with path.open("rb") as handle:
        head = handle.read(8)
    if head.startswith(_MEDIA_HEADS) or head[4:8] == b"ftyp":
        return ""  # a picture, sound or film: no text
    if head.startswith((b"%PDF", b"\xd0\xcf\x11\xe0")):
        raise _Unsearchable
    if head.startswith(b"PK\x03\x04"):
        import html
        import zipfile

        out, budget = [], 200_000_000
        try:
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist():
                    if not info.filename.endswith((".xml", ".rels", ".vml")):
                        continue
                    budget -= info.file_size
                    if budget < 0:
                        raise _Unsearchable
                    raw = archive.read(info).decode("utf-8", errors="replace")
                    # Word splits a name over several runs: also without the tags
                    joined = re.sub(r"<[^>]*>", "", re.sub(r"</(?:w:p|a:p|si|c)>", "\n", raw))
                    out += [html.unescape(raw), html.unescape(joined)]
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, ValueError) as exc:
            raise _Unsearchable from exc
        return "\n".join(out)
    data = path.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    said = data.decode("utf-8", errors="replace")
    if "\ufffd" in said:
        said += "\n" + data.decode("cp1252", errors="replace")
    if path.suffix == ".json":
        try:
            return _json_words(json.loads(said))
        except ValueError:
            pass  # damaged: search it as it is
    return said


def _purge_office_store(root: Path, subject_id: str, after=lambda folder: None, flags: int = 0) -> tuple[int, int, list[str]]:
    """``(removed, unsearchable, errors)``. One folder is one item; an item that mentions the subject anywhere -
    content, undo history, exports - goes as a whole. One unreadable item never keeps the others from being erased."""
    removed, unread, errors = 0, 0, []
    named = re.compile(rf"(?<![\w.-]){re.escape(subject_id)}(?![\w-]|\.\w)", flags)
    if not subject_id or not root.is_dir():
        return 0, 0, []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            hit = blind = False
            for stored in sorted(p for p in folder.rglob("*") if p.is_file() and not p.is_symlink()):
                try:
                    hit = bool(named.search(stored.name) or named.search(_file_text(stored)))
                except _Unsearchable:
                    blind = blind or "exports" not in stored.parts  # an export says what its item says
                if hit:
                    break
            if hit:
                shutil.rmtree(folder)
                after(folder)
                removed += 1
            elif blind:
                unread += 1
        except OSError as exc:
            errors.append(f"{folder.name}: {type(exc).__name__}")
    try:
        removed += _purge_path(root, subject_id)  # records with an identity key, or named after the subject
    except Exception as exc:  # noqa: BLE001
        errors.append(type(exc).__name__)
    return removed, unread, errors


def _office_result(layer_id: str, t0: float, what: str, removed: int, unread: int, errors: list[str]) -> ErasureLayerResult:
    left = f"; {unread} file(s) cannot be searched here (PDF, encrypted or damaged): check them by hand" if unread else ""
    ms = int((time.time() - t0) * 1000)
    if errors:
        return ErasureLayerResult(
            layer_id=layer_id, status=LayerStatus.FAILED, count=removed,
            reason=f"{what} purge error in {len(errors)} item(s): {'; '.join(errors)[:300]}{left}",
            code=ReasonCode.STORE_ERROR.value, duration_ms=ms)
    if unread and not removed:
        return ErasureLayerResult(layer_id=layer_id, status=LayerStatus.SKIPPED, count=0,
                                  reason=f"no {what} mentioned the subject{left}",
                                  code=ReasonCode.NOT_ERASABLE.value, duration_ms=ms)
    return _result(layer_id, t0, removed, absent=False, absent_reason="", empty_reason=f"no {what} mentioned the subject",
                   applied_reason="removed {n} " + what + "(s) for subject" + left)


def _remove_canvas_sets(home: Path, pattern: str) -> None:
    for canvases in (home / "canvases" / "project").glob(pattern):
        shutil.rmtree(canvases)


@dataclass
class SlidesDeckHandler:
    """GDPR Art. 17 erasure for slide decks (Marketplace plugin ``slides``, core/slides).

    A deck whose text, notes or history mentions the subject is removed as a whole, with the Paint canvases its
    drawings were made on: the media and the older states belong to it and cannot be attributed one by one.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-slides"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        return _purge_two_homes(self, subject_id, "slides", "slide deck")


@dataclass
class DocumentsHandler:
    """GDPR Art. 17 erasure for Word documents (Marketplace plugin ``documents``, core/documents), like slide decks."""
    tenant_id: str = "_default"
    layer_id: str = "L-documents"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        return _purge_two_homes(self, subject_id, "documents", "document")


def _purge_two_homes(handler: Any, subject_id: str, store: str, what: str) -> ErasureLayerResult:
    """``<tenant>/office/<store>`` and where older installs kept it, ``<tenant>/<store>``."""
    t0 = time.time()
    home = _tenant_home(handler.tenant_id)
    roots = [r for r in (home / "office" / store, home / store) if r.is_dir()]
    if not roots:
        return _result(handler.layer_id, t0, 0, absent=True, absent_reason=f"{what} store absent",
                       empty_reason="", applied_reason="")
    removed, unread, errors = 0, 0, []
    for root in roots:
        done = _purge_office_store(root, subject_id, lambda f: _remove_canvas_sets(home, f"{store}-{f.name}*"))
        removed, unread, errors = removed + done[0], unread + done[1], errors + done[2]
    return _office_result(handler.layer_id, t0, what, removed, unread, errors)


@contextlib.contextmanager
def _office_index_lock(office: Path):
    """The lock core/office/index.py writes under."""
    with open(office / ".index.lock", "a+") as handle:
        if os.name != "nt":
            import fcntl  # noqa: PLC0415

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


@dataclass
class OfficeStorageHandler:
    """GDPR Art. 17 erasure for the rest of the shared office storage (core/office).

    Workbooks and uploaded files that mention the subject are removed as a whole; a folder named after the
    subject is renamed. Documents and slide decks have their own handlers above.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-office"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        office = _tenant_home(self.tenant_id) / "office"
        if not office.is_dir():
            return _result(self.layer_id, t0, 0, absent=True, absent_reason="office storage absent",
                           empty_reason="", applied_reason="")
        removed, unread, errors = 0, 0, []
        for store in ("sheets", "files"):
            done = _purge_office_store(office / store, subject_id)
            removed, unread, errors = removed + done[0], unread + done[1], errors + done[2]
        try:
            if (office / "mail").is_dir():
                from core.mail import host as mail_host

                with mail_host._changing(self.tenant_id):  # the lock the Mail panel writes under
                    done = _purge_office_store(office / "mail" / "drafts", subject_id, flags=re.IGNORECASE)
                    removed, unread, errors = removed + done[0], unread + done[1], errors + done[2]
                    removed += self._mail(office / "mail", subject_id, self.tenant_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"mail: {type(exc).__name__}")
        try:
            removed += self._index(office, subject_id)
            removed += _purge_path(office, subject_id)  # a loose file named after the subject
        except Exception as exc:  # noqa: BLE001
            errors.append(f"index: {type(exc).__name__}")
        return _office_result(self.layer_id, t0, "office item", removed, unread, errors)

    @staticmethod
    def _mail(store: Path, subject_id: str, tenant_id: str) -> int:
        """Calendar entries and subscriptions that mention the subject, and a mail account that is the subject's, with
        its password and its drafts. Called under the lock of core/mail/host."""
        if not subject_id:
            return 0
        from core.mail import host

        named = re.compile(rf"(?<![\w.-]){re.escape(subject_id)}(?![\w-]|\.\w)", re.IGNORECASE)
        mentions = lambda record: bool(named.search(json.dumps(record, ensure_ascii=False)))  # noqa: E731
        removed = 0
        calendar = store / "calendar.json"
        if calendar.is_file():
            data = json.loads(calendar.read_text(encoding="utf-8"))
            kept = [event for event in data.get("events", []) if not mentions(event)]
            subscriptions = data.get("subscriptions", [])
            gone = []
            for entry in subscriptions:
                key = host._secret_key("CAL_URL", entry["id"])
                try:
                    url = host._secret(tenant_id, key, entry.get("host") or "")
                except Exception:  # noqa: BLE001 - no address stored: the entry itself decides
                    url = ""
                if mentions(entry) or named.search(urllib.parse.unquote(url)):
                    host._forget_secret(tenant_id, key)
                    host._subscribed.pop(f"{tenant_id}:{entry['id']}", None)
                    gone.append(entry)
            dropped = len(data.get("events", [])) - len(kept) + len(gone)
            if dropped:
                removed += dropped
                data["events"], data["subscriptions"] = kept, [s for s in subscriptions if s not in gone]
                host._write(calendar, data)
        accounts = store / "accounts.json"
        if accounts.is_file():
            records = json.loads(accounts.read_text(encoding="utf-8"))
            gone = [record for record in records if mentions(record)]
            if gone:
                for record in gone:
                    removed += host._forget_drafts(tenant_id, record["account_id"])
                    host._forget_secret(tenant_id, host._secret_key("MAIL_PW", record["account_id"]))
                host._write(accounts, [r for r in records if r not in gone])
                removed += len(gone)
        return removed

    @staticmethod
    def _index(office: Path, subject_id: str) -> int:
        """Folder names, in the index and in kept copies of a damaged one."""
        import tempfile

        if not subject_id:
            return 0
        named = re.compile(rf"(?<![\w.-]){re.escape(subject_id)}(?![\w-]|\.\w)")
        removed = 0
        with _office_index_lock(office):
            for copy in office.glob("index.damaged-*.json"):
                if named.search(_file_text(copy)):
                    copy.unlink()
                    removed += 1
            index = office / "index.json"
            if not index.is_file():
                return removed
            try:
                data = json.loads(index.read_text(encoding="utf-8"))
                renamed = [f for f in data["folders"].values() if named.search(f.get("name", ""))]
            except (ValueError, KeyError, TypeError, AttributeError):
                if named.search(index.read_text(encoding="utf-8", errors="replace")):
                    index.unlink()
                    removed += 1
                return removed
            if renamed:
                for entry in renamed:
                    entry["name"] = "removed"
                fd, tmp = tempfile.mkstemp(dir=office, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(data, out, ensure_ascii=False, indent=1)
                os.replace(tmp, index)
        return removed + len(renamed)


@dataclass
class DatasourceConnectionHandler:
    """GDPR Art. 17 erasure for DSI connection manifests (R2-A7).

    ``<tenant>/datasource_connections/<name>.json`` (mode 0600) holds the
    manifest an operator registered: adapter, source config, region, and the
    vault key naming the credential. A manifest created for one person's data
    source names that person; it had no erasure path.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-datasource-connections"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "datasource_connections"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="datasource connection store absent",
                           empty_reason="", applied_reason="")
        try:
            removed = _purge_json_tree(root, subject_id, match_dir_name=False)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"datasource purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no datasource connection matched subject",
                       applied_reason="removed {n} datasource connection(s)")


# ── R4-F1: stores the round-2 guard could not see ────────────────────────────
#
# The round-2 guard enumerated only the directories created by the five writers
# its author imported, so two live personal-data stores — the CEL anchor store
# (the operator's own conversation text) and the tenant-global ACS run index
# (which names the subject's session) — never appeared in its universe and the
# orchestrator reported ``completed`` with both intact. The guard now derives
# its universe from the repo source (see
# ``tests/security/test_erasure_coverage_guard.py``), and every store it finds
# is classified below.


def _cel_safe_key(session_key: str) -> str:
    """Mirror ``operator/context_engineering/anchor.py::_safe_key``.

    The CEL anchor store is ``cel_anchors/<safe_key(session_key)>.jsonl`` — the
    session key with every character outside ``[A-Za-z0-9_.-]`` replaced by
    ``_``. An Art. 17 subject_id may legally contain ``:`` (``web:<sid>``), so
    matching the raw id against the filename finds nothing; the transform has to
    be applied on this side too. Duplicated rather than imported for the same
    reason ``_tenant_global`` duplicates the resolver: this module is loaded
    from the bridges sys.path, where ``operator.context_engineering`` is not
    importable.
    """
    key = str(session_key or "")
    base, sep, epoch = key.rpartition("#")
    if not (sep and epoch.isdigit()):
        base, epoch = key, ""
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", base).strip("_")
    if not s:
        return f"_nosession_{epoch}" if epoch else "_nosession"
    if len(s) > 100:
        digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]
        s = s[:80] + "_" + digest
    return f"{s}_{epoch}" if epoch else s


def _cel_store_name_re(subject_id: str) -> "re.Pattern[str]":
    """Every per-session store NAME a subject can have in the CEL stores
    (``cel_anchors/`` and ``cel_context_priority/``, same ``_safe_key``)."""
    safe = _cel_safe_key(subject_id)
    # A bridge chat's anchor key is "<channel>:<chat>" plus "#<seq>"
    # after each /new (adapter._cel_session); _safe_key turns both
    # separators into "_". A subject given as "<channel>:<chat>" must
    # therefore also match "<safe>_<digits>" — without it every store
    # written after a /new survived an erasure reported as APPLIED.
    # A bridge chat's key is "<channel>:<raw chat id>" — a raw id such
    # as a WhatsApp JID never appears verbatim in the sanitised file
    # name, so also try every bridge channel prefix.
    try:
        try:
            from .channels import BRIDGE_CHANNELS  # type: ignore  # noqa: PLC0415
        except ImportError:
            from channels import BRIDGE_CHANNELS  # type: ignore  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        BRIDGE_CHANNELS = ()
    forms = {safe} | {_cel_safe_key(f"{ch}:{subject_id}") for ch in BRIDGE_CHANNELS}
    # A console chat's store is named after the bare sid while the
    # console's subject is "web:<sid>" (review R6-1): also match the
    # part after the channel prefix.
    if ":" in subject_id:
        forms.add(_cel_safe_key(subject_id.split(":", 1)[1]))
    return re.compile("(?:" + "|".join(re.escape(x) for x in forms) + r")(?:_\d+)?")


@dataclass
class CELAnchorHandler:
    """GDPR Art. 17 erasure for the CEL load-bearing-anchor store (R4-F1).

    ``operator/context_engineering/anchor.py::_store_path`` writes
    ``<tenant>/cel_anchors/<safe_key>.jsonl`` on every turn where the
    ``cel_load_bearing_anchor`` flag is on (it is, in the live capability
    snapshot). Each line is ``{"id", "kind", "text", "added_at", "hash"}`` and
    ``text`` is the user's VERBATIM sentence — the review's reproduction found
    ``"my phone is 0170-… and I live in …"`` still on disk after a ``completed``
    erasure.

    Attribution is the file NAME: the store is per-session and the entries carry
    no identity field of their own, so both the raw subject_id and its
    ``_safe_key`` transform are matched. Documented explicitly because it is the
    ONLY route here — there is nothing in a fact entry to key on.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-cel-anchors"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "cel_anchors"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="CEL anchor store absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            epoch_re = _cel_store_name_re(subject_id)
            # Hold the writers' store lock (anchor.STORE_LOCK_NAME) across the
            # whole purge: a turn's read-modify-write of a store would otherwise
            # re-write a store purged in between, and the erasure reported
            # APPLIED over data that was back on disk (review R5-3).
            import fcntl  # noqa: PLC0415
            with open(root / ".store.lock", "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                for f in sorted(root.glob("*.jsonl")):
                    stem = (f.name[: -len(".pending.jsonl")] if f.name.endswith(".pending.jsonl")
                            else f.stem)
                    if (epoch_re.fullmatch(stem)
                            or _name_names_subject(f.name, subject_id)):
                        f.unlink()
                        removed += 1
                n = _purge_path(root, subject_id)
                removed += n
                if n:
                    # A store (or pending candidate) left with no record is
                    # removed rather than kept as an empty file.
                    for f in root.glob("*.jsonl"):
                        if not f.read_text(encoding="utf-8", errors="surrogateescape").strip():
                            f.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"CEL anchor purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no CEL anchor store matched subject",
                       applied_reason="removed {n} CEL anchor store(s) for subject")


@dataclass
class CELContextPriorityHandler:
    """GDPR Art. 17 for ``<tenant>/cel_context_priority/<safe_key>.json``
    (``context_engineering/context_priority.py``): the topic keys already
    surfaced in one chat session — derived from that session's conversation.
    Attribution is the file NAME, exactly as for the CEL anchor store (same
    ``_safe_key`` transform), so the same name forms are matched. Added
    2026-11-05: the coverage guard had never scanned ``corvin_operator/``."""
    tenant_id: str = "_default"
    layer_id: str = "L-cel-context-priority"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "cel_context_priority"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="CEL context-priority store absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            name_re = _cel_store_name_re(subject_id)
            for f in sorted(root.glob("*.json")):
                if f.is_symlink():
                    continue
                if name_re.fullmatch(f.stem) or _name_names_subject(f.name, subject_id):
                    f.unlink()
                    removed += 1
            removed += _purge_path(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"CEL context-priority purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no CEL context-priority store matched subject",
                       applied_reason="removed {n} context-priority store(s) for subject")


def _console_sid_fingerprints(subject_id: str) -> set[str]:
    """The console's ``sid_fingerprint`` (``auth._sid_fingerprint``:
    ``sha256(sid)[:12]``) for a console subject ``web:<sid>`` or a bare sid."""
    import hashlib as _h  # noqa: PLC0415
    sids = {subject_id}
    if subject_id.startswith("web:"):
        sids.add(subject_id[len("web:"):])
    return {_h.sha256(s.encode("utf-8")).hexdigest()[:12] for s in sids if s}


@dataclass
class ConsoleForgeHandler:
    """GDPR Art. 17 for the console Forge's per-session stores (added 2026-11-05):

    * ``global/forge_intake/uploads/att-<hex>/`` — the raw upload (``data.<ext>``)
      and its ``meta.json``, whose ``owner`` is the uploading session's
      ``sid_fingerprint``. A matching attachment is removed WHOLE (the upload
      next to the record must not survive it). TTL-pruned by the writer
      (24 h unused / 14 d used) — erasure does not wait for that.
    * ``global/forge_runs/run-<id>.json`` (+ ``run-<id>/`` events) — the run
      record, which carries the verbatim request text under ``resume``,
      attributed by ``sid_fingerprint``.

    Both roots also run the generic rule (:func:`_purge_path`).
    """
    tenant_id: str = "_default"
    layer_id: str = "L-console-forge"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        import shutil  # noqa: PLC0415
        t0 = time.time()
        g = _tenant_global(self.tenant_id)
        intake, runs = g / "forge_intake", g / "forge_runs"
        if not intake.is_dir() and not runs.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="console Forge stores absent",
                           empty_reason="", applied_reason="")
        fps = _console_sid_fingerprints(subject_id)
        whole = subject_id == self.tenant_id
        removed = 0
        try:
            uploads = intake / "uploads"
            if uploads.is_dir() and not uploads.is_symlink():
                for d in sorted(uploads.iterdir()):
                    if d.is_symlink() or not d.is_dir():
                        continue
                    meta = _load_json(d / "meta.json")
                    if whole or (isinstance(meta, dict) and meta.get("owner") in fps):
                        shutil.rmtree(d)
                        removed += 1
            if runs.is_dir() and not runs.is_symlink():
                for f in sorted(runs.glob("run-*.json")):
                    if f.is_symlink():
                        continue
                    rec = _load_json(f)
                    if whole or (isinstance(rec, dict) and rec.get("sid_fingerprint") in fps):
                        run_dir = runs / f.stem
                        f.unlink()
                        if run_dir.is_dir() and not run_dir.is_symlink():
                            shutil.rmtree(run_dir)
                        removed += 1
            for root in (intake, runs):
                if root.is_dir():
                    removed += _purge_path(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"console Forge purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no console Forge upload or run matched subject",
                       applied_reason="removed {n} console Forge upload(s)/run(s) for subject")


@dataclass
class A2AFeedHandler:
    """GDPR Art. 17 for the A2A message store (``global/a2a_feed``): message
    text and attachment blobs exchanged with a peer. Attribution is the
    record's ``peer_id`` (the pairing id the operator sees) or its exact
    ``peer_label``; the store's own primitive does the rewrite and the blob
    GC under the writers' lock (review R3 2026-10-05: no handler existed)."""
    tenant_id: str = "_default"
    layer_id: str = "L-a2a-feed"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_global(self.tenant_id) / "a2a_feed"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="A2A message store absent",
                           empty_reason="", applied_reason="")
        try:
            import a2a_feed as _feed  # noqa: PLC0415
            msgs, blobs = _feed.erase_peer(subject_id, tenant_id=self.tenant_id)
            try:  # ADR-2242: the receiver-side stage record of this peer's tasks
                import a2a_task_state as _ats  # noqa: PLC0415
                msgs += _ats.erase_origin(subject_id, tenant_id=self.tenant_id)
            except Exception:  # noqa: BLE001 — covered by the generic path purge below
                pass
            # Plus the documented generic rule every covered store honours
            # (subject-named files, identity-keyed records), under the
            # store's own lock.
            with _feed._store_lock(root):
                msgs += _purge_path(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"A2A feed purge error: {type(exc).__name__}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000))
        return _result(self.layer_id, t0, msgs + blobs, absent=False, absent_reason="",
                       empty_reason="no A2A message named the subject",
                       applied_reason="removed {n} A2A message(s)/attachment(s)")


@dataclass
class FederationConversationHandler:
    """GDPR Art. 17 for agent-to-agent conversation transcripts
    (``global/federation/conversations``, ADR-2234): the peer agent's words
    and the operator's topic. Attribution is the pairing id the transcript was
    held with (``peer.endpoint_id``) — the same subject id ``L-a2a-feed`` uses.
    A running conversation with that peer is stopped and its file removed."""
    tenant_id: str = "_default"
    layer_id: str = "L-federation-conversations"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        fed = _tenant_global(self.tenant_id) / "federation"
        root = fed / "conversations"
        if not fed.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="conversation store absent",
                           empty_reason="", applied_reason="")
        try:
            n = 0
            if root.is_dir():
                repo = Path(__file__).resolve().parents[3]
                if str(repo) not in sys.path:
                    sys.path.insert(0, str(repo))
                from core.federation import conversation as _conv  # noqa: PLC0415
                n = _conv.erase_endpoint(self.tenant_id, subject_id)
            # The whole federation root (2026-11-05): the guard derives
            # ``global/federation`` from the source, not only its subdirectory.
            n += _purge_path(fed, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"conversation purge error: {type(exc).__name__}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000))
        return _result(self.layer_id, t0, n, absent=False, absent_reason="",
                       empty_reason="no conversation was held with the subject",
                       applied_reason="removed {n} conversation transcript(s)")


_GROUP_ATTACH_RE = re.compile(r"^- attachments/([^/\\\n]+?) \(\d", re.M)


@dataclass
class ChatGroupHandler:
    """GDPR Art. 17 for group chats (``global/chat_groups/<id>/``): the
    subject's messages (``sender_participant_id``), the files those messages
    attached, and the subject's participant entry (``participant_id`` or, for
    an A2A peer, ``peer_endpoint_id``). Other members' messages stay — the
    group is not the subject's record. Under the group store's own lock."""
    tenant_id: str = "_default"
    layer_id: str = "L-chat-groups"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_global(self.tenant_id) / "chat_groups"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="group chat store absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            import a2a_friendship as _ft  # noqa: PLC0415
            for gdir in sorted(p for p in root.iterdir() if p.is_dir()):
                with _ft.config_file_lock(gdir):
                    meta_p = gdir / "meta.json"
                    meta = _load_json(meta_p) if meta_p.exists() else None
                    parts = meta.get("participants") if isinstance(meta, dict) else None
                    parts = parts if isinstance(parts, list) else []
                    # Every id the subject posts under here: the subject itself
                    # and any member whose participant_id OR peer_endpoint_id is
                    # the subject (review R4: erasing by endpoint id removed the
                    # membership and left every message).
                    mine = [p for p in parts if isinstance(p, dict) and (
                        p.get("participant_id") == subject_id
                        or p.get("peer_endpoint_id") == subject_id)]
                    ids = {subject_id} | {str(p.get("participant_id")) for p in mine}
                    # A hub relays a member's words as "[<name>] text" under its
                    # own id; a mirror can only attribute those by that prefix.
                    names = {subject_id} | {str(p.get("display_name") or "") for p in mine} - {""}
                    relay_prefixes = tuple(f"[{n}] " for n in names)
                    local_uploader = any(p.get("kind") != "a2a_peer" for p in mine) or not mine
                    msgs = gdir / "messages.jsonl"
                    if msgs.exists():
                        lines = msgs.read_text(encoding="utf-8").splitlines()
                        kept, dropped_files = [], set()
                        for line in lines:
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                kept.append(line)
                                continue
                            text = str(rec.get("text") or "") if isinstance(rec, dict) else ""
                            if isinstance(rec, dict) and (
                                    rec.get("sender_participant_id") in ids
                                    or text.startswith(relay_prefixes)):
                                removed += 1
                                if rec.get("sender_participant_id") in ids:
                                    dropped_files.update(_GROUP_ATTACH_RE.findall(text))
                            else:
                                kept.append(line)
                        if len(kept) != len(lines):
                            _atomic_replace_text(msgs, "\n".join(kept) + ("\n" if kept else ""))
                        # Files only where the subject could have uploaded them
                        # (a local member — a peer's files never land here) and
                        # no remaining message still references them: a quoted
                        # "- attachments/x" line is free text anyone can type.
                        still_used = set()
                        for line in kept:
                            try:
                                still_used.update(_GROUP_ATTACH_RE.findall(str(json.loads(line).get("text") or "")))
                            except (json.JSONDecodeError, AttributeError):
                                continue
                        att_dir = gdir / "attachments"
                        for name in (dropped_files - still_used) if local_uploader else set():
                            f = att_dir / name
                            if (f.is_file() and not f.is_symlink()
                                    and f.resolve().parent == att_dir.resolve()):
                                f.unlink()
                                removed += 1
                    if mine:
                        left = [p for p in parts if p not in mine]
                        removed += len(parts) - len(left)
                        meta["participants"] = left
                        _atomic_replace_text(meta_p, json.dumps(meta, ensure_ascii=False) + "\n")
                    # The generic rule inside this group's lock as well.
                    removed += _purge_path(gdir, subject_id)
            # The documented generic rule for everything else at this level —
            # a subject-named GROUP DIRECTORY (review R5: an explicit
            # "rmtree(ignore_errors=True)" loop here duplicated this exact
            # route and silently counted a partially-failed rmtree as
            # removed; _purge_path's own recursive dir-name match already
            # reaches a top-level gdir, without swallowing an OSError) and
            # subject-named files / identity-keyed records.
            removed += _purge_path(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"group chat purge error: {type(exc).__name__}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000))
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no group message or member named the subject",
                       applied_reason="removed {n} group message(s)/file(s)/membership(s)")


def _purge_ledger_file(f: Path, subject_id: str, held: Any = None) -> int:
    """Record-wise erasure of one session ledger. A record attributed to the
    subject (chat key, sender, …) is removed. A record that names the subject
    ONLY as a group observer is REWRITTEN instead: the observers' framed lines
    (``observer_text``) and the subject's entry go, the owner's turn and the
    answer stay — erasing a bystander must not make the chat forget the
    owner's words (review R5-5). Torn lines: as :func:`_purge_jsonl_file`."""
    kept: list[str] = []
    hit = 0
    for line in f.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        rec = None
        if line.strip():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                if subject_id and subject_id in line:
                    hit += 1
                    continue
        if isinstance(rec, dict):
            observers = rec.get("observers") if isinstance(rec.get("observers"), list) else []
            own = {k: v for k, v in rec.items() if k != "observers"}
            if _mentions_subject(own, subject_id):
                hit += 1
                continue
            if any(_mentions_subject(o, subject_id) for o in observers):
                hit += 1
                if not rec.get("observer_text"):
                    # An older record folded the observers' lines into the
                    # owner's text: they cannot be separated — the record goes.
                    continue
                # All observer lines go (they cannot be split per person), so
                # no observer is left whose consent could withhold the owner's
                # words later (review R10-7).
                rec["observers"] = []
                rec["observer_text"] = ""
                rec["observer_text_erased"] = True
                line = json.dumps(rec, ensure_ascii=False)
        kept.append(line)
    if hit:
        text = "\n".join(kept) + ("\n" if kept else "")
        if held is not None and os.name == "nt":
            _rewrite_held_in_place(held, text)  # cannot replace a file we hold open
        else:
            _atomic_replace_text(f, text)
    return hit


def _ledger_safe_key(subject_id: str) -> str:
    """The adapter's directory form of a chat id (session_state.safe_chat_key)."""
    try:
        try:
            from .session_state import safe_chat_key  # type: ignore  # noqa: PLC0415
        except ImportError:
            from session_state import safe_chat_key  # type: ignore  # noqa: PLC0415
        return safe_chat_key(subject_id)
    except Exception:  # noqa: BLE001
        return re.sub(r"[^A-Za-z0-9_.-]", "_", subject_id or "")


@dataclass
class SessionLedgerHandler:
    """GDPR Art. 17 erasure for the per-chat session ledger (2026-10-02).

    ``session_ledger.py`` appends every bridge turn VERBATIM to
    ``<tenant>/session_ledger/<channel>/<safe_chat>/ledger.jsonl`` (pre-R5: in the
    session workdir, ``.corvin-ledger/``)
    and nothing else ever removes a line: a session reset keeps it on purpose.
    The chat directory is the SANITISED chat key (``a-b`` → ``a_b``), so
    attribution by directory name — what the L-infinite-session handler does —
    misses any subject whose id carries a character the sanitiser rewrites.
    Every record names its raw ``chat_key`` (and a turn its ``sender``), so
    the purge is record-wise (``_purge_jsonl_file``: any identity key in
    ``_SUBJECT_KEYS``) over every ledger in the tenant's session trees, under
    the writer's lock; a ledger left with no records is removed.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-session-ledger"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        th = _tenant_home(self.tenant_id)
        # The ledger store (``session_ledger/``, outside every worker cwd) for
        # the tenant tree and the pre-ADR-0007 voice root, plus ledgers not yet
        # migrated out of a session workdir (``.corvin-ledger/``).
        # The legacy session root the adapter still supports
        # (``$XDG_CACHE_HOME/corvin-voice/sessions``, session_state.py) puts its
        # store beside it — outside the tenant tree (review R7-2).
        xdg = os.environ.get("XDG_CACHE_HOME")
        legacy = Path(xdg) / "corvin-voice" if xdg else None
        store_roots = [r for r in (th / "session_ledger", th / "voice" / "session_ledger",
                                   *((legacy / "session_ledger",) if legacy else ()))
                       if r.is_dir()]
        session_roots = [r for r in (th / "sessions", th / "voice" / "sessions",
                                     *((legacy / "sessions",) if legacy else ()))
                         if r.is_dir()]
        if not store_roots and not session_roots:
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="session tree absent",
                           empty_reason="", applied_reason="")
        files = sorted({*(f for r in store_roots for f in r.rglob("ledger.jsonl")),
                        *(f for r in session_roots for f in r.rglob(".corvin-ledger/ledger.jsonl"))})
        removed = 0
        try:
            import fcntl  # noqa: PLC0415
            for f in files:
                # Hold the WRITER's lock across read → filter → replace, or a turn
                # appended mid-purge is lost. The writer re-checks the inode
                # after taking the lock, so it never appends to the replaced file.
                with open(f, "a+", encoding="utf-8") as lock_fh:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                    emptied = False
                    try:
                        n = _purge_ledger_file(f, subject_id, lock_fh)
                        # A boundary written by the inactivity sweep knows only
                        # the SANITISED directory name ("…@s.whatsapp.net" →
                        # "…_s_whatsapp_net"); match that form too.
                        safe = _ledger_safe_key(subject_id)
                        if safe and safe != subject_id:
                            n += _purge_ledger_file(f, safe, lock_fh)
                        removed += n
                        emptied = bool(n) and not f.read_text(encoding="utf-8").strip()
                        if emptied and os.name != "nt":
                            f.unlink()
                    finally:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                if emptied and os.name == "nt":
                    # Windows cannot unlink a file we hold open; it is empty
                    # already, so a writer that opened it meanwhile (unlink then
                    # fails) only appends to an empty ledger.
                    try:
                        f.unlink()
                    except OSError:
                        pass
            # Anything else under the store tree follows the generic rule (a
            # file named after the subject, a JSON/JSONL record naming it).
            # The ledger pass ran first, so an observer's records were already
            # rewritten, not dropped, before this pass sees them.
            for r in store_roots:
                removed += _purge_path(r, subject_id, match_dir_name=False)
            # A store directory is named after the chat key — for a DM, the
            # subject's id (a phone number). Once its ledger is gone, the
            # directory and its number-only sidecars go too (review R6-6).
            forms = {subject_id, _ledger_safe_key(subject_id)}
            for r in store_roots:
                for d in sorted(r.rglob("*"), reverse=True):
                    if (d.is_dir() and d.name in forms
                            and not (d / "ledger.jsonl").exists()):
                        import shutil as _sh  # noqa: PLC0415
                        _sh.rmtree(d, ignore_errors=True)
                        removed += 1
            if removed:
                # The worker-readable history views are regenerated from the
                # ledger on the next turn; any of them may quote what was just
                # erased, so all go (they hold nothing the ledger does not).
                for r in session_roots:
                    for v in r.rglob(".corvin-history.md"):
                        v.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"session ledger purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no session-ledger record matched subject",
                       applied_reason="removed {n} session-ledger record(s) for subject")


def _path_value_names_subject(obj: Any, subject_id: str, depth: int = 0) -> bool:
    """True when any string in ``obj`` is a PATH with the subject as a segment.

    ``<tenant>/global/acs/runs/<rid>/manifest.json`` attributes its run through
    ``"run_dir": ".../sessions/web:<sid>/acs/runs/<rid>"`` — a filesystem path,
    not an identity field, so :func:`_mentions_subject` walks straight past it.
    Segment-bounded (``split("/")``), never a bare substring.
    """
    if depth > 8:
        return False
    if isinstance(obj, str):
        if "/" not in obj:
            return False
        return any(_name_names_subject(seg, subject_id)
                   for seg in obj.split("/") if seg)
    if isinstance(obj, dict):
        return any(_path_value_names_subject(v, subject_id, depth + 1)
                   for v in obj.values())
    if isinstance(obj, list):
        return any(_path_value_names_subject(v, subject_id, depth + 1) for v in obj)
    return False


@dataclass
class ACSGlobalIndexHandler:
    """GDPR Art. 17 erasure for the tenant-global ACS run index (R4-F1).

    ``chat_runtime.py`` and ``acs_engine_adapter.py`` mirror every ACS run into
    ``<tenant>/global/acs/runs/<run_id>/manifest.json``. :class:`ACSTraceHandler`
    erases the SESSION-scoped run data this index points at; the index itself was
    unclaimed, so after an erasure it still named ``sessions/<subject>/acs/…``
    — and the quota-fallback branch additionally writes the delegate's whole
    ``output/`` working tree under the same run directory, which survived
    untouched.

    A run is the subject's when its manifest names them under an identity key OR
    when any path value in it has the subject as a segment
    (:func:`_path_value_names_subject`) — the shape the live install actually has.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-acs-index"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_global(self.tenant_id) / "acs"
        if not root.is_dir():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="global ACS index absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            import shutil
            runs = root / "runs"
            if runs.is_dir():
                for run_dir in sorted(p for p in runs.iterdir() if p.is_dir()):
                    docs = [_load_json(f) for f in run_dir.glob("*.json")]
                    if any(d is not None and (_mentions_subject(d, subject_id)
                                              or _path_value_names_subject(d, subject_id))
                           for d in docs):
                        shutil.rmtree(run_dir, ignore_errors=False)
                        removed += 1
            removed += _purge_path(root, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"ACS index purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no ACS run matched subject",
                       applied_reason="removed {n} ACS run record(s) for subject")


@dataclass
class TenantStoreHandler:
    """Data-driven Art. 17 handler for a declared group of tenant-home stores.

    One class instead of fifteen near-identical ones: every store below is
    erased by the SAME documented attribution rule (:func:`_purge_path`), so the
    only thing that differs is which entries the layer claims. Grouping keeps the
    per-layer trail readable — a reader sees ``L-user-content skipped
    store_empty`` rather than ten separate lines — while the coverage guard still
    proves each individual entry erases a planted subject file.
    """
    layer_id: str
    entries: tuple
    store: str
    item: str
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        roots = [_entry_path(self.tenant_id, e) for e in self.entries]
        return _purge_roots(self.layer_id, roots, subject_id,
                            store=self.store, item=self.item)


@dataclass
class VideoProducerHandler:
    """GDPR Art. 17 for the Video Producer store (``<tenant>/video_producer``): the tenant's
    saved styles (palette, fonts, logo, background plate), jobs and their task text, rendered
    videos (scenes, audio, posters, caches, report), thumbnails and the two host sidecars
    ``owners.json`` / ``revisions.json``.

    ATTRIBUTION (ADR-2247 R3):

    * the subject IS the tenant (``subject_id == tenant_id``: the whole tenant is erased) - the
      entire store goes;
    * otherwise a JOB is the subject's when ``owners.json`` names the subject as the principal that
      created it (written by the console route at creation), or when the job's record or its
      ``videos/<id>/metadata.json`` names the subject under an identity key (:data:`_SUBJECT_KEYS`,
      the documented rule). Such a job is deleted WHOLE through ``video_job_store.delete_job`` -
      the same function ``DELETE /v1/console/video/jobs/{id}`` uses - so no scene, audio file,
      report or sidecar entry of it survives. Free text (the task) is never searched: a substring
      hunt would delete other people's videos. Jobs made before owners were recorded (before 1.5.0)
      carry no owner and stay unless their record names the subject.
    * a matching job that is still being produced (its process holds ``jobs/<id>.lock``) is NOT
      deleted under it: the layer FAILS and says how many, so the operator cancels and re-runs -
      never a COMPLETED with the job still on disk;
    * an image asset (``assets/<ast_8hex>/``, ADR-2249 D3) is the subject's when its ``asset.json``
      names the subject as ``uploaded_by``; it is removed whole (:func:`_purge_video_assets`);
    * the rest of the store (styles, thumbnails, other files) runs through the generic rule of
      :func:`_purge_path`.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-video-producer"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        root = _tenant_home(self.tenant_id) / "video_producer"
        if not root.exists() and not root.is_symlink():
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="video producer store absent",
                           empty_reason="", applied_reason="")
        import shutil  # noqa: PLC0415

        removed = 0
        live: list[str] = []
        try:
            if subject_id == self.tenant_id:
                if root.is_symlink():
                    root.unlink()
                    removed = 1
                else:
                    removed = sum(1 for p in root.rglob("*") if p.is_file())
                    shutil.rmtree(root)
            elif root.is_symlink() or not root.is_dir():
                removed = 0
            else:
                import video_job_store as vjs  # noqa: PLC0415 - bridges/shared, stdlib only

                owners = vjs.read_map(root, vjs.OWNERS_FILE)
                matched = {jid for jid, who in owners.items() if who == subject_id}
                for jid in vjs.list_job_ids(root):
                    if jid in matched:
                        continue
                    docs = [_load_json(root / "jobs" / f"{jid}.json")]
                    meta = root / "videos" / jid / "metadata.json"
                    if meta.is_file() and not meta.is_symlink():
                        docs.append(_load_json(meta))
                    if any(_mentions_subject(d, subject_id) for d in docs):
                        matched.add(jid)
                for jid in sorted(matched):
                    if vjs.job_is_live(root, jid):
                        live.append(jid)
                        continue
                    files, _size = vjs.delete_job(root, jid)
                    removed += max(files, 1)
                # image assets (ADR-2249 D3): one directory per asset, attributed by the
                # ``uploaded_by`` its record carries - deleted WHOLE (record and image), never
                # rewritten; an unreadable record is not guessed at.
                removed += _purge_video_assets(root / "assets", subject_id)
                # styles, thumbnails and anything else: the documented generic rule. jobs/ and
                # videos/ are attributed per JOB above (a partial per-file delete there would leave
                # the scenes of a job whose record went), the sidecars hold no subject but owners.
                for entry in sorted(root.iterdir()):
                    if entry.name in ("jobs", "videos", "assets", vjs.OWNERS_FILE, vjs.REVISIONS_FILE) \
                            or entry.name.startswith("."):
                        continue
                    removed += _purge_path(entry, subject_id)
        except Exception as exc:  # noqa: BLE001
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"video producer purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        if live:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=(f"{len(live)} video job(s) of the subject are still being produced; "
                        "cancel them and run the erasure again"),
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no video producer record matched subject",
                       applied_reason="removed {n} video producer file(s) for subject")


_VIDEO_ASSET_ID = re.compile(r"ast_[0-9a-f]{8}")


def _purge_video_assets(assets: Path, subject_id: str) -> int:
    """Per-user erasure of Video Producer image assets (ADR-2249 D3, T-0111): every
    ``assets/<ast_8hex>/`` whose ``asset.json`` names the subject as ``uploaded_by`` is removed
    whole. ``uploaded_by`` is THE attribution key of this store (not one of the generic
    :data:`_SUBJECT_KEYS`), so the generic per-file rule would have rewritten the record and left
    the image. A symlink is never followed; an unreadable record is left (its owner is unknown).
    The stated limit: third parties visible in an uploaded image are not attributable."""
    import shutil  # noqa: PLC0415

    if assets.is_symlink() or not assets.is_dir():
        return 0
    removed = 0
    for d in sorted(assets.iterdir()):
        if d.is_symlink() or not d.is_dir() or not _VIDEO_ASSET_ID.fullmatch(d.name):
            continue
        rec = d / "asset.json"
        if rec.is_symlink() or not rec.is_file():
            continue
        doc = _load_json(rec)
        if isinstance(doc, dict) and doc.get("uploaded_by") == subject_id:
            removed += sum(1 for f in d.iterdir() if f.is_file())
            shutil.rmtree(d)
    return removed


@dataclass
class UnattributableStoreHandler:
    """Report — never silently pass — stores that CANNOT be erased per subject.

    ``UNATTRIBUTABLE_DIRS`` holds live stores that carry personal data but no
    per-subject attribution of any kind: no directory name, no file name, no
    identity field. An Art. 17 request cannot select one person's records out of
    them, and a substring hunt over free text would delete other people's.

    The failure mode this exists to prevent is the one the review found: the
    orchestrator returning ``completed`` — a signed statement that the data is
    gone — while the store stands. When such a store is present and non-empty
    this layer returns ``SKIPPED`` with the controlled code ``not_erasable``, so
    the operator sees it in the trail and on the audit chain and can act
    (retention / TTL / a real attribution key) instead of believing the erasure
    was total.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-unattributable-stores"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        t0 = time.time()
        standing: list[str] = []
        for entry in sorted(UNATTRIBUTABLE_DIRS):
            path = _entry_path(self.tenant_id, entry)
            try:
                if path.is_dir() and any(path.rglob("*")):
                    standing.append(entry)
                elif path.is_file() and path.stat().st_size > 0:
                    standing.append(entry)
            except OSError:
                continue
        ms = int((time.time() - t0) * 1000)
        if not standing:
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
                reason="no unattributable store holds data",
                code=ReasonCode.STORE_ABSENT.value, duration_ms=ms,
            )
        return ErasureLayerResult(
            layer_id=self.layer_id, status=LayerStatus.SKIPPED, count=0,
            reason=("stores hold personal data with NO per-subject attribution and "
                    "were NOT erased: " + ", ".join(standing)),
            code=ReasonCode.NOT_ERASABLE.value, duration_ms=ms,
        )


#: Coverage map: which tenant-home ENTRY each real handler claims.
#:
#: ``tests/security/test_erasure_coverage_guard.py`` derives the set of entries
#: the product's writers create from the REPO SOURCE (an AST scan for
#: ``tenant_home()/…``, ``tenant_global_dir()/…``, ``corvin_home()/"tenants"/…``)
#: and from booting the writers it can reach, then fails on any entry that
#: appears in neither this map nor :data:`NON_PERSONAL_DIRS` nor
#: :data:`UNATTRIBUTABLE_DIRS`. That universe is mechanical: unlike the round-2
#: version it cannot be satisfied by a hand-written list of imports.
#:
#: An entry here is a PROMISE, checked by
#: ``TestEveryCoveredEntryActuallyErases``: a subject-named record planted in
#: that entry must be gone after the real chain runs. A claim backed by a
#: permanent ``SKIPPED / not_applicable`` stub — which is what ``skill-forge``,
#: ``skills`` and ``global/data`` were until 2026-09-07 — now fails the guard.
#:
#: What the promise covers is the documented attribution rule of
#: :func:`_purge_path` (directory name · file name · JSON/JSONL identity field),
#: NOT "every byte in the directory": free text that names nobody is left alone
#: on purpose, because guessing deletes other subjects' data.
COVERED_DIRS: dict[str, frozenset[str]] = {
    "L28-recall":            frozenset({"global/memory"}),
    "L-personal-kb":         frozenset({"personal_kb"}),
    "L28.2-user-model":      frozenset({"global/memory"}),
    "L33-artifacts":         frozenset({"sessions"}),
    "ACS-traces":            frozenset({"sessions"}),
    "web-chat":              frozenset({"sessions", "global/web_chat"}),
    "L39-social":            frozenset({"global/social"}),
    "L41-grants":            frozenset({"global/grants"}),
    "L42-org":               frozenset({"global/orgs"}),
    "L-workflow-checkpoints": frozenset({"workflow_runs"}),
    "L163-ulo":              frozenset({"global/ulo"}),
    "L-learning":            frozenset({"learning"}),
    "L-infinite-session":    frozenset({"infinite_session", "sessions"}),
    # R2-A7 — stores that had no Art. 17 path at all until 2026-09-07.
    "L-workflows":               frozenset({"workflows"}),
    "L-browser":                 frozenset({"browser"}),
    "L-vibe-checkpoints":        frozenset({"vibe"}),
    "L-datasource-connections":  frozenset({"datasource_connections"}),
    "L-slides":                  frozenset({"slides", "office"}),
    "L-documents":               frozenset({"documents", "office"}),
    "L-office":                  frozenset({"office"}),
    # R4-F4 — were claimed by permanent no-op stubs; now real purges.
    "L7-skill-forge":        frozenset({"skill-forge", "skills", "_shared", "skills_packages",
                                        "global/skill-forge", "global/skills"}),
    "L24-data-snapshot":     frozenset({"global/data"}),
    # R4-F1 — the two stores the round-2 guard could not see.
    "L-cel-anchors":         frozenset({"cel_anchors"}),
    # 2026-10-02 — the verbatim per-chat session ledger under sessions/.
    "L-session-ledger":      frozenset({"sessions", "session_ledger"}),
    "L-acs-index":           frozenset({"global/acs"}),
    # R4-F1 — the remaining live stores the review listed for triage.
    "L-tenant-memory":       frozenset({"memory"}),
    "L-bridge-runtime":      frozenset({"bridges"}),
    "L-user-content":        frozenset({"files", "artifacts", "global/artifacts",
                                        "packages", "backups", "idea-pipeline",
                                        "plugin-builder", "measurement-week",
                                        "git_sync_repo", "cross_device",
                                        # feedback portal reports (user_email, free text)
                                        "feedback"}),
    "L-compute-runs":        frozenset({"compute", "global/compute"}),
    "L-gateway-runs":        frozenset({"global/gateway"}),
    "L-rag":                 frozenset({"global/rag", "global/rag_hub"}),
    "L-flows":               frozenset({"global/flows", "global/workflows"}),
    "L-space":               frozenset({"global/space"}),
    # 2026-12-27: drawings (Paint, a chat's canvas); a chat's set is named after the chat.
    "L-canvases":            frozenset({"canvases"}),
    "L-incidents":           frozenset({"global/incidents"}),
    "L-identity-directory":  frozenset({"global/scim"}),
    "L-activity-log":        frozenset({"global/chat_activity.jsonl"}),
    # 2026-10-05 review R3 — stores with no Art. 17 path until then.
    "L-a2a-feed":            frozenset({"global/a2a_feed"}),
    "L-chat-groups":         frozenset({"global/chat_groups"}),
    "L-federation-conversations": frozenset({"global/federation/conversations",
                                             "global/federation"}),
    "L-voice":               frozenset({"voice"}),
    # 2026-10-10 (PLAN-0945) - styles, jobs, videos; per-job owner since ADR-2247 R3 (owners.json),
    # jobs deleted whole through video_job_store - see VideoProducerHandler.
    "L-video-producer":      frozenset({"video_producer"}),
    # 2026-11-05 (review SEC-6) - the per-chat stores keyed by uid; see UidKeyedStoreHandler.
    "L-uid-stores":          frozenset({"global/consent", "global/disclosure",
                                        "global/roles", "global/quota",
                                        "global/proactive_consent", "global/proposals",
                                        "global/engine_pref"}),
    "L-cel-context-priority": frozenset({"cel_context_priority"}),
    "L-console-forge":       frozenset({"global/forge_intake", "global/forge_runs"}),
    # R4-F1/F4: the format-specific handlers above own the sqlite tables and the
    # file shapes they were written for; this layer runs the generic attribution
    # rule over the SAME roots, so a record those narrower rules do not look at
    # — the exact shape R4-F4 found surviving under a claimed directory — cannot
    # survive a "completed" erasure either. ``experiments`` was claimed by
    # ``L-learning``, whose handler only ever opens ``<tenant>/learning``.
    "L-store-sweep":         frozenset({"learning", "experiments", "global/memory",
                                        "global/grants", "global/orgs",
                                        "global/social", "global/web_chat",
                                        "workflow_runs"}),
    "L-tenant-registries":   frozenset({
        "agents", "extensions", "custom-layers", "github-dlq",
        "global/concepts", "global/connectors", "global/console_panels",
        "global/datasources", "global/engines", "global/bridges",
        "global/mcp-tools", "global/proactive_ratelimit",
        "global/proactive_quiet_hours", "global/tde",
        "global/browser_attach_consent.json", "global/ce_stage_grades.json",
        "global/connectors.json", "global/connector_vault.json",
        "global/custom_layers.json", "global/delegation_budget.json",
        # cross-bridge notification routing: its targets name chats (chat_id)
        "global/relay.json",
    }),
}

#: Entries a writer may create under the tenant home that hold NO personal data
#: by construction (content-free chains, key material, config, generated code).
#: Exempting an entry here is a claim about its CONTENT — state the reason, and
#: state it honestly: this list is the only way out of the coverage guard.
NON_PERSONAL_DIRS: dict[str, str] = {
    "global/forge":    "hash-chained audit trail — content-free by the ADR-0129 floor, immutable (GDPR Art. 17(3)(b))",
    "audit.jsonl":     "core hash chain — content-free, immutable",
    "global/audit.jsonl": "tenant hash chain — content-free, immutable",
    "keys":            "instance/crypto key material, no subject data",
    "global/agent":    "BYOK instance keypair, no subject data",
    "global/a2a_master_key": "A2A instance master key material (random bytes), no subject data",
    "global/erasure":  "erasure trail files (0600) — the record OF erasure",
    "forge":           "generated tools (code), no subject data",
    "plugins":         "plugin state/config, no subject data (except plugins/data/daily_start, plugins/data/tagesstart and plugins/registry.yaml, listed in UNATTRIBUTABLE_DIRS)",
    "global/tenant.corvin.yaml": "operator config",
    "tenant.corvin.yaml": "operator config",
    "global/audit_layers": "ADR-0124 audit-layer configuration, no subject data",
    "global/auth":     "OIDC issuer trust (issuer URLs + JWKS) — relying-party config, no subject records",
    "cowork":          "persona definitions/cache — operator config, no subject data",
    "datasource_adapters": "exported AWP datasource adapter code, no subject data",
    "compute_backends": "exported AWP compute backend code, no subject data",
    "federated-models": "model artefacts (weights/metadata), no subject data",
    "global/compute_settings.json": "operator compute limits, no subject data",
    "global/imagegen-disclosure.json": "EU AI Act disclosure state (per-tenant flag), no subject data",
    "global/model_catalog_cache.json": "upstream model catalogue cache, no subject data",
    "global/features.json": "console feature-flag overlay — operator config, no subject data",
    "global/ide_nav": "rebuildable anchor index of a knowledge base (paths, commits, entry ids; no body, assignee or member id) and the repo map",
    ".wf_create.lock": "advisory lock file, no content",
    # 2026-11-05 — entries the widened source scan surfaced; each writer was read.
    "global/.secret_rotation_state": "{last_rotation: ts} written by core/compliance/bootstrap_rotation.py, no subject data",
    "global/compliance": "rotation_policy.yaml — operator secret-rotation policy, no subject data",
    "global/deployment": "canary_state.json — rollout traffic %, latency/error metrics, decisions",
    "global/forge_bundle": "quarantined imported tool code + spec + sha (core/forge_bundle/tool_quarantine.py)",
    "global/initiatives.json": "frozen operator project board (titles, deadlines, status, verification)",
    "global/last_shutdown.json": "{at: ts} shutdown marker (turn_recovery.py)",
    "global/layer_forge": "Layer Forge layer definitions, locks and review-prompt versions",
    "global/model_confidence_stats.json": "per (task_type, model) counters and Beta parameters",
    "global/model_feedback_rated.json": "list of audit record hashes already rated (pointers into the content-free chain)",
    "global/model_selection_config.json": "operator model choice per task type",
    "global/model_selection_overrides.json": "operator model overrides per task type (model_selector_variants.py)",
    "global/model_learning.json": "per-model / task-type success rates (aggregates, model_selector_variants.py)",
    "global/quota_tracking.json": "tenant-level budget quota counters (TenantBudgetQuota), no per-user field",
    "global/plugin_events.db": "plugin lifecycle events: plugin id, version, method and input/output/error HASHES",
    "global/plugin_staging": "uploaded plugin packages (.zip), their manifest meta and review decisions",
    "global/plugins_installed": "approved plugin packages (.zip)",
    "global/packages": "installed AWP packages (publisher-name-version tree of package files)",
    "global/quality_gates.db": "quality-gate verdicts and hashes over ADR/concept documents",
    "global/skill_registry_hashes": "<skill>_<ver>.sha256 integrity hashes",
    "global/update_state.json": "updater status, phase, versions, git sha, step log",
    "learning_loop_index": "per-plugin learning-loop manifests and metrics keyed tenant:plugin:loop",
    "workflow_optimizer_config.json": "os.workflow_optimizer SkillConfig (thresholds, model weights)",
    "datasource_checkpoints": "datasource sync watermarks (timestamps / cursors) restored from AWP bundles",
    "global/a2a": "offline-pairing fingerprint ledger — hashes of INSTANCE ids/keys, no person",
    "global/autonomous_forge.yaml": "operator schedule config for autonomous Forge runs",
    "global/branding.yaml": "operator disclosure-card branding extras",
    "global/data_policy.yaml": "operator L24 PII-redaction strategy config",
    "global/dialectic.json": "operator L11 dialectical-decide site modes",
    "global/ldd.json": "operator LDD layer toggles",
    "global/tenant.corvin.json": "operator config (alternate spelling of tenant.corvin.yaml)",
    "global/tenant.corvin.yml": "operator config (alternate spelling of tenant.corvin.yaml)",
}

#: Entries that DO hold personal data but carry no per-subject attribution.
#: :class:`UnattributableStoreHandler` reports each one that is present and
#: non-empty as ``SKIPPED / not_erasable`` so the orchestrator never says
#: "completed" over a store it did not touch. Moving an entry here is an
#: admission, not an exemption — it belongs in COVERED_DIRS the moment the
#: writer gains an identity field or a subject-derived filename.
UNATTRIBUTABLE_DIRS: dict[str, str] = {
    "child_safety": (
        "Child Safety policy of the tenant (core/child_safety/state.py): the parent password as a salted scrypt "
        "hash, schedule and grants, and requests.jsonl with tool class, category and rule id. No record carries a "
        "person's id, so an Art. 17 request cannot select one; the parent switches the feature off and deletes the folder."
    ),
    # 2026-12-27 - the Paint page's drawings. A chat's drawings are erased with it (L-canvases).
    "canvases/project": (
        "drawings of a project or of the Paint page: strokes, text and images with no person's "
        "name on them (a layer says only user or agent), so none can be selected for one subject - "
        "delete the drawing itself (File > Back to list > Delete)."
    ),
    "global/acs_tmp": (
        "acs_runtime.py writes the assembled system prompt to an mkstemp-named "
        ".corvin-sysprompt-*.txt before spawning the engine. Plain text, no "
        "identity field, no subject-derived name, and stale files survive the "
        "spawn — attribution is impossible; the fix is a TTL sweep at the writer."
    ),
    # 2026-11-05 — entries the widened source scan surfaced; each writer was read.
    "global/datahub_artifacts": (
        "datahub_api.py / regenerate.py store generated artifacts profiled from the user's "
        "data (values when include_values is set) with no creator field — fix: record "
        "created_by at the writer."
    ),
    "global/video_producer": (
        "blender_orchestrator.py renders a user's input video to renders/render_<ms>.mp4: "
        "media, timestamp name, no owner — fix: owner-keyed path at the writer."
    ),
    "projects": (
        "core/projects/registry.py: registry.json, settings.json, chat attachments, project locks (and the stores ADR-2321..2323 "
        "add: picker history, import staging, export jobs) are the tenant operator's - console sessions carry no user identity, so "
        "no record names a subject an Art. 17 request could select. The L-projects layer (ProjectsMetadataHandler) reports it "
        "SKIPPED with that note; project folders are user-owned (ADR-2321 Decision 13)."
    ),
    "global/task_tracking": (
        "tasks.db (SQLite): free-text titles/descriptions; owner/assignee/created_by are "
        "free-form strings, the console writes the constant actor 'operator' — no principal "
        "an Art. 17 request could select by."
    ),
    "global/orchestration": (
        "master_orchestrator_state.json + checkpoints: operator_approvals carry approved_by "
        "inside a state_hash-sealed blueprint state (a rewrite breaks the seal). No production "
        "caller instantiates MasterRolloutOrchestrator; reported when present."
    ),
    "knowledge": (
        "the tenant knowledge base (Markdown/YAML in a git repository, kb.py): free text "
        "authored by the operator and agents; erasure would need content matching AND a "
        "history rewrite."
    ),
    "registry": (
        "skill_grades.jsonl: {skill_id, score, timestamp, notes} — free-text notes with no "
        "identity field — fix: record the grading principal at the writer."
    ),
    "plugins/data/daily_start": (
        "Daily Start plugin store (routes/daily_start_api.py, store.json): the operator's own "
        "goals, shopping items, reminders and notes as free text. Console sessions carry no "
        "user identity, so no entry names a subject an Art. 17 request could select; the "
        "operator deletes entries in the panel (DELETE /v1/console/daily-start/entries/{id}). "
        "The blanket 'plugins' exemption in NON_PERSONAL_DIRS does NOT hold for this subtree."
    ),
    "plugins/registry.yaml": (
        "The tenant plugin registry (core/plugins/corvin_plugins/state.py) keeps every plugin's "
        "settings. For a card built with corvin-plugin-from-idea those settings ARE the operator's "
        "own text: field values (names, dates the operator typed) and the helper's lessons. They "
        "carry no user identity, so no value names a subject an Art. 17 request could select; the "
        "operator changes or empties them in the plugin panel or by asking in the chat, and "
        "uninstalling the card removes its record. The card's definition (title, idea, field "
        "names) lives OUTSIDE the tenant home, in the operator's private plugin source "
        "(<checkout>/../CorvinOS-Apps/plugins/contributor/<category>/<plugin id>/plugin.yaml) - "
        "the operator's own files, deleted by hand. The chain record of a change "
        "(plugin.config_changed) holds counts and a changed flag, no names, no digest, no values. "
        "The blanket 'plugins' exemption in NON_PERSONAL_DIRS does NOT hold for this file."
    ),
    "plugins/data/tagesstart": (
        "The same plugin's store under its name until 1.0.0 (Tagesstart, renamed Daily Start "
        "2026-12-06): free-text goals, shopping items, reminders and notes of the operator with "
        "no user identity. Nothing writes it any more; Daily Start copies it once into "
        "plugins/data/daily_start and never deletes it, so an install that had Tagesstart "
        "still holds it. Remove the folder by hand once Daily Start shows the entries. "
        "The blanket 'plugins' exemption in NON_PERSONAL_DIRS does NOT hold for this subtree."
    ),
}


#: ``(layer_id, store-name, item-name)`` for every claim group served by the
#: generic :class:`TenantStoreHandler`. The entries themselves come from
#: :data:`COVERED_DIRS`, so the map and the chain cannot drift apart — a claim
#: without a handler (or a handler without a claim) fails the coverage guard.
_GENERIC_STORE_LAYERS: tuple[tuple[str, str, str], ...] = (
    ("L-tenant-memory",      "tenant memory",        "memory record"),
    ("L-bridge-runtime",     "bridge runtime",       "bridge runtime file"),
    ("L-user-content",       "user content",         "user content item"),
    ("L-compute-runs",       "compute run",          "compute run record"),
    ("L-gateway-runs",       "gateway run",          "gateway run record"),
    ("L-rag",                "RAG index",            "RAG record"),
    ("L-flows",              "flow",                 "flow record"),
    ("L-space",              "space profile",        "space record"),
    ("L-canvases",           "canvas",               "drawing"),
    ("L-incidents",          "incident",             "incident record"),
    ("L-identity-directory", "identity directory",   "directory entry"),
    ("L-activity-log",       "chat activity log",    "activity entry"),
    ("L-voice",              "voice runtime",        "voice record"),
    ("L-tenant-registries",  "tenant registry",      "registry entry"),
    ("L-store-sweep",        "layer store",          "stored record"),
)


#: The per-chat stores keyed BY UID (``{"<uid>": {...}}`` per
#: ``<channel>__<chat>.json``): consent (L17), disclosure (L19), roles (L18) and
#: quota (L20). Their top-level key IS the subject, which the generic
#: :func:`_purge_path` rule (identity FIELDS, file/dir names) never looks at, so
#: until 2026-11-05 a subject's consent, disclosure and role entries survived an
#: erasure reported as completed (review SEC-6).
_UID_KEYED_STORES: tuple[str, ...] = ("consent", "disclosure", "roles", "quota",
                                       "proactive_consent", "proposals", "engine_pref")
#: The stores of :data:`_UID_KEYED_STORES` whose writers still fall back to the
#: pre-tenancy root ``<home>/global/<kind>/`` (records there belong to ``_default``).
_UID_KEYED_LEGACY_ROOT: tuple[str, ...] = ("disclosure", "roles", "quota", "proposals",
                                           "engine_pref")


def _strip_uid_keyed(kind: str, doc: Any, subject_id: str) -> "tuple[bool, bool]":
    """Remove the subject from one uid-keyed chat document.

    Returns ``(changed, delete_file)``. ``proposals`` is ``{"proposals": [{"from_uid":
    …}]}``; ``engine_pref`` is ONE chat preference whose ``set_by_uid`` names who set
    it (the file goes when the subject set it); every other kind is ``{"<uid>": {...}}``.
    """
    if not isinstance(doc, dict):
        return False, False
    if kind == "proposals":
        items = doc.get("proposals")
        if not isinstance(items, list):
            return False, False
        kept = [e for e in items if not (isinstance(e, dict) and e.get("from_uid") == subject_id)]
        if len(kept) == len(items):
            return False, False
        doc["proposals"] = kept
        return True, False
    if kind == "engine_pref":
        return (True, True) if doc.get("set_by_uid") == subject_id else (False, False)
    if subject_id in doc:
        doc.pop(subject_id)
        return True, False
    return False, False


@dataclass
class UidKeyedStoreHandler:
    """GDPR Art. 17 for the uid-keyed chat stores (:data:`_UID_KEYED_STORES`).

    Removes the subject's top-level entry from every chat file under
    ``<tenant>/global/{consent,disclosure,roles,quota}/`` — and, for EVERY
    tenant, from the pre-tenancy root ``<home>/global/{disclosure,roles,quota,
    …}/`` the stores used until 2026-11-05. Records there carry no tenant and
    may have been written by any tenant's process, so the root is a read-only
    LEGACY layer the uid is erased from whichever tenant files the request (the
    uid is the attribution, the location is not - refutation 2026-11-05, RS-7).
    ``subject_id == tenant_id`` removes the tenant's files whole (the legacy root
    only for ``_default``: it is not attributable to any other tenant).

    Matching is EXACT (RS-5): the subject's own top-level key, and a chat file
    whose name is exactly ``<channel>__<subject>.json`` is deleted only when the
    strip leaves it empty. The generic file-name rule of :func:`_purge_path` is
    NOT applied here - it matched the uid as a token inside a GROUP chat's file
    name (Telegram ``-123456789`` is stored as ``telegram___123456789.json``, a
    legacy WhatsApp group as ``whatsapp__<creator-phone>_<ts>_g_us.json``) and
    deleted every other member's consent and roles with it.

    Each file is rewritten under the SAME ``.json.lock`` flock its writer holds
    (bounded; a busy lock FAILS the layer), atomically via
    :func:`_atomic_replace_text`.

    Consent and Art. 7(1): the store entry is the LIVE grant, which the
    subject's erasure request withdraws anyway; the proof that consent was
    given is the pseudonymised ``consent.granted`` record (``uid_hash``) on the
    hash chain, which stays under Art. 17(3)(b)/(e) — the chain is
    ``NON_PERSONAL_DIRS["global/forge"]``.
    """
    tenant_id: str = "_default"
    layer_id: str = "L-uid-stores"

    def _dirs(self) -> list[Path]:
        return [_tenant_global(self.tenant_id) / kind for kind in _UID_KEYED_STORES]

    @staticmethod
    def _legacy_dirs() -> list[Path]:
        return [_corvin_home() / "global" / kind for kind in _UID_KEYED_LEGACY_ROOT]

    @staticmethod
    def _names_subject_exactly(f: Path, subject_id: str) -> bool:
        """``<channel>__<subject>.json`` with the subject sanitised the way every writer
        sanitises a chat key (alnum kept, everything else ``_``, 64 chars) - an exact
        match of the WHOLE chat part, never a token inside it."""
        stem = f.stem
        if "__" not in stem:
            return False
        chat = stem.split("__", 1)[1]
        safe = "".join(ch if ch.isalnum() else "_" for ch in subject_id)[:64]
        return bool(safe) and chat == safe

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        from _bounded_lock import acquire_exclusive  # noqa: PLC0415 - bridges/shared
        from _compat_fcntl import fcntl  # noqa: PLC0415

        t0 = time.time()
        whole = subject_id == self.tenant_id
        legacy = [d for d in self._legacy_dirs() if d.is_dir() and not d.is_symlink()]
        if whole and self.tenant_id != "_default":
            legacy = []  # the legacy root is not attributable to a non-default tenant
        present = [d for d in self._dirs() if d.is_dir() and not d.is_symlink()] + legacy
        if not present:
            return _result(self.layer_id, t0, 0, absent=True,
                           absent_reason="uid-keyed chat stores absent",
                           empty_reason="", applied_reason="")
        removed = 0
        try:
            for d in present:
                for f in sorted(d.glob("*.json")):
                    if f.is_symlink() or not f.is_file():
                        continue
                    lock = f.with_suffix(f.suffix + ".lock")
                    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
                    locked = False
                    try:
                        acquire_exclusive(fd, "uid-keyed chat store", timeout=5.0)
                        locked = True
                        if whole:
                            f.unlink()
                            removed += 1
                            continue
                        doc = _load_json(f)
                        changed, delete = _strip_uid_keyed(d.name, doc, subject_id)
                        # RS-5: the subject's OWN chat file (exact name) goes when nothing
                        # of anyone else is left in it; a group file keeps the others.
                        if (not delete and self._names_subject_exactly(f, subject_id)
                                and isinstance(doc, dict) and not doc):
                            delete, changed = True, True
                        # A file whose WHOLE name is the subject (``<subject>.json``) is
                        # the subject's own record - the exact-name half of the generic
                        # rule, never a token match inside another chat's name.
                        if not delete and f.stem == subject_id:
                            delete, changed = True, True
                        if delete:
                            f.unlink()
                        elif changed:
                            _atomic_replace_text(
                                f, json.dumps(doc, indent=2, sort_keys=True) + "\n")
                        if changed:
                            removed += 1
                    finally:
                        if locked:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
        except Exception as exc:  # noqa: BLE001 - reported as FAILED, never swallowed
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=removed,
                reason=f"uid-keyed store purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason="no uid-keyed chat entry matched subject",
                       applied_reason="removed the subject from {n} chat store file(s)")


#: Root-level routing stores (``<CORVIN_HOME>/…``, shared by every tenant, each
#: record carrying its ``tenant_id``): ``(layer_id, module, store label)``. They
#: hold routing PII — sender uid, chat_id — and, for ``task_runs``, the
#: instruction text the subject wrote. Until 2026-11-05 only ``corvin-erasure
#: run`` purged them, in an un-audited pre-step OUTSIDE the orchestrator, so the
#: console's Art. 17 path left them standing and neither path recorded them in
#: the erasure trail (review SEC-5). They are real chain layers now: both entry
#: points share them and every outcome lands in the trail and on the chain.
_ROOT_ROUTING_STORES: tuple[tuple[str, str, str], ...] = (
    ("L-bg-monitor",          "bg_monitor",        "bg_watch.json wakeup"),
    ("L-completion-notify",   "completion_notify", "pending_notifications record"),
    ("L-task-progress",       "task_progress",     "task_progress update"),
    ("L-task-supervisor",     "task_supervisor",   "task_runs record"),
)


@dataclass
class RootRoutingStoreHandler:
    """GDPR Art. 17 for one root-level routing store (see :data:`_ROOT_ROUTING_STORES`).

    Delegates to the store module's own ``purge_user(uid, tenant_id=…)`` —
    the one function that knows the record shape — scoped to the request's
    tenant (``subject_id == tenant_id`` erases every record of the tenant, like
    every other handler here). The module RAISES when a matching record could
    not be removed; that is reported as ``FAILED / store_error``, never as a
    completed erasure over a survivor.
    """
    layer_id: str
    module: str
    item: str
    tenant_id: str = "_default"

    def purge(self, subject_id: str, request_id: str) -> ErasureLayerResult:
        import importlib  # noqa: PLC0415
        t0 = time.time()
        try:
            mod = importlib.import_module(self.module)
            removed = int(mod.purge_user(subject_id, tenant_id=self.tenant_id))
        except Exception as exc:  # noqa: BLE001 - reported as FAILED, never swallowed
            return ErasureLayerResult(
                layer_id=self.layer_id, status=LayerStatus.FAILED, count=0,
                reason=f"{self.module} purge error: {type(exc).__name__}: {str(exc)[:200]}",
                code=ReasonCode.STORE_ERROR.value,
                duration_ms=int((time.time() - t0) * 1000),
            )
        return _result(self.layer_id, t0, removed, absent=False, absent_reason="",
                       empty_reason=f"no {self.item} matched subject",
                       applied_reason=f"removed {{n}} {self.item}(s) for subject")


# ── default chain factory ────────────────────────────────────────────


def root_routing_store_handlers(tenant_id: str = "_default") -> list:
    """The four root-level routing-store layers (:data:`_ROOT_ROUTING_STORES`).

    Real stores, not stubs: ``corvin-erasure run --use-stubs`` registers them too
    (refutation 2026-11-05, RS-16 - under ``--use-stubs`` they ran nowhere and the
    stub chain did not even name them)."""
    return [RootRoutingStoreHandler(layer_id=lid, module=mod, item=item, tenant_id=tenant_id)
            for lid, mod, item in _ROOT_ROUTING_STORES]


def real_handler_chain(tenant_id: str = "_default") -> list:
    """Return the default chain of *real* per-layer handlers for
    ``corvin_erasure.register_handler``.

    Includes:
      * L28RecallHandler — fully implemented (SQL delete)
      * L28UserModelHandler — fully implemented (FS purge, ADR-0072 V-001)
      * L33ArtifactHandler — fully implemented (FS purge)
      * WebChatHandler — fully implemented (FS purge: ADR-0194 voice archive + turn log)
      * L39SocialParticipationHandler — fully implemented (FS purge)
      * L41GrantHandler — fully implemented (SQL delete, ADR-0054)
      * L42OrgHandler — fully implemented (FS purge, ADR-0055)
      * WorkflowCheckpointHandler — fully implemented (FS purge, ADR-0188 M5)
      * L7SkillForgeHandler — documented stub (operator overrides)
      * L24DataSnapshotHandler — documented stub (operator overrides)
      * IdentityMappingHandlerBase — documented stub (operator subclasses)
    """
    # ADR-0163: ULO objectives must be deleted on GDPR Art. 17 erasure.
    try:
        from ulo import ULOErasureHandler as _ULOErasureHandler  # type: ignore[import-not-found]
        _ulo_handler = _ULOErasureHandler(tenant_id=tenant_id)
    except ImportError:
        _ulo_handler = None

    chain = [
        L28RecallHandler(tenant_id=tenant_id),
        L28UserModelHandler(tenant_id=tenant_id),
        L33ArtifactHandler(tenant_id=tenant_id),
        ACSTraceHandler(tenant_id=tenant_id),
        WebChatHandler(tenant_id=tenant_id),
        L39SocialParticipationHandler(tenant_id=tenant_id),
        L41GrantHandler(tenant_id=tenant_id),
        L42OrgHandler(tenant_id=tenant_id),
        WorkflowCheckpointHandler(tenant_id=tenant_id),
        LearningEventHandler(tenant_id=tenant_id),      # F-A9: ADR-0314 learning store
        TokenMetricsHandler(tenant_id=tenant_id),       # LRN-14: learning/token_metrics.db
        InfiniteSessionHandler(tenant_id=tenant_id),    # F-A9: session state + checkpoints
        # R2-A7: live stores that reported COMPLETED with survivors.
        WorkflowChatHandler(tenant_id=tenant_id),           # workflows/*.chat.jsonl
        BrowserSessionHandler(tenant_id=tenant_id),         # browser/sessions/<id>/
        VibeCheckpointHandler(tenant_id=tenant_id),         # vibe/checkpoints/*.json
        DatasourceConnectionHandler(tenant_id=tenant_id),   # datasource_connections/
        SlidesDeckHandler(tenant_id=tenant_id),             # slides/<deck_id>/
        DocumentsHandler(tenant_id=tenant_id),              # office/documents/<doc_id>/
        OfficeStorageHandler(tenant_id=tenant_id),          # office/{sheets,files}/, folder names
        L7SkillForgeHandler(tenant_id=tenant_id),          # R4-F4: was a no-op stub
        L24DataSnapshotHandler(tenant_id=tenant_id),        # R4-F4: was a no-op stub
        # R4-F1: stores the round-2 guard's writer list could not see.
        CELAnchorHandler(tenant_id=tenant_id),              # cel_anchors/
        CELContextPriorityHandler(tenant_id=tenant_id),     # cel_context_priority/ (2026-11-05)
        ConsoleForgeHandler(tenant_id=tenant_id),           # global/forge_{intake,runs}/ (2026-11-05)
        SessionLedgerHandler(tenant_id=tenant_id),          # session_ledger/** (+ legacy .corvin-ledger/)
        PersonalKbHandler(tenant_id=tenant_id),             # personal_kb/<owner> (ADR-2326, crypto-shredding)
        ACSGlobalIndexHandler(tenant_id=tenant_id),         # global/acs/runs/
        A2AFeedHandler(tenant_id=tenant_id),                # global/a2a_feed/
        ChatGroupHandler(tenant_id=tenant_id),              # global/chat_groups/
        FederationConversationHandler(tenant_id=tenant_id), # global/federation/conversations/
        VideoProducerHandler(tenant_id=tenant_id),          # video_producer/ (styles, jobs, videos)
        ProjectsMetadataHandler(tenant_id=tenant_id),       # projects/ + managed workspace: no per-person key (ADR-2321 D13)
        IdentityMappingHandlerBase(),
    ]
    # R4-F1: the remaining live tenant-home stores, all erased by the same
    # documented attribution rule — one data-driven handler per claim group.
    chain.extend(
        TenantStoreHandler(layer_id=lid, entries=tuple(sorted(COVERED_DIRS[lid])),
                           store=store, item=item, tenant_id=tenant_id)
        for lid, store, item in _GENERIC_STORE_LAYERS
    )
    # SEC-6 (review 2026-11-05): consent / disclosure / roles / quota, keyed by uid.
    chain.append(UidKeyedStoreHandler(tenant_id=tenant_id))
    # SEC-5 (review 2026-11-05): the four root-level routing stores, shared by
    # the CLI and the console through this one chain.
    chain.extend(root_routing_store_handlers(tenant_id))
    chain.append(UnattributableStoreHandler(tenant_id=tenant_id))
    if _ulo_handler is not None:
        chain.append(_ulo_handler)
    return chain
