"""Minimal Web-Chat runtime — ADR-0037 § "New bridge channel `web`".

⚠ Scope of this v1 (Iter 3a, intentionally minimal)
----------------------------------------------------
This is NOT the full bridge-adapter integration. The 5,300-line
``corvin_operator/bridges/shared/adapter.py`` owns:
  * persona resolution (bundle + user overrides + auto-routing)
  * compliance gates (disclosure, consent, quota, observer-transcript)
  * path-gate hook activation, audit-chain emissions
  * engine selection (claude / codex / opencode), helper-model split
  * mid-stream /btw inject, transient-HTTP reset, stream-idle watchdog
  * hot-reload of channel settings, MCP materialisation, add_dirs, etc.

Folding that path into a WebSocket without duplicating logic is a
multi-day refactor. ADR-0037 § "Iteration 3a" calls out that this v1
runs a direct ``claude -p --output-format stream-json`` subprocess and
emits a thin audit envelope. The full integration ("web is just another
bridge channel") is queued as an ADR-0037 amendment.

What IS in v1
-------------
* per-session subprocess (one ``claude`` per chat_key)
* ``--continue``-based session persistence across messages (the same
  contract bridges use), so multi-turn conversations work
* stream-json output parsed into normalised events:
    {type: "delta",  text: ...}
    {type: "tool_use", name: ..., input: ..., id?: ...}
    {type: "tool_diff", id: ..., diff | diff_withheld: ...}   (ADR-2241)
    {type: "result", text: ..., usage: {...}}
    {type: "error",  message: ...}
* per-tenant chat workdir under ``<corvin_home>/sessions/web:<sid>/``
  (matches the adapter's chat_key naming convention so a future
  refactor can pick this up unchanged)
* session lifecycle: create / list / delete; chat_key='web:<sid>'

Beyond v1 (ADR-0114)
--------------------
* Delegation path: behind ``spec.web_chat.delegation_enabled`` (tenant
  opt-in, deny-by-default) substantive turns are triaged; WHERE they then
  run is the operator's ``spec.web_chat.worker_engine`` choice
  (``native`` default | ``acs`` | ``tde``, Console → Settings → Worker
  Engine). In ``acs`` mode they are dispatched
  to ``ACSRuntime(bridge="web", chat=<sid>)`` — the OS side manages,
  workers inherit the user/tenant model (ADR-0112). Worker progress is
  streamed into the chat WebSocket; the run lands in the session
  workdir so the Audit panel's ACS Workflow Graph renders it live.
  ``/delegate <task>`` forces delegation for one turn. Known M1 limit:
  worker-produced files are NOT yet auto-registered as chat artifacts
  (the artifact scan covers the subprocess path only — ADR-0114 M2.1).

Bridge-parity context (ADR-0114 amendment slice)
------------------------------------------------
The per-turn system prompt now resolves the SAME context the bridge adapter
injects, so a web-console turn behaves like a Discord/WhatsApp turn:
  * persona resolution via the cowork resolver (``_persona_prompt_block``)
  * Layer-12 voice-profile audience shaping, chat-render gated
    (``_voice_audience_block``)
  * Tier-1 user profile + Tier-2 memory index
    (``_user_profile_block`` / ``_memory_index_block``)
Every block is fail-safe: a resolution error degrades to the v1 minimal
prompt instead of breaking the chat.

What is NOT in v1
-----------------
* compliance gates other than authenticated session
* full audit hash-chain integration — the thin `web.turn.*` envelopes
  still go to a SEPARATE side-channel log. Exception (first slice of the
  queued amendment): `os_turn.started / tool_called / completed` ARE
  emitted into the canonical L16 chain per turn (EU AI Act Art. 12/13
  traceability — metadata only, mirrors the bridge adapter's event
  family, consumed by the console `/os-turns` route)

Mid-stream /btw inject (ADR-2220, landed after the note above was written)
----------------------------------------------------------------------------
The per-turn subprocess now runs `-p --input-format stream-json
--output-format stream-json`, feeds the first user message as a framed
stdin line, and keeps stdin open+registered (`_register_stdin_web`) until
the first `result` event instead of closing it right after the write. See
`inject_btw_web` below — it is the raw-stdin-fallback third of the bridge
adapter's three-stage `inject_btw` (no ClaudeCodeEngine / ECI
command_manifest layer exists on this path, so stages 1–2 do not apply),
guarded by the SAME `agents.claude_code.guard_prompt_head` neutraliser the
bridge's stdin branch uses. `routes/chat.py::send_btw_note` is the HTTP
entry point (`POST /chat/sessions/{sid}/btw`).

Engine routing
--------------
The console web-chat drives ONE OS engine for the direct (non-delegation)
path: ``claude_code`` → the ``claude -p --output-format stream-json``
subprocess path. The FOUR fail-closed pre-spawn gates (L44/LIP/L34/L35, via
``_spawn_gates.check_console_spawn_or_refusal``) run before it.

A stored ``spec.default_engine`` naming an engine removed by ADR-2091 (Hermes
and every local-Ollama engine) is mapped to ``claude_code`` on read through
``engine_registry.normalize_legacy_engine_id``. When Claude Code is missing or
not authenticated the turn stays on ``claude_code`` and surfaces an actionable
error pointing at Setup — there is no automatic engine fallback.

Other engines (opencode / codex / copilot) are still NOT drivable by the
web-chat and surface an honest up-front mismatch message naming the
configured engine.
"""
from __future__ import annotations
from corvin_core.process_signals import run_tree_safe as _run_tree_safe  # Windows: no hang on timeout

# Token Measurement Integration (ADR-0365)
try:
    from core.learning.token_measurement_hook import record_turn_metrics
    _TOKEN_MEASUREMENT_AVAILABLE = True
except ImportError:
    _TOKEN_MEASUREMENT_AVAILABLE = False
    def record_turn_metrics(*args, **kwargs):
        pass  # No-op fallback

import asyncio
import contextlib
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, NamedTuple

_THIS_DIR = Path(__file__).resolve().parent
_REPO = _THIS_DIR.parents[2]

# Vibe Engineering P-1 (ADR-0275): load the consolidated CEL pipeline by FILE PATH
# under the top-level name "context_engineering" — NOT via a sys.path insert of
# corvin_operator/ (a repo-root operator/ would re-arm the stdlib `operator` shadow, project memory
# "operator/ stdlib-Shadow-Falle"). sys.modules registration is required so the
# package's own relative imports (`from .memory_lookup import …`) resolve. Absent
# (e.g. a wheel install without the operator tree) → the feature is simply off.
_CEL_AVAILABLE = False
_cel_build_brief = None
_cel_render = None
_cel_persist_trace = None
_cel_emit_record = None
_cel_persist_assembly = None  # G1: Glass-Box assembly persistence (console parity)
_cel_build_sections = None
_cel_record_outcome = None  # G4: outcome-feedback loop (ADR-0269 Phase-4b)
_cel_capture_decision = None  # ADR-0407: decision-point capture (outbound hook)
_cel_discard_pending = None   # refused turn → drop its candidate goal (R8-CEL-4)
try:
    import importlib.util as _ilu  # noqa: PLC0415
    # Source tree → <repo>/corvin_operator/context_engineering. Wheel → the vendored
    # copy under _vendor/corvin_operator/. Resolving only the first left the CEL
    # unimportable on every pip install, and because the load sits in a
    # try/except the feature just reported itself unavailable (fixed 2026-08-11).
    _cel_dir = _REPO / "corvin_operator" / "context_engineering"
    if not _cel_dir.is_dir():
        from ._operator_bootstrap import vendor_operator_root as _vor  # noqa: PLC0415
        _vroot = _vor()
        if _vroot is not None:
            _cel_dir = _vroot / "context_engineering"
    _cel_spec = _ilu.spec_from_file_location(
        "context_engineering", str(_cel_dir / "__init__.py"),
        submodule_search_locations=[str(_cel_dir)])
    if _cel_spec and _cel_spec.loader:
        _cel_mod = _ilu.module_from_spec(_cel_spec)
        sys.modules["context_engineering"] = _cel_mod
        _cel_spec.loader.exec_module(_cel_mod)
        _cel_build_brief = _cel_mod.build_brief
        _cel_render = _cel_mod.render_brief_to_text
        _cel_persist_trace = _cel_mod.persist_trace
        _cel_emit_record = _cel_mod.emit_decision_record
        # G1 (Glass Box): the console must persist the assembly record too, not
        # just the trace + decision record. Until now persist_assembly ran ONLY on
        # the bridge path (adapter.py), so GET /vibe-engineering/prompt/{turn}
        # returned found:false for console turns — the Glass Box was empty on the
        # very surface it lives on. These give the console the same Layer-B record.
        _cel_persist_assembly = _cel_mod.persist_assembly
        _cel_build_sections = _cel_mod.build_sections
        # ACTIVE brain (ADR-0282/0283), wired in review R6. The console owns the
        # Vibe Engineering surface AND the pipeline editor, yet only ever called
        # the deterministic `build_brief`: an operator who dragged `llm_synthesis`
        # or `toolforge` into their pipeline got stages recorded `deferred` on
        # every console turn and never run. `run_full_pipeline_async` is the
        # event-loop twin of the bridge's entry point — same two-gate enforcer,
        # with the blocking `claude -p` synthesis on `asyncio.to_thread`.
        _cel_run_full_async = _cel_mod.run_full_pipeline_async
        _cel_render_skills = _cel_mod.render_skill_bindings
        _cel_apply_tools = _cel_mod.apply_tool_bindings
        # ADR-0407 amendment — decision-point capture (OUTBOUND). Ship-dark behind
        # cel_load_bearing_anchor; the wrapper re-checks the flag, so a default
        # install never writes and the turn is byte-identical.
        _cel_capture_decision = _cel_mod.maybe_capture_decision_point
        _cel_discard_pending = getattr(_cel_mod, "discard_pending_goal", None)
        _CEL_AVAILABLE = True
        # G4 (ADR-0269 Phase-4b): record_turn_outcome lives in stages.grades and is
        # NOT re-exported from the package __init__ — bind it from the submodule in a
        # SEPARATE try so a miss here can never disable CEL (it once did: an
        # AttributeError in the main block flipped _CEL_AVAILABLE to False).
        try:
            from context_engineering.stages.grades import (  # noqa: PLC0415
                record_turn_outcome as _rto)
            _cel_record_outcome = _rto
        except Exception:  # noqa: BLE001 — outcome loop simply stays off
            _cel_record_outcome = None
except Exception:  # noqa: BLE001 — CEL absent → feature off, turns unchanged
    _CEL_AVAILABLE = False
_FORGE_PATH = _REPO / "corvin_operator" / "forge"
if str(_FORGE_PATH) not in sys.path:
    sys.path.insert(0, str(_FORGE_PATH))

from forge import paths as _forge_paths  # noqa: E402
from . import task_manager as _task_manager  # noqa: E402
from . import audit as _console_audit  # noqa: E402  — L16 audit chain for execution_context
from . import _spawn_gates  # noqa: E402  — shared fail-closed pre-spawn chokepoint
from . import feature_flags as _feature_flags  # noqa: E402  — ship-dark registry + worker engine
from .execution_context import (  # noqa: E402
    ExecutionContextBuilder, EngineId, DelegationMode, detect_model_source,
)
from .language_resolution import (  # noqa: E402  — ADR-0650 Phase 4 turn language
    load_default_language, load_profile_language, resolve_turn_language,
    store_language_context_in_metadata,
)

# Canonical bridge audit chain (L16) — os_turn.* traceability for web turns
# (EU AI Act Art. 12/13). Best-effort import mirroring the `_cowork is not
# None` guard style: the console must come up even when the bridge tree is
# absent. write_event() is flock-protected, so the console appending to the
# same chain as the adapter is safe cross-process.
_BRIDGES_SHARED = _REPO / "corvin_operator" / "bridges" / "shared"
_bridge_audit = None
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    import audit as _bridge_audit  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _bridge_audit = None

# Claude CLI resolution (shared with the bridge + WorkerEngine) and PATH
# repair. A service manager starts this process with a minimal PATH, so the
# CLI in ~/.local/bin (native installer), ~/.npm-global/bin, nvm, Volta, …
# is invisible to every bare shutil.which("claude") probe — engine
# detection, the dashboard, the healer — not just to the spawn. harden_path
# APPENDS the install dirs that actually hold the CLI, once, at import.
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    import helper_model as _helper_model  # type: ignore  # noqa: E402
    _added_path_dirs = _helper_model.harden_path()
    if _added_path_dirs:
        import logging as _logging  # noqa: E402

        _logging.getLogger(__name__).info(
            "claude CLI install dir(s) appended to PATH: %s", _added_path_dirs,
        )
except Exception:  # noqa: BLE001
    _helper_model = None

# ADR-0171 — universal engine-span audit (role=os for console OS turns).
# Best-effort; a missing module must never break a turn (spans are additive).
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    import engine_span as _espan  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _espan = None

# Voice-profile loader — MUST be the SAME resolver the console profile route
# (routes/profile.py) writes through and the Discord/WhatsApp pipeline reads,
# so the console-chat annotation pipeline (LERN-ZUGABE + METAPHER) actually sees
# the operator's saved voice_audience_* settings. The module is XDG-aware
# (~/.config/corvin-voice/profile.json when XDG_CONFIG_HOME is set, else
# voice_dir()); reading a hardcoded tenant_home/voice/profile.json here silently
# diverged from the writer (reader != writer) and killed both features.
_voice_profile = None
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    import profile as _voice_profile  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _voice_profile = None

# Cowork persona resolver (optional on-top plugin) — the SAME resolver the
# bridge adapter uses (corvin_operator/cowork/lib/resolver.py) so the console web-chat
# resolves the SAME persona system-prompt the Discord/WhatsApp pipeline does
# instead of running a persona-less prompt (ADR-0114 parity slice). Best-effort,
# mirroring the other bridge-tree imports: absence degrades to "no persona
# block" (the prior v1 behaviour) rather than a crash.
_cowork = None
try:
    _cowork_lib = _REPO / "corvin_operator" / "cowork" / "lib"
    if not (_cowork_lib / "resolver.py").is_file():
        # Wheel layout: corvin_operator/ lives in the vendored copy, not repo-relative.
        try:
            from ._operator_bootstrap import vendor_operator_root  # noqa: PLC0415
            _vroot = vendor_operator_root()
        except Exception:  # noqa: BLE001
            _vroot = None
        if _vroot is not None:
            _cowork_lib = _vroot / "cowork" / "lib"
    if (_cowork_lib / "resolver.py").is_file():
        if str(_cowork_lib) not in sys.path:
            sys.path.insert(0, str(_cowork_lib))
        import resolver as _cowork  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _cowork = None

# Tier-2 memory index loader — the SAME module the bridge adapter reads through
# _memory_index_block(). Global / XDG-canonical, like the voice profile. (The
# Tier-1 user-profile block reuses _voice_profile.for_system_prompt(); the
# `profile` module exposes both for_tts_audience() and for_system_prompt().)
_memory_mod = None
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    import memory as _memory_mod  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _memory_mod = None

# Adaptive OS-engine model (ADR-0112 engine-model split: OS turns run
# Haiku/Sonnet by payload size; workers inherit the user model). Best-effort:
# without the module the subprocess falls back to the CLI default model.
_model_selector = None
try:
    import model_selector as _model_selector  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    _model_selector = None

# ADR-2091 legacy-engine mapping — ONE shared helper (bridges/shared), never a
# console-local copy. Absence (vendoring glitch) degrades to identity: a stored
# legacy id then surfaces the honest "engine not drivable" message.
try:
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    from engine_registry import normalize_legacy_engine_id as _normalize_legacy_engine_id  # type: ignore  # noqa: E402
except Exception:  # noqa: BLE001
    def _normalize_legacy_engine_id(engine_id):  # type: ignore[no-redef]
        return engine_id

import logging  # noqa: E402

_log = logging.getLogger(__name__)

# ── Per-session structured debug log ────────────────────────────────────────
# Writes to <workdir>/chat_debug.jsonl — independent of L16 audit chain.
# Never raises; debug logging must not break production turns.
_dbg_lock = threading.Lock()
_DBG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per file, then rotate


def _dbg(workdir: Path, event: str, **fields) -> None:
    """Append one debug event to <workdir>/chat_debug.jsonl."""
    path = workdir / "chat_debug.jsonl"
    rec: dict = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
    for k, v in fields.items():
        try:
            json.dumps(v)
            rec[k] = v
        except (TypeError, ValueError):
            rec[k] = str(v)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    try:
        with _dbg_lock:
            if path.exists() and path.stat().st_size > _DBG_MAX_BYTES:
                p1 = path.with_suffix(".jsonl.1")
                if p1.exists():
                    p1.replace(path.with_suffix(".jsonl.2"))
                path.replace(p1)
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:  # noqa: BLE001
        pass


CHANNEL = "web"
_SID_BYTES = 16  # → 22-char url-safe base64

# ── Voice annotation pipeline (LERN-ZUGABE + METAPHER) ────────────────

def _resolve_voice_scripts_dir() -> Path:
    """Locate corvin_operator/voice/scripts in source OR wheel layout. In a wheel the
    repo-relative path lands in site-packages (no corvin_operator/), so fall back to the
    vendored copy — else the LERN-ZUGABE / METAPHER voice annotation (summarize.py)
    silently no-ops on a pip install (the 'Konsolen-Learning schlug nicht durch'
    class). Mirrors personas.py / landing.py."""
    src = _REPO / "corvin_operator" / "voice" / "scripts"
    if src.is_dir():
        return src
    try:
        from ._operator_bootstrap import vendor_operator_root  # noqa: PLC0415
        vroot = vendor_operator_root()
    except Exception:  # noqa: BLE001
        vroot = None
    if vroot is not None:
        vendored = vroot / "voice" / "scripts"
        if vendored.is_dir():
            return vendored
    return src


_SCRIPTS_DIR = _resolve_voice_scripts_dir()
# Openers that mean "this text already carries a metaphor" — used below to skip
# the second annotation spawn. SSOT is summarize.py::_METAPHER_MARKERS, the list
# its METAPHER system prompt instructs the model to start with; this is a
# hand-copy (the console cannot import a voice script) and must move with it.
# It did not move with 381d330a (ADR-0780, 2026-09-17), so the check matched
# nothing and every turn appended a second metaphor.
# Guard: corvin_operator/voice/scripts/test_summarize.py::
#        test_metapher_markers_agree_across_summarize_adapter_chat_runtime
_METAPHER_MARKERS = (
    "Bildlich gesagt,", "Mit anderen Worten,", "Wenn man so will,",
    "Übersetzt ins Menschliche,",
    "As a picture,", "In other words,", "Suppose,", "Think of it like",
)


# Voice-annotation latency budget. The LERN-ZUGABE / METAPHER suffix spawns
# `claude -p` (Haiku) once per requested mode. On a COLD / fresh install that
# call burns its full internal timeout (~50s each) — and,
# because it used to sit on the critical path BEFORE the turn's `done` event,
# it froze the composer + mic (`disabled={streaming}`) for 1-2 minutes after
# EVERY turn. Symptom (verified via live browser E2E): turn 1 is spoken, then
# the UI appears stuck and no further turn can be sent/spoken. We now HARD-CAP
# each subprocess and skip the (secondary) metaphor once the budget is spent,
# so a slow machine degrades to no-annotation-this-turn instead of a frozen UI.
# A healthy machine (fast Haiku ~3s/call) stays well under budget and is
# unaffected. See the annotation call sites in the claude turn path.
_ANN_CALL_TIMEOUT_S = 8   # per subprocess.run — hard-killed past this
_ANN_TOTAL_BUDGET_S = 5   # skip any remaining call once elapsed exceeds this


# --- ADR-2236: background children of a turn ---------------------------------
_BG_SCOPE_MOD: Any = None  # ADR-2236 cached module, False when unavailable


def _load_bg_scope() -> Any:  # ADR-2236
    """Import ``bg_scope`` from corvin_operator/bridges/shared (shared with the bridges).

    Searched upward from this file so it works from a checkout and from an install;
    ``None`` (feature inert, turn unchanged) when it cannot be found.
    """
    global _BG_SCOPE_MOD
    if _BG_SCOPE_MOD is None:
        _BG_SCOPE_MOD = False
        for parent in Path(__file__).resolve().parents:
            shared = parent / "corvin_operator" / "bridges" / "shared"
            if (shared / "bg_scope.py").is_file():
                if str(shared) not in sys.path:
                    sys.path.insert(0, str(shared))
                try:
                    import bg_scope as _m  # noqa: PLC0415
                    _BG_SCOPE_MOD = _m
                except Exception:  # noqa: BLE001
                    _BG_SCOPE_MOD = False
                break
    return _BG_SCOPE_MOD or None


_STATUS_MARKERS_MOD: Any = None  # CONCEPT-0114 cached module, False when unavailable


def _status_icon(name: str) -> str:
    """Status icon from the one shared vocabulary; empty when the helper is absent."""
    _status_marker_block()  # loads the module once
    return _STATUS_MARKERS_MOD.icon(name) if _STATUS_MARKERS_MOD else ""


def _status_marker_block() -> str:
    """The chat status-marker rule, shared verbatim with the bridge adapter.

    Loaded from corvin_operator/bridges/shared like ``bg_scope`` so Discord and the
    console speak one icon vocabulary. Empty string (prompt unchanged) when the
    module cannot be found — a missing helper never breaks a chat turn.
    """
    global _STATUS_MARKERS_MOD
    if _STATUS_MARKERS_MOD is None:
        _STATUS_MARKERS_MOD = False
        for parent in Path(__file__).resolve().parents:
            shared = parent / "corvin_operator" / "bridges" / "shared"
            if (shared / "status_markers.py").is_file():
                if str(shared) not in sys.path:
                    sys.path.insert(0, str(shared))
                try:
                    import status_markers as _m  # noqa: PLC0415
                    _STATUS_MARKERS_MOD = _m
                except Exception:  # noqa: BLE001
                    _STATUS_MARKERS_MOD = False
                break
    if not _STATUS_MARKERS_MOD:
        return ""
    return "\n\n" + _STATUS_MARKERS_MOD.status_marker_rule()


# First words of a shell command that can reach the outside world (or push state out of the
# workspace): a turn that ran one of these is handed to the user after a restart instead of
# being re-run (turn_recovery.outbound_tools). Names only — the command is never recorded.
_OUTBOUND_COMMAND_WORDS = frozenset((
    "curl", "wget", "gh", "mail", "mailx", "sendmail", "ssh", "scp", "rsync", "sftp", "ftp",
    "aws", "gcloud", "az", "kubectl", "helm", "docker", "twine", "npm", "yarn", "pnpm",
    "cargo", "pip", "telegram-send", "slack", "discord",
))


def _bash_effect_class(tool_input: Any) -> str | None:
    """``"outbound_possible"`` when a Bash command's leading words name a sender, else ``None``.
    ``git push``/``git send-email`` count; a plain ``git status`` does not."""
    try:
        cmd = str((tool_input or {}).get("command") or "").strip()
    except Exception:  # noqa: BLE001
        return None
    if not cmd:
        return None
    for segment in re.split(r"\s*(?:&&|\|\||;|\|)\s*", cmd):
        words = segment.strip().split()
        while words and (words[0] in ("sudo", "env", "nohup", "time") or "=" in words[0]):
            words = words[1:]
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1].lower()
        if head in _OUTBOUND_COMMAND_WORDS:
            return "outbound_possible"
        if head == "git" and len(words) > 1 and words[1].lower() in ("push", "send-email", "request-pull"):
            return "outbound_possible"
    return None


def _stop_proc(proc: Any, grace_s: float = 5.0, *, reason: str = "unspecified",  # ADR-2236
               tenant_id: str = "_default", sid_fingerprint: str | None = None) -> None:
    """SIGTERM first, SIGKILL after *grace_s* if it is still there.

    Measured on the real CLI: SIGKILL leaves its background children ORPHANED (still
    running, unowned); SIGTERM lets the CLI end them itself. So a scope is stopped with
    SIGTERM, and SIGKILL stays the fallback for a CLI that does not react.

    Every signal is recorded first (``process_signals``) with the caller's *reason*, so an
    exit 143 can be matched to who sent it.
    """
    from corvin_core.process_signals import hard_kill, send_signal  # noqa: PLC0415 - leaf module, no cycle
    import signal as _signal  # noqa: PLC0415

    def _send(sig: int, why: str) -> None:
        with contextlib.suppress(ProcessLookupError):
            send_signal(proc.pid, sig, reason=why, tenant_id=tenant_id, sid_fingerprint=sid_fingerprint)

    _send(_signal.SIGTERM, reason)

    def _kill_if_alive() -> None:
        if proc.returncode is None:
            # hard_kill, not send_signal(SIGKILL): Windows has no SIGKILL (Popen.kill there).
            with contextlib.suppress(ProcessLookupError, OSError):
                hard_kill(proc, reason=f"{reason}:grace_expired", tenant_id=tenant_id,
                          sid_fingerprint=sid_fingerprint)

    try:
        asyncio.get_running_loop().call_later(grace_s, _kill_if_alive)
    except RuntimeError:           # no running loop: nothing can wait, stop it for good
        _kill_if_alive()


def _bg_status_event(bgs: Any, tracker: Any) -> dict[str, Any]:  # ADR-2236
    """The ``bg_status`` stream event: which background children are open right now.

    Descriptions are model-authored free text and never leave the server (kind and
    age only).
    """
    now = time.time()
    scrub = getattr(bgs, "safe_description", None)
    return {
        "type": "bg_status",
        "open": len(tracker.open_children),
        # `label` is the ADR-2236 D9 scrubbed description (one line, no mentions,
        # e-mail/secret/token shapes replaced) — the one function every status
        # line uses. `id` is the CLI's task id, only a stable row key.
        "children": [
            {"id": str(c.task_id)[:64], "kind": c.kind, "state": c.state,
             "age_s": int(now - c.started_at),
             "label": (scrub(c.description, 80) if callable(scrub) else "")}
            for c in tracker.all_children[-20:]
        ],
    }


def _annotation_enabled() -> bool:
    """Cheap, spawn-free "could _compute_web_annotation_suffix produce anything?".

    Mirrors that function's own gates (chat-render opt-in + at least one of
    learning/metaphors) WITHOUT running the LLM passes. Exists so the stream can
    tell the client, at the FIRST result event, that a second one is coming:
    the client speaks every result event it sees, so an annotated turn used to
    fire TWO full /voice/tts syntheses — the playback of the first is superseded
    client-side, but the server-side synthesis has already run to completion (and
    archived an orphan file). Cancelling the request would not help either: the
    route is a sync `def`, so a client disconnect does not stop the subprocess.
    """
    if _voice_profile is None:
        return False
    try:
        raw: dict[str, Any] = _voice_profile.load(force=True) or {}
        if not _voice_profile.chat_render_enabled():
            return False
    except Exception:  # noqa: BLE001
        return False
    return (int(raw.get("voice_audience_learning") or 0) > 0
            or raw.get("voice_audience_metaphors") == "on")


async def _compute_web_annotation_suffix(text: str, tenant_id: str) -> str:
    """Append LERN-ZUGABE and/or METAPHER suffix mirroring the voice pipeline.

    Reads voice_audience_* from the tenant voice profile.  Returns the raw
    suffix string (no leading separator) or "" when annotations are not
    requested or any step fails.  Never raises.

    Latency-bounded: each spawned ``claude -p`` is hard-capped at
    ``_ANN_CALL_TIMEOUT_S`` and the metaphor pass is skipped once the running
    turn has already spent ``_ANN_TOTAL_BUDGET_S`` on annotation, so a cold
    engine never freezes the chat composer waiting on the annotation.
    """
    if not text or not text.strip():
        return ""
    if _voice_profile is None:
        return ""
    try:
        # Canonical voice profile (global, XDG-aware) — the SAME file the console
        # profile editor writes and the adapter voice pipeline reads. force=True
        # bypasses the in-module cache so a just-saved Learning/Metaphern toggle
        # takes effect on the next turn. (tenant_id is intentionally unused: the
        # voice profile is global today, matching routes/profile.py's writer.)
        raw: dict[str, Any] = _voice_profile.load(force=True) or {}
    except Exception:  # noqa: BLE001
        return ""

    # Layer-12 chat-render gate: the LERN-ZUGABE / METAPHER annex is VOICE-ONLY
    # by default. It only belongs in the (text) chat bubble when the user opted
    # in via voice_audience_chat_render=on — mirroring adapter.py:2829, which
    # gates the bridge's main-reply audience-block injection on the same flag.
    # Without this, the console rendered the annex in text even with chat_render
    # off, diverging from the Discord/WhatsApp text reply.
    try:
        if not _voice_profile.chat_render_enabled():
            return ""
    except Exception:  # noqa: BLE001
        return ""

    want_appendix = int(raw.get("voice_audience_learning") or 0) > 0
    want_metapher = raw.get("voice_audience_metaphors") == "on"
    if not want_appendix and not want_metapher:
        return ""

    summarizer = _SCRIPTS_DIR / "summarize.py"
    if not summarizer.exists():
        return ""

    env = os.environ.copy()
    env["VOICE_HOOK_RECURSION"] = "1"
    annotated = text
    _t0 = time.monotonic()

    if want_appendix:
        try:
            _in = annotated
            out = await asyncio.to_thread(
                lambda: _run_tree_safe(
                    [sys.executable, str(summarizer), "--lang", "de", "--appendix-mode"],
                    input=_in, capture_output=True, text=True,
                    # Pin the codec. `text=True` alone encodes stdin with the
                    # locale codec (cp1252 on German Windows); one emoji in the
                    # reply kills subprocess's stdin writer THREAD with
                    # UnicodeEncodeError, which — not being an OSError — escapes
                    # `_stdin_write` before `stdin.close()`, so the child never
                    # sees EOF and this call blocks for the whole timeout. The
                    # `except Exception: pass` below then swallows it, so the
                    # LERN-ZUGABE / metaphor annex just silently vanished from the
                    # chat while costing the turn the full annotation budget.
                    encoding="utf-8", errors="replace",
                    env=env, timeout=_ANN_CALL_TIMEOUT_S, check=True,
                )
            )
            if out.stdout.strip():
                annotated = out.stdout.strip()
        except Exception:  # noqa: BLE001
            pass

    # Skip the (secondary) metaphor pass once the turn has already spent the
    # annotation budget — a cold appendix call must not chain into a second slow
    # spawn and double the composer freeze. The learning appendix is primary.
    if want_metapher and (time.monotonic() - _t0) < _ANN_TOTAL_BUDGET_S:
        tail = annotated[-300:] if len(annotated) > 300 else annotated
        if not any(m in tail for m in _METAPHER_MARKERS):
            try:
                _in = annotated
                # Cap this call's OWN timeout to what's left of a single
                # _ANN_CALL_TIMEOUT_S-sized window since turn start, not a
                # fresh full _ANN_CALL_TIMEOUT_S on top of whatever the
                # appendix call already spent — otherwise a 4.9s appendix call
                # (just under the 5s gate above) plus a full 8s metaphor
                # timeout could still freeze the composer for ~13s, well past
                # what "total budget" implies.
                _remaining = max(1.0, _ANN_CALL_TIMEOUT_S - (time.monotonic() - _t0))
                out = await asyncio.to_thread(
                    lambda: _run_tree_safe(
                        [sys.executable, str(summarizer), "--lang", "de", "--metapher-mode"],
                        input=_in, capture_output=True, text=True,
                        # Pin the codec — see the appendix call above.
                        encoding="utf-8", errors="replace",
                        env=env, timeout=_remaining, check=True,
                    )
                )
                if out.stdout.strip():
                    annotated = out.stdout.strip()
            except Exception:  # noqa: BLE001
                pass

    suffix = annotated[len(text):]
    return suffix.lstrip() if suffix else ""
_MAX_SESSIONS_PER_TENANT = 50
_WEB_AUDIT_LOG_NAME = "web_chat.jsonl"  # SEPARATE from canonical chain
_TITLE_MAX_CHARS = 120
# Auto-title cap is shorter than the persisted max so the sidebar stays
# readable; manual renames may use the full 120.
_AUTO_TITLE_MAX_CHARS = 60  # kept for reference; word-limit takes precedence
_AUTO_TITLE_WORD_LIMIT = 4


@dataclass
class WebChatSession:
    sid: str
    tenant_id: str
    created_at: float
    last_active_at: float
    title: str = ""
    turn_count: int = 0
    workdir: Path = field(default_factory=Path)
    # ADR-0650 Phase 4 — the language decision for the turn currently in flight.
    # Transient per-turn state, deliberately NOT persisted in the session meta
    # (_session_from_meta rebuilds every field explicitly): the resolver runs
    # once per turn and must never carry a stale decision across turns.
    language_context: dict[str, Any] | None = field(default=None, repr=False)
    # ADR-0649 Phase 1 — task_id for bridge resume (optional, transient).
    # Set by web API when context is task-scoped; used by _infinite_session_context_block()
    # to load prior session state via SessionBridger.resume_from_bridge().
    task_id: str | None = field(default=None, repr=False)
    # ADR-0080 — the task of the turn currently IN FLIGHT, as (tasks_dir, task_id).
    # Transient per-turn state exactly like language_context above, never persisted
    # (_session_from_meta rebuilds every field explicitly). Written once per turn by
    # _stream_turn_impl right after create_task and read ONLY by
    # _finalize_in_flight_task(), the seam that guarantees a terminal event when the
    # turn ends without one. One turn per session at a time (_session_turn_lock in
    # routes/chat.py), so a single slot is sufficient.
    in_flight_task: tuple[Path, str] | None = field(default=None, repr=False)
    # CONCEPT-0128: the per-turn tracker of the project explorer (None when the chat has no project attached).
    # Transient exactly like in_flight_task: never persisted, set by stream_turn, read at the tool_use site.
    activity_turn: Any = field(default=None, repr=False)
    # Release review R10: the attached project is judged ONCE per turn (manifest + L34) and the same answer feeds the CLI args, the
    # spawn env and the system prompt. ("unset" = not judged yet this turn.)
    attachment_parts: Any = field(default="unset", repr=False)
    # Set by _stream_turn_impl's cancel path when the turn had ALREADY delivered its
    # answer ("final": the closing result was yielded; "children_open": the answer
    # was yielded while background children were still running, ADR-2236). Read
    # once by _finalize_in_flight_task: such a turn is never re-run by turn
    # recovery — measured on a fresh system 2026-10-21 (round 2): a restart during
    # a background scope persisted "GESTARTET\n[answer cancelled here]", recovery
    # re-ran the request and the user got the answer twice plus a second copy of
    # the background job.
    in_flight_answered: str = field(default="", repr=False)
    # ADR-2363: "main" (every chat until then) or "side" (the idea board of a main chat, CONCEPT-0150);
    # a side chat names its main chat in parent_sid. Persisted; a meta file without them is a main chat.
    kind: str = "main"
    parent_sid: str | None = None

    @property
    def chat_key(self) -> str:
        return f"{CHANNEL}:{self.sid}"


# ── On-disk session store ─────────────────────────────────────────────


def _store_dir(tenant_id: str) -> Path:
    return _forge_paths.tenant_global_dir(tenant_id) / "web_chat" / "sessions"


def _meta_path(tenant_id: str, sid: str) -> Path:
    return _store_dir(tenant_id) / f"{sid}.json"


def _workdir(tenant_id: str, sid: str) -> Path:
    # The dir name is the chat_key (``web:<sid>``). The ``:`` is legal on POSIX
    # but ILLEGAL in a Windows filename → on Windows this is sanitised to
    # ``web_<sid>`` so create_session's mkdir no longer raises WinError 267 (no
    # chat could be created on a fresh Windows install). safe_session_subdir is a
    # POSIX no-op + honours any pre-existing legacy dir, so Linux/macOS are byte-
    # identical (no migration, no reader≠writer drift — every reader calls here).
    return _forge_paths.safe_session_subdir(
        _forge_paths.tenant_sessions_dir(tenant_id), f"{CHANNEL}:{sid}")


# ── ADR-0194 Phase 1 — per-turn voice artifact ───────────────────────────────
# The spoken audio for a turn already exists server-side: /voice/tts summarises
# the reply, shells out to say.py (which WRITES an audio file), returns the bytes
# — and then deletes the file. Keeping that file inside the session workdir turns
# it into an ordinary chat artifact for free: _artifact_mime() classifies audio/*,
# the workdir route serves it inline, ArtifactCard renders a real <audio> player,
# and it is erased with the session (Layer 33/36). No extra synthesis and — because
# /voice/tts runs AFTER the turn's `done` — no added turn latency, so the composer
# never stalls waiting for TTS (the freeze class fixed in 0.10.36).
_VOICE_SUBDIR = "voice"


def voice_key(text: str) -> str:
    """Stable key for a turn's spoken audio, derived from the turn TEXT.

    Writer (/voice/tts, which synthesises when the user actually hears the reply)
    and reader (history rehydrate) never share a turn id — a persisted turn has no
    identifier of its own. A hash of the NORMALISED text is what lets them meet:
    the streamed `result` text and the persisted `combined_text` differ in
    whitespace/trailing newlines, which must NOT yield a different key.
    """
    import hashlib  # noqa: PLC0415 — local: only this helper needs it
    norm = re.sub(r"\s+", " ", (text or "")).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def voice_dir(tenant_id: str, sid: str) -> Path:
    """Session-scoped directory holding this chat's per-turn voice audio."""
    return _workdir(tenant_id, sid) / _VOICE_SUBDIR


#: Subdirectory for the chat's whole-session voice SUMMARY (one audio +
#: metadata file, always overwritten on regeneration) — deliberately
#: separate from _VOICE_SUBDIR: per-turn audio there is pruned oldest-first
#: by prune_voice_archive(), which globs and groups files by voice_key(text)
#: hash. This file has no such key (a recap is reworded on every
#: regeneration) and a fixed name, so sharing the directory would risk the
#: pruner either never recognising it (never evicted, harmless) or — if that
#: logic ever changes to a plain oldest-first sweep — silently deleting it.
_VOICE_SUMMARY_SUBDIR = "voice-summary"


def session_summary_dir(tenant_id: str, sid: str) -> Path:
    """Session-scoped directory holding this chat's whole-session voice summary."""
    return _workdir(tenant_id, sid) / _VOICE_SUMMARY_SUBDIR


# ── ADR-0194 Phase 3 — full read-aloud segmentation ──────────────────────────
# The automatic voice is a SUMMARY by construction (/voice/tts runs the reply
# through summarize.py, ≤400 chars). Phase 3 adds the other rendering: speak the
# WHOLE answer, split into segments a TTS provider will accept (OpenAI TTS-1 caps
# at 4096 chars) and a listener can follow.
#
# The load-bearing invariant is COVERAGE: concatenating the segments must
# reproduce every word of the input, in order. A splitter that silently drops a
# tail would reintroduce exactly the defect this phase exists to remove — "a big
# part is never actually read aloud".
_VOICE_SEGMENT_MAX_CHARS = 1800


# Scripts written without spaces between words. A long run in one of these is
# NOT a "token" in the sense the oversized-token rule protects (a URL, an
# identifier) — it is ordinary prose that simply has no space to break at, so
# slicing it by length cuts no word in half. Deliberately narrow: CJK
# ideographs + kana + Hangul + Thai. Latin/Cyrillic/Greek/Arabic runs are NOT
# listed — an oversized token there really is one token and must stay whole.
_SPACE_FREE_SCRIPT_RANGES = (
    (0x3000, 0x303F),   # CJK punctuation (。、，！？ …) — part of the prose
    (0x3040, 0x30FF),   # Hiragana + Katakana
    (0x3400, 0x4DBF),   # CJK Unified Ideographs Extension A
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0xAC00, 0xD7AF),   # Hangul syllables
    (0xF900, 0xFAFF),   # CJK Compatibility Ideographs
    (0xFF00, 0xFFEF),   # Fullwidth forms (！？，：ABC …)
    (0x0E00, 0x0E7F),   # Thai
)

# A token that must never be sliced: a URL / path / bare identifier is ONE atom,
# and half of it is unspeakable noise. Deliberately narrow — everything else
# oversized gets sliced, because respecting the provider cap matters more.
_URLISH_RE = re.compile(r"^[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+$")


def _is_space_free_script(token: str) -> bool:
    """True iff slicing *token* by length is safe — i.e. it is prose in a script
    with no word spaces, rather than a single unsplittable atom.

    The test is NOT "is it majority CJK". That was the first attempt and it was
    wrong in the direction that hurts: a Chinese TECHNICAL answer (CJK prose with
    Latin API names, no spaces, and CJK punctuation — which the ranges did not
    even count) fell under 50% and was left as one 8000-char segment, which the
    route then clamped to 4000 and dropped HALF the answer silently. Worse than
    the loud failure it replaced.

    So: slice anything that carries real space-free-script content and is not
    URL-ish. A URL never contains an ideograph, so the two never collide.
    """
    if not token:
        return False
    if _URLISH_RE.match(token):
        return False        # a URL/path/identifier is one atom — never cut it
    return any(
        any(lo <= ord(ch) <= hi for lo, hi in _SPACE_FREE_SCRIPT_RANGES)
        for ch in token
    )


def split_for_speech(text: str, max_chars: int = _VOICE_SEGMENT_MAX_CHARS) -> list[str]:
    """Split *text* into speakable segments of at most *max_chars*.

    Boundary preference: paragraph → sentence → word. A single "word" longer than
    max_chars (a URL, a base64 blob, a hash) is emitted WHOLE rather than cut: a
    mid-token cut is unspeakable anyway, and honouring the cap there would corrupt
    the only thing the cap protects — the provider's input.

    Coverage is the contract, not a nice-to-have: every word of the input appears
    exactly once, in order, across the returned segments.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    # Sentence-ish units, each keeping its own terminator; blank lines are
    # paragraph breaks and therefore natural segment boundaries too.
    units: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        # ASCII terminators split ONLY when followed by whitespace. A bare
        # [.!?] class also fires inside tokens — "example.com", "3.14", "z.B." —
        # tearing a URL apart into unspeakable fragments (caught by
        # test_oversized_single_token_is_emitted_whole_not_cut).
        #
        # CJK terminators (。！？) split with NO whitespace requirement, because
        # Chinese/Japanese don't put a space after the full stop — and they're
        # unambiguous: unlike '.', they never occur inside a URL or a decimal.
        # Without this the ASCII-only rule matched nothing in CJK text, the
        # space-based word splitter below made no progress either, and a whole
        # answer came back as ONE oversized segment (reproduced: 2800 chars for
        # Chinese WITH full stops, 5000 without). Past the provider's 4096-char
        # cap say.py exits non-zero, /voice/segment returns 204, and playFull
        # reads 204 as end-of-playlist — so a CJK answer got no read-aloud at
        # all, silently. That is the exact defect Phase 3 exists to remove.
        for part in re.split(r"(?<=[.!?])\s+|(?<=[。！？])", para):
            part = part.strip()
            if part:
                units.append(part)

    segments: list[str] = []
    cur = ""

    def _flush() -> None:
        nonlocal cur
        if cur:
            segments.append(cur)
            cur = ""

    for unit in units:
        if len(unit) > max_chars:
            # One sentence bigger than a whole segment — pack it word-wise.
            _flush()
            buf = ""
            for word in unit.split():
                if len(word) > max_chars and _is_space_free_script(word):
                    # A single "word" over the cap that is CJK/Thai-like: the
                    # space-based packing above cannot shrink it (the script has
                    # no word spaces), so emitting it whole would blow the
                    # provider limit and silently kill the whole read-aloud.
                    # Slicing mid-run is safe here precisely BECAUSE the script
                    # has no spaces — there is no word to cut in half. An
                    # oversized LATIN token (a long URL) still falls through and
                    # is emitted whole: cutting that IS destructive, and an
                    # unspeakable URL fragment is worse than an oversized one.
                    if buf:
                        segments.append(buf)
                        buf = ""
                    for i in range(0, len(word), max_chars):
                        chunk = word[i:i + max_chars]
                        if len(chunk) == max_chars:
                            segments.append(chunk)
                        else:
                            buf = chunk  # remainder keeps packing
                    continue
                if buf and len(buf) + 1 + len(word) > max_chars:
                    segments.append(buf)
                    buf = word
                else:
                    buf = f"{buf} {word}" if buf else word
            cur = buf
            continue
        if cur and len(cur) + 1 + len(unit) > max_chars:
            _flush()
        cur = f"{cur} {unit}" if cur else unit
    _flush()
    return segments


def find_turn_voice(tenant_id: str, sid: str, text: str,
                    key: str | None = None) -> Path | None:
    """Return the persisted voice file for a turn's *text*, or None.

    *key* pins the voice_key explicitly (the turn's persisted ``voice_key``
    hint); *text* is only hashed as the legacy fallback when it is absent.

    Extension is provider-dependent (say.py emits OGG-Opus / MP3 / WAV and does
    NOT transcode), so match on the key and take whatever extension landed.
    """
    vdir = voice_dir(tenant_id, sid)
    k = key or (voice_key(text) if text and text.strip() else None)
    if not k:
        return None
    try:
        for p in sorted(vdir.glob(f"{k}.*")):
            # A stale `<key>.<ext>.tmp` (crash / ENOSPC mid-write) also matches
            # `{k}.*`, and would otherwise be served as if it were finished audio.
            if p.suffix == ".tmp" or not p.is_file() or p.stat().st_size <= 0:
                continue
            return p
    except OSError:
        pass
    return None


def find_turn_voice_segments(tenant_id: str, sid: str, text: str,
                             key: str | None = None) -> list[Path]:
    """Archived full-read-aloud segments for a turn's text, in PLAYBACK order.

    Named `<key>-f<NN>.<ext>` by /voice/segment; the zero-padded index is what makes
    a plain lexical sort the correct playback order (`-f09` before `-f10`). The
    summary lives at `<key>.<ext>` and is deliberately NOT matched here — the two
    renderings are separate archives of the same turn.
    """
    k = key or (voice_key(text) if text and text.strip() else None)
    if not k:
        return []
    try:
        return sorted(
            p for p in voice_dir(tenant_id, sid).glob(f"{k}-f*.*")
            # A stale `-fNN.<ext>.tmp` matches this glob too, and would both be
            # served as finished audio and inflate the "voice i/N" labels.
            if p.suffix != ".tmp" and p.is_file() and p.stat().st_size > 0
        )
    except OSError:
        return []


# Per-session ceiling for the ADR-0194 voice archive. There was no cap of any
# kind: _MAX_VOICE_SEGMENTS bounds segments PER TURN and _MAX_SESSIONS_PER_TENANT
# bounds session COUNT, but a single long-lived chat accumulated speech audio for
# every turn forever (~80 KB per summary here — 500 turns is ~40 MB before
# read-aloud segments). Beyond storage that is a GDPR Art. 5(1)(e)
# storage-limitation problem: audio of replies from months ago kept with no
# purpose and no expiry.
_VOICE_ARCHIVE_MAX_BYTES = int(
    os.environ.get("CORVIN_VOICE_ARCHIVE_MAX_BYTES", str(64 * 1024 * 1024)))
# Idle window before a voice group may be evicted. Sized to PLAYBACK cadence,
# not synthesis time: the client prefetches only segment i+1 while i is
# playing, so consecutive archive writes of one live playlist are up to a full
# segment's spoken duration apart — a 1800-char segment
# (_VOICE_SEGMENT_MAX_CHARS) is ~200 s of audio (refutation finding
# 2026-07-17; the first cut used 120 s ≈ 5× say.py synthesis and a live
# playlist could look idle between writes). See prune_voice_archive.
_VOICE_PRUNE_ACTIVE_GRACE_S = int(
    os.environ.get("CORVIN_VOICE_PRUNE_GRACE_S", "300"))


def prune_voice_archive(tenant_id: str, sid: str,
                        max_bytes: int = _VOICE_ARCHIVE_MAX_BYTES,
                        keep: str | None = None) -> int:
    """Evict oldest-first until the session's voice dir fits *max_bytes*.

    Eviction is per TURN (all files sharing a voice_key), never per file. A
    turn's read-aloud is an ORDERED playlist of `<key>-fNN` files, and evicting
    them one at a time produced something strictly worse than losing the audio:
    the survivors were renumbered by attach_voice_artifacts, so the user got a
    player labelled "voice 1/3" that actually started at segment 3 of 5 — the
    first 40% of the answer silently missing, with nothing to signal it. Whole
    groups keep the only degradation the design tolerates: no player at all,
    re-synthesised on demand by the existing Replay / read-aloud controls.

    *keep* names one file (the turn's freshly written audio); its whole group is
    exempt — as is every group younger than the active-write grace window (see
    _VOICE_PRUNE_ACTIVE_GRACE_S), so the cap may be exceeded transiently by the
    current turn plus whatever was written within the grace window. Without it a
    cap smaller than a single file made every turn synthesise its audio and
    immediately delete it again — no player, ever, and the TTS spend burned
    silently on every turn. Same compromise split_for_speech already makes for
    an oversized token: honouring the cap is not worth destroying the one thing
    the cap exists to manage.

    Returns the number of files removed. Best-effort: a failure here must never
    break TTS — the archive is a convenience, the audio was already streamed to
    the caller.

    Eviction is safe by construction: a turn whose audio is gone simply renders
    without a player (find_turn_voice returns None), and the user's existing
    Replay / read-aloud controls re-synthesise it on demand. That is also why
    this needs no index — which matters, because the files are keyed by a hash
    of the text with no back-reference, so "delete the audio for turn X" is not
    expressible; oldest-first over mtime is.
    """
    if max_bytes <= 0:
        return 0
    try:
        vdir = voice_dir(tenant_id, sid)
        if not vdir.is_dir():
            return 0
        # Group by voice_key: `<key>.<ext>` (summary) and `<key>-fNN.<ext>`
        # (read-aloud segments) are all one turn's audio and live or die together.
        groups: dict[str, dict[str, Any]] = {}
        total = 0
        keep_key: str | None = None
        for p in vdir.iterdir():
            # Skip another writer's in-flight temp file: unlinking it makes that
            # writer's replace() raise FileNotFoundError and its archive is
            # silently lost. Both finders already skip .tmp; this must too.
            if not p.is_file() or p.suffix == ".tmp":
                continue
            key = p.name.split(".", 1)[0].split("-f", 1)[0]
            st = p.stat()
            g = groups.setdefault(key, {"mtime": st.st_mtime, "size": 0, "paths": []})
            # A group is as young as its NEWEST file: a playlist written now must
            # not look old just because its first segment was.
            g["mtime"] = max(g["mtime"], st.st_mtime)
            g["size"] += st.st_size
            g["paths"].append(p)
            total += st.st_size
            if keep and p.name == keep:
                keep_key = key
        if total <= max_bytes:
            return 0
        removed = 0
        # Never evict a group that is still being WRITTEN: `keep` only exempts
        # the current writer's own group, so a concurrent turn (second tab,
        # next turn racing a long read-aloud) pruning over the cap could evict
        # a playlist mid-write — the still-arriving `-fNN` segments then formed
        # a partial group that attach_voice_artifacts renumbered from 1, which
        # is exactly the renumbering defect group-eviction exists to prevent.
        # A live playlist touches its group at least once per say.py call, so
        # "newest file older than the grace window" is a safe idle signal; the
        # cap may be exceeded transiently, which the docstring already accepts
        # for the keep-group.
        _now = time.time()
        for key, g in sorted(groups.items(), key=lambda kv: kv[1]["mtime"]):
            if total <= max_bytes:
                break
            if key == keep_key:
                continue
            if _now - g["mtime"] < _VOICE_PRUNE_ACTIVE_GRACE_S:
                continue
            for path in g["paths"]:
                try:
                    path.unlink()
                except OSError:
                    continue
                removed += 1
            total -= g["size"]
        if removed:
            _log.info("voice archive for %s: evicted %d oldest file(s) to stay "
                      "under %d bytes", sid, removed, max_bytes)
        return removed
    except OSError:
        return 0


def _voice_artifact_part(path: Path, label: str) -> dict[str, Any] | None:
    """Build the artifact dict for one persisted voice file, or None if its mime
    doesn't clear the inline-artifact gate. Single source of truth for the
    path/mime/size shape — shared by history hydration (attach_voice_artifacts)
    and the live WS push (publish_voice_event) so the two can never drift."""
    mime = _artifact_mime(path)
    if not mime:
        return None
    return {
        "kind": "artifact",
        "name": path.name,
        "path": f"{_VOICE_SUBDIR}/{path.name}",
        "mime": mime,
        "size": path.stat().st_size,
        "label": label,
    }


# ── Live voice stream event (out-of-band; ADR-0194 live-replay) ─────────────
# /voice/tts and /voice/segment persist the turn's audio via _persist_turn_voice
# and return — until now the archived file only ever became a visible player on
# the NEXT page load, because attach_voice_artifacts() runs solely from the GET
# .../turns route. This is a tiny per-sid fanout so those routes can push one
# event onto the SAME session's open chat WebSocket the moment the archive
# write lands, letting the frontend attach the player to the just-finished
# message live. Deliberately NOT the CCCPubSub (ccc_pubsub.py) pattern —
# that one fans out per-TENANT for cross-tab entity events; this is scoped to
# the single tab actually viewing this chat, and a missing/slow subscriber (tab
# closed, WS mid-reconnect) must never block the REST response that owns it.
_voice_live_subs: dict[str, list[asyncio.Queue]] = {}


def subscribe_voice_live(sid: str) -> tuple[asyncio.Queue, Callable[[], None]]:
    """Subscribe to live voice-attach events for one chat session.

    Returns the queue to await events from and an idempotent unsubscribe
    callback the caller MUST invoke when the connection ends.
    """
    q: asyncio.Queue = asyncio.Queue(maxsize=16)
    _voice_live_subs.setdefault(sid, []).append(q)

    def _unsubscribe() -> None:
        subs = _voice_live_subs.get(sid)
        if not subs:
            return
        try:
            subs.remove(q)
        except ValueError:
            pass
        if not subs:
            _voice_live_subs.pop(sid, None)

    return q, _unsubscribe


def publish_voice_event(sid: str, path: Path, label: str, *, msg_id: str | None = None,
                        turn_id: str | None = None) -> None:
    """Push a live 'voice' stream event for *path* to every open subscriber of
    *sid*. Best-effort: no subscriber (no open tab, or the WS hasn't
    (re)connected yet) is the common case and must stay silent — the reload
    path (attach_voice_artifacts) still picks the file up on next load either
    way, so this is purely an additive live-attach shortcut.
    """
    subs = _voice_live_subs.get(sid)
    if not subs:
        return
    part = _voice_artifact_part(path, label)
    if part is None:
        return
    event = {
        "type": "voice",
        "name": part["name"],
        "path": part["path"],
        "mime": part["mime"],
        "size": part["size"],
        "label": part["label"],
    }
    if msg_id:
        # The message the caller synthesised this for (per-message "Voice summary"):
        # the client attaches the player there instead of to the newest turn.
        event["msg_id"] = msg_id
    if turn_id:
        event["turn_id"] = turn_id  # the turn it was made for (`result.turn_id`)
    _push_voice_live(subs, event)


def _publish_task_recap(tenant_id: str, sid: str, task_id: str) -> None:
    """Announce a finished task voice summary to the chat's open sockets (event loop only).

    Its own event type: the SPA polls task summaries and ignores it, the IDE plugins show
    it under an answer that has no player of its own."""
    subs = _voice_live_subs.get(sid)
    folder = session_summary_dir(tenant_id, sid) / "tasks"
    meta = _read_meta(folder / f"{task_id}.json") if subs else None
    if not isinstance(meta, dict) or not meta.get("audio_file"):
        return
    name = Path(str(meta["audio_file"])).name
    part = _voice_artifact_part(folder / name, "voice")
    if part:
        _push_voice_live(subs, {
            "type": "voice_recap", "name": name, "path": f"{_VOICE_SUMMARY_SUBDIR}/tasks/{name}",
            "mime": part["mime"], "size": part["size"], "label": part["label"],
            "completed_at": meta.get("completed_at") or meta.get("created_at"),
        })


def _push_voice_live(subs: list[asyncio.Queue], event: dict[str, Any]) -> None:
    for q in list(subs):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            continue


# ── /btw mid-stream injection (ADR-2220) ─────────────────────────────────
# Mirrors corvin_operator/bridges/shared/adapter.py's `_running_stdins` /
# `inject_btw` registry+helper pair (ADR-0069 M4/M6, ADR-0648 amendment 2) —
# see that module's docstrings before changing anything here, the pattern is
# deliberately replicated, not reinvented.
#
# The console's per-turn subprocess has no ClaudeCodeEngine abstraction
# (_build_args / _stream_turn_impl below build the argv and write stdin
# directly), so there is no `engine.inject()` / ECI `command_manifest` layer
# to route through first — only the bridge's "stage 3 / _running_stdins
# fallback" shape applies here. Maps chat_key -> the live asyncio stdin
# StreamWriter of the currently-streaming turn. Registered right after the
# FIRST framed user message is written (see _stream_turn_impl's spawn site),
# unregistered the moment the first `result` event arrives — then stdin is
# closed so `claude` can EOF; any /btw arriving after that race gets
# "no_active_stream", exactly like the bridge's documented race outcome.
_running_stdins_web: dict[str, asyncio.StreamWriter] = {}
_running_stdins_web_guard = threading.Lock()


def _register_stdin_web(chat_key: str, stdin: asyncio.StreamWriter) -> None:
    """Register the writable stdin of a streaming console turn so that
    `/btw` can inject an extra framed user-message into the live
    `--input-format stream-json` stdin. Idempotent: a later register for the
    same chat_key replaces the previous pointer."""
    with _running_stdins_web_guard:
        _running_stdins_web[chat_key] = stdin


def _unregister_stdin_web(chat_key: str) -> None:
    """Drop the per-chat stdin pointer. Idempotent — safe to call from both
    the normal-completion and the abnormal-exit (cancel/kill) paths."""
    with _running_stdins_web_guard:
        _running_stdins_web.pop(chat_key, None)


# ── /btw v2: pending queue, idempotency, rate limit (CONCEPT-0107) ─────────
# The injection window of a console turn is stdin registration → first
# `result`. Before it (pre-spawn gates, model resolution, CEL — measured ~10 s)
# a note used to be answered `no_active_stream` and lost, which is exactly the
# moment an operator wants to steer. A turn is "open" from stream_turn() entry
# to its close; a note arriving while the turn is open but stdin is not
# registered yet is QUEUED (gated at enqueue, like a direct write) and flushed,
# in order, right after the turn's own first message. Notes still queued when
# the turn ends (delegated TDE/ACS turns never register stdin) are recorded as
# `undelivered` — never silently dropped, never claimed delivered.
BTW_QUEUE_MAX = 5
BTW_QUEUE_TTL_S = 60.0
BTW_MIN_INTERVAL_S = 2.0
BTW_IDEMPOTENCY_TTL_S = 60.0

_btw_open_turns: set[str] = set()       # chat_keys with a turn between entry and close
#: chat_key -> generation of its current turn. A note belongs to the turn that
#: was open when it arrived: a note whose gate outlives that turn must never
#: be queued into, or written to, the NEXT turn of the same chat.
_btw_turn_gen: dict[str, int] = {}
#: chat_key -> set while the turn flushes its queue (a direct note waits, so
#: the record keeps the order the CLI received them in).
_btw_flushing: dict[str, asyncio.Event] = {}
#: chat_key -> timestamps of recorded notes that never passed a gate
#: (rate-limited, too late). Capped: an authenticated loop must not grow the
#: turn log without bound.
_btw_ungated_log: dict[str, list[float]] = {}
BTW_UNGATED_RECORD_MAX = 20
BTW_UNGATED_RECORD_WINDOW_S = 600.0
_btw_stdin_closed: set[str] = set()     # chat_keys whose turn already closed stdin
_btw_pending: dict[str, list[dict[str, Any]]] = {}
_btw_last_accept: dict[str, float] = {}
_btw_seen: dict[tuple[str, str], tuple[float, "BtwOutcome"]] = {}


class BtwOutcome(NamedTuple):
    """Result of a /btw note: ``status`` is injected / queued / no_active_stream
    / refused; ``reason`` names a refusal (empty otherwise)."""
    status: str
    reason: str = ""


def _btw_turn_opened(chat_key: str) -> None:
    with _running_stdins_web_guard:
        _btw_open_turns.add(chat_key)
        _btw_stdin_closed.discard(chat_key)
        _btw_turn_gen[chat_key] = _btw_turn_gen.get(chat_key, 0) + 1


def _btw_turn_closed(chat_key: str) -> None:
    with _running_stdins_web_guard:
        _btw_open_turns.discard(chat_key)
        _btw_stdin_closed.discard(chat_key)


def _btw_note_parts(text: str) -> list[dict[str, Any]]:
    return [{"kind": "text", "text": f"/btw {text}"}]


def _btw_frame(text: str) -> bytes:
    """The framed stream-json user line for *text*, guarded (ADR-0648 am. 2).
    Raises when the guard is unavailable — callers fail closed."""
    from agents.claude_code import guard_prompt_head as _guard_prompt_head  # noqa: PLC0415
    guarded = _guard_prompt_head(text)
    payload = {"type": "user", "message": {"role": "user", "content": guarded}}
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def _btw_take_pending(chat_key: str) -> list[dict[str, Any]]:
    with _running_stdins_web_guard:
        return _btw_pending.pop(chat_key, [])


def _btw_write_pending(stdin: Any, chat_key: str) -> "tuple[list[dict[str, Any]], list[dict[str, Any]]]":
    """Write every queued, unexpired note of this chat into *stdin*
    (synchronously, so no direct /btw can interleave before registration).
    Returns ``(written, not_written)``; nothing is recorded yet — the caller
    records ``written`` as delivered only after ``drain()`` succeeded (a write
    into a dead pipe does not raise) and everything else as undelivered.
    Must run BEFORE ``_register_stdin_web`` with no await in between."""
    written: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    now = time.time()
    for item in _btw_take_pending(chat_key):
        if now - item["ts"] > BTW_QUEUE_TTL_S:
            rest.append(item)
            continue
        try:
            stdin.write(_btw_frame(item["text"]))
            written.append(item)
        except Exception as e:  # noqa: BLE001 — guard missing / pipe gone ⇒ undelivered
            _log.info("btw flush failed for chat=%s: %s", chat_key, e)
            rest.append(item)
    return written, rest


def _btw_record(sess: "WebChatSession", items: list[dict[str, Any]], status: str) -> list[dict[str, Any]]:
    """Record queued notes with *status* and return their client events."""
    events: list[dict[str, Any]] = []
    for item in items:
        _append_turn(sess, "user", _btw_note_parts(item["text"]), btw=True,
                     btw_status=status, btw_via=item["via"], btw_client_id=item["client_id"],
                     btw_gated=True)
        events.append({"type": "btw_flushed" if status == "injected" else "btw_undelivered",
                       "client_id": item["client_id"]})
    return events


def _btw_drain_undelivered(sess: "WebChatSession") -> list[dict[str, Any]]:
    """Close the turn's steering window and record every note still queued as
    `undelivered`. Closing first means a note whose gate finishes after this
    point is answered `no_active_stream` instead of being queued for nobody."""
    with _running_stdins_web_guard:
        _btw_stdin_closed.add(sess.chat_key)
    return _btw_record(sess, _btw_take_pending(sess.chat_key), "undelivered")


async def inject_btw_web(sess: "WebChatSession", text: str, *, via: str = "text",
                         client_id: str | None = None) -> BtwOutcome:
    """Inject a `/btw <text>` note into the live console chat turn.

    Returns a :class:`BtwOutcome` — the route handler
    (``routes/chat.py::send_btw_note``) maps it onto the HTTP response:
    ``injected`` (written into the live stdin now), ``queued`` (the turn is
    open but its stdin is not registered yet — flushed after its first
    message, or recorded ``undelivered`` if the turn ends first),
    ``no_active_stream`` (no open turn, or it already closed stdin), or
    ``refused`` with a reason (empty, rate_limited, queue_full, gate,
    guard_unavailable). Every outcome but ``empty`` is recorded in the turn
    log, so the chat shows the same note after a reload; only a note that
    passed the gates (``btw_gated``) may ever be re-supplied by the ledger.

    Honesty note (operator instruction, 2026-10-05): this is the bridge's
    raw-stdin path only ("stage 3" of `inject_btw`). The console drives
    `claude_code` only, so there is exactly one live transport here.
    """
    chat_key = sess.chat_key
    text = (text or "").strip()
    via = via if via in ("text", "voice") else "text"
    if not text:
        return BtwOutcome("refused", "empty")
    seen_key = (chat_key, client_id) if client_id else None
    loop = asyncio.get_running_loop()
    reserved_at: float | None = None
    prev_accept: float | None = None
    with _running_stdins_web_guard:
        now = time.time()
        gen = _btw_turn_gen.get(chat_key)
        for k, (ts, o) in list(_btw_seen.items()):
            if now - ts > BTW_IDEMPOTENCY_TTL_S and not isinstance(o, asyncio.Future):
                del _btw_seen[k]
        prior = _btw_seen.get(seen_key) if seen_key is not None else None
        if prior is None:
            last = _btw_last_accept.get(chat_key)
            limited = last is not None and now - last < BTW_MIN_INTERVAL_S
            if not limited:
                # Reserved NOW, not after the gate: two concurrent notes must
                # not both pass the 1-per-2 s limit across the gate's await.
                # Released again when the note is not accepted.
                prev_accept, reserved_at = last, now
                _btw_last_accept[chat_key] = now
            mine: "asyncio.Future[BtwOutcome] | None" = loop.create_future() if seen_key else None
            if seen_key is not None:
                _btw_seen[seen_key] = (now, mine)   # in flight: a duplicate waits for it
    if prior is not None:
        # A retried request with the same id is a no-op: the first outcome.
        first = prior[1]
        if not isinstance(first, asyncio.Future):
            return first
        if first.get_loop() is not loop:
            return BtwOutcome("refused", "in_flight")
        return await asyncio.shield(first)

    note_parts = _btw_note_parts(text)
    wrote = False
    release_slot = False

    def _done(o: BtwOutcome, *, record: str | None = None, gated: bool = False,
              gate_refused: str | None = None) -> BtwOutcome:
        if record is not None and not gated and gate_refused is None:
            # Never-gated notes are recorded (reload-safe) only up to a cap.
            with _running_stdins_web_guard:
                t_now = time.time()
                log = [t for t in _btw_ungated_log.get(chat_key, [])
                       if t_now - t <= BTW_UNGATED_RECORD_WINDOW_S]
                if len(log) >= BTW_UNGATED_RECORD_MAX:
                    record = None
                else:
                    log.append(t_now)
                _btw_ungated_log[chat_key] = log
        if record is not None:
            _append_turn(sess, "user", note_parts, btw=True, btw_status=record,
                         btw_via=via, btw_client_id=client_id, btw_gated=gated,
                         btw_reason=o.reason or (o.status if record != o.status else None),
                         gate_refused=gate_refused)
        with _running_stdins_web_guard:
            if o.status in ("injected", "queued"):
                # The 2 s count from the ACCEPT (the reservation above only
                # closes the race while the gate runs).
                _btw_last_accept[chat_key] = time.time()
            elif (reserved_at is not None and _btw_last_accept.get(chat_key) == reserved_at
                  and release_slot):
                # Not accepted AND never run through the gate (idle chat): give
                # the slot back, a resend must not be "too soon". A note the gate
                # (or queue cap) turned down KEEPS it — otherwise a loop of
                # refused notes runs the L44 model call unmetered.
                if prev_accept is None:
                    _btw_last_accept.pop(chat_key, None)
                else:
                    _btw_last_accept[chat_key] = prev_accept
        if seen_key is not None:
            with _running_stdins_web_guard:
                _btw_seen[seen_key] = (time.time(), o)
            if mine is not None and not mine.done():
                mine.set_result(o)
        return o

    try:
        if limited:
            return _done(BtwOutcome("refused", "rate_limited"), record="refused")
        with _running_stdins_web_guard:
            live = chat_key in _running_stdins_web or (
                gen is not None and chat_key in _btw_open_turns
                and chat_key not in _btw_stdin_closed)
        if not live:
            release_slot = True      # cheap, bounded by the ungated-record cap
            return _done(BtwOutcome("no_active_stream"), record="undelivered")
        # A note reaches the model exactly like a turn does, so it passes the
        # same fail-closed pre-spawn gates (L44 house rules, capabilities, L34,
        # L35) — the bridge gates /btw too. Queued notes are gated HERE.
        try:
            refusal = await asyncio.to_thread(
                _spawn_gates.check_console_spawn_or_refusal, text,
                tenant_id=sess.tenant_id, persona="assistant", channel=CHANNEL,
                chat_key=chat_key, engine_id=_configured_os_engine(sess.tenant_id))
        except Exception:  # noqa: BLE001 — fail closed
            refusal = "gate unavailable"
        if refusal is not None:
            return _done(BtwOutcome("refused", "gate"), record="refused", gate_refused="btw")
        # ADR-0648 amendment 2: frame the JSONL user message ourselves so
        # `guard_prompt_head` runs on the EXACT bytes the CLI will parse — a
        # leading "/cmd" or an "@<path>" in an un-guarded note is a client-side
        # slash-command / file-read inside the live CLI, not inert chat text.
        try:
            frame = _btw_frame(text)
        except Exception as e:  # noqa: BLE001 — guard unavailable ⇒ refuse, never raw-write
            _log.warning("inject_btw_web: prompt guard unavailable for chat=%s: %s", chat_key, e)
            return _done(BtwOutcome("refused", "guard_unavailable"), record="refused")
        with _running_stdins_web_guard:
            same_turn = _btw_turn_gen.get(chat_key) == gen
            stdin = _running_stdins_web.get(chat_key) if same_turn else None
            flushing = _btw_flushing.get(chat_key) if same_turn else None
            queued: "bool | None" = None
            if (stdin is None and same_turn and chat_key in _btw_open_turns
                    and chat_key not in _btw_stdin_closed):
                q = _btw_pending.setdefault(chat_key, [])
                # No pruning here: an expired note is recorded `undelivered`
                # at flush or at the turn's end — never silently dropped. Only
                # unexpired notes count against the cap.
                fresh = [i for i in q if time.time() - i["ts"] <= BTW_QUEUE_TTL_S]
                if len(fresh) >= BTW_QUEUE_MAX:
                    queued = False
                else:
                    q.append({"text": text, "via": via, "ts": time.time(),
                              "client_id": client_id or uuid.uuid4().hex})
                    queued = True
        if stdin is None:
            if queued is None:   # the turn closed its window while the gate ran
                return _done(BtwOutcome("no_active_stream"), record="undelivered", gated=True)
            if queued is False:
                return _done(BtwOutcome("refused", "queue_full"), record="refused", gated=True)
            return _done(BtwOutcome("queued"))          # recorded when flushed / drained
        if flushing is not None:
            await flushing.wait()   # queued notes first, in the record as on the wire
            with _running_stdins_web_guard:
                if _running_stdins_web.get(chat_key) is not stdin or _btw_turn_gen.get(chat_key) != gen:
                    stdin = None
            if stdin is None:
                return _done(BtwOutcome("no_active_stream"), record="undelivered", gated=True)
        try:
            stdin.write(frame)
            wrote = True
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, OSError) as e:
            _log.info("inject_btw_web: write failed (stream likely just ended) for chat=%s: %s",
                       chat_key, e)
            return _done(BtwOutcome("no_active_stream"), record="undelivered", gated=True)
        # Session ledger (ADR-2102): the note's answer arrives inside the running
        # turn's reply, so the note is folded into that turn, not a turn of its own.
        return _done(BtwOutcome("injected"), record="injected", gated=True)
    except BaseException:
        if wrote:
            # Cancelled after the bytes went out: the CLI has the note.
            with contextlib.suppress(Exception):
                _done(BtwOutcome("injected"), record="injected", gated=True)
        else:
            with _running_stdins_web_guard:
                # Never accepted, nothing recorded: the slot goes back.
                if reserved_at is not None and _btw_last_accept.get(chat_key) == reserved_at:
                    if prev_accept is None:
                        _btw_last_accept.pop(chat_key, None)
                    else:
                        _btw_last_accept[chat_key] = prev_accept
            if mine is not None and not mine.done():
                mine.set_result(BtwOutcome("refused", "error"))
                with _running_stdins_web_guard:
                    _btw_seen.pop(seen_key, None)
        raise


#: Recorded when a turn is cancelled while its pre-spawn gate is still deciding.
_GATE_CANCELLED_TEXT = "[stopped before the safety check finished]"


async def _route_off_loop(sess: "WebChatSession", task_text: str, *, engine_id: str,
                          switchable: bool = False):
    """The turn's pre-spawn gate and sensitive-data route, run in a thread (L44 is a model
    call — inline it stalled every chat and request of the console for seconds).

    Returns an ``spawn_gates.L34Route``: ``.refusal`` ends the turn, ``.rerouted`` carries the
    provider and model the OS turn must start on (ADR-2268; only ``switchable`` callers get one).

    Cancel-safe and fail-closed: the user line is already in the turn log when
    this runs. A cancel that lands while the gate decides (before this ran
    inline, nothing could interrupt there) would leave that line unmarked, and
    the session ledger would re-supply text no gate ever cleared (ADR-2102,
    review R4-1). So the line is marked withheld before the cancel propagates.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(
        _spawn_gates.resolve_console_spawn, task_text,
        tenant_id=sess.tenant_id, persona="assistant", channel=CHANNEL,
        chat_key=sess.chat_key, engine_id=engine_id, switchable=switchable))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            _append_turn(sess, "assistant", [{"kind": "text", "text": _GATE_CANCELLED_TEXT}],
                         gate_refused="pre_spawn_cancelled")
        raise


async def _gate_off_loop(sess: "WebChatSession", task_text: str, *, engine_id: str) -> str | None:
    """:func:`_route_off_loop` for a site that never switches: the refusal text, or None."""
    return (await _route_off_loop(sess, task_text, engine_id=engine_id)).refusal


def _turn_text(turn: dict[str, Any]) -> str:
    """Concatenate a persisted turn's text parts — the key the audio is filed under."""
    out: list[str] = []
    for p in turn.get("parts") or []:
        if isinstance(p, dict) and p.get("kind") == "text" and p.get("text"):
            out.append(str(p["text"]))
    return "".join(out)


def _ordered_turn_parts(
    assistant_parts: list[dict[str, Any]],
    final_text_parts: list[str],
    ann_suffix: str = "",
) -> "list[dict[str, Any]] | None":
    """Persisted parts in ARRIVAL order (text, tool, text, ...), like the live stream.

    The live UI appends text and tool cards as they arrive, so a turn ends with its
    closing text. Persisting ONE glued text part before ALL tool parts made a reload
    show the closing summary above dozens of tool cards (and run the narration
    together: "...an.Der Install-Pfad..."). Adjacent text blocks are merged exactly as
    the live reducer merges them; the concatenated text equals the legacy combined
    text. Returns None when the ordered text does not add up to ``final_text_parts``
    (text appended elsewhere) — the caller then keeps the legacy layout.
    """
    out: list[dict[str, Any]] = []
    for p in assistant_parts:
        if p.get("kind") == "text" and p.get("text"):
            if out and out[-1]["kind"] == "text":
                out[-1] = {"kind": "text", "text": out[-1]["text"] + p["text"]}
            else:
                out.append({"kind": "text", "text": p["text"]})
        elif p.get("kind") == "tool":
            out.append(p)
    if "".join(x["text"] for x in out if x["kind"] == "text") != "".join(final_text_parts):
        return None
    first = next((x for x in out if x["kind"] == "text"), None)
    if first is not None:
        first["text"] = first["text"].lstrip()
    last = next((x for x in reversed(out) if x["kind"] == "text"), None)
    if last is not None:
        last["text"] = last["text"].rstrip()
    out = [x for x in out if x["kind"] != "text" or x["text"]]
    if ann_suffix:
        if out and out[-1]["kind"] == "text":
            out[-1] = {"kind": "text", "text": (out[-1]["text"] + "\n\n" + ann_suffix).strip()}
        else:
            out.append({"kind": "text", "text": ann_suffix.strip()})
    return out


def attach_voice_artifacts(tenant_id: str, sid: str,
                           turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append each assistant turn's archived voice file as an artifact part.

    The audio is written by /voice/tts AFTER the turn was already persisted —
    that ordering is deliberate (it keeps TTS off the turn's critical path, so
    the composer never stalls on synthesis). It therefore cannot be inside
    turns.jsonl, and rewriting history after the fact would be a second writer
    for the same record. Resolving it at READ time instead keeps turns.jsonl the
    single source of truth for the turn and lets the archive be purely additive:
    a turn whose audio was never generated (voice toggled off, TTS unavailable)
    simply gets no player, and one generated later starts appearing with no
    migration. Never raises — history must render even if the archive is gone.
    """
    for turn in turns:
        try:
            if turn.get("role") != "assistant":
                continue
            parts = turn.get("parts")
            if not isinstance(parts, list):
                continue
            if any(isinstance(p, dict)
                   and str(p.get("label") or "").startswith("voice") for p in parts):
                continue  # already carries its player(s)
            text = _turn_text(turn)
            # Prefer the key the writer pinned at persist time; hashing the
            # persisted text is only correct when the turn had a single text
            # block (see _append_turn's voice_key_hint). Legacy turns written
            # before the hint existed carry no key and keep the old behaviour.
            hint = turn.get("voice_key")
            key = hint if isinstance(hint, str) and hint else None

            vf = find_turn_voice(tenant_id, sid, text, key=key)
            if vf is not None:
                art = _voice_artifact_part(vf, "voice")
                if art:
                    parts.append(art)
            # Phase 3: the full read-aloud, in playback order, each segment its own
            # player. Only present for turns the user actually asked to hear in full.
            segs = find_turn_voice_segments(tenant_id, sid, text, key=key)
            for i, seg in enumerate(segs, start=1):
                art = _voice_artifact_part(seg, f"voice {i}/{len(segs)}")
                if art:
                    parts.append(art)
        except Exception:  # noqa: BLE001 — a broken archive must not break history
            continue
    return turns


#: Clock difference tolerated between a turn's time and its task's end (as in the SPA's task-recaps.ts).
_RECAP_SLACK_S = 5.0


def attach_task_recaps(tenant_id: str, sid: str,
                       turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give an assistant turn without a recording of its own the audio of its task's
    voice summary, as the same kind of "voice" part ``attach_voice_artifacts`` adds.

    For clients that render one player per answer (the IDE plugins; ``voice_recaps`` on
    GET .../turns). The SPA shows task summaries itself, with their text, and must not get
    them here. A summary belongs to the last answer written before its task ended. Never raises.
    """
    folder = session_summary_dir(tenant_id, sid) / "tasks"
    recaps: list[tuple[float, str]] = []
    try:
        for p in folder.glob("*.json"):
            meta = _read_meta(p)
            if isinstance(meta, dict) and meta.get("audio_file"):
                with contextlib.suppress(TypeError, ValueError):
                    recaps.append((float(meta.get("completed_at") or meta.get("created_at") or 0),
                                   Path(str(meta["audio_file"])).name))
    except OSError:
        return turns
    answers = [t for t in turns if t.get("role") == "assistant" and isinstance(t.get("parts"), list)]
    for done, name in sorted(recaps, reverse=True):
        with contextlib.suppress(OSError, TypeError, ValueError):
            turn = next((t for t in reversed(answers) if float(t.get("ts") or 0) <= done + _RECAP_SLACK_S), None)
            if turn is None or any(str(p.get("label") or "").startswith("voice")
                                   for p in turn["parts"] if isinstance(p, dict)):
                continue
            art = _voice_artifact_part(folder / name, "voice")
            if art:
                turn["parts"].append({**art, "path": f"{_VOICE_SUMMARY_SUBDIR}/tasks/{name}"})
    return turns


def _read_meta(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_meta(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per writer: two writers sharing "<sid>.json.tmp" interleaved
    # bytes into one file and left invalid JSON behind (review R4).
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    # Open with 0o600 before writing so the file is never world-readable.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def _session_from_meta(d: dict[str, Any], tenant_id: str) -> WebChatSession | None:
    try:
        return WebChatSession(
            sid=d["sid"],
            tenant_id=tenant_id,
            created_at=float(d["created_at"]),
            last_active_at=float(d["last_active_at"]),
            title=d.get("title", "") or "",
            turn_count=int(d.get("turn_count", 0)),
            workdir=Path(d.get("workdir") or _workdir(tenant_id, d["sid"])),
            # ADR-2363: anything but a well-formed side chat is a main chat (older meta files carry neither field)
            kind="side" if d.get("kind") == "side" and isinstance(d.get("parent_sid"), str) and d.get("parent_sid") else "main",
            parent_sid=d["parent_sid"] if d.get("kind") == "side" and isinstance(d.get("parent_sid"), str) and d.get("parent_sid") else None,
        )
    except (KeyError, ValueError, TypeError):
        return None


# ── Public API ────────────────────────────────────────────────────────


def list_sessions(tenant_id: str) -> list[WebChatSession]:
    d = _store_dir(tenant_id)
    if not d.exists():
        return []
    out: list[WebChatSession] = []
    for f in sorted(d.iterdir()):
        if f.suffix != ".json":
            continue
        meta = _read_meta(f)
        if not isinstance(meta, dict):
            continue
        sess = _session_from_meta(meta, tenant_id)
        if sess is not None:
            out.append(sess)
    out.sort(key=lambda s: s.last_active_at, reverse=True)
    return out


def get_session(tenant_id: str, sid: str) -> WebChatSession | None:
    path = _meta_path(tenant_id, sid)
    if not path.exists():
        return None
    meta = _read_meta(path)
    if not isinstance(meta, dict):
        return None
    return _session_from_meta(meta, tenant_id)


class SideChatParentError(ValueError):
    """A side chat was requested for a parent that does not exist or is itself a side chat (ADR-2363)."""


def side_session_of(tenant_id: str, parent_sid: str) -> WebChatSession | None:
    """The side chat of a main chat, or None (ADR-2363: at most one)."""
    for s in list_sessions(tenant_id):
        if s.kind == "side" and s.parent_sid == parent_sid:
            return s
    return None


def create_session(tenant_id: str, title: str = "", *, kind: str = "main",
                   parent_sid: str | None = None) -> WebChatSession:
    """Create a chat. ``kind="side"`` (ADR-2363) creates the side chat of the main chat ``parent_sid`` - or
    returns the one it already has - and never counts against, or evicts under, the 50-chat cap."""
    if kind == "side":
        parent = get_session(tenant_id, parent_sid) if parent_sid else None
        if parent is None or parent.kind != "main":
            raise SideChatParentError("a side chat needs an existing main chat as its parent")
        with _meta_update_lock_for(tenant_id):          # one side chat per main chat, also across both host processes
            have = side_session_of(tenant_id, parent.sid)
            if have is not None:
                return have
            return _new_session(tenant_id, title, kind="side", parent_sid=parent.sid)
    if kind != "main":
        raise ValueError(f"unknown chat kind: {kind!r}")
    existing = list_sessions(tenant_id)
    mains = [s for s in existing if s.kind == "main"]
    if len(mains) >= _MAX_SESSIONS_PER_TENANT:
        # Drop the oldest MAIN chat to keep the working set bounded (side chats are outside the cap and go
        # with their main chat, ADR-2363) — never a chat with a turn running right now, in itself or in its
        # side chat (its last_active_at only moves when the turn ends, so a long first turn looked "oldest").
        with _live_turns_guard:
            busy = {sid_ for (tid_, sid_) in _live_turns if tid_ == tenant_id}
        busy |= {s.parent_sid for s in existing if s.kind == "side" and s.sid in busy}
        idle = [s for s in mains if s.sid not in busy]
        if idle:
            oldest = min(idle, key=lambda s: s.last_active_at)
            delete_session(tenant_id, oldest.sid)
    return _new_session(tenant_id, title)


# ── The idea board of a chat (ADR-2364, T-0652) ─────────────────────────
# A dot-file in the session workdir: removed with the chat (delete_session rmtree's the workdir, so delete and
# erasure need no new path), invisible to the artifact scan (dot-files are skipped). Not an audit record: a worker
# in that cwd could rewrite it, so every read validates and an invalid file reads as an empty board.
BOARD_FILE = ".corvin-board.json"
BOARD_MAX_BYTES = 256 * 1024
BOARD_CARD_KINDS = ("note", "message", "drawing", "visual", "attachment")


def empty_board() -> dict[str, Any]:
    return {"version": 1, "cards": []}


def read_board(sess: WebChatSession) -> dict[str, Any]:
    """The session's board, or an empty one when there is none or it is not a valid v1 board. Never follows a
    symlink (``O_NOFOLLOW``) and never reads more than the size limit."""
    path = sess.workdir / BOARD_FILE
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return empty_board()
    try:
        data = os.read(fd, BOARD_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > BOARD_MAX_BYTES:
        return empty_board()
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return empty_board()
    return doc if board_errors(doc) == [] else empty_board()


def board_errors(doc: Any) -> list[str]:
    """Every reason ``doc`` is not a valid v1 board (empty list = valid)."""
    errs: list[str] = []
    if not isinstance(doc, dict) or set(doc) != {"version", "cards"}:
        return ["the board must be exactly {version, cards}"]
    if doc.get("version") != 1:
        errs.append("version must be 1")
    cards = doc.get("cards")
    if not isinstance(cards, list):
        return errs + ["cards must be a list"]
    seen: set[str] = set()
    for i, c in enumerate(cards):
        at = f"cards[{i}]"
        if not isinstance(c, dict) or not set(c) <= {"id", "kind", "ref", "text", "order"} or not {"id", "kind", "order"} <= set(c):
            errs.append(f"{at} must have id, kind, order and at most ref, text")
            continue
        if not isinstance(c["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c["id"]) or c["id"] in seen:
            errs.append(f"{at}.id is invalid or used twice")
        else:
            seen.add(c["id"])
        if c["kind"] not in BOARD_CARD_KINDS:
            errs.append(f"{at}.kind must be one of {', '.join(BOARD_CARD_KINDS)}")
        if not isinstance(c["order"], int) or isinstance(c["order"], bool):
            errs.append(f"{at}.order must be an integer")
        if "ref" in c and (not isinstance(c["ref"], str) or len(c["ref"]) > 512 or c["ref"].startswith("/") or ".." in c["ref"].split("/")):
            errs.append(f"{at}.ref must be a relative path or reference of at most 512 characters")
        if "text" in c and (not isinstance(c["text"], str) or len(c["text"]) > 2000):
            errs.append(f"{at}.text must be text of at most 2000 characters")
    return errs


def write_board(sess: WebChatSession, doc: dict[str, Any]) -> None:
    """Atomically replace the board (temp file in the same directory, then ``os.replace``). Raises ValueError with
    every error for an invalid board or one over the size limit; nothing is written then."""
    errs = board_errors(doc)
    data = (json.dumps(doc, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if not errs and len(data) > BOARD_MAX_BYTES:
        errs = [f"the board is larger than {BOARD_MAX_BYTES} bytes"]
    if errs:
        raise ValueError("; ".join(errs))
    sess.workdir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".corvin-board.", suffix=".tmp", dir=str(sess.workdir))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, sess.workdir / BOARD_FILE)       # replaces a planted link itself, never writes through it
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


#: Written only by the sandboxed Forge tool ``assistant.board_sketch`` (ADR-2371 / CONCEPT-0150
#: T-0656 extension) via an ``x-bind: rw`` path the orchestration layer resolves - the tool has no
#: network access and cannot call PUT .../board itself. One line per pending card. Drained (merged
#: into the real board, then cleared) the next time the board is read, so no live poller is needed.
AGENT_BOARD_INBOX_FILE = "agent_board_inbox.jsonl"
_AGENT_BOARD_MAX_PENDING = 50


def drain_agent_board_inbox(sess: WebChatSession) -> dict[str, Any]:
    """Merge any pending agent-drawn cards into the board, clear the inbox, return the merged board.

    Every entry is tagged ``kind: "drawing"`` regardless of what the line claims - the inbox file's
    identity is the trust boundary, exactly like the canvas agent-ops inbox (NOTE-0028 §13). A
    malformed line is dropped, not fatal to the rest. Best-effort: a failure here still returns the
    board as it was on disk (never blocks a board read over a drawing the agent half-wrote).
    """
    inbox_path = sess.workdir / AGENT_BOARD_INBOX_FILE
    try:
        if not inbox_path.exists():
            return read_board(sess)
        raw = inbox_path.read_text(encoding="utf-8", errors="replace")
        # Consume-then-clear: a line appended by the tool AFTER this read is simply picked up on the
        # next board fetch, not lost - the tool only ever appends, never truncates this file itself.
        inbox_path.write_text("", encoding="utf-8")
    except OSError:
        return read_board(sess)

    board = read_board(sess)
    cards = list(board.get("cards", []))
    next_order = (max((c.get("order", 0) for c in cards), default=-1)) + 1
    added = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line or added >= _AGENT_BOARD_MAX_PENDING:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        png_ref = entry.get("png") if isinstance(entry, dict) else None
        if not isinstance(png_ref, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", png_ref):
            continue
        text = entry.get("text") if isinstance(entry, dict) else None
        card: dict[str, Any] = {
            "id": f"a{secrets.token_hex(6)}", "kind": "drawing",
            "ref": f"attachments/{png_ref}", "order": next_order,
        }
        if isinstance(text, str) and text:
            card["text"] = text[:2000]
        cards.append(card)
        next_order += 1
        added += 1
    if not added:
        return board
    merged = {"version": 1, "cards": cards}
    try:
        write_board(sess, merged)
    except ValueError:
        return board
    return merged


def _new_session(tenant_id: str, title: str, *, kind: str = "main", parent_sid: str | None = None) -> WebChatSession:
    sid = secrets.token_urlsafe(_SID_BYTES)
    now = time.time()
    wd = _workdir(tenant_id, sid)
    wd.mkdir(parents=True, exist_ok=True)
    sess = WebChatSession(
        sid=sid,
        tenant_id=tenant_id,
        created_at=now,
        last_active_at=now,
        title=title.strip()[:_TITLE_MAX_CHARS],
        workdir=wd,
        kind=kind,
        parent_sid=parent_sid,
    )
    _save(sess)
    return sess


def rename_session(tenant_id: str, sid: str, title: str) -> WebChatSession | None:
    """Set a human-readable title on an existing session.

    Empty / whitespace-only input clears the title (the sidebar then falls
    back to the auto-derived heuristic on the next user turn, and to the
    sid prefix in the meantime).
    """
    sess = get_session(tenant_id, sid)
    if sess is None:
        return None
    # Field-wise on the current metadata: a full save of this copy undid a
    # turn-count increment made meanwhile, or recreated a just-deleted chat.
    if not _update_meta(sess, title=(title or "").strip()[:_TITLE_MAX_CHARS]):
        return None
    return sess


def _derive_auto_title(prompt: str) -> str:
    """Squeeze a short, sidebar-friendly title out of the first user turn.

    Takes the first _AUTO_TITLE_WORD_LIMIT words from the first non-empty line
    so the sidebar shows a compact topic label rather than a truncated sentence.
    Returns "" if nothing usable falls out — callers MUST handle that.
    """
    for raw_line in (prompt or "").splitlines():
        words = raw_line.split()
        if not words:
            continue
        title_words = words[:_AUTO_TITLE_WORD_LIMIT]
        title = " ".join(title_words).rstrip(" .,:;!?-—–")
        if len(words) > _AUTO_TITLE_WORD_LIMIT:
            title += "…"
        # Word limit alone cannot bound the length: a single pathological
        # token (URL, hash, "x"*200) is ONE word. Hard-cut as a backstop.
        if len(title) > _AUTO_TITLE_MAX_CHARS:
            title = title[:_AUTO_TITLE_MAX_CHARS].rstrip() + "…"
        return title
    return ""


# Live turns per chat, so deleting a chat (or evicting it at the 50-chat cap)
# stops its running subprocess instead of letting the turn finish into a
# removed workdir. Entries are (event loop, task); delete_session may run in
# a worker thread, so cancellation goes through the loop.
_live_turns: dict[tuple[str, str], set[tuple[Any, Any]]] = {}
_live_turns_guard = threading.Lock()


def register_live_turn(tenant_id: str, sid: str, loop: Any, task: Any) -> None:
    with _live_turns_guard:
        _live_turns.setdefault((tenant_id, sid), set()).add((loop, task))


def unregister_live_turn(tenant_id: str, sid: str, loop: Any, task: Any) -> None:
    with _live_turns_guard:
        entries = _live_turns.get((tenant_id, sid))
        if entries is not None:
            entries.discard((loop, task))
            if not entries:
                _live_turns.pop((tenant_id, sid), None)


def live_turn_tasks(tenant_id: str, sid: str) -> list[Any]:
    """The turn task(s) registered for *sid*, whichever socket started them."""
    with _live_turns_guard:
        return [task for _loop, task in _live_turns.get((tenant_id, sid), ())]


def _cancel_live_turns(tenant_id: str, sid: str) -> None:
    with _live_turns_guard:
        entries = list(_live_turns.pop((tenant_id, sid), set()))
    for loop, task in entries:
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:  # loop already closed
            pass


async def shutdown_live_turns(timeout_s: float = 20.0) -> int:
    """Host shutdown: cancel every running console turn and WAIT (bounded) for its
    own finaliser — the ``CancelledError`` path of ``_stream_turn_impl`` pairs the
    ADR-0171 audit (``web.turn.cancelled`` + ``os_turn.completed`` rc -1), persists
    the streamed text (``[answer cancelled here]``) and ``_finalize_in_flight_task``
    records the task ``interrupted`` so the next boot's turn recovery can re-run it.

    Why the lifespan must do this itself: uvicorn's ``capture_signals`` re-raises the
    SIGTERM with the default handler right after the graceful shutdown, so the
    interpreter dies by signal BEFORE ``asyncio.run``'s task cleanup — a turn still
    pending after the lifespan shutdown is killed silently: no audit pair, no
    persisted answer, no notice (measured on a fresh system 2026-10-21: a complete
    answer the client had already received vanished from the chat, and the task
    HAD output so recovery never re-ran it). Returns how many turns were cancelled.
    """
    with _live_turns_guard:
        entries = [(key, loop, task) for key, tasks in _live_turns.items() for (loop, task) in tasks]
    if not entries:
        return 0
    here = asyncio.get_running_loop()
    waiting: list[Any] = []
    for (tenant_id, sid), loop, task in entries:
        note_cancel_reason(tenant_id, sid, "shutdown")
        if loop is here:
            task.cancel()
            waiting.append(task)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
    if waiting:
        done, pending = await asyncio.wait(waiting, timeout=timeout_s)
        if pending:
            _log.warning("host shutdown: %d chat turn(s) did not finalize within %.0fs",
                         len(pending), timeout_s)
    _log.info("host shutdown: cancelled %d live chat turn(s)", len(entries))
    return len(entries)


# PLAN-0958 P5: WHY a live turn is being cancelled, so its finalizer can tell an operator's stop
# (final, silent apart from the stop itself) from a system cut-off (interrupted, the user is told).
_CANCEL_WHY: dict[tuple[str, str], tuple[str, float]] = {}
_CANCEL_WHY_TTL_S = 120.0


def note_cancel_reason(tenant_id: str, sid: str, why: str) -> None:
    """Record why *sid*'s turn is about to be cancelled (``operator`` | ``detached_timeout``).
    Must be called BEFORE ``task.cancel()``: the finalizer runs inside the cancellation."""
    with _live_turns_guard:
        _CANCEL_WHY[(tenant_id, sid)] = (why, time.time())


def _take_cancel_reason(tenant_id: str, sid: str) -> str | None:
    with _live_turns_guard:
        why, at = _CANCEL_WHY.pop((tenant_id, sid), (None, 0.0))
    return why if why and time.time() - at <= _CANCEL_WHY_TTL_S else None


def _peek_cancel_reason(tenant_id: str, sid: str) -> str | None:
    """The noted cancel reason WITHOUT consuming it (the owner of the turn still reads it)."""
    with _live_turns_guard:
        why, at = _CANCEL_WHY.get((tenant_id, sid), (None, 0.0))
    return why if why and time.time() - at <= _CANCEL_WHY_TTL_S else None


def cancel_live_turn(tenant_id: str, sid: str) -> bool:
    """Cancel *sid*'s running turn(s) without unregistering them — the turn's
    own teardown unregisters. Used when an operator presses stop in a tab that
    did not start the turn (it attached via ``live_turns``). Returns False when
    nothing is running."""
    with _live_turns_guard:
        entries = list(_live_turns.get((tenant_id, sid), set()))
    if entries:
        note_cancel_reason(tenant_id, sid, "operator")
    for loop, task in entries:
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:  # loop already closed
            pass
    return bool(entries)


def delete_session(tenant_id: str, sid: str, *, cascaded: list[str] | None = None) -> bool:
    """Delete a chat whole. Deleting a main chat deletes its side chat too (ADR-2363: no orphans); the side
    chat's sid is appended to ``cascaded`` when the caller passes a list (the route audits it)."""
    sess = get_session(tenant_id, sid)
    side = side_session_of(tenant_id, sid) if sess is not None and sess.kind == "main" else None
    ok = _delete_one_session(tenant_id, sid)
    if ok and side is not None and _delete_one_session(tenant_id, side.sid) and cascaded is not None:
        cascaded.append(side.sid)
    return ok


def _delete_one_session(tenant_id: str, sid: str) -> bool:
    path = _meta_path(tenant_id, sid)
    with _meta_update_lock_for(tenant_id):
        if not path.exists():
            return False
        try:
            path.unlink()
        except OSError:
            return False
    _cancel_live_turns(tenant_id, sid)
    wd = _workdir(tenant_id, sid)
    if wd.exists():
        try:
            # M4: Clean up tasks before removing workdir
            from .task_manager import TaskManager
            tasks_dir = wd / "tasks"
            if tasks_dir.exists():
                tm = TaskManager(tasks_dir)
                tm.cleanup_tasks(f"web:{sid}")
        except Exception:
            pass  # Best-effort cleanup
        try:
            shutil.rmtree(wd)
        except OSError:
            pass
    delete_turns(tenant_id, sid)
    # Its indexed turns in the tenant recall store (memory page) go with it.
    try:
        from . import memory_store as _memory_store  # noqa: PLC0415
        _memory_store.forget_chat(tenant_id, f"{CHANNEL}:{sid}")
    except Exception:  # noqa: BLE001 — best-effort, like the workdir removal
        pass
    # The chat's CEL anchor store (goal / decision facts, keyed by the sid) and
    # its ledger render state: deleting the chat removes every copy of its
    # words, not only the turn log (review R5, CEL side note).
    try:
        from corvin_operator.context_engineering import anchor as _anchor  # noqa: PLC0415
        _anchor.clear(tenant_id, sid)
    except Exception:  # noqa: BLE001 — best-effort, like the workdir removal
        pass
    try:
        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        import session_ledger as _ledger  # type: ignore  # noqa: PLC0415
        shutil.rmtree(_ledger.ledger_dir(wd), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    return True


_meta_thread_lock = threading.Lock()


@contextlib.contextmanager
def _meta_update_lock_for(tenant_id: str):
    """Serialise chat-metadata read-modify-writes across THREADS and across
    the two host processes (gateway + standalone console) on one home: the
    thread lock alone let two processes interleave a touch and a rename into
    an unreadable meta file, and a delete land between a read and a write
    (review R4). POSIX flock; on Windows the fcntl shim is a LockFileEx lock,
    so it excludes the other host process there too."""
    import fcntl  # noqa: PLC0415
    d = _store_dir(tenant_id)
    d.mkdir(parents=True, exist_ok=True)
    with _meta_thread_lock:
        with open(d / ".meta.lock", "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _save(sess: WebChatSession) -> None:
    payload = {
        "sid":             sess.sid,
        "tenant_id":       sess.tenant_id,
        "created_at":      sess.created_at,
        "last_active_at":  sess.last_active_at,
        "title":           sess.title,
        "turn_count":      sess.turn_count,
        "workdir":         str(sess.workdir),
    }
    if sess.kind == "side":                       # ADR-2363; a main chat's meta keeps its old shape
        payload["kind"] = "side"
        payload["parent_sid"] = sess.parent_sid
    _write_meta(_meta_path(sess.tenant_id, sess.sid), payload)


def _update_meta(sess: WebChatSession, **fields: Any) -> bool:
    """Write ``fields`` onto the CURRENT on-disk metadata, never a stale copy.

    The chat WebSocket loads its session once per connection, and a tab keeps
    that socket open for its whole life: saving that copy at the end of a
    turn undid a rename made meanwhile and resurrected a chat deleted
    mid-turn (review R2). A deleted session (metadata gone) is never
    recreated — returns False."""
    path = _meta_path(sess.tenant_id, sess.sid)
    with _meta_update_lock_for(sess.tenant_id):
        meta = _read_meta(path) if path.exists() else None
        if not isinstance(meta, dict):
            return False
        meta.update(fields)
        _write_meta(path, meta)
    for k, v in fields.items():
        setattr(sess, k, v)
    return True


def touch(sess: WebChatSession, *, increment_turn: bool = False) -> None:
    path = _meta_path(sess.tenant_id, sess.sid)
    with _meta_update_lock_for(sess.tenant_id):
        meta = _read_meta(path) if path.exists() else None
        if not isinstance(meta, dict):
            return  # deleted while the turn ran: stays deleted
        turn_count = int(meta.get("turn_count") or 0) + (1 if increment_turn else 0)
        meta.update(last_active_at=time.time(), turn_count=turn_count)
        _write_meta(path, meta)
    sess.last_active_at = meta["last_active_at"]
    sess.turn_count = turn_count
    sess.title = str(meta.get("title") or sess.title)


# ── Subprocess streaming ──────────────────────────────────────────────


def _claude_binary() -> str:
    """The claude CLI to spawn: ``CORVIN_CLAUDE_BIN`` pin → PATH → every known
    install location (``helper_model.resolve_claude_bin``). A bare
    ``"claude"`` is not enough: the console runs under systemd / launchd with
    a stripped PATH that lacks ``~/.local/bin``, and the chat then told the
    operator the CLI was missing on a machine where it works in every shell."""
    if _helper_model is not None:
        try:
            return _helper_model.resolve_claude_bin()
        except Exception:  # noqa: BLE001
            pass
    return (os.environ.get("CORVIN_CLAUDE_BIN") or "").strip() or "claude"


def _console_base_url() -> str:
    """This console's own loopback base URL — for the ADR-0193 corvin-browser
    MCP tool subprocess to call back into the SAME running console process.
    ``CORVIN_CONSOLE_BASE_URL`` overrides wholesale (e.g. non-default test
    ports); otherwise defaults to the systemd/dev.sh-documented 127.0.0.1:8765,
    optionally overridden on just the port via ``CORVIN_CONSOLE_PORT``. Always
    127.0.0.1 — this console binds only to loopback, never a public interface."""
    override = os.environ.get("CORVIN_CONSOLE_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    port = os.environ.get("CORVIN_CONSOLE_PORT", "8765").strip() or "8765"
    return f"http://127.0.0.1:{port}"


#: Which words bring up a Console panel. The worker decides whether a message ASKS for one (system prompt); this is the
#: check in code that the operator, not a document the worker read, brought panels up - review A14. It matches words,
#: never sentences: eight rounds of phrase rules (verb lists, negations, articles; R2-11 to R5-4 and 2026-12-10) each
#: threw wanted panels away ("Zeig mir meine Kosten als Panel", "Ich habe noch kein Dashboard, bau mir eins").
_PANEL_OTHER_SENSE_RE = re.compile(
    r"\b(?:solar|photovoltaic|pv|wall|door|instrument|electrical|breaker|judging|expert)\s*-?panels?\b|"
    r"\bpanels? (?:discussions?|members?|of (?:experts|judges))\b|\b(?:solarpanel|solarmodul)\w*", re.IGNORECASE)
#: Panel words, also inside a compound and in their common misspellings ("Kostenpanel", "Dashboardseite", "Dashbord").
#: The sidebar is where panels live, so naming it is enough ("Zeig meine Kosten in der Seitenleiste").
_PANEL_WORD_RE = re.compile(r"pann?el|dashboa?rd|widget|live[ -]?(?:view|ansicht)|(?:ü|ue)bersichtsseite|side ?bar|seiten ?leiste",
                            re.IGNORECASE)
#: General words for something to look at count only together with the Console ("eine Übersicht in der Konsole").
_PANEL_WEAK_RE = re.compile(
    r"\b(?:(?:over)?views?|pages?|tabs?|tiles?|cards?|lists?|tables?|charts?|graphs?|\w*(?:tracker|monitor)s?|"
    r"\w*(?:ansicht|(?:ü|ue)bersicht|seite|kachel|karte|liste|tabelle|diagramm|grafik|anzeige)(?:e?n)?)\b", re.IGNORECASE)
_PANEL_PLACE_RE = re.compile(r"\b(?:console|konsole|corvin\w*)\b", re.IGNORECASE)
#: The block the chat page puts in front of a message with attachments (web-next/src/pages/chat.tsx): file names are not
#: the operator's words.
_ATTACHED_FILES_RE = re.compile(r"\A\[Files in the session workdir[^\n]*\](?:\n- [^\n]*)*\n*")
#: A longer message is a pasted document: only its first and last two lines are the operator's own frame.
_PANEL_PASTE_CHARS = 1500


def _panel_own_text(prompt: str) -> str:
    """The operator's own words of ``prompt``: without the attachment list, code fences and ``>`` quotes, and of a
    pasted document only the frame."""
    text = re.sub(r"```.*?(?:```|$)", " ", _ATTACHED_FILES_RE.sub("", prompt or ""), flags=re.DOTALL)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith(">")]
    if len(lines) > 5 and sum(map(len, lines)) > _PANEL_PASTE_CHARS:
        lines = lines[:2] + lines[-2:]
    return _PANEL_OTHER_SENSE_RE.sub(" ", "\n".join(lines))


def panel_named(prompt: str) -> bool:
    """True when ``prompt``'s own words name a panel, dashboard, widget, live view or the sidebar - however the sentence
    goes - or a view/page/overview/list/... together with the console."""
    text = _panel_own_text(prompt)
    return bool(_PANEL_WORD_RE.search(text) or (_PANEL_PLACE_RE.search(text) and _PANEL_WEAK_RE.search(text)))


#: Project templates that exist to build a panel (registry entry ``<id>@<n>``): the project IS the standing request.
PANEL_PROJECT_TEMPLATES = frozenset({"plugin-and-panel"})
#: How many stored turns back an earlier request of the same chat still counts.
PANEL_REQUEST_LOOKBACK = 200


def _is_panel_project(att: "dict[str, Any]") -> bool:
    return str(att.get("template") or "").split("@", 1)[0] in PANEL_PROJECT_TEMPLATES


def panel_wanted(sess: "WebChatSession", prompt: str) -> bool:
    """Whether a panel file of THIS turn is installed.

    The worker writes one only when it understood a panel request; this is the check in code that panels are a subject of
    the conversation the operator sees, not only of a document the worker read. Yes, when one of these holds:
      1. this message names a panel (:func:`panel_named`);
      2. the chat is attached to a project made from a panel template: the project is the request;
      3. an earlier message OR answer of this chat named one ("go on", "make it blue", "yes please" to an offer).
    Anything else is no; an error in 2-3 counts as no. A wrong yes costs one sandboxed, named, deletable panel, a wrong no
    throws finished work away; "no panel" needs no rule, a worker told so writes none."""
    if panel_named(prompt):
        return True
    try:
        att = _project_attachment_parts(sess)
        if att and _is_panel_project(att):
            return True
        refused = False     # the answer right after a message says whether a gate refused that message
        for rec in reversed(read_turns(sess.tenant_id, sess.sid, limit=PANEL_REQUEST_LOOKBACK)):
            if rec.get("role") != "user":
                skip = refused = bool(rec.get("gate_refused"))
            elif rec.get("btw"):    # a mid-turn note: counts only when it passed the gates, belongs to the same answer
                skip = not rec.get("btw_gated")
            else:
                skip, refused = refused, False
            text = "\n".join(str(p.get("text") or "") for p in rec.get("parts") or []
                             if isinstance(p, dict) and p.get("kind") == "text")
            if not skip and panel_named(text):
                return True
    except Exception:  # noqa: BLE001 - fail closed: the file is discarded and the turn says so
        _log.warning("panel request lookup failed", exc_info=True)
    return False


#: Shown in the turn when a panel file was discarded because the message asked for none (R2-11): the worker may have
#: said "I built a panel" - the operator must see that nothing was installed.
PANEL_DISCARDED_NOTE = ("\n\nNote: a panel file written in this turn was NOT installed, because your message did not "
                        "ask for a panel. To get one, ask for it explicitly, for example \"build me a panel that "
                        "shows ...\".")


def _declares_replacement(f: "Path") -> bool:
    try:
        return "corvin-panel-replaces" in f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _install_generated_panels(tenant_id: str, workdir: "Path", *, requested: bool = True,
                              discarded: "list[str] | None" = None) -> list[dict]:
    """Install any AI-generated Console panels the worker wrote to its workdir
    (ADR-0366). The system prompt tells the worker: to build a panel, write its full
    HTML to ``corvin-panel*.html``. This is the transfer of those files into the
    panel store, done IN the console process (no HTTP, no auth dance). The consumed
    file is removed so it is not re-installed on a later turn. Never raises — a panel
    install must not break a chat turn. ``requested=False`` (the operator's message
    named no panel): every such file is consumed and audited as denied, nothing is
    installed, and its name is appended to ``discarded`` (the caller tells the operator)."""
    try:
        from .routes.panels import store_panel, extract_title, chat_panel_id  # lazy
    except Exception:  # noqa: BLE001
        return []
    try:
        wd = Path(workdir)
        if not wd.is_dir():
            return []
    except Exception:  # noqa: BLE001
        return []
    from . import audit as _console_audit  # lazy: avoid import cycle at module load
    from types import SimpleNamespace
    from .routes.license_gates import _gate  # same forge.create gate as POST /panels
    out: list[dict] = []
    files = sorted(wd.glob("corvin-panel*.html"))
    if not files:
        return []
    # The chat path is a second route into the panel store: it gets the SAME
    # capability gate as POST /panels (forge.create, 402 on deny, 503 fail-closed)
    # and the same audit record. A denied install is audited and the generated
    # file is consumed, so it is not retried on every later turn.
    try:
        _gate(
            SimpleNamespace(tenant_id=tenant_id),
            capability="forge.create",
            entry_point="console:chat:panel_install",
            deny_reason="Forge is a member-only feature",
            upgrade_url="https://corvin-labs.com/upgrade",
        )
        gate_ok, deny_reason = True, ""
    except Exception as exc:  # noqa: BLE001 — deny or enforcement failure: fail closed
        gate_ok = False
        deny_reason = "forge-create-denied"
        _ = exc
    if not requested:
        gate_ok, deny_reason = False, "panel-not-requested"
    # A rename goes first: a new panel that takes the old title in the same turn must not be the one it replaces.
    files.sort(key=lambda f: not _declares_replacement(f))
    for f in files:
        try:
            if not gate_ok:
                _console_audit.action_denied(
                    tenant_id=tenant_id, sid_fingerprint="system",
                    action="panel.install", target_kind="console_panel",
                    target_id="ai-chat", reason=deny_reason,
                )
                f.unlink(missing_ok=True)
                if not requested and discarded is not None:
                    discarded.append(f.name)
                continue
            html = f.read_text(encoding="utf-8", errors="replace")
            if not html.strip():
                continue
            title = extract_title(html)
            panel_id = chat_panel_id(tenant_id, html, title)
            meta = store_panel(tenant_id, panel_id, title, html, created_by="ai-chat")
            try:
                _console_audit.panel_created(
                    tenant_id=tenant_id, panel_id=panel_id, title=title,
                    nav_group=meta.get("nav_group", "ai"), icon=meta.get("icon", "Sparkles"),
                    sid_fingerprint="system", created_by="ai-chat",
                )
            except Exception:  # noqa: BLE001 — the audit must not undo a stored panel silently
                pass
            out.append(meta)
            f.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 — one bad file must not stop the rest
            continue
    return out


# Engine ids the console web-chat can actually drive for an OS turn.
#   * claude_code → the direct `claude -p --output-format stream-json` subprocess
#     path (below).
# Any OTHER engine_id (opencode / codex_cli / copilot) is genuinely not yet
# drivable by the console and still gets the honest up-front mismatch message.
# Hermes (local Ollama) was removed by ADR-2091; a stored legacy id is mapped
# to claude_code on read by _configured_os_engine.
_DIRECT_OS_ENGINES = frozenset({"claude_code"})

# Human-readable labels for the up-front engine-mismatch message. Mirrors
# routes/engine.py::_ENGINE_METADATA labels so the chat names the engine the
# operator picked in Setup. Unknown ids fall back to a titleised id.
_ENGINE_LABELS = {
    "claude_code": "Claude Code",
    "codex_cli": "Codex CLI",
    "opencode": "OpenCode",
    "copilot": "GitHub Copilot",
}


def _engine_label(engine_id: str) -> str:
    return _ENGINE_LABELS.get(engine_id) or engine_id.replace("_", " ").title()


def _configured_os_engine(tenant_id: str) -> str:
    """Resolve the tenant's configured OS engine (spec.default_engine).

    Mirrors the adapter's resolution floor: tenant spec.default_engine →
    "claude_code". Returns the canonical engine_id. Empty / unset → claude_code,
    matching engine_pref.py and the legacy default-spawn contract. A value
    naming an engine removed by ADR-2091 (``hermes``, ``hermes-*``, ``local``,
    ``ollama``, ``opencode_ollama``, ``claude_code_local``) maps to
    ``claude_code`` — mapped on read, never rejected.
    """
    val = _tenant_spec(tenant_id).get("default_engine")
    if isinstance(val, str) and val.strip():
        return _normalize_legacy_engine_id(val.strip()) or "claude_code"
    return "claude_code"


# `os_turn.engine_substituted` (F-E2) recorded the automatic Claude → Hermes
# swap. ADR-2091 removed that swap, so nothing emits the event any more; its
# EVENT_SEVERITY entry and this allowlist stay so records already on the chain
# keep their severity and fields.
_ENGINE_SUBSTITUTED_EVENT = "os_turn.engine_substituted"
try:
    from forge import security_events as _fse  # type: ignore  # noqa: E402
    _fse.register_event_allowlist(
        _ENGINE_SUBSTITUTED_EVENT, frozenset({"configured", "effective", "reason"}),
    )
except Exception:  # noqa: BLE001 — forge missing: _console_audit itself is unusable
    pass


def _effective_os_engine(tenant_id: str, *, audit: bool = True) -> str:
    """The engine the OS turn runs on — the configured one, always.

    There is no automatic fallback engine (ADR-2091 removed Hermes): when the
    claude binary is missing or not authenticated the turn STAYS on
    ``claude_code`` and ``_engine_unavailable_message`` returns an actionable
    error pointing at Setup. ``audit`` is accepted for call-site compatibility
    and has no effect.
    """
    del audit
    return _configured_os_engine(tenant_id)

def _claude_authenticated() -> bool:
    """Cheap, subprocess-free Claude Code auth probe (per-turn engine selection).

    Delegates to the ONE shared probe, ``engine_detection.claude_authenticated``
    (API key, 3rd-party platform flag in env or settings.json, OAuth /
    enterprise-gateway login in ~/.claude/.credentials.json; fail-open on a read
    error). Guard: tests/test_claude_auth_probe_parity.py.
    """
    try:
        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        import engine_detection as _ed  # type: ignore  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        _log.warning("claude auth probe unavailable (engine_detection import failed)", exc_info=True)
        return True  # fail-open, as the probe itself does on a read error
    return _ed.claude_authenticated()


def _engine_unavailable_message(engine_id: str) -> str | None:
    """Up-front guard for the direct-subprocess path (#8).

    Returns a user-facing chat message (DE+EN) when this v1 runtime cannot
    drive the configured engine — either because the operator selected a
    non-claude OS engine in Setup, or because the `claude` binary is missing
    on PATH. Returns None when the claude path is good to go.

    This guards the direct OS-turn subprocess path only, which drives nothing
    but ``claude_code``. Delegated turns do not use it: ``_worker_engine_target``
    routes the delegated branch of ``stream_turn`` to ACS or TDE, and ACS spawns
    each worker itself as a ``claude -p`` subprocess (``acs_runtime._call_worker_sync``),
    not through the L22 WorkerEngine classes (T-0237). So instead of a raw
    "claude binary not found" we name the configured engine and point the operator
    at the Engines page.
    """
    # 1. Engines removed by ADR-2091 (Hermes / local Ollama) map to claude_code.
    engine_id = _normalize_legacy_engine_id(engine_id) or "claude_code"

    # 2. Genuinely-unsupported OS engine selected in Setup (opencode / codex /
    #    copilot) → the console cannot drive it yet. Name it honestly and point
    #    at the Engines page or the delegation / Agentic Compute paths.
    if engine_id not in _DIRECT_OS_ENGINES:
        label = _engine_label(engine_id)
        return (
            f"Die Web-Konsole ist auf die Engine **{label}** eingestellt "
            f"(`spec.default_engine = {engine_id}`), aber der Web-Chat führt "
            f"OS-Turns derzeit nur über Claude Code aus. Wechsle die "
            f"Engine unter Einstellungen → Engines auf „Claude Code“, "
            f"oder nutze für {label} die Delegations- bzw. "
            f"Agentic-Compute-Pfade.\n\n"
            f"The web console is configured to use the **{label}** engine "
            f"(`spec.default_engine = {engine_id}`), but the web chat currently "
            f"runs OS turns through Claude Code only. Switch the "
            f"engine to “Claude Code” on the Settings → Engines "
            f"page, or use the delegation / Agentic Compute paths for {label}."
        )
    # 3. claude selected but the binary is absent or not executable.
    binary = _claude_binary()
    if os.path.isabs(binary):
        _claude_bad = not (os.path.isfile(binary) and os.access(binary, os.X_OK))
    else:
        _claude_bad = shutil.which(binary) is None
    if _claude_bad:
        return (
            f"Die Engine **Claude Code** ist ausgewählt, aber das `{binary}` "
            f"CLI wurde nicht gefunden. Installiere die Claude CLI (oder setze "
            f"`CORVIN_CLAUDE_BIN`) und prüfe die Engine-Einrichtung unter "
            f"Einstellungen → Engines.\n\n"
            f"The **Claude Code** engine is selected, but the `{binary}` CLI "
            f"was not found. Install the Claude CLI (or set `CORVIN_CLAUDE_BIN`) "
            f"and check the engine setup on the Settings → Engines page."
        )
    # 4. claude present but not signed in (no OAuth session, no API key, no
    #    Bedrock/Vertex/Foundry flag). Spawning would fail every turn with a raw
    #    CLI auth error; there is no fallback engine (ADR-2091), so say what to do.
    if not _claude_authenticated():
        return (
            f"Die Engine **Claude Code** ist ausgewählt, aber nicht angemeldet. "
            f"Führe `{binary} auth login` aus (oder hinterlege einen API-Key) "
            f"über Einrichtung → Engines, dann erneut senden.\n\n"
            f"The **Claude Code** engine is selected but not signed in. Run "
            f"`{binary} auth login` (or add an API key) via Setup → Engines, "
            f"then send again."
        )
    return None


def get_engine_unavailable_message(tenant_id: str) -> str | None:
    """Public helper: return a user-facing message if the tenant's OS engine cannot
    be driven by the web chat, else None.  Used by the WebSocket handler to guard
    the quota charge — no turn should be billed when the engine isn't even set up.
    """
    return _engine_unavailable_message(_effective_os_engine(tenant_id, audit=False))


def will_delegate(sess: "WebChatSession", prompt: str, *,
                  phase_decision: object | None = None) -> bool:
    """Public mirror of stream_turn's delegation decision (chat_runtime ~L2131).

    The WebSocket handler uses this to skip the engine-unavailable guard for
    turns that will take the ACS-delegation path — delegation runs on
    engine-independent workers, so refusing it because the *direct* OS engine
    (opencode/codex/copilot, or a missing claude) isn't drivable is wrong AND
    the refusal text itself points the user at delegation. Kept in lock-step
    with the runtime decision so gate and execution never disagree.

    ``phase_decision`` is the turn's ONE L5 phase decision
    (:func:`turn_phase_decision`); the caller passes the same object to
    ``stream_turn(route_phase=...)``, so guard and turn never read the readiness
    cache separately and answer differently (review r2_s2-2).
    """
    if not _delegation_enabled(sess.tenant_id):
        return False
    try:
        from .aco.repair import is_acs_throttled as _is_acs_throttled
        if _is_acs_throttled(sess.workdir):
            return False
    except Exception:  # noqa: BLE001 — repair module unavailable → no throttle
        pass
    # `/delegate` is resolved the same way stream_turn resolves it (~L4277):
    # an explicit delegate command routes to ACS in every mode, so the guard
    # must not refuse such a turn because the direct engine is undrivable.
    _pl = prompt.strip().lower()
    force_delegate = (_pl == _DELEGATE_PREFIX
                      or _pl.startswith(_DELEGATE_PREFIX + " "))
    if not (force_delegate or _should_delegate(prompt, tenant_id=sess.tenant_id)):
        return False
    # The operator's worker-engine selection has the last word: on a `native`
    # install a delegation-worthy prompt still runs in-process unless it is
    # big-data-shaped, and then the engine guard the caller wants to skip DOES
    # apply. Mirror the runtime decision exactly (stream_turn ~L4540).
    return _worker_engine_target(
        prompt,
        mode=_feature_flags.worker_engine_mode(sess.tenant_id),
        force_delegate=force_delegate,
        tenant_id=sess.tenant_id,
        phase_decision=phase_decision,
    ) != "native"


def record_unavailable_skill_route(sess: "WebChatSession", prompt: str, *,
                                   phase_decision: object | None) -> bool:
    """The engine guard is about to refuse this turn (the OS engine is unavailable).
    When the refusal is the Skill's doing — a cleared Phase 2 decision, a turn the
    bundled rule would have delegated and the Skill de-escalated to ``native`` —
    record it like the bridge does (review r3_s2-1): the decision (with its
    ``routing.phase2_decision`` record) and a JUDGED ``ok: false`` outcome for the
    engine the Skill chose, so readiness and the rollback judge see the harm. Before,
    the console answered 503 and wrote no ledger row at all.

    Returns True when it recorded. Any other refusal records nothing (as before).
    A decision whose ``routing.phase2_decision`` record did not commit serves the
    bundled engine (audit-first); the guard still refuses — it already said so — and
    the outcome is recorded NOT-JUDGED ``no_engine``. Never raises."""
    try:
        import dataclasses as _dc  # noqa: PLC0415

        if getattr(phase_decision, "phase", None) != "dual_write":
            return False
        shadow = _dc.replace(phase_decision, phase="shadow", reason="phase1_shadow")
        if not will_delegate(sess, prompt, phase_decision=shadow):
            return False          # the bundled rule itself stays native: not the Skill's
        _pl = prompt.strip().lower()
        force_delegate = (_pl == _DELEGATE_PREFIX or _pl.startswith(_DELEGATE_PREFIX + " "))
        meta = _new_route_meta()
        t0 = time.monotonic()
        _worker_engine_target(
            prompt, mode=_feature_flags.worker_engine_mode(sess.tenant_id),
            force_delegate=force_delegate, tenant_id=sess.tenant_id, sink=meta,
            phase_decision=phase_decision)
        if "routed_engine" not in meta:
            return False
        if meta.get("route_source") == "skill":
            _report_console_route_outcome(sess.tenant_id, meta, served=meta["routed_engine"],
                                          ok=False, started=t0)
        else:
            _report_console_route_outcome(sess.tenant_id, meta, served=meta["routed_engine"],
                                          ok=False, started=t0, excluded="no_engine")
        return True
    except Exception:  # noqa: BLE001 — the routing record never costs the turn
        return False


def turn_phase_decision(tenant_id: str) -> object | None:
    """The console turn's ONE L5 phase decision, taken before the engine guard and
    carried into the turn (review r2_s2-2). Pure: no audit, no ledger row."""
    try:
        if str(_BRIDGES_SHARED) not in sys.path:
            sys.path.insert(0, str(_BRIDGES_SHARED))
        from delegation_policy import turn_phase_decision as _decide  # noqa: PLC0415

        return _decide(tenant_id=tenant_id, surface="console")
    except Exception:  # noqa: BLE001 — each reader then decides for itself
        return None


_LANGUAGE_RULE_AUTODETECT = (
    "LANGUAGE: Detect the user's language automatically and reply in the same language. "
    "German message → German reply. English message → English reply. "
    "Never switch languages unless the user explicitly requests it."
)

#: When the worker builds a panel. A chat attached to a panel project gets the second text INSTEAD of the first
#: (_turn_system_prompt): told both, the model followed the stricter one and offered a panel instead of building it.
_PANEL_ON_REQUEST = (
    "BUILDING A CONSOLE PANEL: Only when the operator explicitly asks you to build/create a "
    "panel, a dashboard, or a live view of some data for their Console, naming it as such. "
    "A wish for a tracker, list, card or helper in other words is NOT such a request: answer "
    "it in the chat and build nothing (an own plugin is built only on 'create me a plugin "
    "that ...'). ")
_PANEL_IN_PANEL_PROJECT = (
    "BUILDING A CONSOLE PANEL: This chat belongs to a project that was made to build a Console "
    "panel. Whatever the operator wants to see, follow, keep an eye on or change here IS a panel "
    "request, in whatever words: build or update the panel in THIS turn with the data a panel can "
    "read, and say what it cannot show. Never answer with an offer to build one. Only a plain "
    "question about something else is just answered. ")

_WEB_CHAT_SYSTEM_PROMPT = (
    "When saving any output files (images, PDFs, data files, SVGs, code) during this session, "
    "always write them to the CURRENT WORKING DIRECTORY using relative paths "
    "(e.g. ./dog.svg, ./output.png, ./report.pdf). "
    "Do NOT write to the playground repository or any absolute path outside the current directory. "
    "Files saved in the current directory are automatically detected and displayed in the web chat.\n\n"
    # ADR-0366 — the KI builds Console panels on request.
    + _PANEL_ON_REQUEST +
    "On a panel request, write the panel's FULL, "
    "self-contained HTML+JS to a file named `corvin-panel.html` in the current directory "
    "(use `corvin-panel-2.html`, etc. for more than one). It is installed automatically "
    "when this turn ends and appears in the sidebar under 'Plugins' at once — do NOT try to POST "
    "it anywhere, do NOT ask the operator to confirm, enable or install it, and do NOT ask them "
    "to check or report back: it needs no approval. Several panels asked for together are built "
    "in the SAME turn, one file each. A follow-up in a chat that already asked for a panel, or "
    "in a chat attached to a panel project, needs no new request: write the WHOLE file again (it was moved into "
    "the Console, so it is gone from your folder); the same title replaces that panel. To give a "
    "panel a new title, add `<meta name=\"corvin-panel-replaces\" content=\"<its old title>\">`, "
    "otherwise the old one stays beside it. Anywhere else a panel file nobody asked for is discarded. "
    "The panel runs sandboxed inside the Console and talks to it via postMessage: on load "
    "it must `parent.postMessage({type:'corvin:panel:ready',protocolVersion:'1'},'*')`, then "
    "listen for a `corvin:host:hello` message (`ctx.theme` is 'dark'|'light'). It has an opaque "
    "origin: `fetch()` to the Console API, cookies and localStorage do NOT work in it. To read "
    "Console data, declare the paths in the head — `<meta name=\"corvin-panel-data\" "
    "content=\"/sessions /cost/summary\">` — and after the hello ask the host: "
    "`parent.postMessage({type:'corvin:panel:fetch',id:'1',path:'/sessions'},'*')`; the answer is "
    "`{type:'corvin:host:data',id:'1',ok:true,status:200,data}` or `{ok:false,status,error}` (show "
    "the error, never a blank panel). At most 4 requests at a time. Readable paths, GET only: /sessions (→ {sessions:[{session_key,"
    "bridge,chat,size_bytes,last_activity}]}, last_activity in epoch seconds; no titles, no turn "
    "counts), /vibe-engineering/traces (→ {sessions:[{turns:[]}]}), /vibe-engineering/pipeline, /vibe-engineering/grades, "
    "/vibe-engineering/state, /monitor/phase3-performance, /cost/summary (→ {today_spend,"
    "yesterday_spend,weekly_avg,monthly_avg}, USD strings; *_avg is per day), /cost/breakdown (→ {llm_cost}, "
    "USD string; ask for `/cost/breakdown?days=7` to get a 7-day sum), /cost/by-model (→ {models:{<model id>:<USD "
    "string>}}, also with ?days=; declare every path without its query), /talent/score, /talent/history, /talent/task-types. Any other data goes into "
    "the file itself; when a wanted field is not readable, show what is and say so in one line. Give the panel an <h1> or <h2> title (it becomes the nav "
    "label). Style it for a dark UI (light text). Keep it one file, no external assets.\n\n"
    # The LANGUAGE paragraph is the AUTO-DETECT default; _web_chat_system_prompt()
    # swaps it for the pinned-language rule when the operator set a Display
    # Language in Settings → Profile (see _language_rule()). `+` — not implicit
    # concatenation: this is a NAME, not a literal.
    + _LANGUAGE_RULE_AUTODETECT
)


def _profile_language() -> tuple[str, str]:
    """``(pin, default)`` of the profile's display language: the OPERATOR's pin
    (authoritative over the user's language) and the configured value
    regardless of who set it (the installer's locale seed counts here only).
    A profile module without the provenance helpers (an older copy, a test
    stub exposing only ``load``) reports its value as a pin — the behaviour
    every install had before 2026-10-21."""
    if _voice_profile is None:
        return "", ""
    try:
        pin_fn = getattr(_voice_profile, "display_language_pin", None)
        if pin_fn is not None:
            return (str(pin_fn() or "").strip(),
                    str(_voice_profile.display_language_default() or "").strip())
        lang = str((_voice_profile.load() or {}).get("display_language") or "").strip()
        return lang, lang
    except Exception:  # noqa: BLE001 — an unreadable profile never breaks the prompt
        return "", ""


def _language_rule() -> str:
    """The LANGUAGE paragraph, chosen by whether the operator pinned one.

    An explicit Settings → Profile language must WIN. The base prompt's
    auto-detect rule ("German message → German reply, English message → English
    reply") directly contradicted the profile line appended later, and the model
    followed the base rule — so an operator with Display Language = Deutsch kept
    getting English replies to English-looking input (reported 2026-07-20, and
    reproduced end-to-end: an English question got an English answer even with
    the profile block already saying "ALWAYS answer in de"). Emitting only ONE
    of the two rules removes the contradiction instead of hoping the later line
    wins.
    """
    # Only an OPERATOR pin is authoritative. The installer seeds
    # display_language from the system locale (profile.seed_display_language);
    # that seed is a default for language-less input, never a reason to
    # answer a German question in English.
    lang, default = _profile_language()
    if not lang:
        if default:
            return (_LANGUAGE_RULE_AUTODETECT
                    + f" When the message has no language of its own, reply in "
                      f"{default} (the install default).")
        return _LANGUAGE_RULE_AUTODETECT
    return (
        f"LANGUAGE: ALWAYS reply in {lang}. This is the operator's explicit "
        f"setting and OVERRIDES the language of the incoming message — reply in "
        f"{lang} even when the user writes in another language, and never switch "
        f"because a quoted snippet, a code sample or a proper noun is in another "
        f"language."
    )

# Cap how many uploaded files we enumerate in the system-prompt manifest so a
# session with many attachments cannot bloat the prompt unboundedly. Files past
# the cap are still on disk and summarised by a trailing "… and N more" line.
_ATTACH_MANIFEST_MAX = 50


def _attachment_manifest(sess: WebChatSession) -> str:
    """Build a system-prompt block listing the files the user uploaded into this
    session's ``attachments/`` directory, with ABSOLUTE paths.

    Sourced from disk at turn time (NOT from the frontend message text), so it is
    present on EVERY turn — including follow-up questions where the user does not
    re-attach — and is immune to any frontend change. Absolute paths make it
    independent of the subprocess cwd. Returns ``""`` when there are no uploads,
    so a normal chat turn is unaffected. This is the robust, load-bearing channel
    that tells the engine the uploaded files exist and are readable; the frontend
    text header is now only a UI affordance, not the functional path.
    """
    try:
        attach_dir = sess.workdir / "attachments"
        if not attach_dir.is_dir():
            return ""
        files = sorted(
            p for p in attach_dir.iterdir()
            if p.is_file() and not p.name.startswith(".")
        )
    except OSError:
        return ""
    if not files:
        return ""
    lines: list[str] = []
    for p in files[:_ATTACH_MANIFEST_MAX]:
        try:
            size = p.stat().st_size
        except OSError:
            continue
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        lines.append(f"- {p} ({size / 1024:.1f} KB, {mime})")
    if not lines:
        return ""
    extra = ""
    if len(files) > _ATTACH_MANIFEST_MAX:
        extra = (f"\n- … and {len(files) - _ATTACH_MANIFEST_MAX} more file(s) in "
                 f"{attach_dir}")
    return (
        "\n\nUPLOADED FILES — the user has attached the following file(s) to this "
        "chat session. They exist on the local filesystem at the absolute paths "
        "below and you CAN open them. Whenever the user refers to \"the file\", "
        "\"the attachment\", \"this CSV/PDF/image\", \"the document\", or asks you "
        "to analyse, summarise, or plot uploaded data, READ the relevant path with "
        "the Read tool (or the Bash tool for large or binary files) BEFORE "
        "answering — never claim you cannot access an uploaded file.\n"
        + "\n".join(lines) + extra
    )


# Default OS-turn persona for the console web-chat. v1 hardcoded "assistant"
# with no resolution; the ADR-0114 parity slice resolves it through the SAME
# cowork resolver the bridge adapter uses so the console inherits the persona
# role, voice audience shaping and Tier-1/Tier-2 memory context.
_WEB_CHAT_PERSONA = "assistant"


async def _warm_own_helpers(tenant_id: str | None) -> None:
    """Fill the capability map's helper cache for ``tenant_id`` off the event loop. Never raises."""
    if _cowork is None or not tenant_id:
        return
    try:
        import capability_map as _cm  # type: ignore  # noqa: PLC0415 - next to resolver on sys.path
        await asyncio.to_thread(_cm.own_helpers, str(tenant_id))
    except Exception:  # noqa: BLE001 - the prompt path reads the files itself then
        pass


def _persona_prompt_block(tenant_id: str | None = None) -> str:
    """Resolve the OS-turn persona via cowork and return its system-prompt text
    (``append_system``, with ``system_prompt`` as fallback) as an appendable
    block. Empty string when cowork is unavailable or the persona has no prompt.
    Never raises — a failure here must NOT break the console chat (fail-safe,
    not fail-closed)."""
    if _cowork is None:
        return ""
    try:
        # the SESSION's tenant: the capability map lists that tenant's own helpers (review C1); the console
        # serves several tenants, so the process environment is never the answer here. owner_turn (R2-1): a
        # console chat is its operator's (local-login, localhost only) - the one surface that is always the owner.
        merged = _cowork.resolve(_WEB_CHAT_PERSONA, overrides={}, tenant_id=tenant_id, owner_turn=True)
        if not isinstance(merged, dict):
            return ""
        text = (merged.get("append_system")
                or merged.get("system_prompt") or "").strip()
        return ("\n\n" + text) if text else ""
    except Exception:  # noqa: BLE001
        return ""


def _infinite_session_context_block(sess: WebChatSession) -> str:
    """Attempt to resume context from a prior session via SessionBridger (ADR-0649).

    If a previous session created a bridge with recovered context, inject that
    context into this turn's system prompt so the new Claude instance knows
    the goals, strategies, and state from the prior session.

    Fail-safe: if bridge loading fails, return empty string and continue normally.
    No user notice needed — session transitions are transparent."""
    if not sess or not sess.task_id:
        return ""

    try:
        from core.infinite_session.session_bridger import SessionBridger
        from core.infinite_session.event_store import EventStore
        from core.infinite_session.crypto_binding import CryptoBinding
        from core.infinite_session.paths import core_audit

        # Try to load and resume from a prior session bridge.
        # Bridges are task-scoped: use sess.task_id to find the most recent one.
        event_store = EventStore(tenant_id=sess.tenant_id)
        crypto_binding = CryptoBinding(event_store.root_dir.parent)
        bridger = SessionBridger(event_store, crypto_binding)

        # Find the most recent bridge for this task (if any).
        # Bridges are stored at <tenant_root>/bridges/<task_id>/*.json
        bridge_dir = event_store.root_dir.parent / "bridges" / sess.task_id
        if not bridge_dir.exists():
            return ""  # No bridges for this task yet

        # Load the most recent bridge (by modification time)
        bridge_files = sorted(bridge_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not bridge_files:
            return ""

        bridge_id = bridge_files[0].stem  # filename without .json extension
        recovered, reason = bridger.resume_from_bridge(
            tenant_id=sess.tenant_id,
            task_id=sess.task_id,
            bridge_id=bridge_id,
        )

        if not recovered:
            # Bridge loading failed (signature mismatch, snapshot unavailable, etc.)
            return ""

        # Successfully recovered context from bridge.
        state_dict = recovered.get("state_dict", {})
        if not state_dict:
            return ""

        # Audit-first: the restored context reaches the prompt only after its
        # CONTENT-FREE record committed to the core chain (core_audit raises
        # when it does not, and the except below withholds the block).
        # Until 2026-11-05 this function imported a non-existent
        # ``core.paths.audit_backend`` and therefore never returned a block.
        core_audit(
            "infinite_session.context_restored",
            tenant_id=sess.tenant_id,
            details={"task_id": sess.task_id,
                     "content_hash": recovered.get("snapshot_hash", "")},
        )

        # Format the recovered context for injection into the system prompt.
        recovered_text = "## RECOVERED CONTEXT (from prior session):\n\n"
        for key, value in sorted(state_dict.items()):
            if isinstance(value, (str, int, float, bool)):
                recovered_text += f"- **{key}**: {value}\n"
            elif isinstance(value, (list, dict)):
                recovered_text += f"- **{key}**: {json.dumps(value, ensure_ascii=False)[:200]}...\n"
            else:
                recovered_text += f"- **{key}**: {str(value)[:200]}\n"

        return f"\n\n{recovered_text}"

    except Exception as e:  # noqa: BLE001
        # Infinite sessions are a feature, not critical — fail gracefully
        import logging
        logging.exception(f"_infinite_session_context_block failed: {e}")
        return ""


def _persona_mcp_config(tenant_id: str = "_default", workdir: "Path | None" = None,
                        *, browser_token: str | None = None, ide_token: str | None = None) -> str | None:
    """Materialize the web-chat persona's MCP servers into an ``--mcp-config``
    file path, mirroring the bridge adapter's spawn wiring (adapter.py
    ``_resolve_spawn_inputs``): resolver-injected servers (forge, skill_forge,
    corvin_orchestration, corvin_delegate, ...) merged over the mcp_manager
    catalog's tenant-activated tools (imagegen-zero-config, ...), persona
    winning on key conflicts.

    Adversarial-review CRITICAL (ADR-0190 pass, 2026-07-12): the console
    web-chat — the designated command center — injected the full capability
    map ("you can call workflow_run / a2a_send / ...") into the system prompt
    but attached NO MCP servers to the ``claude -p`` subprocess, so every
    advertised capability was a confidently-wrong claim on this path. The
    messenger path was wired correctly all along; this brings the console to
    parity.

    Never raises; returns None when nothing is available (fail-safe)."""
    if _cowork is None:
        return None
    try:
        # the SESSION's tenant: the capability map lists that tenant's own helpers (review C1); the console
        # serves several tenants, so the process environment is never the answer here
        merged = _cowork.resolve(_WEB_CHAT_PERSONA, overrides={}, tenant_id=tenant_id)
        if not isinstance(merged, dict):
            return None
        mcp = merged.get("mcp_servers")

        # mcp_manager catalog tools (ADR-0096/0191), persona wins on conflict.
        try:
            import mcp_manager.activate as _mcp_activate  # type: ignore
        except ImportError:
            _mcp_activate = None
        if _mcp_activate is not None:
            try:
                catalog_mcp = _mcp_activate.get_active_mcp_servers(
                    tenant_id,
                    image_outdir=str(workdir / "outputs") if workdir else None,
                    browser_token=browser_token,
                    browser_base_url=_console_base_url() if browser_token else None,
                    ide_token=ide_token,
                    ide_base_url=_console_base_url() if ide_token else None,
                )
                if catalog_mcp:
                    allowed_plugins = merged.get("mcp_plugins_allowed")
                    if isinstance(allowed_plugins, list):
                        catalog_mcp = {k: v for k, v in catalog_mcp.items()
                                       if k in allowed_plugins}
                    combined = dict(catalog_mcp)
                    if isinstance(mcp, dict):
                        combined.update(mcp)
                    mcp = combined
            except Exception:  # noqa: BLE001
                pass
        if not isinstance(mcp, dict) or not mcp:
            return None
        return _cowork.materialize_mcp({"mcp_servers": mcp, **{
            k: merged[k] for k in ("allowed_forged_tools",) if k in merged
        }})
    except Exception:  # noqa: BLE001
        return None


def _voice_audience_block() -> str:
    """Layer-12 voice-profile audience block, mirroring adapter.py:2463-2470.
    TTS-only by default; only injected into the (text) console prompt when the
    user opted in via ``voice_audience_chat_render=on`` — the SAME gate the
    bridge applies. Never raises."""
    if _voice_profile is None:
        return ""
    try:
        if not _voice_profile.chat_render_enabled():
            return ""
        aud = _voice_profile.for_tts_audience("de")
        return ("\n\n" + aud) if aud else ""
    except Exception:  # noqa: BLE001
        return ""


def _user_profile_block() -> str:
    """Tier-1 user profile block (global / XDG-canonical) — the SAME module the
    bridge adapter renders via its own _user_profile_block(). The returned text
    already carries its own leading separator. Never raises."""
    if _voice_profile is None:
        return ""
    try:
        return _voice_profile.for_system_prompt() or ""
    except Exception:  # noqa: BLE001
        return ""


def _memory_index_block() -> str:
    """Tier-2 memory index block (topic files + one-line summaries) — the SAME
    module the bridge adapter renders via its own _memory_index_block(). The
    returned text already carries its own leading separator. Never raises."""
    if _memory_mod is None:
        return ""
    try:
        return _memory_mod.for_system_prompt() or ""
    except Exception:  # noqa: BLE001
        return ""


_KB_BLOCK_TEMPLATE = """

## Knowledge base and tasks (this workspace)
This workspace's knowledge base (decisions/ADRs, concepts, plans, and initiatives -> epics -> tasks) is at `{{KB_DIR}}`. The console Tasks board is a projection of it. When the user asks to record, plan, track or move a task, an idea, a concept or a decision, use ONLY its CLI, with exactly this command prefix (the path gate allows nothing else, and never edit KB files by hand):
`{{PYTHON}} {{KB_PY}} <command>`
- look first: `find <words> [--type task]`, `show <id>`
- create: `new task --title "..." --epic E-NNN [--dod "..."]` (an epic needs an initiative: `new initiative --title "..."`, then `new epic --title "..." --initiative I-NN`); also `new concept|decision|idea|plan --title "..."`
- move a task: `task T-NNNN in_progress|blocked|done|cancelled [--reason "..."] [--dod "..."]` (done needs a definition of done; blocked/cancelled need a reason)
- afterwards `check` must report `blocking: 0`."""


def _knowledge_base_block(sess: "WebChatSession") -> str:
    """Tells the agent where THIS tenant's knowledge base is and how to file tasks in it
    (ADR-2205 / ADR-2265). Without it a console chat could not record a task: the gate skills
    reach chat only through CEL, which cuts them before their KB section. Shown only once the
    tenant's KB exists (the projector creates it at first boot). Never raises."""
    try:
        _load_bg_scope()  # puts corvin_operator/bridges/shared on sys.path
        import kb_locator  # noqa: PLC0415
        kb = kb_locator.resolve(sess.tenant_id)
        if not (kb / "scripts" / "kb.py").is_file():
            return ""
        return kb_locator.render(_KB_BLOCK_TEMPLATE, sess.tenant_id)
    except Exception:  # noqa: BLE001
        return ""


def _acs_directive_block(task_text: str) -> str:
    """Bridge-parity ACS-X directive for the console OS-turn (ADR-0203).

    The messenger bridges have injected the ``<acs_directive>`` block
    (ADR-0155) on every turn since ACS-X shipped; the console never did — so
    a console user asking for a recurring monitor, a persistent goal, or a
    data-compute job got no primitive guidance at all. Classify with the
    SHARED heuristic (same table as the bridges; heuristic stage only — the
    per-turn path must not spawn a Haiku subprocess) and render the same
    block. Fail-open: any failure returns "" and the turn proceeds without
    the directive, exactly like the adapter's try/except contract.
    """
    if not task_text.strip():
        return ""
    try:
        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        from acs_classify import heuristic_classify, render_directive_block  # type: ignore  # noqa: PLC0415
        _bp = _recurrence_supplement(heuristic_classify(task_text), task_text)
        # Review F9: this block is injected ONLY on the DIRECT OS-turn (the ACS
        # fan-out path builds its own manager prompt). The WORKFLOW directive
        # says "Use the Workflow tool for parallel multi-agent execution" —
        # which routes through run_acs_workflow and CHARGES compute_units. On a
        # turn the triage already decided to keep direct + un-metered, that is a
        # contradictory instruction. Suppress it: the direct turn uses Claude
        # Code's own built-in Task tool for any sub-delegation it needs.
        if _bp.primitive == "WORKFLOW":
            return ""
        block = render_directive_block(_bp, persona="assistant")
        return ("\n\n" + block) if block else ""
    except Exception:  # noqa: BLE001 — advisory layer, never break the turn
        return ""


# ── ADR-0213 — ACS delegation result → OS engine transcript sync ────────
# See ADR-0114's follow-up (ADR-0213) for the root cause: the delegation
# branch below never invokes `claude -p` for the OS role, so the CLI's own
# on-disk transcript never advances even though `touch(increment_turn=True)`
# tells the NEXT turn's `resume = turn_count > 0` check that it did.

_CONTEXT_SYNC_SYSTEM = (
    "You are receiving a background note about a task you already delegated "
    "to ACS workers earlier in this same conversation. The delegation and "
    "its result already happened outside this turn — you are not being "
    "asked to do anything now, and no tools are available in this turn. "
    "Read the note, then reply with a short (one sentence) acknowledgement "
    "in the note's language. Do not start new work, do not ask follow-up "
    "questions, and do not repeat the note verbatim."
)

# Hard character caps on both the echoed task and the result text (ADR-0213
# open question #1): an uncompressed worker result echoed into a `claude -p`
# prompt is an unbounded prompt-injection surface with model authority — a
# manipulated sub-task's output would otherwise ride straight back into the
# OS engine's own transcript. Mirrors the `final[:250]` pattern already used
# for user-facing error messages above, just with more headroom since this
# note is never shown to the user.
_CONTEXT_SYNC_TASK_CAP = 200
_CONTEXT_SYNC_RESULT_CAP = 1200
_CONTEXT_SYNC_TIMEOUT = 90.0  # seconds — tool-less, --max-turns 1, should be fast
_CONTEXT_SYNC_OUTPUT_CAP = 20_000  # chars retained from the ack subprocess's own stdout/stderr


def _compress_acs_result_for_context(res: Any, task_text: str, run_id: str,
                                     engine_label: str = "ACS workers") -> str:
    """Build the compressed, tool-less acknowledgement note for the
    context-sync call (ADR-0213). Truncates both the echoed task and the
    ACS result to hard character caps — see the caps' docstring above for
    why this must never pass the raw ``result.json`` through.

    ``ACSResult.final_output`` is a ``dict`` (structured output), not a
    string like ``summary``/``error`` — a plain ``or`` chain across all
    three picks whichever is truthy first and would hand a dict straight
    to ``.strip()`` the moment ``summary`` is empty on an otherwise
    successful, structured-output-only run (adversarial review finding).
    """
    task = task_text.strip()
    task_preview = task[:_CONTEXT_SYNC_TASK_CAP]
    if len(task) > _CONTEXT_SYNC_TASK_CAP:
        task_preview += "…"
    body = (getattr(res, "summary", "") or "").strip()
    if not body:
        final_output = getattr(res, "final_output", None)
        if final_output:
            try:
                body = json.dumps(final_output, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                body = str(final_output)
    if not body:
        body = (getattr(res, "error", "") or "").strip()
    body_preview = body[:_CONTEXT_SYNC_RESULT_CAP]
    if len(body) > _CONTEXT_SYNC_RESULT_CAP:
        body_preview += "…"
    return (
        f"[Background note — a task you delegated to {engine_label} has "
        "finished. This note is informational only; no action is "
        "requested.]\n\n"
        f"Delegated task: {task_preview}\n"
        f"Run ID: {run_id}\n"
        f"Status: {getattr(res, 'status', 'unknown')}\n"
        f"Result:\n{body_preview or '(no result text)'}\n"
    )


def _kill_proc_tree(proc: Any, reason: str) -> None:
    """Hard-kill *proc*; on Windows the whole tree. A bare ``proc.kill()`` there is
    TerminateProcess on the top process only, so a ``claude.cmd`` shim dies while its
    node.exe engine keeps running (and keeps writing the transcript)."""
    from corvin_core.process_signals import hard_kill  # noqa: PLC0415 - leaf module, no cycle
    hard_kill(proc, reason=reason)


class _ContextSyncProcHolder:
    """Mutable holder so an awaiting caller can kill the sync subprocess
    spawned inside ``_sync_acs_result_to_transcript``'s ``to_thread`` call
    if the enclosing turn is cancelled (client disconnect, server
    shutdown). Mirrors ``acs_runtime._WorkerProcessHolder``, which exists
    for the identical reason: ``asyncio.to_thread()`` does not itself
    interrupt a blocking ``subprocess.Popen``/``communicate()`` call
    already running in the executor thread — without this, a cancelled
    turn leaves the tool-less sync `claude -p` process running for up to
    ``_CONTEXT_SYNC_TIMEOUT`` seconds after the turn already ended."""

    def __init__(self) -> None:
        self.popen: "subprocess.Popen | None" = None
        self.lock = threading.Lock()

    def kill(self) -> None:
        with self.lock:
            proc = self.popen
        if proc is not None and proc.poll() is None:
            try:
                _kill_proc_tree(proc, "context_sync_cancel")
            except Exception:  # noqa: BLE001 — best-effort, never raise from cleanup
                pass


def _sync_acs_result_to_transcript(sess: WebChatSession, res: Any, run_id: str,
                                    task_text: str, *, model: str | None,
                                    resume: bool,
                                    proc_holder: "_ContextSyncProcHolder | None" = None,
                                    engine_label: str = "ACS workers",
                                    ) -> bool:
    """ADR-0213 — write a compressed acknowledgement of an ACS delegation
    result into the REAL claude CLI transcript via a tool-less
    ``claude -p [--continue] --max-turns 1 --disallowedTools "*"`` call, so
    the next ``--continue`` turn (the normal spawn path a few hundred lines
    below) actually knows the delegation happened.

    Synchronous and blocking by design — callers MUST run this via
    ``asyncio.to_thread`` (mirrors ``_render_acs_graph``'s use of the same
    pattern for the same reason: do not block the event loop). Pass a
    ``proc_holder`` so a cancelled caller can kill the subprocess (see
    ``_ContextSyncProcHolder``).

    The acknowledgement note is compressed BEFORE the subprocess spawns —
    a failure in ``_compress_acs_result_for_context`` must never leave an
    already-spawned, never-communicated `claude -p` process orphaned with
    an open stdin pipe (adversarial review finding: the previous ordering
    computed the note only after `Popen`, so a compression bug crashed
    into the catch-all below without ever calling ``communicate``/kill).

    Returns True only when the subprocess exits 0 — i.e. the transcript
    provably advanced. Callers must treat False as "no transcript write
    happened" and apply the C1 fallback (``touch(increment_turn=False)``),
    exactly like a first-turn-ever spawn failure. Never raises."""
    try:
        note = _compress_acs_result_for_context(res, task_text, run_id, engine_label)
        import acs_runtime as _acs  # type: ignore  # noqa: PLC0415 — path already on sys.path by the caller
        args = _build_args(sess, resume=resume, model=model,
                            task_text=task_text, purpose="context_sync")
        is_win_shim = (sys.platform == "win32" and args
                       and str(args[0]).lower().endswith((".cmd", ".bat")))
        from agents._win_shim import no_console_window_flags  # noqa: PLC0415
        if is_win_shim:
            from agents._win_shim import windows_shim_command  # noqa: PLC0415
            argv = windows_shim_command(args)
        else:
            argv = args
        # creationflags=no_console_window_flags(): CREATE_NO_WINDOW on
        # Windows (2026-08-02, reported live) — without it, every context-
        # sync spawn flashes up a brand-new, visible console. 0 (a safe
        # no-op) on POSIX.
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=str(sess.workdir),
            text=True, encoding="utf-8", errors="replace",
            creationflags=no_console_window_flags(),
        )
        if proc_holder is not None:
            with proc_holder.lock:
                proc_holder.popen = proc
        try:
            # R2-E1: the sync note is derived from worker OUTPUT — sentinel at
            # byte 0 so it can never be read as a slash command.
            from agents.claude_code import guard_prompt_head as _guard_prompt_head  # noqa: PLC0415
            _acs._communicate_capped(  # noqa: SLF001 — shared, already-hardened helper
                proc, input_text=_guard_prompt_head(note), timeout=_CONTEXT_SYNC_TIMEOUT,
                cap_chars=_CONTEXT_SYNC_OUTPUT_CAP,
            )
        except subprocess.TimeoutExpired:
            _log.warning("[ADR-0213] context-sync subprocess timed out after %ss "
                         "(run_id=%s) — applying C1 fallback (turn_count not advanced)",
                         _CONTEXT_SYNC_TIMEOUT, run_id)
            return False
        if proc.returncode != 0:
            _log.warning("[ADR-0213] context-sync subprocess exited %s (run_id=%s) — "
                         "applying C1 fallback (turn_count not advanced)",
                         proc.returncode, run_id)
        return proc.returncode == 0
    except Exception as exc:  # noqa: BLE001 — best-effort; caller applies C1 fallback on False
        _log.warning("[ADR-0213] context-sync failed (%s: %s, run_id=%s) — "
                     "applying C1 fallback (turn_count not advanced)",
                     type(exc).__name__, exc, run_id)
        return False


def _language_closing_block() -> str:
    """The final, standalone language instruction — empty when no Display
    Language is pinned by the OPERATOR (then the base auto-detect rule stands
    alone; the installer's locale seed is a default, not a pin)."""
    lang, _default = _profile_language()
    if not lang:
        return ""
    return (
        f"\n\n=== OUTPUT LANGUAGE (highest priority, overrides everything above) ===\n"
        f"Write your ENTIRE reply to the user in {lang}. The user set this in "
        f"Settings → Profile and it is binding. Do NOT mirror the language of the "
        f"user's message, of quoted text, of file contents or of any instruction "
        f"above — if the user writes in English, you still answer in {lang}. "
        f"(Code, identifiers and file paths stay as-is.)"
    )


def _cel_brief_block(cel_brief: str) -> str:
    """Vibe Engineering (ADR-0275 P-1): the CEL context brief appended to the
    turn's system prompt. Empty when the flag is off or the brief is empty — a
    quiet, unchanged path (invariant I5)."""
    if not cel_brief or not cel_brief.strip():
        return ""
    return "\n\n" + cel_brief.strip() + "\n"


def _session_ledger_block(sess: WebChatSession, current_prompt: str = "") -> str:
    """Re-supply every turn of this chat the live CLI transcript does not hold.

    The chat's ``turns.jsonl`` is already an append-only record of every turn;
    the CLI transcript behind ``--continue`` is not (auto-compaction rewrites
    it). ``session_ledger`` checks each recorded turn against the transcript
    after its last ``compact_boundary`` and re-supplies the missing ones on
    every turn — the same rule the bridge adapter applies (one renderer, two
    surfaces). Fail-safe: any error yields "" and the turn proceeds."""
    try:
        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        import session_ledger as _ledger  # type: ignore  # noqa: PLC0415
        # The worker is pointed at the generated ``.corvin-history.md`` view in
        # its workdir, never at ``turns.jsonl``: the UI log keeps a refused
        # message's text for the chat window (review R5-2).
        engine = _configured_os_engine(sess.tenant_id) or "claude_code"
        verdict: dict = {}

        def _withhold(rec: dict):
            # Per-turn L34 against the engine that will read the history: one
            # forbidden turn is withheld, the rest stays (R7-4, R9-1/R9-2).
            try:
                from data_classification import classify_task  # type: ignore  # noqa: PLC0415
                from spawn_gates import check_l34 as _l34, detector_on as _detector_on  # type: ignore  # noqa: PLC0415
                # ADR-2268: the tenant's detector opt-in, shared with the turn gate.
                _det = _detector_on(sess.tenant_id)
                for cls in {classify_task(str(t), detector=_det)
                            for t in (rec.get("user"), rec.get("assistant")) if t}:
                    if cls not in verdict:
                        verdict[cls] = _l34(engine, sess.tenant_id, classification=cls,
                                            channel=CHANNEL, chat_key=sess.chat_key) is None
                    if not verdict[cls]:
                        return "data_flow"
                return None
            except Exception:  # noqa: BLE001 — fail closed
                return "data_flow"

        return _ledger.render_turn_log_context(
            read_turns(sess.tenant_id, sess.sid), sess.workdir,
            resumed=sess.turn_count > 0,
            channel="web", chat_key=sess.chat_key, tenant_id=sess.tenant_id,
            # The system prompt is built BEFORE this turn's user message is
            # logged; naming it lets an earlier unanswered message stay history.
            current_prompt=current_prompt or None,
            withhold=_withhold,
        )
    except Exception:  # noqa: BLE001
        return ""


def _attached_project_block(sess: "WebChatSession") -> str:
    """ADR-2317: tell the assistant WHERE the attached project is and what it may do there. Without this the project is only an extra
    directory the CLI may read: "create a file in the project" lands in the chat's own folder (found by the live explorer test)."""
    try:
        att = _project_attachment_parts(sess)
        if not att:
            return ""
        can = (f"You may create and change files in it. The project is complete in its own git repository (code, knowledge base, tasks), so when "
               f"a change is finished, commit exactly the files you changed there with one clear message "
               f"(`git -C {shlex.quote(str(att['add_dir']))} add -- <files>`, then the same with `commit -m \"...\" -- <files>`). Never commit passwords or keys, and never push: the user "
               f"does that with 'Sync with team' on the project's page." if att.get("access") == "write"
               else "It is read-only for you: read it, but do not try to change its files.")
        from core.projects import builtin as _builtin  # noqa: PLC0415
        if _builtin.is_builtin(att.get("project_id")) and att.get("write_withheld"):
            can = (f"It is read-only for you in this chat ({att['write_withheld']}); read it, but do not try to change its files. "
                   "Tell the user, so they can fix the knowledge base's kb/_meta/sources.yaml or its folder names.")
        elif _builtin.is_builtin(att.get("project_id")) and att.get("access") == "write":
            # Corvin's own knowledge base (ADR-2348): content is writable, identity/status/A3 material is kb.py's, the commands run as an
            # agent, and the kb.py path is written so the L10 path gate's pin matches (unquoted, forward slashes on Windows)
            can = _builtin.chat_guidance(str(att["add_dir"]))
        root = att["add_dir"]
        return (f"\n\n## Attached project (important)\nThe user's project \"{att.get('title', att['project_id'])}\" is the folder {root} "
                f"(data class: {att.get('classification', 'internal')}). That folder is NOT your current working directory. "
                f"Every file the user asks for \"in the project\", \"here\" or \"in the repo\" MUST be created or changed inside {root}, "
                f"with the absolute path {root}/<file name>. Never put such a file in your own working directory - the user will not find it. "
                f"One exception: a Console panel (`corvin-panel*.html`) is ALWAYS written to your own working directory, also when its source is "
                f"in the project - only there it is installed and shown in the sidebar. "
                f"{can}\n")
    except Exception:  # noqa: BLE001 - an attachment problem must never break a turn
        return ""


def _chat_of_panel_project(sess: "WebChatSession") -> bool:
    try:
        att = _project_attachment_parts(sess)
        return bool(att) and _is_panel_project(att)
    except Exception:  # noqa: BLE001 - an attachment problem must never break a turn
        return False


def _turn_facts(sess: "WebChatSession", prompt: str, *, resume: bool) -> str:
    """Console state for THIS turn, put in front of the user message.

    Not in the system prompt: `claude --continue` keeps the system prompt of the chat's first turn and ignores a new one
    (measured 2026-12-10 with CLI 2.1.318, .319 and .325), so a project attached later, or the panel the last turn built,
    never reached the model - it asked the user to check whether the panel had appeared."""
    parts: list[str] = []
    try:
        from .routes.panels import chat_panel_titles  # noqa: PLC0415 - lazy, as in _install_generated_panels
        # only where panels are the subject: told in every chat, the model brought them up after a plain "hello"
        about_panels = panel_wanted(sess, prompt)
        titles = chat_panel_titles(sess.tenant_id) if about_panels else []
        # titles of other chats reach this engine: the same data-flow check as an attached project's title
        titles = [t for t in titles if project_rules_allowed(sess.tenant_id, t)]
    except Exception:  # noqa: BLE001 - a missing list must never break a turn
        about_panels, titles = False, []
    if titles or (about_panels and resume):      # an empty list too: an earlier turn may have named one that is gone
        parts.append(
            "Panels built in chats that are installed and visible in the sidebar under 'Plugins' RIGHT NOW (titles, data "
            "only; replaces every earlier list): " + json.dumps(titles, ensure_ascii=False) + ". Rely on it: a panel in the "
            "list is there, one that is not was never installed or was deleted; never ask the user to look whether one "
            "appeared. The corvin-panel.html of an installed panel is gone from your folder because the Console took it "
            "over - that is normal.")
    if resume:
        parts.append(_attached_project_block(sess).strip())
        if _chat_of_panel_project(sess):
            parts.append(_PANEL_IN_PANEL_PROJECT.strip())
    parts = [p for p in parts if p]
    if not parts:
        return ""
    return "[Console facts for this turn - written by the Console, not by the user]\n" + "\n".join(parts) + "\n[End of facts]"


def _turn_system_prompt(sess: WebChatSession, task_text: str = "",
                        cel_brief: str = "", *, ledger_prompt: str | None = None,
                        with_ledger: bool = True) -> str:
    """Base web-chat system prompt + per-turn uploaded-file manifest, plus the
    bridge-parity context blocks (ADR-0114): the resolved persona role, the
    Layer-12 voice-profile audience shaping, the Tier-1 user profile and the
    Tier-2 memory index — and, when ``task_text`` is given, the per-task
    ACS-X ``<acs_directive>`` block (ADR-0203 bridge parity). Each added
    block is fail-safe (the helper swallows its own errors) so any failure
    degrades to the v1 minimal prompt rather than breaking the console chat.

    ADR-0649 (Infinite Sessions): Automatically resume context from prior sessions
    via SessionBridger if available."""
    return (
        _WEB_CHAT_SYSTEM_PROMPT.replace(_LANGUAGE_RULE_AUTODETECT, _language_rule())
        .replace(_PANEL_ON_REQUEST, _PANEL_IN_PANEL_PROJECT if _chat_of_panel_project(sess) else _PANEL_ON_REQUEST)
        + _status_marker_block()
        + _attachment_manifest(sess)
        + _persona_prompt_block(sess.tenant_id)
        + _user_profile_block()
        + _memory_index_block()
        + _knowledge_base_block(sess)
        + _attached_project_block(sess)
        + _voice_audience_block()
        + _acs_directive_block(task_text)
        + _cel_brief_block(cel_brief)
        + _infinite_session_context_block(sess)
        # ``ledger_prompt``: this turn's message even when ``task_text`` is
        # held out of the cached prompt (cel_cache_stable) — without it an
        # earlier unanswered message was dropped from history (review R5-6).
        + (_session_ledger_block(sess, task_text if ledger_prompt is None else ledger_prompt)
           if with_ledger else "\n\n[session ledger block: not persisted]\n")
        # LAST WORD on language. The rule near the top and the profile line in
        # the middle were both present and still lost: in a ~10 KB, overwhelmingly
        # ENGLISH system prompt a single early directive gets diluted, and an
        # English user message tipped it — reproduced end-to-end (the written
        # prompt file provably contained "ALWAYS reply in de", no competing rule,
        # yet the reply came back English; the SAME directive alone via `claude -p`
        # yields German). Restating it as the final instruction is what makes the
        # operator's Settings → Profile language actually stick.
        + _language_closing_block()
    )


_VALID_WEB_PERMISSION_MODES = {"default", "plan", "acceptEdits", "bypassPermissions"}


def _web_permission_mode(tenant_id: str) -> str | None:
    """Resolve the web-chat OS-turn permission mode.

    Deny-by-default is the *wrong* default here: the web console has no
    interactive permission-prompt UI, so a real ``--permission-mode`` (default/
    plan/acceptEdits) leaves headless ``-p`` tool-permission requests with
    nothing to answer them and they hang — even for files inside the session's
    own cwd. Mirror the rest of the system (ClaudeCodeEngine's ``None`` default
    and task_worker_pool's ``permission_mode="bypassPermissions"``): skip prompts
    unless a tenant explicitly opts into a stricter mode via
    ``spec.web_chat.permission_mode``. corvinOS's real guardrails are the L10
    path-gate, L34/L35 flow/egress guards and the L44 house-rules — not the SDK
    prompt.
    """
    wc = _tenant_spec(tenant_id).get("web_chat") or {}
    mode = wc.get("permission_mode")
    if isinstance(mode, str) and mode in _VALID_WEB_PERMISSION_MODES:
        return mode
    return None  # → --dangerously-skip-permissions


def _web_workspace_roots(tenant_id: str) -> list[str]:
    """Extra directories the web-chat agent may touch, beyond the session cwd.

    Fix direction A from the permission bug report: configure a workspace root
    (or several) ONCE per tenant via ``spec.web_chat.workspace_roots`` and every
    new session inherits it as an allowed ``--add-dir`` — so access to e.g.
    ``C:\\Users\\<user>\\projects`` works reliably in this and future sessions
    without any interactive grant.
    """
    wc = _tenant_spec(tenant_id).get("web_chat") or {}
    roots = wc.get("workspace_roots") or wc.get("additional_dirs") or []
    if isinstance(roots, str):
        roots = [roots]
    out: list[str] = []
    for r in roots:
        if isinstance(r, str) and r.strip():
            out.append(os.path.expanduser(r.strip()))
    return out


def _write_turn_system_prompt(sess: WebChatSession, task_text: str = "",
                              cel_brief: str = "", *, ledger_prompt: str | None = None) -> Path:
    """Write this turn's merged system prompt to a file in the session
    workdir and return its path.

    Windows fresh-install fix: ``--append-system-prompt <text>`` used to pass
    the FULL merged prompt (persona + attachment manifest + user profile +
    memory index + voice-audience block — routinely several KB) as one raw
    CLI argument. On Windows the ``claude`` binary resolves to a ``.cmd``
    shim, which (per the RCE-safe rewrite below) must be launched via a
    SINGLE ``cmd /c "<command line>"`` string — but cmd.exe's own internal
    command-line buffer is capped at ~8191 characters, far below the ~32767
    ``CreateProcess`` allows for a direct ``.exe`` launch. A multi-KB system
    prompt blows past that every time, and every turn failed immediately
    with cmd.exe's own "command line too long" error before ``claude`` ever
    started — reported live on a fresh Windows 11 install, first turn.
    ``--append-system-prompt-file <path>`` (an alias documented in
    ``claude --help``: "--append-system-prompt[-file]") takes a short path
    instead, keeping every platform's argv small regardless of prompt size —
    strictly safer everywhere, not just a Windows workaround. A dot-prefixed
    filename keeps it out of every artifact-scan site in this module (all of
    which already skip ``name.startswith(".")``).
    """
    path = sess.workdir / ".corvin-system-prompt.txt"
    path.write_text(_turn_system_prompt(sess, task_text, cel_brief, ledger_prompt=ledger_prompt),
                    encoding="utf-8")
    return path


def _build_args(sess: WebChatSession, *, resume: bool, model: str | None = None,
                 browser_token: str | None = None, ide_token: str | None = None, task_text: str = "",
                 purpose: str = "turn", cel_brief: str = "",
                 ledger_prompt: str | None = None) -> list[str]:
    """Build a ``claude -p`` invocation for this turn.

    Resume mode uses ``--continue`` so the per-workdir session state
    carries across turns. First turn falls back to a fresh subprocess.
    The --append-system-prompt-file ensures output files land in the session
    workdir (not the playground repo) so artifact detection works.

    Permission handling (the fresh-install hang fix): the web console has no
    interactive permission-prompt UI, so we must NOT run in the CLI's default
    (interactive) permission mode under ``-p``. We mirror the bridge/task-worker
    default — skip prompts unless the tenant opts into a stricter mode — and
    always register the session workdir (plus any configured workspace roots) as
    allowed ``--add-dir`` directories so the Bash/PowerShell working-directory
    sandbox agrees with the file-tool layer.

    ``purpose="context_sync"`` (ADR-0213) builds a minimal, TOOL-LESS
    ``claude -p [--continue] --max-turns 1 --disallowedTools "*"``
    invocation used only to hand an ACS delegation summary back into the OS
    engine's own CLI transcript. No MCP config, no persona/system-prompt
    blocks, no ``--add-dir``, no tenant allowed-tools merge — the sync call
    must never be able to execute a tool, independent of any tenant
    permission-mode configuration.
    """
    binary = _claude_binary()
    # On Windows, shutil.which() may resolve the npm-installed claude to a
    # .cmd shim (e.g. claude.cmd). asyncio.create_subprocess_exec cannot start
    # a .cmd directly, so it has to run through cmd.exe. We resolve the shim
    # path here but do NOT prepend ``cmd /c`` in the argv: untrusted argv
    # content (e.g. a memory/profile path) must never cross the cmd.exe
    # re-parse boundary as a list2cmdline-quoted argv element — cmd treats
    # the ``\"`` escape as a quote toggle, so ``" & powershell … & "`` would
    # break out and execute (BatBadBut host RCE). The spawn site instead
    # wraps a .cmd shim through _win_shim's cmd.exe-safe quoting. argv[0] stays
    # the resolved .cmd path so the spawn can detect the shim case.
    if sys.platform == "win32" and not os.path.isabs(binary):
        resolved = shutil.which(binary)
        args: list[str] = [resolved or binary]
    else:
        args = [binary]

    if purpose == "context_sync":
        sync_prompt_path = sess.workdir / ".corvin-context-sync-system-prompt.txt"
        sync_prompt_path.write_text(_CONTEXT_SYNC_SYSTEM, encoding="utf-8")
        args += ["-p",
                 "--output-format", "json",
                 "--append-system-prompt-file", str(sync_prompt_path),
                 "--disallowedTools", "*",
                 "--max-turns", "1"]
        if model:
            args += ["--model", model]
        if resume:
            args.append("--continue")
        return args

    # ADR-2220: --input-format stream-json keeps stdin open for a second
    # (and third, ...) framed user message while the turn is streaming — the
    # same transport the bridge adapter's ClaudeCodeEngine uses for live
    # `/btw` injection (`agents.claude_code._build_args`,
    # `prompt_via_stdin=True`). Without it `claude -p` reads stdin as one
    # opaque prompt and EOFs the moment the caller closes the pipe, so a
    # mid-stream write can never reach the running turn — which is exactly
    # why the web console's /btw never did anything before this ADR.
    args += ["-p",
             "--input-format", "stream-json",
             "--output-format", "stream-json",
             "--verbose",
             "--append-system-prompt-file",
             str(_write_turn_system_prompt(sess, task_text, cel_brief,
                                           ledger_prompt=ledger_prompt))]

    # MCP servers — the persona's resolver-injected servers + mcp_manager
    # catalog tools, exactly like the bridge adapter's spawn path. Without
    # this the console chat advertised capabilities (via the injected
    # capability map) that no attached server could actually serve.
    mcp_config_path = _persona_mcp_config(sess.tenant_id, sess.workdir,
                                          browser_token=browser_token, ide_token=ide_token)
    if mcp_config_path:
        args += ["--mcp-config", mcp_config_path]

    # Permission mode: None → skip prompts (default); else a real mode.
    perm_mode = _web_permission_mode(sess.tenant_id)
    if perm_mode is None or perm_mode == "bypassPermissions":
        args.append("--dangerously-skip-permissions")
    else:
        args += ["--permission-mode", perm_mode]
        # Under a prompting permission mode the persona's allowed_tools list
        # is what pre-approves the MCP tools (mirrors adapter.py/_build_args
        # in claude_code.py — space-joined single argv element).
        try:
            _merged = _cowork.resolve(_WEB_CHAT_PERSONA, overrides={}) if _cowork else None
            _allowed = (_merged or {}).get("allowed_tools") or []
            if _allowed:
                args += ["--allowedTools", " ".join(str(t) for t in _allowed)]
        except Exception:  # noqa: BLE001
            pass

    # Always allow the session's own working directory, plus any tenant-
    # configured workspace roots, for both the file-tool and Bash sandbox layers.
    args += ["--add-dir", str(sess.workdir)]
    for d in _web_workspace_roots(sess.tenant_id):
        args += ["--add-dir", d]

    # ADR-2317: an attached project is made available - never made the cwd. Rules arrive through
    # --add-dir + the CLAUDE.md-dirs env (set where the spawn env is built), the project's MCP block through
    # an extra --mcp-config, and write access is withheld by deny rules (read-only unless a grant says otherwise).
    _att = _project_attachment_parts(sess)
    if _att:
        args += ["--add-dir", _att["add_dir"]]
        if _att.get("mcp_config"):
            args += ["--mcp-config", _att["mcp_config"]]
        args += ["--disallowedTools", *_att["deny"]]

    if model:
        args.extend(["--model", model])
    if resume:
        args.append("--continue")
    return args


def project_rules_allowed(tenant_id: str, text: str) -> bool:
    """ADR-2317 D6: may the project's rules text (CLAUDE.md) go to the OS engine? Fail closed."""
    try:
        from data_classification import classify_task  # type: ignore  # noqa: PLC0415
        from spawn_gates import check_l34 as _l34, detector_on as _detector_on  # type: ignore  # noqa: PLC0415
        engine = _configured_os_engine(tenant_id) or "claude_code"
        cls = classify_task(text, detector=_detector_on(tenant_id))
        return _l34(engine, tenant_id, classification=cls, channel=CHANNEL, chat_key="") is None
    except Exception:  # noqa: BLE001
        return False


def project_class_refusal(tenant_id: str, classification: str) -> "str | None":
    """ADR-2319: the L34 gate's refusal for a project of this data class against the OS engine, or None if the
    class may go there. Fail closed: a gate that cannot be consulted refuses."""
    try:
        from spawn_gates import check_l34 as _l34  # type: ignore  # noqa: PLC0415
        engine = _configured_os_engine(tenant_id) or "claude_code"
        return _l34(engine, tenant_id, classification=str(classification), channel=CHANNEL, chat_key="")
    except Exception:  # noqa: BLE001
        return "the data-flow gate could not be consulted; the project is not attached"


def _project_attachment_parts(sess: "WebChatSession") -> "dict[str, Any] | None":
    """The attached project's spawn additions for this chat, judged by L34 against the OS engine; None if none.
    Cached for the turn (``sess.attachment_parts``, reset by ``stream_turn``)."""
    cached = getattr(sess, "attachment_parts", "unset")
    if cached != "unset":
        return cached
    parts = _project_attachment_parts_uncached(sess)
    if getattr(sess, "activity_turn", "no-turn") != "no-turn" and getattr(sess, "_in_turn", False):
        sess.attachment_parts = parts
    return parts


def _project_attachment_parts_uncached(sess: "WebChatSession") -> "dict[str, Any] | None":
    try:
        from core.projects import attachment as _pa  # noqa: PLC0415
        if _pa.attached(sess.tenant_id, sess.sid) is None:
            return None
        engine = _configured_os_engine(sess.tenant_id) or "claude_code"

        def _l34_allows(text: str) -> bool:
            return project_rules_allowed(sess.tenant_id, text)

        return _pa.spawn_parts(sess.tenant_id, sess.sid, l34_allows=_l34_allows,
                               class_allows=lambda cls: project_class_refusal(sess.tenant_id, cls) is None)
    except Exception:  # noqa: BLE001 - an attachment problem must never break a chat turn
        _log.warning("project attachment skipped", exc_info=True)
        return None


# ── ADR-0114 — Web-Chat Delegation Path ──────────────────────────────
# OS turn = management (triage, adaptive Haiku/Sonnet); substantive tasks
# are dispatched to ACS workers which inherit the user/tenant model
# (ADR-0112). Opt-in per tenant: spec.web_chat.delegation_enabled.

_DELEGATE_PREFIX = "/delegate"

_DELEGATION_BUDGET_DEFAULTS = {
    # Maintainer decision 2026-07-20 (supersedes 2026-07-16): defaults sit AT the
    # settings.py::_BUDGET_KEYS ceilings so a task never stops on an unconfigured
    # budget — a mid-task budget stop reads as a failure and kept aborting real
    # work. The ceilings themselves stay put and stay guarded: acs_validator
    # R32/R35/R36 still fail LOUDLY on anything above them (the a47c6d3 100x
    # inflation class), and the manager-LLM still cannot RAISE any per-call
    # bound (_worker_budget_for_spawn clamps). What this deliberately gives up
    # is the "one metered compute unit must not authorize the maximum fan-out"
    # guard the 2026-07-16 decision kept: a fresh free-tier install may now
    # spend its daily ACS run at full width/length. MUST stay aligned with
    # _BUDGET_KEYS (a test pins this).
    "max_loops": 100,          # planning rounds for the whole delegation loop
    "max_depth": 4,            # recursive worker-delegation depth (M4) — NOT a loop counter and NOT
                               # raised with the rest: depth is the fan-out EXPONENT (it multiplies
                               # the worker ceiling), and an exhausted depth never aborts a task —
                               # the worker just does the subtask itself instead of sub-delegating.
                               # acs_validator R32 caps this at 10; 4 matches the ACS runtime default.
    "max_total_workers": 64,   # worker subprocesses per delegated turn (= R35 ceiling)
    "max_wall_time": 86400,    # 24 h wall-clock ceiling for the whole delegation loop (= R36 ceiling)
    "timeout_seconds": 86400,  # 24 h per worker subprocess (= _WORKER_TIMEOUT_CEILING); the spawn is
                               # additionally deadlined against REMAINING wall time
    "max_worker_turns": 5000,  # per-worker turn cap (= settings ceiling); the old runtime default of 5
                               # killed workers mid-tool-use → error_max_turns → "unknown error"
}

# Plain-language names for the knobs a delegation can stop on. Keys match the
# BudgetEnvelope.check() breach strings ("max_loops=20 reached").
_BUDGET_LABELS = {
    "max_loops":         {"de": "die Anzahl der Planungsrunden",
                          "en": "the number of planning rounds"},
    "max_total_workers": {"de": "die Anzahl paralleler Worker",
                          "en": "the number of parallel workers"},
    "max_wall_time":     {"de": "die Laufzeit",
                          "en": "the wall-clock time"},
    "max_total_tokens":  {"de": "das Token-Budget",
                          "en": "the token budget"},
    "max_tool_calls":    {"de": "die Anzahl der Tool-Aufrufe",
                          "en": "the number of tool calls"},
}

# Word lists deliberately avoid every de/en-ambiguous token ("was", "in",
# "an", "die", single-letter "a") — the same trap that flipped the voice
# text-first language detection on short German answers (review 2026-07-17).
_DE_HINT_WORDS = frozenset((
    "der", "und", "nicht", "eine", "ist", "ich", "mit", "für", "auf",
    "bitte", "mach", "erstelle", "dann", "wenn", "noch", "auch", "aber",
    "kannst", "soll", "wird", "sind", "wie", "zu", "im", "den", "dem",
    "einen", "aus", "bei", "nach", "über", "alle", "diese", "dieser",
    "das", "ein", "mal", "mir", "es", "oder", "kann", "hier", "jetzt",
    "dass", "schon", "mehr", "neu", "komplett", "baue", "analysiere",
    "schreib", "zeig", "erklär",
))
_EN_HINT_WORDS = frozenset((
    # "will" (German modal verb), "file"/"files" (Denglisch tech prompts) are
    # deliberately absent — same ambiguity rule as above.
    "the", "and", "not", "is", "are", "please", "create", "then", "if",
    "also", "but", "can", "should", "how", "what", "it", "to",
    "of", "this", "that", "with", "for", "on", "you", "from", "all",
    "send", "email", "make", "give", "write", "run", "use", "add", "fix",
    "check", "show", "into", "about", "report", "new",
))


def _prompt_is_german(prompt: str) -> bool:
    """Pick the language for delegation status messages from the user's own
    prompt — the one text this user is guaranteed to read.

    Umlaut/ß presence is STRONG German evidence but CAPPED at +2 total, not
    a knockout and not per-word: "Send an email to Jürgen about the Q3
    report" is English with a German name in it, and "Can you email Jürgen
    Müller about the Zürich meeting?" must not out-vote five English
    stopwords just because it carries three umlaut proper nouns (two
    refutation rounds, 2026-07-17). Everything else is a count of
    unambiguous stopwords; German needs a strict majority, ties default to
    English (repo rule: user-facing runtime text defaults to English). A
    heuristic, not a detector — the failure cost is a status message in the
    wrong-but-readable language.
    """
    text = (prompt or "").lower()
    words = re.findall(r"[a-zäöüß]+", text)
    de = 2 if any(any(ch in w for ch in "äöüß") for w in words) else 0
    de += sum(1 for w in words if w in _DE_HINT_WORDS)
    en = sum(1 for w in words if w in _EN_HINT_WORDS)
    return de > en


def _budget_stop_message(breach: str, iterations: int | None,
                         workers: int | None, *, german: bool) -> str:
    """Explain a bounded stop instead of reporting it as a failure.

    Reaching a delegation budget is the system working as configured, but it used
    to surface as "Delegation fehlgeschlagen: ACS workflow failed with status
    'budget_exhausted' (N iteration(s))" — indistinguishable from a crash for
    anyone who has never seen these numbers, which is everyone on a fresh
    install. ACS already reports WHICH limit was met; name it, say what was done,
    and point at the one place it can be raised. Bilingual because the final
    result text is also SPOKEN by the voice pipeline — a hard-German message
    made the voice switch language mid-session for English users.
    """
    lang = "de" if german else "en"
    key = breach.split("=", 1)[0].strip() if breach else ""
    labels = _BUDGET_LABELS.get(key)
    did = []
    if german:
        what = labels["de"] if labels else "ein Budget-Limit"
        if iterations:
            did.append(f"{iterations} Runde(n)")
        if workers:
            did.append(f"{workers} Worker")
        did_str = f" Bis dahin: {', '.join(did)}." if did else ""
        return (
            f"Budget erreicht — ich habe hier gestoppt, weil {what} aufgebraucht "
            f"war.{did_str} Das ist kein Fehler: die Teilergebnisse oben bleiben "
            f"gültig. Wenn die Aufgabe mehr braucht, kannst du das Limit unter "
            f"Settings → Delegation Budget anheben ({key or 'Budget'}) und es "
            f"erneut versuchen."
        )
    what = labels["en"] if labels else "a budget limit"
    if iterations:
        did.append(f"{iterations} round(s)")
    if workers:
        did.append(f"{workers} worker(s)")
    did_str = f" Progress so far: {', '.join(did)}." if did else ""
    return (
        f"Budget reached — I stopped here because {what} was used up."
        f"{did_str} This is not an error: the partial results above remain "
        f"valid. If the task needs more, you can raise the limit under "
        f"Settings → Delegation Budget ({key or 'budget'}) and try again."
    )

# Triage heuristic vocabulary (deterministic, 0 ms, no API — same rationale
# as auto-routing's default heuristic mode).
# M3 quality pass: split into STRONG (always delegate, even short) and WEAK
# (delegate only when long or multi-step). "review", "debug", "refactor",
# "test", "fix" are strong — even a 3-word command is substantive work.
# Triage heuristics (M3): regex patterns with word-boundary anchors to avoid
# false-positives like "latest" → "test", "prefix" → "fix", "contest" → "test".
# Strong verbs always delegate regardless of prompt length.
# Weak verbs delegate only when combined with length ≥160 or a multi-step marker.
_TRIAGE_STRONG_RE = re.compile(
    r"\b("
    r"überprüfe|review|reviewe|code[\s\-]?review"
    r"|debugge|debug"
    r"|refaktoriere|refactor"
    r"|teste|testen"            # German imperative only; bare "test" is too ambiguous
    r"|behebe|behebt|beheben|fix"
    r"|migriere|migrate"
    r"|deploye|deploy"
    r")\b",
    re.IGNORECASE,
)
_TRIAGE_VERB_RE = re.compile(
    r"\b("
    r"analysiere|analyze|analyse"
    r"|erstelle?|create"
    r"|baue|build"
    r"|implementiere|implement"
    r"|generiere|generate"
    r"|entwickle|develop"
    r"|recherchiere|research"
    r"|vergleiche|compare"
    r"|schreibe|write"
    r"|entwerfe|design"
    r"|erkläre|erklaere|explain"
    r"|fasse|summarize|summarise"
    r")\b",
    re.IGNORECASE,
)
_TRIAGE_MULTI_RE = re.compile(
    r"\b("
    r"und dann|anschließend|danach|mehrere[nrm]?|parallel"
    r"|schritte|steps|multiple"
    r"| dann(?=\s|$)"
    r"|then\b"
    r")\b",
    re.IGNORECASE,
)

# ── ACS-suitability triage (2026-07-20 rework) ────────────────────────
# ACS is a manager/worker FAN-OUT: independent subtasks, each worker a fresh
# `claude -p` with only its subtask + ≤3 KB context state, spawned OUTSIDE the
# session workspace, results merged by a JSON-schema manager loop. That shape
# fits decomposable, read-mostly, parallel work — and structurally MISFITS
# coding: coding is sequential (explore → edit → test → fix), needs the shared
# session workspace + conversation context, and parallel workers editing the
# same files conflict. The direct Claude Code OS-turn does all of that natively
# (session-pinned workdir, its own Task-tool sub-delegation when parallelism
# helps) AND is un-metered — while every ACS turn burns one
# compute_units_per_day (free tier: 1/day). Routing a "fix this bug" into the
# fan-out spends the user's single daily unit on the worse tool.
#
# Coding-shaped prompts: a coding verb or code-context token routes the turn
# to the DIRECT path even when long. Word-boundary anchors as above.
_TRIAGE_CODING_RE = re.compile(
    r"\b("
    r"bug|bugs|fehler|error|exception|traceback|stack\s?trace"
    r"|debugge|debug|debugging"
    r"|refaktoriere|refactor|refactoring"
    r"|kompiliert?|compile[sd]?|build\s+(fails?|error)"
    r"|unit[\s\-]?tests?|failing\s+tests?|tests?\s+(schlagen|fails?|rot|red|grün|green)"
    r"|repo|repository|branch|commit|merge|pull[\s\-]?request|diff"
    r"|funktion|function|methode|method|klasse|class\b|modul|module"
    r"|endpoint|api|schnittstelle"
    r"|code|quellcode|source\s?file|skript|script"
    r"|implementiere|implement|programmiere"
    # Engineering work orders that are SPECIFIC enough to count alone. Measured on real prompts
    # (2026-10-21): most of the prompts that delegated were developer imperatives with none of
    # the nouns above ("setze das alles um und teste e2e", "adversarial review", "push auf
    # main"), so they reached the ACS fan-out through the generic length/strong-verb rule.
    # The ambiguous verbs (fix, behebe, umsetzen, testen) are NOT here: see
    # _TRIAGE_WORKORDER_WEAK_RE, they need a second one.
    # Only words that have no common non-software meaning. NOT here, on purpose (a review found
    # each in everyday text): bare "adversarial" (court systems), "release 2" (an album), PR (a PR
    # department, Puerto Rico), migrate (birds), deployed (troops), "implemented" (a law).
    r"|e2e|end[\s\-]to[\s\-]end|adversarial[\s\-]+(?:review|test\w*|runde|round|refutation|widerlegung)"
    r"|release\s+v?\d+\.\d+"
    r"|implementier\w*"
    r"|git\s+push|push(e|en)?\s+(\S+\s+){0,2}(auf|to|on)\s+main"
    # Crash/freeze vocabulary (review F5): a bug report rarely names a code
    # token — "die App stürzt ab", "fix the crash", "hängt sich auf" — yet is
    # squarely coding work that must stay on the sequential direct turn.
    r"|crash|absturz|abstürzt|stürzt\s+ab|abgestürzt"
    r"|hängt(\s+sich)?(\s+auf)?|hangs?|freeze[sd]?|einfriert|eingefroren"
    r"|app|anwendung|programm|deployment|deploy"
    r")\b"
    r"|\.(py|js|ts|tsx|jsx|go|rs|java|c|cpp|h|cs|rb|php|sh|ps1|yaml|yml|json|toml|sql|md)\b"
    r"|```",
    re.IGNORECASE,
)
# EXPLICIT parallelism — the user named workers / parallelism / fan-out. This
# is unambiguous intent and outranks the ACS-X blueprint gate (review F2/F3/F4):
# a product-noun collision (Apple *Watch*, 4K *Monitor*) must never hijack an explicit worker request to the direct path.
# Morphology: `parallel\w*` catches "parallele/parallelen"; `worker[ns]?`
# catches "Workern" (review F4).
_EXPLICIT_PARALLEL_RE = re.compile(
    r"\b(parallel\w*|gleichzeitig|worker[ns]?|fan[\s\-]?out)\b",
    re.IGNORECASE,
)
# An EXPLICIT worker / fan-out demand — the ONLY parallelism signal strong
# enough to override the LOOP/GOAL/COMPUTE blueprint or an incidental coding
# token at rule 1b (D6 refutation 2026-07-20). Deliberately narrower than
# _EXPLICIT_PARALLEL_RE: a bare adverb ("parallel"/"gleichzeitig") is excluded
# — "überwache die Dashboards parallel" is genuine monitoring (LOOP → DIRECT),
# not a fan-out request — and so is a bare "worker(s)" noun, which collides
# with "celery worker crashes" (a coding task). A count/quantifier or the
# "parallele Worker" / "fan-out" phrasing is required, matching every pinned
# F2/F3/F4 fan-out prompt ("mit mehreren Workern", "3 workern", "mehrere
# parallele Worker").
_EXPLICIT_WORKER_RE = re.compile(
    r"\b("
    r"fan[\s\-]?out"
    r"|parallele[nrms]?\s+worker[ns]?"
    r"|(\d+|mehrere[nrm]?|zwei|drei|vier|fünf|sechs|several|multiple)"
    r"\s+(parallele[nrms]?\s+)?worker[ns]?"
    # "parallele <plural work-noun>" — the inflected adjective + a plural
    # fan-out noun ("drei parallele Recherchen") is an explicit fan-out; the
    # bare adverb "parallel" ("… Dashboards parallel") is NOT and is excluded.
    r"|parallele[nrms]?\s+(recherchen|analysen|durchläufe|läufe|abfragen|suchen)"
    r")\b",
    re.IGNORECASE,
)
# A real worker-engine name, required before a DELEGATE-shaped prompt routes to
# the direct path (review F2): a bare "delegiere" (no engine) must not
# silently steer a task off the fan-out.
_NAMED_ENGINE_RE = re.compile(
    r"\b(copilot|codex|opencode|claude[\s\-]?code)\b",
    re.IGNORECASE,
)
# Fan-out-shaped prompts: explicit parallelism, multi-source research,
# per-item bulk work, multi-perspective review — the shapes where N
# independent workers genuinely beat one sequential turn. `parallel\w*` and
# `recherche[n]?` cover the inflected/noun German forms (review F4).
_TRIAGE_FANOUT_RE = re.compile(
    r"\b("
    r"parallel\w*|gleichzeitig|worker[ns]?|fan[\s\-]?out"
    r"|unabhängig\s+voneinander|independently"
    # `mehrere[nrm]?` covers the German flexion forms — the dative "aus
    # mehreren Quellen" matched neither bare `mehrere` nor `mehrere\s+quellen`
    # (adversarial review D7).
    r"|mehrere[nrm]?\s+(quellen|perspektiven|varianten|ansätze|kandidaten|recherchen)"
    r"|multiple\s+(sources|perspectives|variants|approaches|candidates)"
    r"|aus\s+\w+\s+perspektiven|from\s+\w+\s+perspectives"
    r"|für\s+jede[ns]?\b|for\s+each\b|je\s+eine?n?\b"
    r"|recherchiere|recherchen|research"
    r"|vergleiche|compare"
    r"|sammle|collect|crawle"
    r")\b",
    re.IGNORECASE,
)
# One unbroken run of 60+ token characters: a pasted key, token, URL or long hash (a SHA-1 is 40
# and a UUID 36 characters, so a list of those still counts as prose). The class is
# deliberately NOT \S: text written without spaces (Japanese, Chinese) or with accented letters
# must keep counting as text, and so must a CSV paste (its commas break the run).
_UNBROKEN_BLOB_RE = re.compile(r"[A-Za-z0-9+/=_\-.:%?&#~@]{60,}")
# Ambiguous engineering verbs. Each also has an everyday meaning ("setze den Wecker um 6",
# "Diät umsetzen", "Wasserschaden beheben", "Medikament testen"), so ONE of them is not coding;
# two different ones are a work order ("setze das alles um und teste ...").
_TRIAGE_WORKORDER_WEAK_RE = re.compile(
    r"\b(?:(?P<fix>fix(?:e|en|t)?)|(?P<behebe>behebe\w*)"
    r"|(?P<umsetz>umsetz\w*|umgesetzt|setz\w*\s+(?:\S+\s+){0,3}um(?!\s*\d))"
    r"|(?P<test>test(?:e|en|et|ing)|test\s+(?:it|this|that|them)))\b",
    re.IGNORECASE,
)
def _is_coding_shaped(p: str) -> bool:
    """Coding vocabulary, or an engineering work order (two DIFFERENT ambiguous verbs)."""
    return bool(_TRIAGE_CODING_RE.search(p)) or (
        len({m.lastgroup for m in _TRIAGE_WORKORDER_WEAK_RE.finditer(p)}) >= 2)


# Fan-out markers that are ambiguous on their own: "a race bug where two threads run parallel",
# "flaky tests that pass independently", "implement mehrere Varianten". In a coding prompt they
# outrank the coding shape only together with a perspective or source noun ("... aus drei
# Perspektiven parallel"); _EXPLICIT_WORKER_RE's own comment already says a bare "parallel" is not
# a fan-out request.
_TRIAGE_AMBIGUOUS_FANOUT_RE = re.compile(
    r"parallel\w*|gleichzeitig|unabhängig\s+voneinander|independently"
    r"|mehrere[nrm]?\s+(?:varianten|ansätze|kandidaten)|multiple\s+(?:variants|approaches|candidates)",
    re.IGNORECASE,
)
_TRIAGE_PERSPECTIVE_RE = re.compile(r"perspektiv|perspective|quellen|sources|blickwinkel|angles", re.IGNORECASE)

# Fan-out markers that do NOT outrank a coding prompt: per-item quantifiers and the generic
# research/compare/collect verbs. "Fix the login bug and compare the two fixes" is coding. Explicit
# parallelism ("parallel", "Worker", "Perspektiven", "mehrere Quellen") still wins (ADR-0202).
_TRIAGE_WEAK_FANOUT_RE = re.compile(
    r"für\s+jede[ns]?|for\s+each|je\s+eine?n?"
    r"|recherchiere|recherchen|research|vergleiche|compare|sammle|collect|crawle",
    re.IGNORECASE,
)

# German recurrence "alle N Minuten/Stunden/Tage" (adversarial review D6): the
# shared acs_classify heuristic only knows "jede[rn] …" and English
# "every N …", so this equally common form classified as DIRECT — and its
# frequent companion word "parallel" ("prüfe alle 10 Minuten parallel …") then
# hijacked the scheduler task into the quota-burning ACS fan-out via rule 1b.
# Console-side supplement (acs_classify is a shared bridge module; the fix
# lives in the routing layer that needs it — known-gap §7 of
# delegation-routing.md tracks folding the tables together).
_RECURRENCE_DE_RE = re.compile(
    r"\balle\s+(\d+|zwei|drei|vier|fünf|zehn|paar)\s*"
    r"(minuten?|stunden?|sekunden?|tage[n]?)\b",
    re.IGNORECASE,
)


def _recurrence_supplement(bp, task_text: str):
    """Upgrade a weak/DIRECT blueprint to LOOP on a German 'alle N <unit>'
    recurrence. Mirrors the 0.90 weight of the shared `jede[rn]…` signal.
    Never downgrades a strong (>=0.90) non-DIRECT classification; fail-open."""
    try:
        if (bp is not None
                and bp.primitive != "LOOP"
                and (bp.primitive == "DIRECT" or bp.confidence < 0.90)
                and _RECURRENCE_DE_RE.search(task_text)):
            from acs_classify import ACSBlueprint  # type: ignore  # noqa: PLC0415
            return ACSBlueprint(
                primitive="LOOP", confidence=0.90, path="heuristic",
                reason="console supplement: German recurrence 'alle N <unit>'")
    except Exception:  # noqa: BLE001 — advisory layer, never break the turn
        pass
    return bp

# --- Console chat inline-artifact gate -------------------------------------
# A file Claude (or a delegated ACS run) writes is surfaced into the chat as an
# inline artifact iff the console frontend can render it. This MUST stay in sync
# with the render branches of `ArtifactCard` in
# `web-next/src/pages/chat.tsx` — anything renderable there must pass here, or
# the file is silently dropped before it ever reaches the browser. (Conversely,
# the gate is deliberately narrower than "every text/* file" so incidental
# source files Claude writes — .py/.js/.ts → text/x-* — do not spam the chat.)
_ARTIFACT_MIME_PREFIXES = ("image/", "audio/", "video/")
_ARTIFACT_MIME_EXACT = frozenset({
    "application/pdf", "application/json",
    "text/html", "text/csv", "text/plain", "text/markdown",
})
# Extension fallback for media/data types that mimetypes.guess_type() may not
# resolve on a given platform (e.g. .opus/.flac/.mkv/.md), mapped to the mime
# the frontend expects. Mirrors the ext lists in ArtifactCard.
_ARTIFACT_EXT_FALLBACK = {
    # images
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    # audio
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".m4a": "audio/mp4", ".flac": "audio/flac",
    ".aac": "audio/aac", ".opus": "audio/opus", ".weba": "audio/webm",
    # video
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".m4v": "video/mp4", ".ogv": "video/ogg",
    # documents / data
    ".pdf": "application/pdf", ".html": "text/html", ".htm": "text/html",
    ".csv": "text/csv", ".json": "application/json",
    ".txt": "text/plain", ".md": "text/markdown", ".sql": "text/plain",
    # office deliverables: shown as a download card (no inline preview) — a
    # generated .docx/.pptx/.xlsx is an output the operator asked for, and was
    # silently dropped from the chat before. Source files / archives stay out.
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".epub": "application/epub+zip", ".rtf": "application/rtf",
}


def _artifact_mime(fpath: Path) -> str | None:
    """Return the mime to surface ``fpath`` as an inline chat artifact, else None.

    Single source of truth for the artifact gate, shared by the direct
    subprocess path and the ACS-delegation path. Resolves the mime via
    ``mimetypes`` first; if that misses (or returns a non-renderable ``text/x-*``
    type), falls back to a known media/data extension so platform gaps in the
    mimetypes DB never drop a file the console can render.
    """
    mime, _ = mimetypes.guess_type(str(fpath))
    if mime and (mime.startswith(_ARTIFACT_MIME_PREFIXES) or mime in _ARTIFACT_MIME_EXACT):
        return mime
    return _ARTIFACT_EXT_FALLBACK.get(fpath.suffix.lower())


# ACS internal directories / root files that are never user artifacts.
# Used by both the M1 post-run scan and the M2 live-streaming poll.
_ACS_SKIP_DIRS = frozenset({
    "traces", "iterations", "workers", "gate_results", "subtasks",
})
_ACS_SKIP_ROOT_FILES = frozenset({"manifest.json", "result.json"})
# ACS's own acceptance index (written under output/FINAL on every accepted run,
# corvin_operator acs_runtime). Bookkeeping, not a deliverable: surfacing it made
# every delegated turn show a "manifest.json" chip next to the real report.
_ACS_SKIP_RUN_FILES = frozenset({("output", "FINAL", "manifest.json")})

# ── Internal session bookkeeping — never a user-facing chat artifact ──────────
# Session-workdir top-level trees the runtime writes for ITSELF. The direct
# OS-turn's artifact scan diffs the whole workdir (`after_files - _before_files`)
# and used to surface every one of these as an artifact chip.
#
# Reproduced from a real console chat (web:ISGd-xIvqn, 2026-07-27): each
# model-chosen `delegate_*` MCP call writes a WDAT bookkeeping run under
# `acs/runs/<run_id>/{manifest,result}.json` (`corvin_delegate.delegation.
# _write_wdat_run`). That turn made 72 of them, so the scan emitted 144 artifact
# chips named `manifest.json` / `result.json` over and over — the "hundertmal
# dasselbe" the operator reported. The ACS delegation branch already filtered
# these via _ACS_SKIP_DIRS/_ACS_SKIP_ROOT_FILES, but only relative to its OWN
# run_dir, so the direct turn had no filter at all.
_SESSION_INTERNAL_DIRS = frozenset({
    "acs",      # ACS + delegate_* run records (manifest/result/traces/workers)
    "tasks",    # TaskManager job state
    "tde",      # TDE run records
    "voice",    # STT/TTS scratch
    ".corvin",  # nested runtime state
    # the session voice summary (session-summary.meta.json + history audio): written by a detached job that
    # runs DURING the next turn, so its files were attached to that turn as if the turn had made them
    # (review C8: "session-summary.meta.json" as a chat attachment). The Voice summary panel owns them.
    _VOICE_SUMMARY_SUBDIR,
})
# How many artifact chips one turn may emit. A backstop independent of the
# skip-list above: a future subsystem that writes hundreds of renderable files
# into the workdir must not be able to flood the chat again. Truncation is
# ANNOUNCED (a notice event), never silent — a silently dropped artifact reads
# as "the turn produced nothing".
_MAX_TURN_ARTIFACTS = 50

# Seconds the post-run ACS scan waits before it re-reads each candidate's size.
# The live poll needs two equal sightings; the post-run scan had none, so a worker
# killed mid-write left a truncated deliverable in the turn history (RT-02).
_POST_RUN_STABLE_WINDOW_S = 0.5


def _artifacts_truncated_notice(*, emitted: int, suppressed: int) -> dict[str, Any]:
    """The one `artifacts_truncated` event, shared by both artifact branches.

    English: repository rule — user-facing runtime text defaults to English and
    the model answers in the user's language at runtime. This string is emitted
    by the runtime itself, not by a model, so it has no language to follow; it
    shipped as a German literal in the first draft of the cap.
    """
    return {
        "type": "notice",
        "subtype": "artifacts_truncated",
        "emitted": emitted,
        "suppressed": suppressed,
        "message": (
            f"… and {suppressed} more file(s) — only the first "
            f"{_MAX_TURN_ARTIFACTS} are shown here."
        ),
    }


def _is_session_internal(rel: Path) -> bool:
    """True when ``rel`` (relative to the session workdir) is runtime bookkeeping.

    Kept deliberately coarse — a whole-tree exclusion by top-level directory —
    because the failure mode is asymmetric: a missed exclusion floods the chat
    with meaningless chips, while an over-broad one only hides a file the user
    can still reach through the Agentic-Compute / Tasks panels that own it.
    """
    parts = rel.parts
    return bool(parts) and parts[0] in _SESSION_INTERNAL_DIRS


def _scan_turn_artifacts(
    workdir: Path, before_files: set[Path],
) -> tuple[list[dict[str, Any]], int]:
    """Files this turn created that belong in the chat, plus a suppressed count.

    The direct OS-turn's artifact scan, extracted so it is testable without a
    subprocess — the flood it guards against (see _SESSION_INTERNAL_DIRS) was
    only observable end-to-end before.

    Returns ``(parts, suppressed)`` where ``parts`` are ``kind="artifact"``
    dicts capped at :data:`_MAX_TURN_ARTIFACTS` and ``suppressed`` is how many
    qualifying files the cap dropped (0 when nothing was truncated). Internal
    bookkeeping is filtered BEFORE the cap, so runtime state can never consume
    the budget a real output file needs.
    """
    after_files = set(workdir.rglob("*"))
    new_files = sorted(
        f for f in (after_files - before_files)
        if f.is_file() and not f.name.startswith(".")
    )
    parts: list[dict[str, Any]] = []
    suppressed = 0
    for fpath in new_files:
        mime = _artifact_mime(fpath)
        if mime is None:
            continue
        rel = fpath.relative_to(workdir)
        if _is_session_internal(rel):
            continue
        if len(parts) >= _MAX_TURN_ARTIFACTS:
            suppressed += 1
            continue
        try:
            size = fpath.stat().st_size
        except OSError:
            continue
        # .as_posix(), not str() — the artifact-generating tool most commonly
        # nests one level deep (e.g. imagegen's outputs/), and str(Path) renders
        # with the OS-NATIVE separator. On a Windows-hosted console that embeds
        # a literal backslash in this JSON "path", which the frontend (chat.tsx
        # splits on "/") and the serving route's _SAFE_SUBPATH regex
        # (forward-slash only) both then reject — the artifact card renders but
        # its <img>/download URL 404s, with no user-visible error beyond a
        # broken-image icon.
        parts.append({
            "kind": "artifact", "name": fpath.name,
            "path": rel.as_posix(), "mime": mime, "size": size,
        })
    return parts, suppressed


def _acs_artifact_label(fpath: Path, scan_root: Path) -> str | None:
    """Return a short M5 provenance label for an ACS artifact, or None.

    The label is attached to the WebSocket artifact event so the frontend
    can display a small badge (e.g. "Graph", "live").
    """
    if fpath.name == "acs_delegation_graph.png":
        return "Graph"
    return None


def _render_acs_graph(scan_root: Path) -> Path | None:
    """Render the ACS delegation topology as a PNG (M3 — ADR-0170).

    Reads workers/, iterations/, and subtasks/ from ``scan_root``, draws a
    hierarchical tree with matplotlib (optional dependency), and saves the
    result to ``scan_root/output/acs_delegation_graph.png``.

    Returns the output path on success, None when matplotlib is unavailable
    or there is no worker data to visualise.
    """
    try:
        import matplotlib  # type: ignore[import]
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # type: ignore[import]
        import matplotlib.patches as mpatches  # type: ignore[import]
    except ImportError:
        return None

    workers_dir = scan_root / "workers"
    iterations_dir = scan_root / "iterations"
    subtasks_dir = scan_root / "subtasks"

    if not workers_dir.is_dir():
        return None

    # ── Iteration metadata ───────────────────────────────────────────────────
    iteration_data: dict[int, dict] = {}
    if iterations_dir.is_dir():
        for iter_file in sorted(iterations_dir.glob("iter_*.json")):
            try:
                data = json.loads(iter_file.read_text(encoding="utf-8"))
                n = int(iter_file.stem.split("_")[-1])
                iteration_data[n] = data
            except Exception:
                pass

    # ── Workers per iteration ────────────────────────────────────────────────
    workers_by_iter: dict[int, list[dict]] = {}

    def _iter_num_from_name(name: str) -> int:
        for part in name.split("_"):
            if part.startswith("it") and part[2:].isdigit():
                return int(part[2:])
            if part.startswith("iter") and part[4:].isdigit():
                return int(part[4:])
        return 0

    for entry in sorted(workers_dir.iterdir()):
        n = _iter_num_from_name(entry.name)
        if entry.is_file() and entry.suffix == ".json":
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            data.setdefault("worker_id", entry.stem)
            data.setdefault("type", "worker")
            workers_by_iter.setdefault(n, []).append(data)
        elif entry.is_dir():
            manifest_f = entry / "manifest.json"
            try:
                data = json.loads(manifest_f.read_text(encoding="utf-8")) if manifest_f.exists() else {}
            except Exception:
                data = {}
            data.setdefault("worker_id", entry.name)
            data.setdefault("type", "sub_manager")
            workers_by_iter.setdefault(n, []).append(data)

    if not workers_by_iter:
        return None

    # ── Figure layout ────────────────────────────────────────────────────────
    num_iters = len(workers_by_iter)
    max_workers = max(len(ws) for ws in workers_by_iter.values())
    fig_w = max(10.0, max_workers * 2.5 + 2.0)
    fig_h = max(5.0, num_iters * 3.2 + 2.5)

    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    ax.set_xlim(0, fig_w)
    ax.set_ylim(0, fig_h)
    ax.axis("off")

    STATUS_COLOR = {"success": "#16a34a", "failed": "#dc2626", "error": "#ea580c"}
    GRAY = "#6b7280"

    def _box(x: float, y: float, w: float, h: float,
              label: str, sub: str = "", color: str = "#3b82f6") -> None:
        rect = mpatches.FancyBboxPatch(
            (x - w / 2, y - h / 2), w, h,
            boxstyle="round,pad=0.08", linewidth=1.2,
            edgecolor=color, facecolor=color + "28",
        )
        ax.add_patch(rect)
        ax.text(x, y + (0.12 if sub else 0.0), label,
                ha="center", va="center", fontsize=7.5, fontweight="bold", color=color)
        if sub:
            ax.text(x, y - 0.22, sub,
                    ha="center", va="center", fontsize=6.0, color=GRAY)

    cx = fig_w / 2
    mgr_y = fig_h - 0.9
    _box(cx, mgr_y, 3.0, 0.65, "ACS Manager", color="#7c3aed")

    for idx, (iter_n, workers) in enumerate(sorted(workers_by_iter.items())):
        iter_y = mgr_y - 1.4 - idx * 3.0
        idata = iteration_data.get(iter_n, {})
        decision = idata.get("decision", "DELEGATE")
        conf = idata.get("confidence", 0.0)
        iter_label = f"Iter {iter_n + 1}  [{decision} {int(conf * 100)}%]"
        _box(cx, iter_y, 3.6, 0.58, iter_label, color="#d97706")
        ax.plot([cx, cx], [mgr_y - 0.33, iter_y + 0.29],
                color=GRAY, lw=0.8, ls="--")

        n_w = len(workers)
        spacing = fig_w / (n_w + 1)
        worker_y = iter_y - 1.45
        for w_i, wdata in enumerate(workers):
            wx = spacing * (w_i + 1)
            wid = wdata.get("worker_id", f"w{w_i}")
            wstatus = wdata.get("status", "")
            wconf = wdata.get("confidence", 0.0)
            wtype = wdata.get("type", "worker")
            wlabel = (wid[:18] + "…") if len(wid) > 18 else wid
            wsub = f"{int(wconf * 100)}%" if wconf else ""
            if wstatus in STATUS_COLOR:
                wcolor = STATUS_COLOR[wstatus]
            elif wtype == "sub_manager":
                wcolor = "#7c3aed"
            else:
                wcolor = "#3b82f6"
            box_w = min(2.0, spacing - 0.3)
            _box(wx, worker_y, box_w, 0.60, wlabel, wsub, color=wcolor)
            ax.plot([cx, wx], [iter_y - 0.29, worker_y + 0.30],
                    color=GRAY, lw=0.7, ls=":")

    fig.suptitle("ACS Delegation Graph", fontsize=10, fontweight="bold", y=0.99)
    plt.tight_layout(rect=[0, 0, 1, 0.97])

    out_dir = scan_root / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "acs_delegation_graph.png"
    try:
        plt.savefig(out_path, dpi=120, bbox_inches="tight")
    finally:
        plt.close(fig)

    return out_path


def compute_inbox_notify(
    workdir: Path,
    task_id: str,
    description: str,
    status: str,
    artifact_paths: list[str],
) -> None:
    """Write a compute-task completion notification to a session's inbox (M4).

    L24 / L25 compute layers call this on task completion.
    ``artifact_paths`` must be relative to ``workdir``.
    The notification is drained and surfaced in chat at the user's next turn.
    """
    inbox = workdir / "compute_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    payload = {
        "task_id": task_id,
        "description": description,
        "status": status,
        "artifact_paths": artifact_paths,
        "completed_at": int(time.time()),
    }
    # Use atomic fsync+rename so _drain_compute_inbox never sees a partial
    # JSON from a process kill mid-write (partial files get stuck in inbox/).
    _write_meta(inbox / f"{task_id}_result.json", payload)


def _drain_compute_inbox(sess: "WebChatSession") -> list[dict[str, Any]]:
    """Return stream events for pending compute-task notifications (M4).

    Moves processed notification files to compute_inbox/processed/ so they
    are not re-delivered on subsequent turns.
    """
    inbox = sess.workdir / "compute_inbox"
    if not inbox.is_dir():
        return []
    processed = inbox / "processed"
    try:
        processed.mkdir(exist_ok=True)
    except OSError:
        # Cannot create processed/ (disk full, bad permissions, etc.).
        # Skip the drain rather than propagating an OSError before task_id
        # is bound, which would abort the entire turn.
        return []
    events: list[dict[str, Any]] = []
    for nf in sorted(inbox.glob("*_result.json")):
        try:
            data = json.loads(nf.read_text(encoding="utf-8"))
        except Exception:
            continue
        task_id = data.get("task_id", nf.stem)
        description = data.get("description", "compute task")
        status = data.get("status", "completed")
        artifact_paths: list[str] = data.get("artifact_paths", [])
        icon = _status_icon("done" if status == "completed" else "failed")
        events.append({
            "type": "delta",
            "text": f"{icon} Compute-Task `{task_id}` fertig: {description}\n",
        })
        for ap in artifact_paths:
            fpath = sess.workdir / ap
            if not fpath.is_file():
                continue
            mime = _artifact_mime(fpath)
            if mime is None:
                continue
            try:
                sz = fpath.stat().st_size
            except OSError:
                continue
            events.append({
                "type": "artifact",
                "name": fpath.name,
                "path": ap,
                "mime": mime,
                "size": sz,
                "label": "compute",
            })
        try:
            nf.rename(processed / nf.name)
        except OSError:
            pass
    return events


# mtime-keyed cache: the spec is read on EVERY turn (delegation flag) —
# re-parse only when the file actually changed, keep hot-reload semantics.
_tenant_spec_cache: dict[str, tuple[float, dict]] = {}
_TENANT_SPEC_LOCK = threading.Lock()


def _tenant_spec(tenant_id: str) -> dict:
    """Best-effort read of tenant.corvin.yaml::spec (mtime-cached)."""
    try:
        p = (_forge_paths.corvin_home() / "tenants" / tenant_id
             / "global" / "tenant.corvin.yaml")
        if not p.is_file():
            return {}
        mtime = p.stat().st_mtime
        with _TENANT_SPEC_LOCK:
            cached = _tenant_spec_cache.get(str(p))
            if cached and cached[0] == mtime:
                return cached[1]
        import yaml  # type: ignore[import-untyped]  # noqa: PLC0415
        raw = yaml.safe_load(p.read_text("utf-8")) or {}
        spec = raw.get("spec")
        spec = spec if isinstance(spec, dict) else {}
        with _TENANT_SPEC_LOCK:
            _tenant_spec_cache[str(p)] = (mtime, spec)
        return spec
    except Exception:  # noqa: BLE001
        return {}


def _delegation_enabled(tenant_id: str) -> bool:
    """ADR-0114: deny-by-default — delegation is an explicit tenant opt-in."""
    wc = _tenant_spec(tenant_id).get("web_chat") or {}
    return bool(wc.get("delegation_enabled", False))


def _delegation_budget(tenant_id: str) -> dict:
    """Budget envelope for delegated runs.

    Priority order (highest first):
      1. delegation_budget.json  — written by the console Settings UI
      2. spec.web_chat.budget    — tenant.corvin.yaml overrides
      3. _DELEGATION_BUDGET_DEFAULTS — module-level defaults
    """
    import json as _djson  # noqa: PLC0415
    out = dict(_DELEGATION_BUDGET_DEFAULTS)
    # Layer 2: tenant.corvin.yaml overrides
    wc = _tenant_spec(tenant_id).get("web_chat") or {}
    for key, val in (wc.get("budget") or {}).items():
        if key in out and isinstance(val, int) and val > 0:
            out[key] = val
    # Layer 1: delegation_budget.json (console Settings UI) overrides everything
    budget_path = _forge_paths.tenant_global_dir(tenant_id) / "delegation_budget.json"
    try:
        stored = _djson.loads(budget_path.read_text(encoding="utf-8"))
        for key, val in stored.items():
            if key in out and isinstance(val, int) and val > 0:
                out[key] = val
    except Exception:  # noqa: BLE001 — file absent, parse error, etc.
        pass
    return out


def _acs_x_blueprint(prompt: str):
    """Classify the task with the shared ACS-X heuristic (bridge parity).

    Returns an ``acs_classify.ACSBlueprint`` or ``None`` when the shared
    module is unavailable (fail-open — the console triage then falls back to
    its own regex rules alone). Heuristic stage ONLY: the triage path must
    stay 0 ms / no-subprocess, so the Haiku fallback stage is never invoked
    here. Import is lazy + path-inserted because chat_runtime lives in
    core/console while acs_classify lives in corvin_operator/bridges/shared.
    """
    try:
        _shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        from acs_classify import heuristic_classify  # type: ignore  # noqa: PLC0415
        return _recurrence_supplement(heuristic_classify(prompt), prompt)
    except Exception as _exc:  # noqa: BLE001 — advisory layer, never break the turn
        # Log ONCE per process (review observation): if acs_classify ever fails
        # to import in a deployment, rule 2 silently vanishes and every
        # LOOP/GOAL/COMPUTE/DELEGATE task reverts to quota-burning ACS with zero
        # signal. A single warning turns that from invisible into diagnosable.
        global _ACS_X_IMPORT_WARNED
        if not _ACS_X_IMPORT_WARNED:
            _ACS_X_IMPORT_WARNED = True
            _log.warning("[delegation] acs_classify unavailable (%s) — routing "
                         "rule 2 (LOOP/GOAL/COMPUTE/DELEGATE→direct) disabled; "
                         "tasks may over-route to the ACS fan-out", _exc)
        return None


_ACS_X_IMPORT_WARNED = False


# ACS-X primitives that must NEVER route into the ACS fan-out: their correct
# execution mechanism is something else entirely (scheduler//loop iteration,
# session goal, L25 compute, a single engine delegation) and every ACS turn
# burns one compute_units_per_day. Part of the ADR-0203 priority ladder.
_NON_FANOUT_PRIMITIVES = frozenset({"LOOP", "GOAL", "COMPUTE", "DELEGATE"})


def _should_delegate(prompt: str, *, tenant_id: str, sink: dict | None = None,
                     phase_decision: object | None = None) -> bool:
    """The triage heuristic, then the ADR-0251 route-selection hook.

    ``tenant_id`` is keyword-REQUIRED rather than defaulted. The hook bus is
    per-tenant, and a ``"_default"`` fallback here would send every tenant's
    lookup to one bucket — silently, and only on installs that have more than
    one tenant, which is the worst possible place for a quiet default.

    The heuristic itself stays whole in ``_should_delegate_bundled``: it is a
    deterministic 0 ms ladder with its own extensive test suite, and threading a
    plugin call through it would make those tests depend on process-wide bus
    state. A hook may only ever SUPPRESS delegation here — see
    ``delegation_policy.resolve_delegation_route`` for why that is
    one-directional.
    """
    bundled = _should_delegate_bundled(prompt)
    try:
        if str(_BRIDGES_SHARED) not in sys.path:
            sys.path.insert(0, str(_BRIDGES_SHARED))
        from delegation_policy import resolve_delegation_route, routing_features  # noqa: PLC0415

        # ``sink`` marks the ONE call per turn that is the routing decision
        # (ADR-2092 G0); the other triage reads of the same turn pass none.
        return resolve_delegation_route(
            bundled, tenant_id=tenant_id, request={"surface": "console"},
            surface="console", sink=sink,
            turn_id=(sink or {}).get("turn_id"),
            features=routing_features(prompt, tenant_id=tenant_id) if sink is not None else None,
            # The guard's phase decision, also for a turn that stays native
            # (review DLG-15): one decision per turn on every branch.
            phase_decision=phase_decision,
        )
    except Exception:  # noqa: BLE001
        # Triage must never cost the turn; the bundled verdict is the
        # pre-feature behaviour.
        return bundled


def should_delegate_bundled(prompt: str) -> bool:
    """Public re-export of the ADR-0202/0203 triage heuristic (ADR-0255).

    The bridge adapter (``corvin_operator/bridges/shared/adapter.py``) imports this
    directly — precedent for a cross-package `corvin_console` import already
    exists there (``feature_flags``, ``task_manager``, ``aco.htrace_uploader``)
    — so a bridge turn and a console turn classify with the SAME function
    instead of a second, divergence-prone copy of a ~140-line heuristic.
    """
    return _should_delegate_bundled(prompt)


def _should_delegate_bundled(prompt: str) -> bool:
    """Heuristic triage: does THIS task fit the ACS fan-out? (ADR-0202/0203)

    True → ACS manager/worker fan-out. False → the normal direct Claude Code
    OS-turn, which is NOT "no delegation": Claude Code does its own built-in
    Task-tool sub-delegation there, in the shared session workspace, un-metered
    — and the OS-turn system prompt carries the ACS-X ``<acs_directive>``
    (bridge parity, ADR-0203) steering LOOP/GOAL/COMPUTE/DELEGATE-shaped tasks
    to their correct mechanism.

    Priority ladder (deterministic, 0 ms, no API):
      1. ``/delegate`` prefix → ACS (explicit user override, unchanged).
      1b. An EXPLICIT worker/fan-out demand ("mehreren Workern", "3 workers",
         "fan-out", "parallele Recherchen") → ACS, checked BEFORE the blueprint
         and coding gates: the user literally named workers, and a product-noun
         collision (Apple *Watch*, 4K *Monitor*) or an incidental
         coding token ("API") must not hijack that to DIRECT (F2/F3/F4 + D6(a)).
         A BARE parallel adverb ("parallel"/"gleichzeitig") is deliberately NOT
         enough here (D6 refutation): it is too weak to force the quota-burning
         fan-out — "überwache die Dashboards parallel" is monitoring (LOOP),
         "prüfe alle 10 Minuten parallel" is a scheduler task — so a bare adverb
         falls through to rule 2 (blueprint → DIRECT) and rule 3 (fan-out shape),
         which already require a substantive multi-source shape.
      2. ACS-X shape LOOP/GOAL/COMPUTE at ANY confidence → DIRECT: a
         recurring/monitoring task belongs to the scheduler or a /loop
         iteration, a persistent objective to the goal system, data
         processing to L25 compute — never a quota-burning one-shot fan-out.
         "Any confidence" is the F1 fix: "stündlich"/"täglich" weigh 0.60-
         0.65, below the old 0.70 gate, yet must still not burn quota. The
         DELEGATE primitive routes DIRECT only when a real engine is NAMED
         (F2: a bare "delegiere" must not steer off the fan-out).
         Checked BEFORE the fan-out shape so "recherchiere jede Stunde ..."
         does not mis-route into ACS on its research wording.
      3. Fan-out-shaped (multi-source research, per-item bulk work,
         multi-perspective) → ACS — N independent workers beat one turn.
      4. Coding-shaped (bug/fix/refactor/implement/test/crash with code
         context) → DIRECT, even when long: coding is sequential, needs the
         shared workspace + conversation context, and each ACS turn burns one
         compute_units_per_day. Pre-2026-07-20 the strong-verb list sent
         every coding task into the fan-out — the historical error classes
         (error_max_turns, worker parse failures, "Delegation
         fehlgeschlagen: unknown error") almost all came from that mismatch.
      5. Remaining substantive work (strong verbs, long or multi-step weak
         verbs, ≥400 chars) → ACS, as before.
    Regex anchors prevent false-positives: "latest" ≁ test, "prefix" ≁ fix.
    """
    p = prompt.strip()
    # Length counts prose only. A pasted licence key, JWT or URL is one unbroken run of
    # 60+ characters and says nothing about the task's size: 5 of 62 real delegations
    # (2026-10-21) were a pasted key that crossed the 400-character threshold on its own.
    _plen = len(_UNBROKEN_BLOB_RE.sub(" ", p))
    # Word-boundary match, in lockstep with stream_turn's `_force_delegate`
    # (2026-07-24 refutation: a bare `startswith` here made "/delegatex …"
    # delegate while stream_turn treated it as a plain prompt — two parsers
    # for one grammar, the exact divergence ADR-0215 F3 removed).
    _pl = p.lower()
    if _pl == _DELEGATE_PREFIX or _pl.startswith(_DELEGATE_PREFIX + " "):
        return True
    # D6 (adversarial review 2026-07-20): the coding triage and the
    # LOOP/GOAL/COMPUTE blueprint are evaluated BEFORE rule 1b fires. Rule 1b
    # used to sit unconditionally above both, so incidental parallel
    # vocabulary ("celery worker crashes", "zwei Nutzer gleichzeitig",
    # "alle 10 Minuten parallel") hijacked coding and scheduler tasks into
    # the quota-burning fan-out — violating the §6 invariants of
    # delegation-routing.md ("Coding never routes into the ACS fan-out",
    # "LOOP … never route into the ACS fan-out"). DELEGATE deliberately stays
    # BELOW rule 1b: a named engine + explicit workers must keep fanning
    # out (F2/F3/F4).
    _coding = _is_coding_shaped(p)
    _bp = _acs_x_blueprint(p)
    # Rule 1b — an EXPLICIT worker/fan-out demand wins over the classifier's
    # product-noun collisions (Apple *Watch* → LOOP 0.85, 4K *Monitor*) AND
    # over an incidental coding token: the user literally named
    # workers, so honour it (F2/F3/F4, + D6(a) refutation — an "API" token must
    # not cancel "mit mehreren Workern"). The earlier fix suppressed this on a
    # 0.90 confidence threshold, which let the whole 0.60–0.85 LOOP band
    # ("überwache … parallel") slip through on a bare adverb. The real
    # discriminator is signal STRENGTH, not confidence: only an explicit
    # worker/fan-out phrase reaches here. A bare "parallel"/"gleichzeitig"
    # adverb falls through to rule 2 (the LOOP/GOAL/COMPUTE blueprint routes it
    # DIRECT) and rule 3 (which demands a substantive multi-source shape).
    if _EXPLICIT_WORKER_RE.search(p):
        return True
    # Rule 1c (ADR-0217) — big-data shapes are delegation-AFFIRMATIVE: they
    # route into the delegated branch, where _worker_engine_target sends
    # them to the ACS manager/worker fan-out in EVERY worker-engine mode —
    # it is the one auto-delegation a `native` install still performs
    # ("ACS only for big data"). Without this, the COMPUTE blueprint at
    # rule 2 swallowed e.g. "Analysiere 500 GB Serverlogs … vergleiche die
    # Regionen" into a DIRECT turn and the big-data→ACS mapping never fired
    # (found by the ADR-0217 real-E2E run). Two carve-outs keep their
    # structurally cheaper mechanism: recurrence/goal shapes (scheduler /
    # goal system — a DAILY big-data scan is still a scheduler task) and a
    # NAMED worker engine (the direct delegate_* path).
    if _is_big_data_task(p):
        _named_delegate = bool(
            _bp is not None and _bp.primitive == "DELEGATE"
            and _NAMED_ENGINE_RE.search(p)
        )
        if not _named_delegate and (
            _bp is None or _bp.primitive not in ("LOOP", "GOAL")
        ):
            return True
    # Rule 2 — non-fan-out ACS-X primitives route to their correct mechanism.
    if _bp is not None and _bp.primitive in _NON_FANOUT_PRIMITIVES:
        if _bp.primitive == "DELEGATE":
            # Only a NAMED engine is an unambiguous delegate intent.
            if _NAMED_ENGINE_RE.search(p):
                return False
        elif _bp.confidence >= 0.50:  # LOOP/GOAL/COMPUTE at any real signal
            return False
    # A coding task whose ONLY fan-out markers are weak ones (a per-item quantifier like "für
    # jeden Schritt einen Testfall", or the generic verbs vergleiche/recherchiere/sammle) is still
    # sequential coding (§6 invariant: coding never routes into the ACS fan-out). Explicit
    # parallelism ("parallel", "Worker", "Perspektiven", "mehrere Quellen") keeps its precedence over
    # the coding carve-out below (ADR-0202).
    _fanout_hits = [m.group(0) for m in _TRIAGE_FANOUT_RE.finditer(p)]
    _has_perspective = bool(_TRIAGE_PERSPECTIVE_RE.search(p))
    if _coding and all(
        _TRIAGE_WEAK_FANOUT_RE.fullmatch(h)
        or (not _has_perspective and _TRIAGE_AMBIGUOUS_FANOUT_RE.fullmatch(h))
        for h in _fanout_hits
    ):
        return False
    if _fanout_hits:
        has_verb = bool(_TRIAGE_VERB_RE.search(p) or _TRIAGE_STRONG_RE.search(p))
        has_multi = bool(_TRIAGE_MULTI_RE.search(p))
        # Fan-out markers on smalltalk ("wie vergleiche ich?") still need a
        # substantive shape: a verb plus multi-step/length. (Explicit
        # parallel/worker words already returned True at rule 1b.)
        if has_verb and (has_multi or _plen >= 160):
            return True
    if _coding:
        return False
    if _plen >= 400:
        return True
    if _TRIAGE_STRONG_RE.search(p):
        return True
    has_verb = bool(_TRIAGE_VERB_RE.search(p))
    has_multi = bool(_TRIAGE_MULTI_RE.search(p))
    return has_verb and (has_multi or _plen >= 160)
def _is_big_data_task(prompt: str) -> bool:
    """Deterministic big-data signal — the ONE auto-delegation a `native`
    install still performs. The implementation now lives in the shared
    ``delegation_policy`` module so the bridge adapter classifies identically
    (moved 2026-07-26); this wrapper keeps the console-local name that the
    routing tests and call sites already use.
    """
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    from delegation_policy import is_big_data_task as _shared  # noqa: PLC0415
    return _shared(prompt)



def _tde_available() -> bool:
    """Availability probe for the ADR-0217 auto-route: can THIS install actually
    RUN a TDE turn? Two conditions, both required (2026-07-24 review):

    1. The full TDE module set imports. Covers the source tree (repo-relative
       injection) and wheel installs (vendored `_vendor/corvin_operator/orchestration`
       — now on sys.path via `_operator_bootstrap._OPERATOR_SUBTREES`).
    2. The `claude` CLI resolves. `_stream_tde_turn`'s very first action is a
       real `claude -p` InitialAnalysis call (analysis_runner → helper_model.
       resolve_claude_bin), which raises `AnalysisUnavailable` when the binary
       is absent. On an install without the CLI that would make every
       auto-delegated turn a guaranteed terminal failure — the TDE path has no
       degrade ladder of its own — so if the CLI is missing we report
       unavailable and let the ACS branch handle delegation instead.

    Import cost is paid once — subsequent calls hit sys.modules."""
    try:
        _orch = Path(__file__).resolve().parents[3] / "corvin_operator" / "orchestration"
        if _orch.is_dir() and str(_orch) not in sys.path:
            sys.path.insert(0, str(_orch))
        import tde.analysis_runner  # noqa: F401, PLC0415
        import tde.engine_registry  # noqa: F401, PLC0415
        import tde.send_integration  # noqa: F401, PLC0415
        import tde.worker_ipc  # noqa: F401, PLC0415
        import helper_model  # noqa: PLC0415

        # resolve_claude_bin never raises and falls back to the bare name
        # "claude" — so a truthy return does NOT prove the CLI exists. Verify
        # the resolved value is an actual executable (absolute path on disk, or
        # resolvable on PATH).
        import os as _os  # noqa: PLC0415
        import shutil as _shutil  # noqa: PLC0415
        # expanduser: resolve_claude_bin returns a "~/…" pin verbatim, so a
        # tilde pin set in a non-shell context (systemd Environment=, .env)
        # would otherwise hit the relative-with-sep branch and report TDE
        # unavailable (2026-07-24 round-3 refutation).
        _bin = _os.path.expanduser(helper_model.resolve_claude_bin())
        if _os.path.isabs(_bin):
            _resolved = _os.path.isfile(_bin) and _os.access(_bin, _os.X_OK)
        elif _os.sep in _bin or "/" in _bin:
            # A RELATIVE pin with a separator ("./bin/claude") resolves against
            # the process cwd — but the worker spawns with cwd=tempdir
            # (worker_ipc.run_one_shot), so a console-cwd isfile() check would
            # be a false positive that then fails at spawn with a terminal
            # error instead of degrading to ACS. Treat it as unavailable
            # (fail-safe → ACS degrade), 2026-07-24 refutation.
            _resolved = False
        else:
            _resolved = bool(_shutil.which(_bin))
        return _resolved
    except Exception:  # noqa: BLE001 — any import/resolution defect → not available
        return False


def _tde_quota_peek_ok() -> bool:
    """Non-charging peek at the shared agentic-compute pool (ADR-0216).

    The AUTHORITATIVE charge stays inside TieredDelegationEngine.execute's
    `_enforce_tde_compute_quota` chokepoint — this peek only steers the
    auto-route AWAY from TDE when the pool is already exhausted, so the turn
    lands in the ACS branch below whose `_cq_inc` denial feeds the hardened
    ADR-0201 degrade ladder (single direct turn + notice) instead of TDE's
    terminal quota error. Fail-closed: a missing/broken license module returns
    False → the ACS branch repeats its own fail-closed check and surfaces the
    canonical 402."""
    try:
        _op_root = str(Path(__file__).resolve().parents[3] / "corvin_operator")
        if _op_root not in sys.path:
            sys.path.insert(0, _op_root)
        from license.compute_quota import get_today_count as _peek_count  # type: ignore  # noqa: PLC0415
        from license.validator import (  # type: ignore  # noqa: PLC0415
            get_limit as _peek_limit,
            load_license_from_env as _peek_load,
        )
        _peek_load()
        limit = _peek_limit("compute_units_per_day")
        if limit is None:
            return True
        return _peek_count(_forge_paths.corvin_home()) < int(limit)
    except Exception:  # noqa: BLE001 — fail-closed toward the ACS branch's own gate
        return False


def _worker_engine_target(
    prompt: str,
    *,
    mode: str,
    force_delegate: bool,
    tenant_id: str = "_default",
    sink: dict | None = None,
    phase_decision: object | None = None,
) -> str:
    """Which engine runs this turn: "native" | "acs" | "tde".

    ``mode`` is the operator's Settings → Engine selection. The decision itself
    lives in the shared ``delegation_policy`` module so every surface (console,
    bridges, remote triggers) routes identically from one source of truth; this
    wrapper only computes the surface-specific signals it feeds:

      * the big-data shape of the prompt, and
      * the TDE availability / pool-headroom probes — evaluated ONLY when the
        operator selected ``tde`` and no earlier rung of the ladder already
        decided, so a ``native`` install never pays for a TDE import probe.

    Since ADR-0251 the shared entry is ``resolve_worker_engine``, which runs the
    same pure rule and then offers its answer to an ``engine.engine_selection``
    hook. ``tenant_id`` is threaded through for that: the hook bus is per-tenant,
    and a default here would silently route every tenant's hook lookup to
    ``_default``. With ``plugin_extension_points`` off — the default — the two
    entries are behaviourally identical.
    """
    if str(_BRIDGES_SHARED) not in sys.path:
        sys.path.insert(0, str(_BRIDGES_SHARED))
    from delegation_policy import resolve_worker_engine as _shared_target  # noqa: PLC0415
    from delegation_policy import routing_features as _routing_features  # noqa: PLC0415
    is_big_data = _is_big_data_task(prompt)
    if mode == "tde" and not (force_delegate or is_big_data):
        tde_available, quota_ok = _tde_available(), _tde_quota_peek_ok()
    else:
        tde_available = quota_ok = False
    return _shared_target(
        mode=mode,
        force_delegate=force_delegate,
        is_big_data=is_big_data,
        tde_available=tde_available,
        quota_ok=quota_ok,
        tenant_id=tenant_id,
        surface="console",
        sink=sink,
        turn_id=(sink or {}).get("turn_id"),
        # The engine guard (sink None) needs the SAME features as the turn, or in a
        # cleared Phase 2 the Skill's advice differs between guard and turn
        # (review s3_routing-5).
        features=_routing_features(prompt, tenant_id=tenant_id),
        phase_decision=phase_decision,
    )


def _new_route_meta() -> dict:
    import uuid  # noqa: PLC0415

    return {"turn_id": uuid.uuid4().hex[:20]}


def _record_console_route(tenant_id: str, meta: dict, prompt: str, *,
                          explicit_tde: bool = False) -> None:
    """Routing record for a console turn the triage never reached (delegation off,
    throttled, or ``/use-engine claude_code``): it runs native (ADR-2092 G0).

    ``explicit_tde`` — ``/use-engine tiered_delegation`` on a TDE install: the
    user chose the engine, so it is recorded as a forced TDE route (the Skill
    confirms a forced route and readiness never counts it as a disagreement)."""
    try:
        if str(_BRIDGES_SHARED) not in sys.path:
            sys.path.insert(0, str(_BRIDGES_SHARED))
        from delegation_policy import route_and_record, routing_features  # noqa: PLC0415

        engine = "tde" if explicit_tde else "native"
        route_and_record(
            tenant_id=tenant_id, bundled=engine, force_delegate=explicit_tde,
            is_big_data=False, mode=engine, surface="console",
            turn_id=meta.get("turn_id"),
            features=routing_features(prompt, tenant_id=tenant_id), sink=meta,
            post_hoc=True,
        )
    except Exception:  # noqa: BLE001 — the routing record never costs the turn
        pass


def _route_console_turn(prompt: str, *, tenant_id: str, sink: dict,
                        phase_decision: object | None, pre_gate: bool,
                        force_delegate: bool, worker_mode: str,
                        explicit_tde: bool) -> tuple[bool, str]:
    """The console turn's ONE routing record: triage, worker-engine target, and the
    post-hoc record for a turn the triage never reached. ``(pre_delegate, target)``.

    Synchronous by nature (Skill execution with a 500 ms budget, chained audit
    writes under the cross-process chain lock, the ledger ``flock``, rollback
    state reads) — so ``stream_turn`` runs it through
    :func:`_route_console_turn_off_loop`, never inline on the event loop.
    """
    pre = pre_gate and (force_delegate or _should_delegate(
        prompt, tenant_id=tenant_id, sink=sink, phase_decision=phase_decision))
    target = (
        _worker_engine_target(prompt, mode=worker_mode, force_delegate=force_delegate,
                              tenant_id=tenant_id, sink=sink,
                              phase_decision=phase_decision)
        if pre else "native"
    )
    if "routed_engine" not in sink:
        _record_console_route(tenant_id, sink, prompt, explicit_tde=explicit_tde)
    return pre, target


async def _route_console_turn_off_loop(sess: "WebChatSession", prompt: str, *,
                                       sink: dict, started: float,
                                       **kw: Any) -> tuple[bool, str]:
    """:func:`_route_console_turn` in a worker thread (review DLG-14, 2026-11-05).

    Until then it ran inline in ``_stream_turn_impl``: a contended audit-chain lock
    or a router at its 500 ms budget stalled every chat and request of the console
    process — the 2026-09-13 incident shape. Cancel-safe: the thread cannot be
    interrupted, so a turn cancelled while it decides gets its decision row joined
    to a NOT-JUDGED ``cancelled`` outcome once the record lands (the turn's own
    ``finally`` ran before the row existed and reported nothing).
    """
    fut = asyncio.ensure_future(asyncio.to_thread(
        _route_console_turn, prompt, tenant_id=sess.tenant_id, sink=sink, **kw))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        loop = asyncio.get_running_loop()

        def _join_cancelled(f: "asyncio.Future") -> None:
            if f.cancelled() or f.exception() is not None:
                return
            if "routed_engine" not in sink or sink.get("outcome_reported"):
                return              # the turn's own ``finally`` already joined it
            # Claimed HERE, on the loop thread — the same thread the turn's
            # ``finally`` checks the flag on — so the two never both report.
            sink["outcome_reported"] = True
            meta = {k: v for k, v in sink.items() if k != "outcome_reported"}
            # The outcome write (ledger flock) stays off the loop as well.
            loop.run_in_executor(None, lambda: _report_console_route_outcome(
                sess.tenant_id, meta, served=str(meta.get("routed_engine") or "native"),
                ok=False, started=started, excluded="cancelled"))

        fut.add_done_callback(_join_cancelled)
        raise


def _cut_turn_outcome(why: "str | None") -> "str | None":
    """NOT-JUDGED reason for a console turn cut with rc == -1, or None = JUDGED.

    ``why`` is the reason noted with :func:`note_cancel_reason` before the cancel.
    ``detached_timeout`` (the server's wall-clock watchdog stopped a turn whose engine
    ran ``_DETACHED_TURN_MAX_S`` without finishing) is a failure of the served engine:
    None, recorded ``ok: false`` (review r2_s2-5). ``shutdown`` is a host restart cut
    (``orphaned``, as the boot reaper records it). An operator stop, and a cut with no
    noted reason, is ``cancelled``."""
    if why == "detached_timeout":
        return None
    if why == "shutdown":
        return "orphaned"
    return "cancelled"


def _report_console_route_outcome(tenant_id: str, meta: dict, *, served: str,
                                  ok: bool, started: float,
                                  excluded: "str | None" = None) -> None:
    """``excluded`` marks a NOT-JUDGED turn (``cancelled`` / ``no_engine``): recorded and
    counted, never part of the join rate, a success rate or the rollback judge."""
    if "routed_engine" not in meta or meta.get("outcome_reported"):
        return
    meta["outcome_reported"] = True
    try:
        from delegation_policy import record_turn_outcome  # noqa: PLC0415

        record_turn_outcome(
            tenant_id=tenant_id, turn_id=meta.get("turn_id"), surface="console",
            used=served, ok=ok, latency_ms=(time.monotonic() - started) * 1000.0,
            source=str(meta.get("route_source") or "bundled"),
            excluded=excluded,
        )
    except Exception:  # noqa: BLE001
        pass


def _build_delegation_spec(task: str, budget: dict) -> dict:
    """Wrap a chat task into a minimal AWP delegation_loop workflow."""
    return {
        "awp": "1.0.0",
        "workflow": {
            "name": "web-chat-delegation",
            "description": task,
            "version": "1.0.0",
        },
        "orchestration": {
            "engine": "delegation_loop",
            "delegation_loop": {"budget": dict(budget)},
        },
        "state": {"initial": {"task": task}},
    }


def _audit_path(tenant_id: str) -> Path:
    return _store_dir(tenant_id) / _WEB_AUDIT_LOG_NAME


def _turns_path(tenant_id: str, sid: str) -> Path:
    """Per-session message log used by the SPA to re-hydrate a chat on
    re-open. One JSON object per line, append-only:
        {"role": "user" | "assistant", "ts": <epoch_s>, "parts": [...]}
    """
    return _store_dir(tenant_id) / f"{sid}.turns.jsonl"


def record_side_turn(sess: "WebChatSession", prompt: str, reply: str, *,
                     artifacts: list[dict[str, Any]] | None = None) -> None:
    """Persist a turn the OS session never ran — a console slash command the
    dispatcher answered deterministically (/plugin-builder, /help, …) or a
    plugin's entry (Daily Start, ``routes/daily_start_api.py``) — so the
    session ledger (ADR-2102) still knows it: ``cli_spawned=False``, never live.

    ``artifacts``: extra assistant parts of the shape ``_scan_turn_artifacts``
    produces (``{"kind": "artifact", "name", "path" (relative to the session
    workdir), "mime", "size", "label"?}``) - the chat renders them as cards
    (a video as a player) and serves them from the workdir only.

    The ledger re-supplies the user's text into later system prompts, so it
    passes the same pre-spawn gate a turn would, against the engine that will
    read it; a refusal (or a gate error — fail closed) is marked
    ``gate_refused`` and withheld (review R4-10). Never raises."""
    try:
        refusal = _spawn_gates.check_console_spawn_or_refusal(
            prompt, tenant_id=sess.tenant_id, persona="assistant", channel=CHANNEL,
            chat_key=sess.chat_key, engine_id=_configured_os_engine(sess.tenant_id))
    except Exception:  # noqa: BLE001 — fail closed
        refusal = "gate unavailable"
    try:
        _append_turn(sess, "user", [{"kind": "text", "text": prompt}])
        _append_turn(sess, "assistant", [{"kind": "text", "text": reply}, *(artifacts or [])],
                     gate_refused="side_turn" if refusal is not None else None,
                     cli_spawned=False)
    except Exception:  # noqa: BLE001
        pass


def _chat_cost_from_result(evt: Any) -> dict[str, Any] | None:
    """The CLI-reported whole-process cost of a ``result`` event (``chat_efficiency.cli_cost_from_result``).

    Never raises: a record the turn cannot persist is a turn without a complete-cost figure, not a failed turn.
    """
    try:
        from .chat_efficiency import cli_cost_from_result  # noqa: PLC0415
        return cli_cost_from_result(evt)
    except Exception:  # noqa: BLE001
        return None


def _append_turn(sess: "WebChatSession", role: str, parts: list[dict[str, Any]],
                 voice_key_hint: str | None = None, tde_progress: dict[str, Any] | None = None,
                 execution_context: dict[str, Any] | None = None,
                 gate_refused: str | None = None, cli_spawned: bool = False,
                 btw: bool = False, btw_status: str | None = None,
                 btw_via: str | None = None, btw_client_id: str | None = None,
                 btw_gated: bool = False, btw_reason: str | None = None,
                 notice: str | None = None, recovery: dict[str, Any] | None = None,
                 turn_usage: dict[str, Any] | None = None) -> None:
    """Append one turn (user or assistant) to the session's turns log.

    ``notice`` (PLAN-0958 P2): the kind of a system notice (interruption / resume / ending,
    ``task_notices.py``). A notice is UI record only - ``session_ledger`` skips it, a worker
    is never handed it.

    ``recovery`` (BGT-15, user turns): ``{"attempt": n, "of_turn": <task_id>}`` - this user
    turn is ``turn_recovery``'s automatic re-run of that cut-off task. The text is the
    request as typed; the marker, not a prefix in the text, says it was re-run.

    ``voice_key_hint`` (ADR-0194 Phase 1) pins the voice_key of the text this
    turn will actually be SPOKEN as, which is not always derivable from the
    persisted parts — see the comment at the call site. Omitted for user turns
    and for legacy records, where the reader falls back to hashing the turn text.

    ``tde_progress`` (ADR-0214 k=8): TDE delegation metrics (steps, counts, L34 status).
    Attached by _stream_tde_turn() before persisting, so audit graph survives reload.
    Omitted for non-TDE turns (backward-compatible; optional field in turns.jsonl).

    ``execution_context`` (Phase 2a): Engine, model, delegation, and performance metadata
    for the turn. Attached by stream_turn() for audit and frontend rendering.
    Omitted for non-OS turns (user messages, delegation fan-out).

    ``turn_usage`` (ADR-2263): the confirmed model, the routed model and the raw usage the
    ``turn_usage`` stream event carried. Persisted so the chat shows the same line after a
    reload; a turn without it is shown without a model/token line, never with a guess.

    Best-effort: a failed write does not break the stream — the user
    message is still in the WebSocket history client-side, and the
    assistant's reply was already streamed back."""
    path = _turns_path(sess.tenant_id, sess.sid)
    payload = {"role": role, "ts": time.time(), "parts": parts}
    # ADR-0650 Phase 4 — attach the turn's resolved language to EVERY persisted
    # turn. Done here rather than threaded through the ~20 _append_turn call
    # sites so the early-exit paths (gate refusals, engine errors, quota
    # notices) carry it too: the Voice Summary reads the last turn, and a
    # refusal spoken in the wrong language is exactly the failure the resolver
    # exists to prevent.
    _lang_ctx = getattr(sess, "language_context", None)
    if _lang_ctx:
        payload["language_context"] = _lang_ctx
    if voice_key_hint:
        payload["voice_key"] = voice_key_hint
    if tde_progress:
        payload["tde_progress"] = tde_progress
    if execution_context:
        payload["execution_context"] = execution_context
    if turn_usage:
        payload["turn_usage"] = dict(turn_usage)
    if btw:
        # A mid-turn /btw note: session_ledger.records_from_turn_log folds it
        # into the turn it was sent during instead of starting a new one.
        payload["btw"] = True
        # CONCEPT-0107: what happened to the note (injected / refused /
        # undelivered), how it was given (text / voice) and the client's id
        # for it — the chat renders the same BTW bubble after a reload.
        if btw_status:
            payload["btw_status"] = btw_status
        if btw_via:
            payload["via"] = btw_via
        if btw_client_id:
            payload["client_id"] = btw_client_id
        if btw_reason:
            payload["btw_reason"] = btw_reason
        # Only a note that passed the pre-spawn gates may ever be re-supplied
        # to a worker by the session ledger (a rate-limited or too-late note
        # never reached them).
        if btw_gated:
            payload["btw_gated"] = True
    if notice:
        payload["notice"] = notice
    if recovery:
        payload["recovery"] = dict(recovery)
    if gate_refused:
        # A pre-spawn gate answered: the session ledger re-supplies this turn
        # with the user's text WITHHELD, never past the gate (ADR-2102).
        payload["gate_refused"] = gate_refused
    if role == "assistant":
        # Session ledger (ADR-2102): only an answer the OS `claude` session
        # produced puts its turn into that session's transcript. Delegated
        # (TDE/ACS), gate- and error-answered turns did not; schema v2 says the
        # flag is meaningful (older records carry neither and keep the old rule).
        payload["v"] = 2
        payload["cli_spawned"] = bool(cli_spawned)
    try:
        # Under the meta lock delete_session takes too: a chat deleted while
        # a turn ran (or a cancel handler firing after the delete) must not
        # get its turn log recreated — deletion is an erasure path.
        with _meta_update_lock_for(sess.tenant_id):
            if not _meta_path(sess.tenant_id, sess.sid).exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            # Tenant memory (ADR A-10): index the answered turn-pair into the
            # tenant recall store, PII-redacted like the bridge path. Inside the
            # lock so a concurrent delete_session's forget_chat cannot miss it.
            try:
                from . import memory_store as _memory_store  # noqa: PLC0415
                _memory_store.note_chat_turn(
                    tenant_id=sess.tenant_id, sid=sess.sid, chat_key=sess.chat_key,
                    role=role, parts=parts,
                    answered=bool(cli_spawned or tde_progress or execution_context),
                    refused=bool(gate_refused), aside=bool(btw or notice))
            except Exception:  # noqa: BLE001 — memory never breaks a turn
                pass
    except OSError:
        pass


def read_turns(tenant_id: str, sid: str, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Read the session's persisted message history, optionally tail-limited.

    Returns oldest-first. Missing file → empty list (a session may have
    never produced a turn yet).
    """
    path = _turns_path(tenant_id, sid)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # A torn or foreign line can still be valid JSON (``null``, a
                # number, a list); every reader calls ``.get`` on a turn.
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    if limit is not None and len(out) > limit:
        out = out[-limit:]
    return out


def delete_turns(tenant_id: str, sid: str) -> None:
    """Remove the persisted history for a session (called from
    delete_session)."""
    path = _turns_path(tenant_id, sid)
    try:
        path.unlink()
    except OSError:
        pass


def _audit_emit(sess: WebChatSession, event: str, **extra: Any) -> None:
    """Write a thin envelope to a SEPARATE log (NOT the canonical
    hash-chain). This is the load-bearing reminder that v1 is not yet
    chain-integrated; the file name itself signals 'side-channel'.
    """
    path = _audit_path(sess.tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts":         time.time(),
        "event":      event,
        "channel":    CHANNEL,
        "chat_key":   sess.chat_key,
        "tenant_id":  sess.tenant_id,
        "turn":       sess.turn_count,
        **extra,
    }
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")
    except OSError:
        pass


# Patterns applied in order to redact sensitive values from shell commands.
# Each entry: (compiled pattern, replacement).  The replacement uses *** as
# placeholder so the UI can show the structure without leaking the value.
_CMD_REDACT: list[tuple[re.Pattern[str], str]] = [
    # NAME=value / NAME="value" / NAME='value' with a sensitive variable name
    (re.compile(
        r"(?i)((?:password|passwd|token|secret|api[_-]?key|apikey|auth[_-]?key|"
        r"credential|private[_-]?key|access[_-]?key|client[_-]?secret|signing[_-]?key)"
        r"\s*=\s*)('[^']*'|\"[^\"]*\"|\S+)",
    ), r"\1***"),
    # Bearer <token> (HTTP Authorization headers)
    (re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-+/]{8,}={0,2})"), r"\1***"),
    # URL with embedded credentials: https://[user[:pass]@]host
    (re.compile(r"(https?://)[^@\s]+@"), r"\1***@"),
    # --password=value / --password value / --token value / etc.
    (re.compile(
        r"(?i)(--(?:password|passwd|token|secret|api[-_]?key|auth(?:orization)?|credential)"
        r"(?:=|\s+))('[^']*'|\"[^\"]*\"|\S+)",
    ), r"\1***"),
    # -p value  (short password flag — mysql, psql, etc.)
    (re.compile(r"(?<!\w)(-p )(\S+)"), r"\1***"),
]


def _redact_cmd(cmd: str) -> str:
    """Redact known-sensitive patterns from a shell command for safe UI display."""
    for pattern, replacement in _CMD_REDACT:
        cmd = pattern.sub(replacement, cmd)
    return cmd


def _sanitize_tool_input(tool_name: str, full_input: dict[str, Any]) -> dict[str, Any]:
    """Extract safe, non-sensitive parameters for UI display (GDPR Art. 5).

    Returns a subset of tool_input with values that won't leak secrets.
    Secrets, file paths, and command bodies are stripped; only safe metadata shown.
    """
    safe = {}

    # Whitelist of (tool, param_name, sanitizer_func) tuples.
    # sanitizer_func: receives raw value, returns safe string or None to skip.
    SAFE_PARAMS = [
        # Bash: show full command with sensitive values redacted to ***
        ("bash", "command", lambda v: _redact_cmd(str(v)) if v and str(v).strip() else None),
        # File tools: show only the filename, not the full path (GDPR-safe)
        ("read", "file_path", lambda v: Path(v).name if v else None),
        ("edit", "file_path", lambda v: Path(v).name if v else None),
        ("write", "file_path", lambda v: Path(v).name if v else None),
        # URLs: safe to show (public endpoints)
        ("web_fetch", "url", lambda v: v if v else None),
        ("web_search", "query", lambda v: v if v else None),
        # Patterns: safe metadata
        ("bash", "pattern", lambda v: v if v and len(str(v)) < 50 else None),
        # Generic fallback for unknown tools: show key count only
    ]

    # Normalize: lowercase + strip underscores so "Bash"/"bash", "WebFetch"/"web_fetch" all match.
    tname_norm = tool_name.lower().replace("_", "")
    for tool, param, sanitizer in SAFE_PARAMS:
        if tool.replace("_", "") == tname_norm and param in full_input:
            try:
                sanitized = sanitizer(full_input[param])
                if sanitized is not None:
                    safe[param] = sanitized
            except Exception:
                pass  # silently skip on any error (e.g. Path() on non-string)

    return safe


# ── Chat diff (ADR-2241) ──────────────────────────────────────────────────────
#
# The diff a tool card shows is the one Claude Code itself computed: the CLI's
# stream-json `user` event carries `tool_use_result.structuredPatch` for every
# Edit / MultiEdit / Write it EXECUTED. Nothing here diffs anything — a denied or
# failed edit has no structured result, so it shows no change. The shown text is
# bounded, and it is withheld WHOLE when any credential detector of the
# fail-closed core.pii.sensitive gate fires (a partially scrubbed secret is still
# a leaked secret), or when the scan cannot finish.
_DIFF_TOOLS = frozenset({"Edit", "MultiEdit", "Write"})
_DIFF_MAX_LINES = 200
_DIFF_MAX_LINE_CHARS = 400
_DIFF_SCAN_LINE_CHARS = 1000  # scan past the cut so a secret split by it is still seen
_DIFF_TURN_BUDGET = 400_000   # chars of diff per turn: one turns.jsonl line, one sessionStorage copy


def _tool_result_diff(result: Any) -> "dict[str, Any] | None":
    """Chat-card fields for one executed file tool, from its CLI result.

    Returns ``{"diff": str, "diff_truncated": bool}``, ``{"diff_withheld": reason}``
    or None (nothing to show: an error result, a no-op, an unknown shape).
    ``diff`` is unified-diff hunks with file line numbers, every line prefixed
    by exactly one of `` ``/``+``/``-`` or an ``@@`` header.
    """
    if not isinstance(result, dict):
        return None
    lines: list[str] = []
    patch = result.get("structuredPatch")
    if isinstance(patch, list) and patch:
        for h in patch:
            if not isinstance(h, dict) or not isinstance(h.get("lines"), list):
                return None
            lines.append(f"@@ -{h.get('oldStart', 0)},{h.get('oldLines', 0)} "
                         f"+{h.get('newStart', 0)},{h.get('newLines', 0)} @@")
            lines.extend(str(x) for x in h["lines"][:_DIFF_MAX_LINES + 1])
            if len(lines) > _DIFF_MAX_LINES:
                break
    elif result.get("type") == "create" and isinstance(result.get("content"), str):
        # A created file has an empty structuredPatch; its content IS the change.
        content = result["content"]
        n = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        if n == 0:
            return None
        lines.append(f"@@ -0,0 +1,{n} @@")
        lines.extend("+" + x for x in content.split("\n", _DIFF_MAX_LINES + 1)[:min(n, _DIFF_MAX_LINES + 1)])
    return _finalize_diff_lines(lines)


def _finalize_diff_lines(lines: "list[str]") -> "dict[str, Any] | None":
    """Bound + credential-gate diff lines (shared by the Edit/Write result and
    the Bash snapshot diff, so both go through the SAME fail-closed gate)."""
    if not lines:
        return None
    truncated = len(lines) > _DIFF_MAX_LINES
    shown = lines[:_DIFF_MAX_LINES]
    try:
        from core.pii.code_secrets import detect_code_secrets  # noqa: PLC0415
        if detect_code_secrets("\n".join(x[:_DIFF_SCAN_LINE_CHARS] for x in shown)):
            return {"diff_withheld": "credential"}
    except Exception:  # noqa: BLE001 — a scan that cannot finish withholds
        return {"diff_withheld": "scan_failed"}
    out: list[str] = []
    for x in shown:
        if len(x) > _DIFF_MAX_LINE_CHARS:
            x, truncated = x[:_DIFF_MAX_LINE_CHARS] + "…", True
        out.append(x)
    return {"diff": "\n".join(out), "diff_truncated": truncated}


# ── L44 + L-integrity + L34 + L35 pre-spawn gates (CRITICAL compliance) ───────
#
# The owner-console web-chat runs an OS turn either by spawning ``claude -p``
# directly (the v1 subprocess path) or by fanning out via ``ACSRuntime`` (the
# ADR-0114 delegation path). The bridge adapter runs FOUR fail-closed gates
# before EVERY OS-turn spawn: L44 acceptable-use (ADR-0143), ADR-0141 Tier-3
# capability presence, L34 data-classification (ADR-0042) and L35 egress
# (ADR-0043). All four now live in the shared ``_spawn_gates`` chokepoint
# (``check_console_spawn_or_refusal``) so EVERY authenticated console spawn
# surface runs the identical gate — an ungated authenticated LLM spawn path is
# a structural fail-open of a load-bearing EU-AI-Act-Art.5 mechanism. The
# round-3 house-rules + capability logic was lifted into that module verbatim;
# round-4 added L34/L35. The gate runs on the user's prompt before either spawn
# path in ``stream_turn``.


# ---------------------------------------------------------------------------
# ADR-0222 Phase 2 — measurement-week sampler (default OFF)
# ---------------------------------------------------------------------------

#: Strong refs to in-flight measurement tasks. asyncio only holds a WEAK
#: reference to a bare create_task() result, so without this set a measurement
#: can be garbage-collected mid-run and vanish without a trace.
_MEASUREMENT_TASKS: "set[asyncio.Task[Any]]" = set()

#: How many measurements may run at once. Each one is two `claude -p` one-shots
#: plus two judge calls, so letting them pile up per concurrent chat turn would
#: saturate the CLI/rate-limit budget and distort the very token and latency
#: numbers being measured. Excess turns are simply not sampled.
_MEASUREMENT_MAX_CONCURRENT = 1

_MEASUREMENT_ENABLED_ENV = "TDE_MEASUREMENT_ENABLED"
_MEASUREMENT_SAMPLE_RATE_ENV = "TDE_MEASUREMENT_SAMPLE_RATE"


def _measurement_should_sample() -> bool:
    """Decide whether THIS turn gets measured.

    Off unless ``TDE_MEASUREMENT_ENABLED=1``. ``TDE_MEASUREMENT_SAMPLE_RATE``
    (0.0–1.0, default 1.0) thins that further: a measured turn costs roughly 3x
    the tokens of an unmeasured one (TDE + direct + tier, plus two judge calls),
    so an operator running the measurement week on live traffic can trade sample
    density for spend. An unparseable or out-of-range rate reads as 0.0 — a
    typo'd rate must not silently triple every turn's cost.
    """
    if os.getenv(_MEASUREMENT_ENABLED_ENV) != "1":
        return False
    raw = os.getenv(_MEASUREMENT_SAMPLE_RATE_ENV, "").strip()
    if not raw:
        return True
    try:
        rate = float(raw)
    except ValueError:
        _log.warning("%s=%r is not a number — not sampling this turn",
                     _MEASUREMENT_SAMPLE_RATE_ENV, raw)
        return False
    if not (0.0 <= rate <= 1.0):
        _log.warning("%s=%r outside [0.0, 1.0] — not sampling this turn",
                     _MEASUREMENT_SAMPLE_RATE_ENV, raw)
        return False
    if rate >= 1.0:
        return True
    import random  # noqa: PLC0415 — sampling only, no crypto requirement
    return random.random() < rate


async def _run_tde_measurement(ctx: dict[str, Any]) -> None:
    """Body of one detached measurement. Never raises into the caller."""
    try:
        from tde.tde_measurement import (  # noqa: PLC0415
            MeasurementRecorder,
            RealTdeOrchestrator,
        )
    except ImportError:
        # Orchestration tree absent (e.g. a wheel install) — nothing to measure.
        _log.warning("TDE measurement skipped: tde.tde_measurement unavailable",
                     exc_info=True)
        return

    sample = await RealTdeOrchestrator.orchestrate(
        task_id=ctx["task_id"],
        task_text=ctx["task_text"],
        tde_tokens=ctx["tde_tokens"],
        tde_output=ctx["tde_output"],
        task_complexity=ctx["task_complexity"],
        user_model=ctx["user_model"],
        workload_type=ctx["workload_type"],
        confidence=ctx["confidence"],
    )
    if sample is None:
        # RealTdeOrchestrator already logged the specific reason it refused.
        return
    await MeasurementRecorder.get_instance().record_sample(sample)
    _log.info("ADR-0222 measurement recorded for %s (band=%s)",
              sample.task_id, sample.task_band)


def _spawn_tde_measurement(ctx: dict[str, Any]) -> None:
    """Fire the measurement OFF the turn's critical path.

    Detached on purpose: the two baseline turns take minutes, and the user's TDE
    answer has already been streamed and persisted by the time this runs. Doing
    it inline (as the k=4 hook did — it sat BEFORE the result yields) made every
    measured turn appear to hang with a finished answer in hand.

    Trade-off accepted: a process shutdown mid-measurement loses that sample.
    Measurement-week data collection is best-effort by design, and a lost sample
    is strictly better than a delayed chat turn or a partial one written to the log.
    """
    if len(_MEASUREMENT_TASKS) >= _MEASUREMENT_MAX_CONCURRENT:
        _log.info("TDE measurement skipped for %s: %d already in flight",
                  ctx.get("task_id"), len(_MEASUREMENT_TASKS))
        return
    coro = _run_tde_measurement(ctx)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        # No running loop (shouldn't happen inside the turn, but never let
        # measurement bookkeeping break a turn). Close the coroutine we just
        # created, otherwise it is reported as "never awaited" on GC.
        coro.close()
        _log.warning("TDE measurement not started: no running event loop")
        return
    _MEASUREMENT_TASKS.add(task)

    def _done(t: "asyncio.Task[Any]") -> None:
        _MEASUREMENT_TASKS.discard(t)
        if t.cancelled():
            return
        exc = t.exception()  # retrieve, else asyncio logs "never retrieved"
        if exc is not None:
            _log.warning("TDE measurement failed for %s: %r",
                         ctx.get("task_id"), exc)

    task.add_done_callback(_done)


async def _run_shadow_measurement(ctx: dict[str, Any]) -> None:
    """Body of one detached SHADOW measurement (TDE_ROBUST_USABLE_PLAN Step 3).

    Unlike _run_tde_measurement (which measures a TDE turn that ALREADY ran as
    the main turn), the shadow path fires when the user got a NATIVE answer: it
    runs TDE ITSELF as one of the measured arms (output discarded, never shown)
    via orchestrate_shadow, so the ADR-0222 gate gets real per-band evidence
    without ever surfacing a TDE answer. Never raises into the caller.
    """
    try:
        from tde.tde_measurement import (  # noqa: PLC0415
            MeasurementRecorder,
            RealTdeOrchestrator,
        )
    except ImportError:
        _log.warning("shadow measurement skipped: tde.tde_measurement unavailable",
                     exc_info=True)
        return

    sample = await RealTdeOrchestrator.orchestrate_shadow(
        task_id=ctx["task_id"],
        task_text=ctx["task_text"],
        session_key=ctx["session_key"],
        tenant_id=ctx["tenant_id"],
        user_model=ctx["user_model"],
    )
    if sample is None:
        # orchestrate_shadow already logged the specific reason it refused.
        return
    await MeasurementRecorder.get_instance().record_sample(sample)
    _log.info("ADR-0222 shadow measurement recorded for %s (band=%s)",
              sample.task_id, sample.task_band)


def _spawn_shadow_measurement(ctx: dict[str, Any]) -> None:
    """Fire a shadow measurement OFF the native turn's critical path.

    Same detached, concurrency-1-gated, fail-closed mechanism as
    _spawn_tde_measurement (shares _MEASUREMENT_TASKS): the native answer is
    already streamed + persisted by the time this runs, and a process shutdown
    mid-measurement just loses the sample (best-effort by design).
    """
    if len(_MEASUREMENT_TASKS) >= _MEASUREMENT_MAX_CONCURRENT:
        _log.info("shadow measurement skipped for %s: %d already in flight",
                  ctx.get("task_id"), len(_MEASUREMENT_TASKS))
        return
    coro = _run_shadow_measurement(ctx)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        _log.warning("shadow measurement not started: no running event loop")
        return
    _MEASUREMENT_TASKS.add(task)

    def _done(t: "asyncio.Task[Any]") -> None:
        _MEASUREMENT_TASKS.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            _log.warning("shadow measurement failed for %s: %r",
                         ctx.get("task_id"), exc)

    task.add_done_callback(_done)


# ---------------------------------------------------------------------------
# Automatic, persisted whole-session voice summary
# ---------------------------------------------------------------------------
#
# routes/voice.py's generate_and_persist_session_summary() is the pipeline;
# this is the trigger. It fires after every successfully completed turn, off
# the turn's critical path, so a chat's voice summary stays current whether
# or not a browser tab is open to watch it happen — the whole point being
# that a user can come back later (a different chat, a different login) and
# still find one waiting. should_auto_generate_session_summary() bounds the
# spend: most turns skip regeneration entirely.

#: Strong refs to in-flight summary tasks — see _MEASUREMENT_TASKS above for
#: why a bare create_task() result is not enough on its own.
_SESSION_SUMMARY_TASKS: "set[asyncio.Task[Any]]" = set()

#: How many chats may regenerate their summary at once. Each one is a
#: transcript-summarise `claude -p` spawn plus a `say.py` TTS spawn — the
#: same paid spend class as _MEASUREMENT_TASKS, so it gets the same small cap.
_SESSION_SUMMARY_MAX_CONCURRENT = 2

#: (tenant_id, sid) pairs with a regeneration currently in flight. Turns on
#: the SAME chat can complete faster than one regeneration takes; without
#: this a burst of quick replies would queue up redundant concurrent runs
#: for a chat that only needs its LATEST state summarised once.
_SESSION_SUMMARY_INFLIGHT: "set[tuple[str, str]]" = set()


#: (tenant_id, sid) -> the chat's Voice-on toggle as of its latest user turn.
_VOICE_ON: "dict[tuple[str, str], bool]" = {}

#: Chats whose turn finished while a regeneration was already in flight and
#: Voice was on: that run summarised an older state, so one more is owed.
_SESSION_SUMMARY_RERUN: "set[tuple[str, str]]" = set()


#: Voice-on is persisted next to the chat's summaries so a console restart does
#: not silently turn it off: the client only re-sends the toggle with the next
#: user message, and every completed task in between would otherwise go unsummarised.
_VOICE_STATE_NAME = "voice-state.json"


def _voice_state_path(tenant_id: str, sid: str) -> Path:
    return session_summary_dir(tenant_id, sid) / _VOICE_STATE_NAME


def note_voice_on(tenant_id: str, sid: str, on: bool) -> None:
    """Record the chat's Voice-on toggle (sent with every user turn).

    Written to disk only when it changes, and only for a chat that exists.
    """
    key = (tenant_id, sid)
    if _VOICE_ON.get(key) == on:
        return
    _VOICE_ON[key] = on
    if get_session(tenant_id, sid) is None:
        return
    path = _voice_state_path(tenant_id, sid)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps({"voice_on": bool(on)}), encoding="utf-8")
        tmp.replace(path)  # atomic — a torn state file would read as "off"
    except OSError:
        _log.warning("voice state persist failed for %s:%s", tenant_id, sid, exc_info=True)


def voice_on_for(tenant_id: str, sid: str) -> bool:
    """The chat's Voice-on toggle: memory first, else the persisted value
    (restored after a restart). Unknown or unreadable means off."""
    key = (tenant_id, sid)
    if key in _VOICE_ON:
        return _VOICE_ON[key]
    try:
        on = bool(json.loads(_voice_state_path(tenant_id, sid).read_text(encoding="utf-8"))["voice_on"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    _VOICE_ON[key] = on
    return on


async def _run_session_summary_auto(tenant_id: str, sid: str) -> None:
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    await asyncio.to_thread(
        _voice.generate_and_persist_session_summary, tenant_id, sid, trigger="auto")


#: Strong refs to in-flight per-task summaries (same reasoning as above).
_TASK_SUMMARY_TASKS: "set[asyncio.Task[Any]]" = set()

#: Concurrent per-task summary pipelines. Unlike the chat-level recap, a task
#: that finds the slots busy WAITS for one instead of being dropped: with Voice
#: on, every completed task must get its own summary.
_TASK_SUMMARY_MAX_CONCURRENT = 2
_TASK_SUMMARY_SLOTS: "asyncio.Semaphore | None" = None


#: (tenant_id, sid, task_id) with an attempt loop running, so the sweep never
#: starts a second one for the same task.
_TASK_SUMMARY_INFLIGHT: "set[tuple[str, str, str]]" = set()

#: Seconds between attempts at a summary that failed (multiplied by the attempt number).
_TASK_SUMMARY_RETRY_DELAY_S = 30.0


async def _run_owed_task_summary(tenant_id: str, sid: str, task_id: str) -> None:
    """Attempt an owed summary until it is delivered or the attempts run out.
    The slot is released between attempts, so a failing task never blocks others."""
    global _TASK_SUMMARY_SLOTS
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    if _TASK_SUMMARY_SLOTS is None:
        _TASK_SUMMARY_SLOTS = asyncio.Semaphore(_TASK_SUMMARY_MAX_CONCURRENT)
    for attempt in range(1, _voice._TASK_SUMMARY_MAX_ATTEMPTS + 1):
        async with _TASK_SUMMARY_SLOTS:
            outcome = await asyncio.to_thread(
                _voice.run_owed_task_summary, tenant_id, sid, task_id)
        if outcome == "done":
            with contextlib.suppress(Exception):
                _publish_task_recap(tenant_id, sid, task_id)
        if outcome != "retry":
            return
        await asyncio.sleep(_TASK_SUMMARY_RETRY_DELAY_S * attempt)


def _spawn_owed_task_summary(tenant_id: str, sid: str, task_id: str) -> bool:
    """Start the detached attempt loop for an owed summary. False when one is
    already running for it or no event loop is available."""
    key = (tenant_id, sid, task_id)
    if key in _TASK_SUMMARY_INFLIGHT:
        return False
    coro = _run_owed_task_summary(tenant_id, sid, task_id)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        _log.warning("task voice summary not started: no running event loop")
        return False
    _TASK_SUMMARY_TASKS.add(task)
    _TASK_SUMMARY_INFLIGHT.add(key)

    def _done(t: "asyncio.Task[Any]") -> None:
        _TASK_SUMMARY_TASKS.discard(t)
        _TASK_SUMMARY_INFLIGHT.discard(key)
        if t.cancelled():
            return  # the marker stays: the next chat connection resumes it
        exc = t.exception()  # retrieve, else asyncio logs "never retrieved"
        if exc is not None:
            _log.warning("task voice summary failed for %s:%s/%s: %r",
                         tenant_id, sid, task_id, exc)

    task.add_done_callback(_done)
    return True


def _spawn_task_summary(sess: "WebChatSession", task_id: str, *,
                        user_text: str, answer_text: str,
                        completed_at: float | None = None) -> None:
    """Owe (durably) and start a voice summary for one completed task — only
    while the chat's Voice is on. Never awaited by the turn."""
    if not voice_on_for(sess.tenant_id, sess.sid):
        return
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    if _voice.owe_task_summary(sess.tenant_id, sess.sid, task_id,
                               user_text=user_text, answer_text=answer_text,
                               completed_at=completed_at):
        _spawn_owed_task_summary(sess.tenant_id, sess.sid, task_id)


#: Tenants whose owed summaries were already resumed in this process.
_OWED_SWEPT: "set[str]" = set()


def resume_owed_task_summaries(tenant_id: str) -> int:
    """Once per process and tenant: restart every summary a previous process
    (or a cancelled attempt) still owed. Called when a chat connects — the
    moment the operator comes back — and needs the running event loop."""
    if tenant_id in _OWED_SWEPT:
        return 0
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    started = 0
    try:
        for sid, task_id in _voice.pending_task_summaries(tenant_id):
            started += _spawn_owed_task_summary(tenant_id, sid, task_id)
    except Exception:  # noqa: BLE001 — the sweep must never break a connection
        _log.warning("owed task summaries sweep failed for %s", tenant_id, exc_info=True)
        return started
    _OWED_SWEPT.add(tenant_id)
    return started


#: Tenants whose missing session summaries were already queued in this process.
_BACKFILL_SWEPT: "set[str]" = set()

#: Attempts per chat (the failure is usually a transient `claude -p` / TTS
#: error), the pause between them (multiplied by the attempt number) and the
#: pause between chats — the backfill is one SERIAL loop, so catching up on
#: dozens of chats never becomes a burst of paid spawns.
_BACKFILL_MAX_ATTEMPTS = 3
_BACKFILL_RETRY_DELAY_S = 60.0
_BACKFILL_GAP_S = 5.0


async def _run_summary_backfill(tenant_id: str, sids: "list[str]") -> None:
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    for sid in sids:
        if (tenant_id, sid) in _SESSION_SUMMARY_INFLIGHT:
            continue  # a turn-triggered regeneration is already on it
        for attempt in range(1, _BACKFILL_MAX_ATTEMPTS + 1):
            ok = await asyncio.to_thread(
                _voice.generate_and_persist_session_summary, tenant_id, sid, trigger="backfill")
            if ok:
                break
            if attempt < _BACKFILL_MAX_ATTEMPTS:
                await asyncio.sleep(_BACKFILL_RETRY_DELAY_S * attempt)
        await asyncio.sleep(_BACKFILL_GAP_S)


def resume_missing_session_summaries(tenant_id: str) -> int:
    """Once per process and tenant: queue a summary for every chat that has
    answered turns but none persisted (chats that predate the feature, or whose
    only attempt failed — a summary is otherwise triggered solely by the close
    of a COMPLETED turn, so such a chat waits for a turn that may never come).
    Returns how many chats were queued. Needs the running event loop."""
    if tenant_id in _BACKFILL_SWEPT:
        return 0
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    try:
        sids = _voice.sessions_missing_summary(tenant_id)
    except Exception:  # noqa: BLE001 — the sweep must never break a connection
        _log.warning("missing session summaries sweep failed for %s", tenant_id, exc_info=True)
        return 0
    _BACKFILL_SWEPT.add(tenant_id)
    if not sids:
        return 0
    coro = _run_summary_backfill(tenant_id, sids)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        _BACKFILL_SWEPT.discard(tenant_id)
        return 0
    _SESSION_SUMMARY_TASKS.add(task)
    task.add_done_callback(_SESSION_SUMMARY_TASKS.discard)
    return len(sids)


def summarizable_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The turns a summarizer / title / recap model may read.

    Never a /btw note that did not reach the model or never passed the
    pre-spawn gates (rate-limited, too late — CONCEPT-0107), never a note a
    gate refused, and never a user line whose turn a gate refused (the refusal
    is the assistant line carrying ``gate_refused``) — those spawns have no
    gate of their own, so the turn log must not feed them ungated text.
    """
    out: list[dict[str, Any]] = []
    for t in turns:
        if t.get("btw"):
            if t.get("gate_refused") or t.get("btw_status") not in (None, "injected"):
                continue
            out.append(t)
            continue
        if t.get("role") == "assistant" and t.get("gate_refused"):
            while out and out[-1].get("btw"):
                out.pop()
            if out and out[-1].get("role") == "user":
                out.pop()
            continue
        out.append(t)
    return out


def _last_exchange(tenant_id: str, sid: str) -> tuple[str, str]:
    """(user text, assistant text) of the chat's most recent persisted exchange."""
    user = answer = ""
    recent = [t for t in read_turns(tenant_id, sid, limit=40) if not t.get("btw")]
    if recent and recent[-1].get("role") == "assistant" and recent[-1].get("gate_refused"):
        return "", ""   # the latest turn was refused/stopped by a gate: nothing to summarise
    for turn in reversed([t for t in summarizable_turns(read_turns(tenant_id, sid, limit=40))
                          if not t.get("btw")][-8:]):
        text = _turn_text(turn).strip()
        if not text:
            continue
        if turn.get("role") == "assistant" and not answer:
            answer = text
        elif turn.get("role") == "user" and answer:
            user = text
            break
    return user, answer


def _on_turn_closed(sess: "WebChatSession", slot: "tuple[Path, str] | None") -> None:
    """Spawn the voice recaps when the turn that just closed COMPLETED.

    Runs from stream_turn()'s finally — the one place every success exit (native,
    TDE, ACS-delegated) and a consumer that closes at the last yield both pass.
    Decided by the task's recorded status, so an interrupted turn (cancelled by a
    client disconnect) is never summarised as if it had finished.
    """
    if slot is None:
        return
    tasks_dir, task_id = slot
    try:
        task = _task_manager.TaskManager(tasks_dir).get_task(task_id)
        if task is None or task.status != _task_manager.TaskStatus.COMPLETED:
            return
        _spawn_session_summary_auto(sess)
        if voice_on_for(sess.tenant_id, sess.sid):
            user_text, answer_text = _last_exchange(sess.tenant_id, sess.sid)
            _spawn_task_summary(sess, task_id, user_text=user_text, answer_text=answer_text,
                                completed_at=time.time())
    except Exception:  # noqa: BLE001 — a recap must never break turn teardown
        _log.warning("voice recap spawn failed for %s:%s", sess.tenant_id, sess.sid,
                     exc_info=True)


def _spawn_session_summary_auto(sess: "WebChatSession") -> None:
    """Fire a detached, best-effort voice-summary regeneration for *sess*.

    Never awaited by the turn — a slow or failed regeneration must not add
    latency to, or break, the chat turn that triggered it.
    """
    key = (sess.tenant_id, sess.sid)
    # Voice on => a fresh summary after every turn (the 3-turn gate is for
    # background upkeep when nobody asked for audio).
    forced = voice_on_for(sess.tenant_id, sess.sid)
    if key in _SESSION_SUMMARY_INFLIGHT:
        if forced:
            _SESSION_SUMMARY_RERUN.add(key)  # latest turn not covered yet
        return
    if len(_SESSION_SUMMARY_TASKS) >= _SESSION_SUMMARY_MAX_CONCURRENT:
        # Never just drop: an un-forced request used to vanish here, leaving the
        # chat without a summary until another turn happened to close. Owe it
        # to the next free slot (the gate below still decides whether it runs).
        _SESSION_SUMMARY_RERUN.add(key)
        return
    from .routes import voice as _voice  # noqa: PLC0415
    try:
        if not forced and not _voice.should_auto_generate_session_summary(
                sess.tenant_id, sess.sid, sess.turn_count):
            return
    except Exception:  # noqa: BLE001 — the gate itself must never break a turn
        _log.warning("session-summary auto-generation gate failed for %s:%s",
                     sess.tenant_id, sess.sid, exc_info=True)
        return

    coro = _run_session_summary_auto(sess.tenant_id, sess.sid)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        _log.warning("session summary auto-generation not started: no running event loop")
        return
    _SESSION_SUMMARY_TASKS.add(task)
    _SESSION_SUMMARY_INFLIGHT.add(key)

    def _done(t: "asyncio.Task[Any]") -> None:
        _SESSION_SUMMARY_TASKS.discard(t)
        _SESSION_SUMMARY_INFLIGHT.discard(key)
        # Drain EVERY owed chat into the slots this finish freed, not only this
        # chat: a request deferred at the concurrency cap belongs to another key.
        for owed in list(_SESSION_SUMMARY_RERUN):
            if owed in _SESSION_SUMMARY_INFLIGHT:
                continue
            if len(_SESSION_SUMMARY_TASKS) >= _SESSION_SUMMARY_MAX_CONCURRENT:
                break
            _SESSION_SUMMARY_RERUN.discard(owed)
            fresh = get_session(*owed)
            if fresh is not None:
                _spawn_session_summary_auto(fresh)
        if t.cancelled():
            return
        exc = t.exception()  # retrieve, else asyncio logs "never retrieved"
        if exc is not None:
            _log.warning("session summary auto-generation failed for %s:%s: %r",
                         sess.tenant_id, sess.sid, exc)

    task.add_done_callback(_done)


# ---------------------------------------------------------------------------
# LLM session title — upgrades the instant first-words heuristic title
# ---------------------------------------------------------------------------

#: Strong refs to in-flight title tasks (a bare create_task() is only weakly held).
_SESSION_TITLE_TASKS: "set[asyncio.Task[Any]]" = set()
_SESSION_TITLE_INFLIGHT: "set[tuple[str, str]]" = set()
_SESSION_TITLE_TRANSCRIPT_BUDGET = 4000
_SESSION_TITLE_TIMEOUT_S = 100.0


def _first_user_text(tenant_id: str, sid: str) -> str:
    for turn in summarizable_turns(read_turns(tenant_id, sid)):
        if turn.get("role") == "user" and not turn.get("btw"):
            text = _turn_text(turn).strip()
            if text:
                return text
    return ""


def upgrade_session_title(tenant_id: str, sid: str) -> str:
    """Replace the first-words heuristic title with an LLM topic title.

    Runs blocking (subprocess) — call via ``asyncio.to_thread``. Returns the
    new title, or "" when nothing changed. Only ever overwrites a title that
    is still EXACTLY what ``_derive_auto_title`` produced from the first user
    turn: an operator rename (or a title set at creation) is never touched, and
    once upgraded the title no longer matches, so this is idempotent. A failed
    generation leaves the heuristic title, and the next turn retries.
    """
    sess = get_session(tenant_id, sid)
    if sess is None or not sess.title.strip():
        return ""
    first = _first_user_text(tenant_id, sid)
    if not first or sess.title != _derive_auto_title(first):
        return ""
    from .routes import voice as _voice  # noqa: PLC0415 — avoid import cycle at module load
    script = _voice._VOICE_SCRIPTS / "summarize.py"
    if not script.exists():
        return ""
    transcript = _voice._build_session_transcript(
        tenant_id, sid, budget=_SESSION_TITLE_TRANSCRIPT_BUDGET)
    if not transcript:
        return ""
    try:
        proc = _run_tree_safe(
            [sys.executable, str(script), "--title-mode",
             "--max-chars", str(_AUTO_TITLE_MAX_CHARS)],
            input=transcript, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_SESSION_TITLE_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    title = (proc.stdout or "").strip().splitlines()[0].strip() if proc.returncode == 0 and (proc.stdout or "").strip() else ""
    if not title:
        return ""
    # Re-read: the operator may have renamed the chat while the LLM ran.
    fresh = get_session(tenant_id, sid)
    if fresh is None or fresh.title != sess.title:
        return ""
    if not _update_meta(fresh, title=title[:_TITLE_MAX_CHARS]):
        return ""
    _audit_emit(fresh, "web.session_title_generated", title_chars=len(fresh.title))
    return fresh.title


async def _run_session_title_upgrade(tenant_id: str, sid: str) -> None:
    await asyncio.to_thread(upgrade_session_title, tenant_id, sid)


def _spawn_session_title_upgrade(sess: "WebChatSession") -> None:
    """Detached, best-effort title upgrade; never delays or breaks the turn."""
    key = (sess.tenant_id, sess.sid)
    if key in _SESSION_TITLE_INFLIGHT or len(_SESSION_TITLE_TASKS) >= 2:
        return
    coro = _run_session_title_upgrade(sess.tenant_id, sess.sid)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _SESSION_TITLE_TASKS.add(task)
    _SESSION_TITLE_INFLIGHT.add(key)

    def _done(t: "asyncio.Task[Any]") -> None:
        _SESSION_TITLE_TASKS.discard(t)
        _SESSION_TITLE_INFLIGHT.discard(key)
        if not t.cancelled() and t.exception() is not None:
            _log.warning("session title upgrade failed for %s:%s: %r",
                         sess.tenant_id, sess.sid, t.exception())

    task.add_done_callback(_done)


# ---------------------------------------------------------------------------
# ADR-0222 k=3 — native-arm-only DECISION collection (ship-dark, zero-cost)
# ---------------------------------------------------------------------------
#
# Separate from the expensive shadow sampler above: this runs NO LLM calls. It
# only records what the delegation heuristic decided (would-delegate y/n) and
# the outcome of the arm that ACTUALLY ran — native (rc, latency) — as an honest
# native-only counterfactual (ADR-0222's "wrong counterfactual" caveat: we can
# only measure the arm that ran, never fabricate the delegated one). The samples
# are content-free (no prompt/PII) and NEVER feed the 3-arm decision gate, so
# collecting them can never authorise defaulting TDE on. Gated ONLY by the
# ship-dark `tde_measurement_collection` flag (default off = no sample, turn
# byte-identical); no maintainer-only env guard, because a tiny JSONL append is
# not the metered-compute risk the shadow sampler is.

#: Strong refs to in-flight decision-collection tasks — a bare create_task()
#: result is only weakly held, so without this set a detached append can be GC'd
#: mid-flight. Kept separate from _MEASUREMENT_TASKS: a cheap append must not be
#: blocked by (nor block) an expensive in-flight shadow/TDE measurement.
_DECISION_TASKS: "set[asyncio.Task[Any]]" = set()


async def _run_decision_measurement(ctx: dict[str, Any]) -> None:
    """Body of one detached decision-collection append. Never raises."""
    try:
        from tde.tde_measurement import (  # noqa: PLC0415
            DecisionMeasurementRecorder,
            DecisionMeasurementSample,
            size_band_of,
        )
    except ImportError:
        _log.warning("decision measurement skipped: tde.tde_measurement unavailable",
                     exc_info=True)
        return

    try:
        prompt_chars = int(ctx["prompt_chars"])
        sample = DecisionMeasurementSample(
            task_id=ctx["task_id"],
            timestamp=time.time(),
            would_delegate=bool(ctx["would_delegate"]),
            observed_arm="native",
            native_rc=int(ctx["native_rc"]),
            native_latency_ms=int(ctx["native_latency_ms"]),
            prompt_chars=prompt_chars,
            size_band=size_band_of(prompt_chars),
            worker_engine_mode=str(ctx.get("worker_engine_mode", "native")),
        )
    except (KeyError, TypeError, ValueError):
        # A malformed ctx must never book a fabricated sample (fail-closed).
        _log.warning("decision measurement dropped: invalid sample fields",
                     exc_info=True)
        return

    await DecisionMeasurementRecorder(ctx["decision_log_path"]).record(sample)
    _log.info("ADR-0222 decision sample recorded for %s "
              "(would_delegate=%s, rc=%s, size_band=%s)",
              sample.task_id, sample.would_delegate, sample.native_rc,
              sample.size_band)


def _spawn_decision_measurement(ctx: dict[str, Any]) -> None:
    """Fire the decision append OFF the turn's critical path (best-effort).

    The user's native answer is already streamed + persisted by the time this
    runs; a process shutdown mid-append just loses the sample. Detached so a
    slow disk never delays the turn, and fully fail-closed so a recording fault
    can never break it.
    """
    coro = _run_decision_measurement(ctx)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        _log.warning("decision measurement not started: no running event loop")
        return
    _DECISION_TASKS.add(task)

    def _done(t: "asyncio.Task[Any]") -> None:
        _DECISION_TASKS.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            _log.warning("decision measurement failed for %s: %r",
                         ctx.get("task_id"), exc)

    task.add_done_callback(_done)


async def _stream_tde_turn(
    sess: "WebChatSession",
    task_text: str,
    tm: Any,
    task_id: str,
    *,
    os_audit: Any,
    audit_emit: Any,
    emit_completed: Any,
    os_model: str,
    resume: bool,
) -> AsyncIterator[dict[str, Any]]:
    """ADR-0214 — explicit TDE opt-in turn (`/use-engine tiered_delegation`).

    Runs the Tiered Delegation Engine: one REAL InitialAnalysis LM call,
    then parallel step execution with three-gate delegation (L34 → budget →
    loss) via SubprocessWorkerIPC. Yields the same event shapes as the other
    turn paths, plus the `engine` event that feeds the per-turn badge.

    Reached two ways, BOTH only while the operator selected `worker_engine:
    tde` in Settings → Worker Engine: the explicit `/use-engine
    tiered_delegation` opt-in (the original ADR-0214 canary path), and the
    ADR-0114 auto-delegation branch (`_worker_engine_target`; /delegate and
    big-data shapes still go to ACS, and an unavailable engine or exhausted
    pool degrades to the direct OS-turn). The default mode is `native`, which
    never reaches this function.

    Attribution note: the ADR-0171 engine span emitted via os_audit
    ("os_turn.started") is attributed to the configured OS engine — which is
    accurate for the ADR-0213 context-sync `claude -p` call this turn makes;
    the TDE execution itself is attributed via the task event
    (engine="tiered_delegation") and the tde.* audit chain.
    """
    import types as _types

    tm.record_event(task_id, {
        "event": "task.started", "engine": "tiered_delegation",
        "turn": sess.turn_count,
    })
    os_audit("os_turn.started", {"model": "tde/helper"})

    rc = 1
    final = ""
    # ok / _tde_bare_output are read by the ADR-0222 measurement hook AFTER the
    # try block. Both are only assigned on the success path, so without these
    # initialisers an exception inside the TDE block left `ok` unbound and the
    # hook's own guard (`and ok`) raised UnboundLocalError OUTSIDE the try that
    # was meant to contain measurement failures — turning a failed TDE turn into
    # a crashed generator whenever the measurement flag was on.
    ok = False
    #: TDE answer WITHOUT the UI engine badge. The badge is display chrome; the
    #: judge must score model content only, or it reads the badge as a quality
    #: difference the TDE arm never actually incurred.
    _tde_bare_output = ""
    #: Populated inside the try only when this turn is selected for ADR-0222
    #: sampling; stays None otherwise (and on every failure path).
    _measure_ctx: "dict[str, Any] | None" = None
    # Unique run id — second-granularity time.time() collides across
    # concurrent sessions (round-2 finding).
    run_id = f"tde-{int(time.time())}-{secrets.token_hex(4)}"

    def _close_books(rc_val: int, *, reason: "str | None" = None,
                     error: "str | None" = None) -> None:
        """Pair os_turn.started/task.started exactly once (round-3: every
        yield is a cancellation window — books must close BEFORE yields)."""
        kw: dict[str, Any] = {"tde_run_id": run_id}
        if reason:
            kw["reason"] = reason
        audit_emit(sess, "web.turn.completed", rc=rc_val,
                   result_chars=len(final), usage=None, **kw)
        ev: dict[str, Any] = {
            "event": "task.completed" if rc_val == 0 else "task.failed",
            "exit_code": rc_val,
        }
        if error:
            ev["error"] = error
        else:
            ev["summary"] = f"TDE run {run_id}: {len(final)} chars output"
        tm.record_event(task_id, ev)
        emit_completed(rc_val)

    books_closed = False
    _reply_persisted = False
    try:
        # tde_run_id (ADR-0214 audit-graph endpoint): the frontend has no other
        # way to learn this turn's correlation id — it never appears as a
        # structured field elsewhere, only buried in the free-text summary of
        # the closing task.completed event. Stamping it on the "engine" event
        # lets chat-registry.ts's existing engine-stamping case attach it to
        # the ChatMessage so the Audit panel's TDE Graph tab can find it.
        yield {"type": "engine", "engine": "tiered_delegation",
               "label": "TDE (Tiered Delegation Engine)", "tde_run_id": run_id}
        yield {"type": "delta",
               "text": "⚙ Tiered Delegation Engine started — "
                       "running the initial analysis…\n"}

        # orchestration dir → sys.path (repo-relative pattern, bridges/shared)
        _orch = Path(__file__).resolve().parents[3] / "corvin_operator" / "orchestration"
        if _orch.is_dir() and str(_orch) not in sys.path:
            sys.path.insert(0, str(_orch))

        # Import pre-check BEFORE spending anything: on a wheel install
        # without the orchestration tree, fail the turn cleanly and skip the
        # context-sync subprocess (syncing a known-dead error would cost a
        # real `claude -p`).
        try:
            from tde.analysis_runner import run_initial_analysis_sync  # noqa: PLC0415
            from tde.engine_registry import EngineRegistry  # noqa: PLC0415
            from tde.send_integration import SendIntegration  # noqa: PLC0415
            from tde.worker_ipc import ProcHolder  # noqa: PLC0415
        except ImportError as _imp_err:
            # Robust degrade (TDE_ROBUST_USABLE_PLAN Step 1): the orchestration
            # tree is missing (wheel install without it). Do NOT surface an
            # error and do NOT close ANY books here — emit only the degrade
            # sentinel and return. The native Claude Code OS-turn the caller
            # falls through to owns os_turn.completed + web.turn.completed with
            # the REAL rc; the ADR-0171 os-span START (3809, attributed to
            # _os_engine, not TDE) is idempotently closed there. Calling
            # _close_books/emit_completed here would seal that span with rc=1 and
            # the native emit_completed (nonlocal-guarded) would no-op → wrong
            # span status + a duplicate web.turn.completed. (Pre-dispatch
            # _tde_available() already probes imports, so this is the rare
            # TOCTOU case.)
            _log.info("ADR-0222/TDE: modules unavailable (%s) — degrading to "
                      "native OS-turn", _imp_err)
            yield {"type": "_tde_degraded", "reason": "import"}
            return

        # Round-4 finding: unlike the ADR-0213 context-sync call below
        # (_ContextSyncProcHolder), this subprocess had no cancellation
        # holder — a client disconnect mid-analysis left the `claude -p`
        # one-shot running for up to _ANALYSIS_TIMEOUT_S (180s) after the
        # turn already ended. Killed from the outer except below.
        _analysis_holder = ProcHolder()
        # k=8: initialized BEFORE the try — the failure branches below (analysis
        # timeout, CLI missing, malformed plan) reach _append_turn(...,
        # tde_progress=tde_progress_dict) too; binding it inside the try made
        # every degraded TDE turn die with UnboundLocalError instead of
        # persisting the assistant turn (adversarial review 2026-07-24).
        tde_progress_dict: dict[str, Any] | None = None
        try:
            context: dict[str, Any] = {
                "statement": {"task": task_text},
                "task_text": task_text,
            }
            analysis = await asyncio.to_thread(
                run_initial_analysis_sync, task_text, context,
                proc_holder=_analysis_holder,
            )
            plan = analysis.global_plan
            yield {"type": "delta", "text": (
                f"⚙ Analyse: {analysis.classification.task_type} / "
                f"{analysis.classification.complexity} — {len(plan.steps)} Steps, "
                f"parallele Ausführung startet…\n"
            )}

            integration = SendIntegration(
                registry=EngineRegistry(real_ipc=True),
                # ADR-0215 F4: scope this turn's loss-tracker evidence to
                # this (tenant, session) — was previously a single
                # process-wide singleton shared (and silently mixed) across
                # every concurrent tenant/session.
                session_key=f"{sess.tenant_id}:{sess.sid}",
                # ADR-0007: stamp every tde.* chain event with the
                # authenticated tenant so the audit-graph endpoint can scope
                # runs per tenant (adversarial review 2026-07-24).
                tenant_id=sess.tenant_id,
            )
            engine_name, result = await integration.select_engine_and_execute(
                "/use-engine tiered_delegation\n" + task_text, context, analysis,
                run_id=run_id,
            )

            summary = result.get("summary") or {}
            selection = result.get("engine_selection") or {}

            # TDE-Progress: Emit structured progress summary (mirrors ACS's worker-completion tracking).
            # Frontend uses this for decision-tree visualization in audit panel + inline badge.
            succeeded = summary.get('succeeded', 0)
            step_count = summary.get('step_count', 0)
            delegated = summary.get('delegated', 0)
            local_count = summary.get('local', 0)
            l34_forced = selection.get("l34_forced", False)

            # k=8: Construct TdeProgress for backend persistence (ADR-0214).
            # Will be attached to ChatMessage via _append_turn so audit graph survives reload.
            tde_progress_dict = {
                "run_id": run_id,
                "total_steps": step_count,
                "completed_steps": succeeded,
                "delegated_count": delegated,
                "local_count": local_count,
                "l34_forced": l34_forced,
                "latency_delta_pct": summary.get("latency_delta_pct"),
                "token_savings_pct": summary.get("token_savings_pct"),
                "token_usage_instrumented": summary.get("token_usage_instrumented", False),
                # ADR-0219 R2: surface the REAL token numbers the engine now
                # measures (ADR-0218 Phase 0 + R1 local/delegated split). None on
                # an un-instrumented run; the panel shows them only when present.
                "total_tokens": summary.get("total_tokens"),
                "tokens_delegated": summary.get("tokens_delegated"),
                "tokens_local": summary.get("tokens_local"),
                "tokens_by_model": summary.get("tokens_by_model"),
                "tokens_by_kind": summary.get("tokens_by_kind"),
                "cost_usd": summary.get("cost_usd"),
                # ADR-0216 badge fields (2026-07-24 round-4 review): the badge's
                # quota + classification lines were dead because these were never
                # forwarded from summary. quota_* are None on an unmetered run;
                # the badge omits the chip when quota_limit is None.
                "quota_used_today": summary.get("quota_used_today"),
                "quota_limit": summary.get("quota_limit"),
                "task_type": summary.get("task_type"),
                "complexity": summary.get("complexity"),
            }

            # GDPR Art. 30 Audit: Log L34 gate decision (compliance-load-bearing
            # per CLAUDE.md). Required whether delegation happened or not — the
            # gate decision is itself auditable. Emitted via tde_audit (the
            # HASH-CHAINED canonical path), NOT audit_emit: the latter writes a
            # separate, unchained per-tenant web log, which violated the
            # "every audit event must hash-chain" baseline (adversarial review
            # 2026-07-24). Key names must be in tde_audit._ALLOWED_KEYS —
            # delegated_count/local_count/l34_forced are; bare delegated/local
            # would be silently scrubbed.
            try:
                from tde import tde_audit as _tde_audit  # noqa: PLC0415
                _tde_audit.emit("l34_prescan",
                                l34_forced=l34_forced,
                                delegated_count=delegated,
                                local_count=local_count,
                                tde_run_id=run_id,
                                tenant_id=sess.tenant_id)
            except Exception:  # noqa: BLE001 — audit is best-effort by contract
                _log.warning("tde.l34_prescan audit emit failed", exc_info=True)

            if step_count > 0:
                # ADR-0215 (2026-07-24): completes the "TODO: TDE-Engine must
                # calculate actual savings" note from commit fcb6aaf, which
                # removed a `token_savings_pct` field that was always 0 (no
                # real token-usage instrumentation exists — worker_ipc.
                # run_one_shot uses --output-format text, not json). Rather
                # than re-add a fabricated token number, this surfaces what
                # tde_engine._summarize() now genuinely measures: real
                # wall-clock latency, delegated vs. local. `token_savings_pct`
                # stays explicitly None (never a silently-defaulted 0 that
                # looks like a real measurement) until real token
                # instrumentation lands.
                yield {"type": "engine_progress",
                       "engine": "tiered_delegation",
                       "run_id": run_id,
                       "total_steps": step_count,
                       "completed_steps": succeeded,
                       "delegated_count": delegated,
                       "local_count": local_count,
                       "l34_forced": l34_forced,
                       "latency_delta_pct": summary.get("latency_delta_pct"),
                       "token_savings_pct": summary.get("token_savings_pct"),
                       "token_usage_instrumented": summary.get("token_usage_instrumented", False),
                       # ADR-0219 R2: real token numbers (see the persisted dict above).
                       "total_tokens": summary.get("total_tokens"),
                       "tokens_delegated": summary.get("tokens_delegated"),
                       "tokens_local": summary.get("tokens_local"),
                       "tokens_by_model": summary.get("tokens_by_model"),
                       "tokens_by_kind": summary.get("tokens_by_kind"),
                       "cost_usd": summary.get("cost_usd"),
                       "quota_used_today": summary.get("quota_used_today"),
                       "quota_limit": summary.get("quota_limit"),
                       "task_type": summary.get("task_type"),
                       "complexity": summary.get("complexity")}

            if engine_name != "tiered_delegation":
                # Round-4 finding: the FIRST "engine" stream event above is
                # emitted before anything ran and is hardcoded to
                # "tiered_delegation" (this whole function only runs for the
                # explicit opt-in). When L34's prescan forces claude_code
                # (selection["l34_forced"]), the turn actually executed
                # entirely locally — a consumer that keys off the structured
                # `engine` event (the documented purpose of this event, per
                # the per-turn engine badge) rather than the German badge
                # text kept showing "tiered_delegation" for a turn that never
                # delegated anything. Emit a corrective event with the engine
                # that actually ran.
                yield {"type": "engine", "engine": engine_name,
                       "label": f"{engine_name} (L34-Pre-Gate erzwungen)"
                                if selection.get("l34_forced") else engine_name,
                       "tde_run_id": run_id}
            # Peek/charge TOCTOU (2026-07-24 round-5 review): the auto-route's
            # non-charging `_tde_quota_peek_ok` can pass, then a parallel channel
            # consumes the last shared-pool unit before this run's authoritative
            # charge — TDE returns reason="quota_exhausted". Surface the SAME
            # friendly upgrade notice the ACS branch shows instead of the raw
            # "compute_units_per_day exceeded" error, honouring the ADR-0201
            # "quota degrades, never hard-fails" invariant on the TDE path too.
            if result.get("reason") == "quota_exhausted":
                # Robust degrade (TDE_ROBUST_USABLE_PLAN Step 1): shared compute
                # pool exhausted mid-run (peek/charge TOCTOU). Instead of ending
                # the turn with an upgrade notice, degrade to the native Claude
                # Code OS-turn — which is NOT metered against the pool — so the
                # user still gets an answer. The caller shows the correct
                # shared-pool notice for reason="quota" before running native.
                # Emit NOTHING to audit here (see the ImportError branch above):
                # the native path owns the single os-span close + the single
                # web.turn.completed with the real rc.
                _log.info("ADR-0222/TDE: shared pool exhausted mid-run — "
                          "degrading to native OS-turn")
                yield {"type": "_tde_degraded", "reason": "quota"}
                return
            parts: list[str] = []
            for r in result.get("results", []) or []:
                out = getattr(r, "output", None)
                if getattr(r, "success", False) and out:
                    parts.append(str(out))
            final = ("\n\n".join(parts)).strip() or str(result.get("error") or "")
            ok = bool(result.get("success"))
            rc = 0 if ok else 1
            _tde_bare_output = final  # capture BEFORE the badge is appended

            badge = (
                f"\n\n—\n⚙ Engine: {engine_name} · Steps: "
                f"{summary.get('succeeded', 0)}/{summary.get('step_count', 0)} ok · "
                f"delegiert: {summary.get('delegated', 0)} · lokal: "
                f"{summary.get('local', 0)}"
            )
            if selection.get("l34_forced"):
                badge += " · L34-Pre-Gate: Delegation blockiert (claude_code erzwungen)"
            final = (final + badge).strip()

            # ADR-0222 Phase 2 (k=5): capture the measurement inputs HERE, where
            # summary/selection/os_model are all bound, so the sampler itself can
            # be started safely after the try block. `total_tokens` is the REAL
            # instrumented figure (ADR-0219 R1) and is None on an uninstrumented
            # run — the orchestrator drops such samples rather than booking a zero
            # that would read as 100% savings. The k=4 hook read result["usage"],
            # a key that does not exist on this result, so EVERY sample it could
            # have produced carried tde_tokens=0.
            # PARTIAL instrumentation must not be measured. summary["total_tokens"]
            # sums ONLY the steps that returned a usage block
            # (instrumented_step_count), so on a run where some steps reported
            # usage and others did not, it is an UNDER-count of what TDE actually
            # spent — biasing every savings figure in TDE's own favour, which is
            # the exact class of fabricated evidence ADR-0222 exists to prevent.
            # Requiring full coverage keeps the comparison honest; the run is
            # simply not sampled otherwise.
            _steps_total = summary.get("step_count") or 0
            _steps_instrumented = summary.get("instrumented_step_count") or 0
            _fully_instrumented = (_steps_total > 0
                                   and _steps_instrumented == _steps_total)
            if ok and _measurement_should_sample() and not _fully_instrumented:
                # Logged, never silent: an operator watching a measurement week
                # produce no samples must be able to see WHY, rather than
                # concluding the sampler is broken.
                _log.info(
                    "ADR-0222: not sampling %s — only %d/%d TDE steps were "
                    "token-instrumented, so total_tokens would under-count",
                    run_id, _steps_instrumented, _steps_total)
            if ok and _fully_instrumented and _measurement_should_sample():
                _measure_ctx = {
                    "task_id": run_id,
                    "task_text": task_text,
                    "tde_tokens": summary.get("total_tokens"),
                    "tde_output": _tde_bare_output,
                    "task_complexity": summary.get("complexity"),
                    "user_model": os_model,
                    "workload_type": summary.get("task_type"),
                    # No per-turn confidence is threaded through the TDE path;
                    # None makes the tier baseline fall back to the user's model
                    # (net savings 0 — the honest conservative reading, per
                    # whole_task_tier_baseline's documented limitation).
                    "confidence": None,
                }
        except Exception as e:  # noqa: BLE001 — degrade, never crash the socket
            # Robust degrade (TDE_ROBUST_USABLE_PLAN Step 1): an in-flight TDE
            # failure (analysis timeout, worker IPC, malformed plan) BEFORE any
            # real content was streamed — the first content yield is below
            # (final delta), everything above it is progress chrome only. Fall
            # through to the native Claude Code OS-turn instead of surfacing
            # "TDE-Turn fehlgeschlagen". Emit NOTHING to audit (see ImportError
            # branch): the native path owns the single os-span close + the
            # single web.turn.completed with the real rc. Post-success guard: if
            # TDE already produced a good answer (final set, rc 0) and the
            # exception is in the measurement-setup tail, KEEP the answer rather
            # than throwing away a completed TDE turn for a native re-run.
            if final and rc == 0:
                _log.warning("ADR-0222/TDE: post-success exception (%r) — "
                             "keeping the completed TDE answer", e)
                # fall through to the normal close/persist/yield below
            else:
                _log.warning("ADR-0222/TDE: in-flight failure (%r) — degrading "
                             "to native OS-turn", e)
                yield {"type": "_tde_degraded", "reason": "runtime"}
                return

        # Bookkeeping BEFORE the result yields: a disconnect on any yield
        # below must not leave the task RUNNING / audit unpaired.
        _close_books(rc)
        books_closed = True

        # Persist the assistant turn BEFORE the result yields too (2026-07-24
        # round-5 review, Area #5): _close_books already marked the task
        # completed, so a cancel on either yield below must not leave a
        # completed task with no persisted reply. Guarded by _reply_persisted
        # so the post-try block does not double-append.
        _append_turn(sess, "assistant", [{"kind": "text", "text": final}],
                     tde_progress=tde_progress_dict)
        _reply_persisted = True

        yield {"type": "delta", "text": "\n" + final + "\n"}
        yield {"type": "result", "text": final, "usage": None}
    except (asyncio.CancelledError, GeneratorExit):
        # Client disconnect / server shutdown mid-TDE: close the audit pair
        # before propagating (os_turn.started must not stay unmatched —
        # mirrors the ACS path). The InitialAnalysis one-shot is
        # killed explicitly (round-4 finding, see _analysis_holder above);
        # the per-step delegated/local worker one-shots inside
        # select_engine_and_execute() are still only bounded by their own
        # timeouts + process-group kill (run_one_shot) — killing those on
        # mid-batch cancellation is a larger, tracked follow-up (would need
        # holder plumbing through AdaptiveDelegationExecutor's parallel
        # batches, not a single subprocess).
        try:
            _analysis_holder.kill()  # no-op if never started / already done
        except NameError:
            pass
        if not books_closed:
            audit_emit(sess, "web.turn.cancelled", tde_run_id=run_id)
            tm.record_event(task_id, {"event": "task.failed", "exit_code": -1,
                                      "error": "cancelled mid-TDE"})
            emit_completed(-1)
        raise

    # The reply is normally already persisted before the result yields (Area #5
    # above); this is the fallback for any path that reached here without
    # setting _reply_persisted. k=8: tdeProgress attached for backend
    # persistence so the audit graph survives reload.
    if not _reply_persisted:
        _append_turn(sess, "assistant", [{"kind": "text", "text": final}],
                     tde_progress=tde_progress_dict)

    # ADR-0213 context-sync: advance the claude CLI transcript so the next
    # `--continue` sees this turn. Run it ONLY for a successful turn (rc == 0):
    # a failed / quota-denied TDE turn produced no assistant content worth
    # carrying forward, and the sync is a real `claude -p --continue` on the
    # EXPENSIVE user OS model (Opus/Sonnet) that is NOT metered against the
    # compute pool — spending it on a dead turn is pure waste (2026-07-24
    # review, Area #2; mirrors the import-failure path that already skips it).
    # Behind the `acs_context_sync` feature flag (ships dark). Off = the
    # pre-ADR-0213 behavior: no extra `claude -p` replay, `_sync_ok` stays
    # False, and the C1 fallback below deliberately does NOT advance
    # turn_count — so the next `--continue` never resumes a transcript that
    # never recorded this delegation. Quiet degrade, not an error.
    _sync_ok = False
    if rc == 0 and _feature_flags.is_enabled("acs_context_sync", sess.tenant_id):
        _shim = _types.SimpleNamespace(
            summary=final[:_CONTEXT_SYNC_RESULT_CAP],
            final_output=None, error=None, status="completed",
        )
        _sync_holder = _ContextSyncProcHolder()
        try:
            _sync_ok = await asyncio.to_thread(
                _sync_acs_result_to_transcript, sess, _shim, run_id,
                task_text, model=os_model, resume=resume,
                proc_holder=_sync_holder,
                engine_label="the Tiered Delegation Engine (TDE)",
            )
        except (asyncio.CancelledError, GeneratorExit):
            _sync_holder.kill()
            raise
        except Exception:  # noqa: BLE001 — best-effort, C1 fallback below
            _sync_ok = False
        os_audit("os_turn.context_sync", {"delegated_run_id": run_id, "synced": _sync_ok})
    touch(sess, increment_turn=_sync_ok)

    # ADR-0222 Phase 2 (k=5): start the measurement-week sampler LAST — after the
    # answer is streamed, after it is persisted, and after the ADR-0213
    # context-sync has finished. Placed here rather than earlier because the
    # context-sync is itself an awaited `claude -p --continue` on the expensive
    # user model: starting the sampler before it would put two baseline turns in
    # flight alongside it, and the CLI/rate-limit contention would land in the
    # very token and latency numbers being measured — the same contention noise
    # that made the baselines sequential in the first place.
    #
    # Unreachable on the cancellation path (that branch re-raises above), so a
    # disconnected client never pays for two baseline turns.
    if _measure_ctx is not None:
        _spawn_tde_measurement(_measure_ctx)

    yield {"type": "done"}


def _emit_execution_context_event(
    exec_ctx: Any,  # ExecutionContext | None
    turn_id: str,
    sess: WebChatSession,
) -> None:
    """Emit execution context audit event — L16 compliance (ADR-0248, Phase 2b).

    This is a best-effort helper: if execution context is unavailable or emit
    fails, no exception propagates to the caller (fail-closed). The audit chain
    uses flock-protected write_event, so concurrent sessions are safe.

    Args:
        exec_ctx: ExecutionContext object (can be None for graceful degradation)
        turn_id: Unique turn identifier (e.g., "ot_<random>")
        sess: WebChatSession with tenant_id, chat_key, turn_count
    """
    if not exec_ctx:
        return  # No context available; fail gracefully
    try:
        ctx_dict = exec_ctx.to_dict() if hasattr(exec_ctx, 'to_dict') else {}
        if not ctx_dict:
            return  # Empty context; nothing to emit
        _console_audit.execution_context(
            turn_id=turn_id,
            session_id=sess.chat_key,
            tenant_id=sess.tenant_id,
            engine_id=ctx_dict.get("engine_id", "unknown"),
            model_source=ctx_dict.get("model_source", "unknown"),
            model_name=ctx_dict.get("model_name", ""),
            delegation_mode=ctx_dict.get("delegation_mode", "native"),
            duration_ms=ctx_dict.get("duration_ms", 0),
            exit_code=ctx_dict.get("exit_code", 0),
            acs_run_id=ctx_dict.get("acs_run_id"),
            tde_router_decision=ctx_dict.get("tde_router_decision"),
            tokens_input=ctx_dict.get("tokens_input"),
            tokens_output=ctx_dict.get("tokens_output"),
            tool_calls_count=ctx_dict.get("tool_calls_count", 0),
            started_at=ctx_dict.get("started_at"),
            completed_at=ctx_dict.get("completed_at"),
            turn_number=sess.turn_count,
        )
    except Exception:  # noqa: BLE001 — fail-closed: audit failure doesn't break the turn
        pass


def _finalize_in_flight_task(sess: WebChatSession) -> str | None:
    """Write a terminal event for the in-flight task if it never got one.

    ADR-0080's quota counter reads ``status`` out of the on-disk task meta, and
    nothing reconciles that field against reality: a task only leaves ``running``
    when some code path records a terminal event. Every ORDINARY exit of
    ``_stream_turn_impl`` does (task.completed / task.failed, ~25 call sites) —
    but an INTERRUPTED turn did not. The impl catches
    ``(CancelledError, GeneratorExit)`` in three places, and each one emits the
    paired ADR-0171 audit end and re-raises without touching the task lifecycle;
    an interruption earlier than that (pre-spawn gates, model resolution, context
    build) reached no handler at all. So a client that vanished mid-turn — a
    browser refresh, a closed tab, a dropped WiFi link — left the task ``running``
    forever, and the FIFTH one reached ``max_concurrent=5`` and made every further
    turn on that chat raise ``QuotaExceededError`` permanently. Measured
    2026-09-21: one mid-turn disconnect, then ``running=1`` at t+30s with the event
    log holding only ``['task.created', 'task.started']``.

    The ADR-0232 boot sweep (``corvin_plugins.bootstrap._reap_stale_tasks``) cleans
    such orphans up, but only at boot — which is the wrong half of the problem: the
    console here keeps running for days, so the leak accumulates while nothing
    sweeps. This is the producer-side other half.

    Two properties are load-bearing:

    * **Idempotent by status, not by bookkeeping.** It writes only while the task
      is still ``running``/``pending``, so the ~25 normal terminal writes are never
      followed by a second one (which would double-count the turn and re-emit its
      ADR-0314 outcome). That check is the whole safety argument — deliberately NOT
      a "did we already finalize" flag, which would drift from the meta it guards.
    * **No pid liveness probe here, unlike the boot sweep.** The sweep infers from
      outside that a turn is over and needs ``_task_pid_alive`` to avoid finalizing
      a reparented engine that is still streaming (incident 2026-06-17). This runs
      *because* the generator is closing: the consumer is gone, the impl's own
      ``finally`` has already killed the subprocess, and no further event can ever
      be written to this task. There is nothing live to false-positive on.

    Fully synchronous on purpose: it runs inside a ``finally`` during cancellation,
    where any ``await`` would immediately re-raise ``CancelledError`` and skip the
    write. Best-effort — a chat turn must never fail because its bookkeeping did.

    Returns the finalized task_id, or None when there was nothing to finalize.
    """
    slot, sess.in_flight_task = sess.in_flight_task, None
    answered, sess.in_flight_answered = sess.in_flight_answered, ""
    if slot is None:
        return None
    tasks_dir, task_id = slot
    try:
        tm = _task_manager.TaskManager(tasks_dir)
        task = tm.get_task(task_id)
        if task is None or task.status not in (
            _task_manager.TaskStatus.RUNNING, _task_manager.TaskStatus.PENDING
        ):
            return None
        # PLAN-0958 P5. An OPERATOR stop is final: task.cancelled, no notice, never
        # resumed (ADR-2236 D14). Anything else that closed the turn - the detached-turn
        # watchdog, a shutdown cancel, a vanished consumer - is a system cut-off:
        # task.interrupted (resumable, not terminal) and the user is told. record_event()
        # maps cancelled to a terminal status (freeing the quota) and emits NO ADR-0314
        # outcome - an abandoned turn is not a signal about whether the engine did well.
        why = _take_cancel_reason(sess.tenant_id, sess.sid)
        if why == "operator":
            tm.record_event(
                task_id,
                {"event": "task.cancelled", "reason": "operator_cancel"},
                reason="turn cancelled by the operator",
                tenant_id=sess.tenant_id,
            )
            _log.info("finalized task %s (chat=%s) as cancelled by the operator", task_id, sess.chat_key)
            return task_id
        reason_code = why or "turn_closed_without_terminal_event"
        if answered:
            # The answer was delivered before the cut (the cancel path persisted it).
            # No signal exit code: turn_recovery.is_restart_kill reads only a C1 exit
            # as "re-run after the restart", and re-running a request whose answer
            # exists repeats the answer. Background children that were still open
            # did NOT continue — say so (C9 "does NOT continue on its own"); a turn
            # whose closing result was out lost nothing and gets no notice.
            reason_code = f"{reason_code}_after_answer"
        tm.record_event(
            task_id,
            # A host shutdown is a signal exit for turn_recovery.is_restart_kill
            # (classify_failure: RESTART_EXIT_CODES → C1): a turn that produced
            # no output is re-run after the restart, exactly like a reaped orphan.
            {"event": "task.interrupted", "reason": reason_code,
             "exit_code": -1 if (reason_code == "shutdown" and not answered) else None},
            reason="turn interrupted before any terminal event",
            tenant_id=sess.tenant_id,
        )
        # A host shutdown posts no notice here: the streamed text (if any) ends with
        # "[answer cancelled here]", and turn recovery at the next start posts its own
        # "interrupted by a service restart … continues automatically" when it re-runs
        # the turn. A C9 "does NOT continue on its own" right before that contradicted it
        # (measured 2026-10-21).
        if answered == "children_open" or (reason_code != "shutdown" and not answered):
            _notify_system_interruption(sess, tm, task_id, reason_code)
    except Exception:  # noqa: BLE001 — bookkeeping must never break a turn
        _log.debug("could not finalize in-flight task %s", task_id, exc_info=True)
        return None
    _log.info(
        "finalized interrupted task %s (chat=%s) as interrupted (%s) — quota freed",
        task_id, sess.chat_key, reason_code,
    )
    return task_id


def _notify_system_interruption(sess: WebChatSession, tm: Any, task_id: str, reason_code: str) -> None:
    """Tell the user a turn was cut off by the system and does NOT resume on its own (PLAN-0958 P5).
    A detached turn that hit its time limit is class C4; any other unexplained close is C9.
    Best-effort and synchronous (runs inside a cancellation); never raises."""
    try:
        from . import task_notices
        task = tm.get_task(task_id)
        instruction = str((getattr(task, "input", None) or {}).get("instruction") or "")
        task_notices.emit(
            sess, "needs_user", task_id=task_id,
            # C1 = a service restart (cut-off background work after the answer,
            # round 2); C4 = the detached-turn time limit; anything else is C9.
            failure_class=("C4" if reason_code == "detached_timeout"
                           else "C1" if reason_code.startswith("shutdown") else "C9"),
            instruction=instruction, attempt=0, max_attempts=0,
        )
    except Exception:  # noqa: BLE001
        _log.debug("could not notify interruption of %s", task_id, exc_info=True)


async def _turn_commit_begin(sess: "WebChatSession") -> "tuple[str, dict[str, Any]] | None":
    """Snapshot of the attached project's repository before a turn, or None (no project attached, assistant read-only, no usable
    repository). Never raises: committing is a convenience that must not touch the turn."""
    try:
        from core.projects import attachment as _pa  # noqa: PLC0415
        from . import projects_service as _svc  # noqa: PLC0415
        pid = _pa.attached(sess.tenant_id, sess.sid)
        if not pid:
            return None
        snap = await asyncio.to_thread(_svc.autosave_begin, sess.tenant_id, pid, write_only=True)
        # registered here, on the loop, with no await after the snapshot: a turn cancelled during the snapshot never registers
        joined = _svc.autosave_join(sess.tenant_id, pid, snap)
        return (pid, joined) if joined else None
    except Exception:  # noqa: BLE001
        _log.info("turn commit: snapshot skipped", exc_info=True)
        return None


async def _turn_commit_finish(sess: "WebChatSession", pending: "tuple[str, dict[str, Any]] | None") -> None:
    """Commit the files the turn wrote into the project (and only those: the person's own edits stay untouched). Shielded, so a
    cancelled turn still gets its files committed; the cancellation is re-raised after."""
    if pending is None:
        return
    pid, snap = pending
    title = " ".join(str(sess.title or "chat").split())[:60] or "chat"
    try:
        from . import projects_service as _svc  # noqa: PLC0415
        await asyncio.shield(asyncio.to_thread(
            _svc.autosave_finish, sess.tenant_id, pid, snap, f'chat "{title}"', "chat"))
    except asyncio.CancelledError:
        raise                       # the shielded thread still finishes and releases the project's counter itself
    except Exception:  # noqa: BLE001 - e.g. the executor is gone: the thread never ran, so release the counter here
        _log.info("turn commit: not committed", exc_info=True)
        try:
            _svc.autosave_abandon(sess.tenant_id, pid, snap)
        except Exception:  # noqa: BLE001
            pass


async def stream_turn(
    sess: WebChatSession,
    prompt: str,
    *,
    sid_fingerprint: str = "",
    recovery: dict[str, Any] | None = None,
    route_phase: object | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Public entry point: ``_stream_turn_impl`` plus a guaranteed task finalizer.

    ``route_phase`` — the L5 phase decision the WebSocket engine guard already used
    for this turn (:func:`turn_phase_decision`); the turn routes on the same one.

    ``recovery`` (``turn_recovery``, BGT-15): ``{"attempt": n, "of_turn": <task_id>}`` marks
    this turn as the automatic re-run of a request a host restart cut off. ``prompt`` is then
    the request AS THE USER TYPED IT - it is what the chat log, the task log and the session
    ledger record, with the marker beside it - and only the engine receives
    ``turn_recovery.PROMPT_PREFIX`` in front of it. Until 2026-10-21 the caller passed the
    prefixed prompt and it was stored, and re-supplied, as the user's own words.

    The only reason this wrapper exists is the ``finally`` below. The impl is a
    ~2200-line async generator with ~25 terminal-event call sites, and the one
    thing none of them can cover is the generator being CLOSED rather than run to
    completion. ``contextlib.aclosing`` around the impl makes that close
    deterministic (a bare ``async for`` delegation would leave it to the garbage
    collector, so the finalizer could run before the impl's own cleanup) and
    orders it first, so a terminal event the impl still manages to write wins over
    ours. See ``_finalize_in_flight_task`` for why this is not solved by the boot
    sweep.
    """
    sess.in_flight_task = None
    sess.attachment_parts = "unset"
    sess._in_turn = True
    _btw_turn_opened(sess.chat_key)
    # ADR-2343 (amended, ADR-2345): what the assistant writes into the attached project during this turn is committed when the turn ends.
    # The snapshot is taken INSIDE the try below: a turn cancelled while it runs must still reset the turn state in the finally.
    _turn_commit = None
    # CONCEPT-0128 / ADR-2320: the project explorer sees this turn. Resolved ONCE here; every call below swallows its own errors,
    # so the explorer can never break a turn. The finish is published exactly once, in the `finally`, even when the generator is closed.
    try:
        from core.projects import activity as _activity  # noqa: PLC0415
        sess.activity_turn = _activity.tracker_for(sess.tenant_id, sess.sid, sess.title)
        if sess.activity_turn is not None:
            sess.activity_turn.start()
    except Exception:  # noqa: BLE001
        sess.activity_turn = None
    try:
        _turn_commit = await _turn_commit_begin(sess)
        async with contextlib.aclosing(
            _stream_turn_impl(sess, prompt, sid_fingerprint=sid_fingerprint, recovery=recovery,
                              route_phase=route_phase)
        ) as gen:
            async for event in gen:
                _at = sess.activity_turn
                if _at is not None and event.get("type") in ("done", "error"):
                    _at.reason = "done" if event.get("type") == "done" else "error"
                if event.get("type") == "done":
                    # CONCEPT-0107: a note still queued is undelivered — say so
                    # before `done`, so the client's reconcile reads the record.
                    for _ev in _btw_drain_undelivered(sess):
                        yield _ev
                yield event
    finally:
        try:
            # Before the turn is closed: the next turn of this chat waits for the chat's turn lock, which is held until this generator
            # ends, so it never snapshots while this commit runs. A second cancel while it runs must not skip the close below, hence
            # the nested try: the close always runs.
            await _turn_commit_finish(sess, _turn_commit)
        finally:
            try:
                if sess.activity_turn is not None:
                    sess.activity_turn.finish()
            finally:
                sess.activity_turn = None
                sess.attachment_parts = "unset"
                sess._in_turn = False
            _btw_drain_undelivered(sess)   # abnormal exit: record, nobody to tell
            _btw_turn_closed(sess.chat_key)
            slot = sess.in_flight_task  # read BEFORE the finalizer clears it
            _finalize_in_flight_task(sess)
            _on_turn_closed(sess, slot)


async def _stream_turn_impl(
    sess: WebChatSession,
    prompt: str,
    *,
    sid_fingerprint: str = "",
    recovery: dict[str, Any] | None = None,
    route_phase: object | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run one turn against claude and yield normalised events.

    ``sid_fingerprint`` (the caller's login SessionRecord.sid_fingerprint, when
    known) is used ONLY to mint the ADR-0193 internal browser-tool token below
    — it never gates or scopes anything about the turn itself.

    Yielded shapes:
      {type: "delta",    text: str}
      {type: "tool_use", name: str, input: dict, id?: str}   # id: Edit/MultiEdit/Write
      {type: "tool_diff", id: str, diff: str, diff_truncated: bool}
      {type: "tool_diff", id: str, diff_withheld: "credential" | "scan_failed"}
      {type: "result",   text: str, usage: dict | None}
      {type: "error",    message: str}
      {type: "done"}
    """
    if not prompt or not prompt.strip():
        yield {"type": "error", "message": "empty prompt"}
        yield {"type": "done"}
        return

    # Chat-spoken model pin ("nutze opus für diese Aufgabe", model_pin.py).
    if not recovery:
        _pin_reply = None
        try:
            import model_pin as _model_pin  # type: ignore  # noqa: PLC0415
            if _model_pin.parse_directive(prompt) is not None:
                # Off the loop: it writes the audit chain.
                _pin_reply = await asyncio.to_thread(
                    _model_pin.handle_directive, prompt, session_dir=sess.workdir,
                    tenant_id=sess.tenant_id, channel=CHANNEL)
        except Exception:  # noqa: BLE001 — a pin fault must never break the turn
            _log.warning("model pin directive failed", exc_info=True)
        if _pin_reply is not None:
            # Off the loop and awaited before the first yield: the gate inside can be a model call of seconds.
            await asyncio.to_thread(record_side_turn, sess, prompt, _pin_reply)
            yield {"type": "delta", "text": _pin_reply}
            yield {"type": "result", "text": _pin_reply, "usage": None}
            yield {"type": "done"}
            return

    # BGT-15 (2026-10-21): a recovery re-run records `prompt` as the user's own words; the
    # restart prefix is an instruction to the ENGINE and is added at the spawn sites only
    # (the native CLI's stdin message and the ACS delegation spec), never to anything persisted.
    _engine_prefix = ""
    if recovery:
        from .turn_recovery import PROMPT_PREFIX as _restart_prefix  # noqa: PLC0415
        _engine_prefix = _restart_prefix

    # ADR-0650 Phase 4 — resolve THE language for this turn, once, before any
    # work happens. Priority is Profile > Input > Response > system default;
    # the profile is canonical, so a user who configured Deutsch keeps Deutsch
    # even on an English prompt. The decision is stashed on the session (read
    # by _append_turn for every persisted turn) and emitted on the stream so
    # the client and the Voice Summary use the same value the backend chose.
    # Best-effort: a resolver failure must never cost the user their turn.
    sess.language_context = None
    try:
        _lang_ctx = resolve_turn_language(
            user_text=prompt,
            response_text="",  # not produced yet; profile/input decide the turn
            profile_lang=load_profile_language(sess.tenant_id),
            system_default=load_default_language(sess.tenant_id) or "en",
        )
        _lang_meta: dict[str, Any] = {}
        store_language_context_in_metadata(_lang_meta, _lang_ctx)
        sess.language_context = _lang_meta["language_context"]
        yield {"type": "language", **_lang_meta["language_context"]}
    except Exception:  # noqa: BLE001 — language is advisory, never turn-fatal
        _log.debug("language resolution failed for this turn", exc_info=True)

    # M4 (ADR-0170) — drain compute-task inbox before processing the new turn
    # so background results surface at the next user interaction, not delayed.
    sess.workdir.mkdir(parents=True, exist_ok=True)
    for _inbox_evt in _drain_compute_inbox(sess):
        yield _inbox_evt

    # ADR-0080 M1 — task lifecycle (L16 audit alternative)
    sess.workdir.mkdir(parents=True, exist_ok=True)
    tasks_dir = sess.workdir / "tasks"
    tm = _task_manager.TaskManager(tasks_dir)
    task_id = tm.create_task(
        chat_key=sess.chat_key,
        instruction=prompt,
        persona="assistant",
        turn_number=sess.turn_count,
        tenant_id=sess.tenant_id,  # ADR-0314 outcome sink: the task's own tenant, never env
        # BGT-15: the re-run marker sits beside the request, never inside its text
        **({"recovery": dict(recovery)} if recovery else {}),
    )
    # Hand the task to stream_turn's finalizer: from here on an interrupted turn
    # gets a terminal event instead of leaking a permanently-``running`` task
    # against this chat's max_concurrent quota. See _finalize_in_flight_task.
    sess.in_flight_task = (tasks_dir, task_id)

    # Phase 2a: Instantiate ExecutionContext builder — tracks engine, model,
    # delegation, tokens, duration for the entire turn lifecycle.
    _exec_ctx_builder = ExecutionContextBuilder(
        tenant_id=sess.tenant_id,
        turn_number=sess.turn_count,
    )

    resume = sess.turn_count > 0
    # ADR-0112 engine-model split: OS turns run the adaptive Haiku/Sonnet
    # pair, distinct from ACS workers which inherit the user/tenant model.
    # Mirrors the adapter's resolution tiers: operator override env →
    # autoselect gate → payload-sized autoselect (prompt + web system
    # prompt + session history, not bare len(prompt)). Falls back to the
    # CLI default when the selector module is unavailable.
    # Resolve engine early so the turn.start debug event can record it, and so
    # the model-selection call site below can bound a plugin's answer to THIS
    # engine's registry. The full pre-spawn gate check also uses this value.
    _os_engine = _effective_os_engine(sess.tenant_id)

    _os_model: str | None = None
    if _model_selector is not None:
        try:
            payload = _model_selector.estimate_os_turn_chars(
                prompt, _WEB_CHAT_SYSTEM_PROMPT, session_dir=sess.workdir,
            )
            # Build a minimal profile dict from tenant spec (ADR-0024 / ADR-0119 / ADR-0123).
            # The SAME 6-Tier resolver the bridge adapter calls — single source of truth for
            # OS-model resolution across both surfaces. Unlike the bridge (which has per-persona
            # profiles), the console builds a runtime profile from spec.engine_models.<engine>
            # so Tier 2.5 (tenant config) can be consulted correctly. Pass the os_model field
            # so if it's set in tenant.yaml it respects that choice instead of defaulting to
            # adaptive autoselect (Tier 3).
            profile_for_model_resolve: dict[str, Any] = {}
            try:
                # Tier 2.5: tenant-level spec.engine_models.<engine>.os_model setting
                from engine_models import get_tenant_engine_model  # type: ignore  # noqa: PLC0415,I001
            except ImportError:
                try:
                    from .engine_models import get_tenant_engine_model  # type: ignore  # noqa: PLC0415
                except Exception:  # noqa: BLE001
                    get_tenant_engine_model = None  # type: ignore

            if get_tenant_engine_model is not None:
                try:
                    tenant_os_model = get_tenant_engine_model(sess.tenant_id, _os_engine, "os_model")
                    if tenant_os_model:
                        # Feed the tenant setting as an explicit profile.model so resolve_os_model
                        # Tier 2 catches it (explicit pin wins over everything else). This makes the
                        # Console's Settings → AI Engines choice actually work end-to-end.
                        profile_for_model_resolve["model"] = tenant_os_model
                except Exception:  # noqa: BLE001
                    pass  # Failed to read tenant setting; fall through to Tier 3 (autoselect)

            # The user's own chat pin outranks the tenant default.
            if _os_engine == "claude_code":
                try:
                    import model_pin as _model_pin  # type: ignore  # noqa: PLC0415
                    _chat_pin = _model_pin.read_pin(sess.workdir)
                    if _chat_pin:
                        profile_for_model_resolve["model"] = _chat_pin
                        _model_pin.consume_once(sess.workdir)
                except Exception:  # noqa: BLE001
                    _log.warning("model pin read failed", exc_info=True)

            _os_model = _model_selector.resolve_os_model(
                profile_for_model_resolve if profile_for_model_resolve else None,
                payload_chars=payload,
                engine_id=_os_engine,
                tenant_id=sess.tenant_id,
                # Tier 2.9: the real complexity classifier decides. Passing the
                # prompt is what makes it a routing input instead of a shadow
                # record — without it every turn fell through to Tier 3, which
                # returns Sonnet unconditionally, so the Model Cost Optimizer
                # only ever saw a single-model mix.
                task_input=prompt,
            )
            # ADR-0251 — the `engine.model_selection` call site, shared with the
            # bridge adapter so both surfaces apply one plugin contract. A hook
            # may name any model registered for this engine and nothing else;
            # with the flag off this returns its input untouched.
            _os_model = _model_selector.resolve_step_model(
                _os_model,
                engine_id=_os_engine,
                tenant_id=sess.tenant_id,
                request={"surface": "console"},
            )
        except Exception:  # noqa: BLE001
            _os_model = None
    # ADR-0193 — mint a short-lived internal bearer token so the native
    # corvin-browser MCP tool (a SEPARATE subprocess --mcp-config spawns,
    # which does not reliably inherit env from the claude process that
    # spawns it — see get_active_mcp_servers()'s image_outdir precedent)
    # can call this console's OWN /v1/console/browser/* REST API over
    # loopback and reach the SAME live sessions the SPA live-view watches.
    # Threaded through _build_args -> _persona_mcp_config -> the catalog's
    # per-tool env, exactly like image_outdir. Cheap even if the turn never
    # touches the browser tool — no browser session is created until the MCP
    # tool's first HTTP call.
    from .browser import internal_auth as _browser_internal_auth  # noqa: PLC0415
    _browser_token = _browser_internal_auth.mint(sess.tenant_id, sid_fingerprint)
    # IDE control: only when this chat's IDE is connected right now (it said so with ide_hello on the chat socket).
    from . import ide_bridge as _ide_bridge  # noqa: PLC0415
    _ide_token = (_ide_bridge.mint(sess.tenant_id, sess.sid, sid_fingerprint)
                  if _ide_bridge.connected(sess.tenant_id, sess.sid) else None)
    # Vibe Engineering P-1 (ADR-0275): build the consolidated CEL brief HERE —
    # before the pre-spawn compliance gates below — and inject it into the turn's
    # system prompt. Behind the ships-dark `vibe_engineering` flag; fail-safe (a
    # CEL error runs the turn without a brief). Invariant I1: the brief only
    # shapes the prompt; the gates still inspect the task text, not the brief.
    # The capability map's helper list reads the tenant's registry and skill files: done in a worker thread here, so
    # the system prompt built below (on the event loop) finds it cached and only stats files (R2-8, "Console Event
    # Loop Stays Free").
    await _warm_own_helpers(sess.tenant_id)
    _cel_brief_text = ""
    _cel_ran_stage_ids: list[str] = []  # G4: stages that ran this turn, for the outcome loop
    _fg_injected: list[str] = []  # follow-up grading: skill ids the skill block carries
    _fg_block = ""
    if _CEL_AVAILABLE and _feature_flags.is_enabled("vibe_engineering", sess.tenant_id):
        try:
            # ACTIVE brain (ADR-0282/0283) — a SECOND ships-dark flag on top of
            # `vibe_engineering`, exactly as on the bridge. Off → the deterministic
            # brief, byte-identical to before. On → the full two-gate pipeline:
            # Gate-1 on the raw task, the deferred egress/forge stages, Gate-2 on
            # the assembled payload, capability-class bind re-validation. Every
            # enforcer lives in `run_full_pipeline_async`, never here.
            _cel_active = False
            try:
                _cel_active = _feature_flags.is_enabled(
                    "vibe_engineering_active", sess.tenant_id)
            except Exception:  # noqa: BLE001 — no flag subsystem → active off
                _cel_active = False
            if _cel_active:
                def _cel_gate(_text: str) -> "tuple[bool, str]":
                    # The SAME four fail-closed console pre-spawn gates the turn
                    # itself runs below (L44 + ADR-0141 + L34 + L35). None = allow.
                    _ref = _spawn_gates.check_console_spawn_or_refusal(
                        _text, tenant_id=sess.tenant_id,
                        persona=_WEB_CHAT_PERSONA, channel=CHANNEL,
                        chat_key=sess.chat_key, engine_id=_os_engine)
                    return (_ref is None, _ref or "")

                _persona = {}
                try:
                    _persona = (_cowork.resolve(_WEB_CHAT_PERSONA, overrides={})
                                if _cowork else {}) or {}
                except Exception:  # noqa: BLE001 — unresolvable persona → fail-closed
                    _persona = {}
                _cel_globs = (list(_persona.get("allowed_tools"))
                              if isinstance(_persona.get("allowed_tools"), list)
                              else ["*"])
                _cel_caps = {
                    "forge_enabled": bool(_persona.get("forge_enabled")),
                    "skill_forge_enabled": bool(_persona.get("skill_forge_enabled")),
                }
                _bundle, _cel_trace = await _cel_run_full_async(
                    prompt, sess.tenant_id, sess, gate_fn=_cel_gate,
                    persona_patterns=_cel_globs, persona_caps=_cel_caps,
                    persona=_WEB_CHAT_PERSONA)
                if _bundle is not None and getattr(_bundle, "synthesised_prompt", None):
                    _cel_brief_text = _bundle.synthesised_prompt.strip()
                elif _cel_trace.get("gate2_denied") or _cel_trace.get("gate1_denied"):
                    # A denied turn injects NOTHING — not even the deterministic
                    # fallback, which Gate-2 never inspected (mirrors the bridge).
                    _cel_brief_text = ""
                else:
                    _cel_brief_text = (_cel_render(
                        getattr(_bundle, "brief", None) if _bundle else None) or "")
                # Skills take the injection channel, never `--allowedTools`
                # (ADR-0281 R1b). Bodies were inspected by Gate-2 already.
                if _bundle is not None:
                    try:
                        _sk_block = _cel_render_skills(_bundle) or ""
                    except Exception:  # noqa: BLE001
                        _sk_block = ""
                    if _sk_block:
                        _cel_brief_text = ((_cel_brief_text + "\n\n" + _sk_block)
                                           if _cel_brief_text else _sk_block)
                    # Forged tools need no argv change here: the console spawns with
                    # `--dangerously-skip-permissions` (no `--allowedTools` at all),
                    # and under a prompting permission mode `_build_args` already
                    # passes the persona's globs, which include `mcp__forge__*` for
                    # a forge-enabled persona. The re-validated names are recorded
                    # so the Decision Record and the trace show what was bound.
                    try:
                        _at, _mc, _dropped = _cel_apply_tools(
                            _bundle, _cel_globs, [], {}, _cel_caps)
                        if _at:
                            _cel_trace["tools_bound"] = list(_at)
                        if _dropped:
                            _cel_trace.setdefault("tools_dropped", []).extend(
                                [getattr(t, "name", "?") for t in _dropped])
                    except Exception:  # noqa: BLE001 — bookkeeping never breaks a turn
                        pass
            else:
                _cbrief, _cel_trace = _cel_build_brief(prompt, sess.tenant_id, sess)
                # ADR-0396: inject memory BODIES, not just titles, when the flag is on (ship-dark,
                # default off). EXP-001: title-only brief answers 0.00 tool-disabled; content 0.833.
                _incl_content = _feature_flags.is_enabled("cel_brief_includes_content", sess.tenant_id)
                try:
                    _cel_brief_text = _cel_render(_cbrief, include_content=_incl_content) or ""
                except TypeError:  # older render signature — fall back to title-only
                    _cel_brief_text = _cel_render(_cbrief) or ""
            try:  # persist the trace for the read-only pipeline view (P1, cache)
                _cel_persist_trace(_cel_trace, sess.workdir,
                                   f"turn-{sess.turn_count}")
            except Exception:  # noqa: BLE001 — trace persistence is best-effort
                pass
            try:  # ADR-0278: audit-complete Decision Record (Layer A + Layer B)
                _cel_emit_record(
                    _cel_trace, _cel_brief_text,
                    turn_id=f"turn-{sess.turn_count}",
                    tenant_id=sess.tenant_id, workdir=sess.workdir,
                    session_id=Path(sess.workdir).name)
            except Exception:  # noqa: BLE001 — auditability never breaks the turn
                pass
            try:  # G1 (Glass Box): persist the assembly record so the console's
                # own turns show their final_prompt at GET /prompt/{turn}. Mirrors
                # the bridge (adapter.py:3373). final_prompt is the assembled system
                # prompt WITH the CEL block — exactly what the worker engine receives.
                if _cel_persist_assembly is not None:
                    # _bundle exists only on the active-brain branch; the common
                    # deterministic turn defines _cbrief instead. Fetch both safely.
                    _pa_bundle = locals().get("_bundle")
                    _pa_src = _pa_bundle if _pa_bundle is not None else locals().get("_cbrief")
                    _pa_forged_skills = [
                        getattr(s, "skill_id", "?")
                        for s in (getattr(_pa_bundle, "skills_to_bind", None) or [])
                    ]
                    _cel_persist_assembly(
                        sess.workdir, f"turn-{sess.turn_count}",
                        sections=(_cel_build_sections(_pa_src)
                                  if (_pa_src is not None and _cel_build_sections) else []),
                        cel_text=_cel_brief_text,
                        # The inspector copy lives in the worker's cwd: it never
                        # carries the re-supplied history (review R10-4, same rule
                        # as the bridge's cel-briefs).
                        final_prompt=_turn_system_prompt(sess, prompt, _cel_brief_text,
                                                         with_ledger=False),
                        forged_tools=list(_cel_trace.get("tools_bound", []) or []),
                        forged_skills=_pa_forged_skills)
            except Exception:  # noqa: BLE001 — inspector detail is best-effort
                pass
            try:  # G4: remember which stages actually ran, for the outcome loop.
                # A stage that did not run (not_run / deferred) must not be graded.
                _cel_ran_stage_ids = [
                    s.get("stage") for s in (_cel_trace.get("stages") or [])
                    if s.get("stage") and s.get("status") not in ("not_run", "deferred")
                ]
            except Exception:  # noqa: BLE001
                _cel_ran_stage_ids = []
            try:  # outcome grading: the ids the rendered skill block really carries;
                # recorded only once the native spawn starts with it (below)
                from . import followup_grading as _fg  # noqa: PLC0415
                _fg_block = str(locals().get("_sk_block") or "")
                _fg_injected = _fg.injected_skill_ids(locals().get("_bundle"), _fg_block)
            except Exception:  # noqa: BLE001 — grading bookkeeping never breaks a turn
                _fg_injected, _fg_block = [], ""
        except Exception:  # noqa: BLE001 — fail-safe: turn runs without the brief
            _cel_brief_text = ""
    # ADR-0395 (cache-stable CEL). The volatile CEL brief in the --append-system-prompt
    # file shares the Claude-Code CLI's SINGLE system-prompt cache block with its ~51k base
    # prompt + tool defs, so a per-turn brief change re-creates that whole prefix instead of
    # reading it (measured: multi-turn +147% cost; A/B review confirmed mechanism 1a). Behind
    # this flag, move the two volatile blocks — the ACS directive AND the CEL brief — OUT of
    # the cached system prompt and INTO the per-turn user message (fed via stdin, which lands
    # AFTER the system cache breakpoint), so the appended system file stays byte-stable and
    # base+tools stay cache-READ. The gate still inspects `_task_text` (the raw user prompt),
    # never this prefix — Invariant I1 holds.
    _cel_cache_stable = _feature_flags.is_enabled("cel_cache_stable", sess.tenant_id)
    _volatile_user_prefix = ""
    if _cel_cache_stable:
        _volatile_user_prefix = (
            _acs_directive_block(prompt) + _cel_brief_block(_cel_brief_text)).strip()
        args = _build_args(sess, resume=resume, model=_os_model,
                           browser_token=_browser_token, ide_token=_ide_token, task_text="", cel_brief="",
                           ledger_prompt=prompt)
    else:
        args = _build_args(sess, resume=resume, model=_os_model,
                           browser_token=_browser_token, ide_token=_ide_token, task_text=prompt,
                           cel_brief=_cel_brief_text)

    # First-turn auto-title: derive a readable label from the prompt so the
    # sidebar shows "Wie groß ist die Wahrscheinlichkeit, dass …" instead of
    # the 22-char hash. Manual renames win — the heuristic only fires when
    # the user has not picked a title yet. Persisted before the subprocess
    # spawns so a crashed turn still gets a useful sidebar entry.
    # /delegate is a routing directive, not part of the task — strip it for
    # the title AND reuse the flag in the delegation branch below.
    # Word-boundary guard (2026-07-24 review, LOW): require the prefix to be
    # the whole token, so "/delegatex foo" is a plain prompt, not a command
    # that turns "x foo" into the task.
    _p_stripped = prompt.strip()
    _pl = _p_stripped.lower()
    _force_delegate = _pl == _DELEGATE_PREFIX or _pl.startswith(_DELEGATE_PREFIX + " ")
    _task_text = (_p_stripped[len(_DELEGATE_PREFIX):].strip()
                  if _force_delegate else prompt)
    # Strip the directive from the OS prompt too: the delegation branch can
    # degrade to the normal direct turn (quota/import/uncreatable-dir), which
    # must never hand the raw "/delegate …" command text to the LLM — the same
    # class the `/use-engine acs` branch already fixed (2026-07-24 review).
    # Use the stripped text even when empty (bare "/delegate"): `or prompt`
    # would restore the raw command and leak it to the LLM on the fallback
    # turn (2026-07-24 refutation).
    if _force_delegate:
        prompt = _task_text
    # ADR-0214 — explicit engine override (`/use-engine <engine> <task>`,
    # `/engine-auto <task>`, `/debug-engine <task>`).
    #
    # ADR-0215 F3: this used to be a second, hand-rolled regex
    # (`re.IGNORECASE` + `.lower()`) living side-by-side with
    # `tde.slash_command_parser.SlashCommandParser` (no `IGNORECASE`, no
    # `.lower()`) — two parsers for the same grammar that could silently
    # diverge, plus `/engine-auto` and `/debug-engine` were parseable by
    # SlashCommandParser but never reachable here, so both advertised
    # commands (`slash_command_parser.format_help()`) were dead in the
    # console. Fixed: this is now the single call site that parses
    # `/use-engine` et al.; `_stream_tde_turn`'s call into `SendIntegration`
    # re-parses the same grammar internally (that duplication is intentional
    # — `SendIntegration` is also the standalone CLI/bridge entry point per
    # its own module docstring — but both now share one implementation, not
    # two divergent regexes).
    _tde_force = False
    _force_direct = False  # ADR-0217 HIGH-1: explicit `/use-engine claude_code`
                           # must win over the auto-delegation heuristic.
    _debug_engine = False
    _ue_unknown: "str | None" = None
    try:
        _orch_dir = Path(__file__).resolve().parents[3] / "corvin_operator" / "orchestration"
        if _orch_dir.is_dir() and str(_orch_dir) not in sys.path:
            sys.path.insert(0, str(_orch_dir))
        from tde.slash_command_parser import SlashCommandParser as _SlashCommandParser  # noqa: PLC0415

        _parsed = _SlashCommandParser().parse(prompt.strip())
    except ImportError:
        _parsed = None  # TDE modules unavailable (e.g. wheel install without
                         # the orchestration tree) — fall through as a plain
                         # prompt, same degrade-gracefully contract as the
                         # `_stream_tde_turn` import guard below.
    except ValueError as _parse_exc:
        # Unknown /use-engine target.
        _parsed = None
        _ue_unknown = str(_parse_exc).split(":", 1)[-1].split(".", 1)[0].strip() or "?"

    if _parsed is not None:
        _ue_task = _parsed.task_text
        if _parsed.debug_mode:
            _debug_engine = True
            _task_text = _ue_task
        elif _parsed.engine_override == "tiered_delegation":
            _tde_force = True
            _task_text = _ue_task
        elif _parsed.engine_override == "acs":
            _force_delegate = True
            _task_text = _ue_task
            # Strip the directive from the OS prompt too — the delegation
            # branch can fall back to the normal turn (quota/import), which
            # must not hand the raw command text to the LLM (round-3 finding).
            prompt = _ue_task or prompt
        elif _parsed.engine_override == "claude_code":
            # ADR-0217 HIGH-1/HIGH-2: an explicit sequential-engine choice must
            # beat the auto-delegation heuristic (§6: explicit user commands
            # beat every classifier) AND strip the directive from BOTH the OS
            # prompt and _task_text — otherwise the raw "/use-engine claude_code
            # <task>" string leaks into the delegated pipeline (worker prompts,
            # analysis, auto-title, pre-spawn gate).
            _force_direct = True
            # Use _ue_task even when empty (bare "/use-engine claude_code"):
            # `or _task_text`/`or prompt` would keep the raw command and leak
            # it to the LLM + auto-title + pre-spawn gate (2026-07-24 refutation).
            _task_text = _ue_task
            prompt = _ue_task
        elif _parsed.original_message.strip().lower().startswith("/engine-auto"):
            # Explicit auto-detect request: identical to a plain prompt —
            # just strip the directive and continue normally. _task_text is
            # cleaned too (HIGH-2) so the delegated path never sees the command.
            _task_text = _ue_task
            prompt = _ue_task

    # `_os_engine` is resolved further up now — it moved above the model block
    # in 2026-07-27's ADR-0251 work, because the `engine.model_selection` hook
    # needs the engine id to check a plugin's answer against THAT engine's
    # registry, and `_os_model` is consumed by `_build_args` before this point.
    # Resolving it twice would mean two `shutil.which` probes per turn.

    # Phase 2a: Start execution context tracking with resolved engine and model.
    _exec_ctx_builder.start(
        engine_id=_os_engine or "",
        model_name=_os_model or "",
    )

    # ── DEBUG: turn.start ────────────────────────────────────────────────────
    _dbg_t0 = time.monotonic()
    _dbg(sess.workdir, "turn.start",
         sid=sess.sid, chat_key=sess.chat_key,
         tenant=sess.tenant_id,
         prompt_len=len(prompt),
         # No prompt_preview here — this project's own compliance baseline
         # requires audit/debug details stay metadata-only (a raw prompt
         # fragment routinely contains a user's name, email, or the start of
         # a pasted secret within 120 chars). chat_debug.jsonl also sits
         # outside the L16 hash-chain and outside the L36 erasure
         # orchestrator's coverage, so this was PII persisting with no
         # retention/erasure guarantee (adversarial review finding).
         force_delegate=_force_delegate,
         resume=resume,
         os_engine=_os_engine,
         os_model=str(_os_model or ""),
    )

    title_event: dict[str, Any] | None = None
    if not resume and not sess.title.strip():
        auto = _derive_auto_title(_task_text)
        if auto and _update_meta(sess, title=auto):
            title_event = {"type": "session_title", "title": auto}

    if title_event:
        yield title_event

    _audit_emit(sess, "web.turn.started", prompt_chars=len(prompt))
    # NOTE: the `task.started` event is recorded per-path AFTER the engine
    # process exists so it can carry the real subprocess pid — the boot
    # stale-task reaper's liveness gate (TaskManager._task_pid_alive) reaps a
    # RUNNING task ONLY when its recorded pid is gone; an event with no pid
    # makes every live console turn look like an orphan. Recording it here,
    # before any process exists, was the state-corruption root cause.

    # L16 chain: one os_turn per user interaction — metadata only, no prompt
    # text (GDPR Art. 5). Same event family the bridge adapter emits, so the
    # console's /os-turns route renders web and bridge channels alike.
    _os_turn_id = "ot_" + secrets.token_urlsafe(9)
    _os_turn_start = time.monotonic()
    # Wall-clock start (epoch s) — distinct from the monotonic timer above.
    # The ACS global-index manifest (#4) sorts by started_at in wall time, so
    # the delegated run must carry an epoch timestamp, not a monotonic offset.
    _os_turn_start_wall = time.time()
    _os_tools_called = 0
    _os_tool_seq = 0          # sequence counter for os_turn.tool_called events
    _os_completed_emitted = False
    # Raw Claude Code CLI `usage` object for this turn, read by
    # `_os_emit_completed` below. It MUST be bound here, before that closure is
    # defined: it is a free variable there, and it used to be first assigned
    # only in the native-claude streaming section far below. Every exit path
    # that emits earlier — the ACS delegation branch, the
    # TDE hand-off, and every early error return — therefore hit
    # `NameError: free variable 'last_usage' referenced before assignment`
    # AFTER `_os_completed_emitted` was already set True, so those turns wrote
    # no `os_turn.completed` at all and the Model Cost Optimizer never saw
    # them. Binding it up here costs nothing and makes the closure total.
    last_usage: dict[str, Any] | None = None
    # The CLI's own whole-process cost of this turn (total_cost_usd + modelUsage, subagents included),
    # from the LAST result event: both are cumulative over the one process a turn spawns. None until a
    # result reports one - a turn without it is priced from `usage` alone and says so (chat_efficiency).
    _cli_cost: dict[str, Any] | None = None
    # Requested model; overwritten with the subprocess-confirmed model from
    # the stream-json init event once it arrives.
    _os_model_used = _os_model or ""
    # Model the CLI confirmed in its `init` event ONLY — what `turn_usage` reports.
    # The requested model above must never leak into it (nothing is estimated).
    _turn_model_confirmed: str | None = None
    # The turn_usage payload, built where the stream event is yielded and persisted
    # with the final assistant turn; None when the turn never reached that point.
    _turn_usage: dict[str, Any] | None = None
    # ADR-0171 — one engine.span per OS turn (role=os), engine-agnostic,
    # dual-emitted on the SAME chain as os_turn.* so the console can build
    # the OS graph from spans uniformly. Paired by a stable per-turn span_id.
    _os_span_id = f"spn-os-{_os_turn_id}"
    _os_span_started = False
    _os_started_written = False   # an os_turn.started went out: a cut turn must pair it

    # ADR-0641/0642/0644 — os.model_selector SHADOW classification, extended
    # to the console web-chat turn (previously wired only into the bridge
    # adapter's call_claude/call_claude_streaming — the Engine Config page's
    # confidence analytics stayed at "no real outcomes learned" for every
    # console conversation because this call site never existed here).
    # Advisory only: never alters routing, never raises. Paired with
    # report_turn_outcome() in _os_emit_completed() below. See
    # corvin_operator/bridges/shared/model_selector_shadow.py for the contract.
    try:
        _bridge_shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if str(_bridge_shared) not in sys.path:
            sys.path.insert(0, str(_bridge_shared))
        import model_selector_shadow as _mss  # type: ignore  # noqa: PLC0415
        # `shadow_classify_task` is a SYNC function (audit write incl. a
        # threading.Lock + cross-process flock on the audit chain). Calling
        # it directly here — inside `stream_turn`'s async generator — blocks
        # the ENTIRE event loop, not just this turn, for as long as that lock
        # takes to acquire. Live incident 2026-09-13: every web-chat turn
        # since the ADR-0697 deploy stalled silently right at this call (no
        # exception, no os_turn.started emitted, only ACO's repair layer
        # flushing the orphaned turn.start minutes later). `to_thread` moves
        # the blocking call off the loop so a slow/contended lock delays only
        # this turn's shadow classification, never the process.
        await asyncio.to_thread(_mss.shadow_classify_task, prompt, sess.tenant_id, sess.chat_key)
    except Exception:  # noqa: BLE001
        pass

    def _os_audit(event: str, extra: dict[str, Any] | None = None) -> None:
        nonlocal _os_started_written
        if event == "os_turn.started":
            _os_started_written = True
        if _bridge_audit is None:
            return
        try:
            _bridge_audit.audit_event(
                event,
                channel=CHANNEL,
                chat_key=sess.chat_key,
                persona="assistant",
                details={"turn_id": _os_turn_id, **(extra or {})},
            )
        except Exception:  # noqa: BLE001
            pass  # audit is best-effort here; chain health is boot-checked
        # Emit the engine-span START exactly once, when the OS turn starts.
        if event == "os_turn.started" and _espan is not None:
            nonlocal _os_span_started
            if not _os_span_started:
                _os_span_started = True
                try:
                    _espan.emit_start(
                        _bridge_audit.audit_event,
                        span_id=_os_span_id, role="os",
                        engine_id=_os_engine, model_id=_os_model_used,
                        run_id=_os_turn_id, turn_id=_os_turn_id,
                        channel=CHANNEL, chat_key=sess.chat_key,
                    )
                except Exception:  # noqa: BLE001
                    pass

    def _os_emit_completed(rc: int) -> None:
        nonlocal _os_completed_emitted
        if _os_completed_emitted:
            return
        _os_completed_emitted = True
        # ADR-0696 — real per-model token usage for the cost-efficiency
        # dashboard (core/learning/model_selection_learner.py). last_usage
        # is the raw Claude Code CLI `usage` object (or None if the turn
        # ended before any `result` event arrived, e.g. error/cancel) —
        # guard with `or {}` rather than fabricate a number.
        _usage = last_usage or {}
        _os_audit("os_turn.completed", {
            "duration_ms": int((time.monotonic() - _os_turn_start) * 1000),
            "tools_called": _os_tools_called,
            "exit_code": rc,
            "timed_out": False,
            "model": _os_model_used,
            "input_tokens": int(_usage.get("input_tokens") or 0),
            "output_tokens": int(_usage.get("output_tokens") or 0),
            # 2026-09-13 finding — see the matching comment in adapter.py's
            # os_turn.completed emission: cache tokens dominate real spend
            # for a cache-heavy turn (one sample: 3.2M cache-read tokens vs
            # 266 input_tokens). Priced by model_selection_learner.py.
            "cache_creation_input_tokens": int(_usage.get("cache_creation_input_tokens") or 0),
            "cache_read_input_tokens": int(_usage.get("cache_read_input_tokens") or 0),
        })
        # ADR-0641/0642/0644 — real outcome feedback for the shadow
        # classification above, closing the loop into the Bayesian
        # confidence optimizer. `rc == 0` mirrors the same coarse
        # success-only-accounting convention the bridge adapter's
        # equivalent call site uses. SHADOW: never influences which model
        # served the turn — classification already happened at turn start.
        try:
            _bridge_shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
            if str(_bridge_shared) not in sys.path:
                sys.path.insert(0, str(_bridge_shared))
            import model_selector_shadow as _mss  # type: ignore  # noqa: PLC0415
            _mss.report_turn_outcome(sess.chat_key, success=(rc == 0))
        except Exception:  # noqa: BLE001
            pass
        # ADR-0171 — engine-span END (paired with the start above). status from rc.
        if _espan is not None and _os_span_started:
            try:
                _espan.emit_end(
                    _bridge_audit.audit_event,
                    span_id=_os_span_id, role="os",
                    engine_id=_os_engine, model_id=_os_model_used,
                    run_id=_os_turn_id, turn_id=_os_turn_id,
                    # -1 is the console's own cut-off (cancel / shutdown), not an
                    # engine failure: the Models panel counts it apart (model_usage).
                    status="ok" if rc == 0 else ("cancelled" if rc == -1 else "error"),
                    duration_ms=int((time.monotonic() - _os_turn_start) * 1000),
                    tool_call_count=_os_tools_called,
                    # The START carries these; without them the END is attributed to
                    # no chat, the per-session engine-spans view never pairs it and
                    # every console OS span reads "unfinished".
                    channel=CHANNEL, chat_key=sess.chat_key,
                )
            except Exception:  # noqa: BLE001
                pass
        # ADR-2092 G1 — join the finished turn to its routing decision. The
        # engine that SERVED is native unless the delegation actually ran (a
        # quota fallback serves natively) or a branch named it explicitly
        # (forced TDE). Two kinds of turn are NOT-JUDGED (ADR-2092 G1 as
        # amended 2026-10-27): one in which no engine ran (gate refusal, TDE
        # switched off, debug engine, empty directive) and one that was cut
        # (rc == -1) for a reason that says nothing about the engine — see
        # ``_cut_turn_outcome``: an operator stop is ``cancelled``, a host
        # shutdown ``orphaned``. Both are recorded with ``excluded`` — neither a
        # success nor a failure of the served engine, and out of the join rate.
        # The server's own detached-turn watchdog (the engine ran 30 minutes
        # without finishing) is a JUDGED failure (review r2_s2-5). A client
        # disconnect no longer cuts a turn (routes/chat.py ``_detach_turn``).
        # The NameError guards are defensive — every current caller runs after
        # the routing gate.
        try:
            _rm = _route_meta
        except NameError:
            _rm = None
        if _rm is not None and _rm.get("no_engine"):
            _report_console_route_outcome(
                sess.tenant_id, _rm, served=str(_rm.get("routed_engine") or "native"),
                ok=False, started=_route_t0, excluded="no_engine",
            )
        elif _rm is not None:
            try:
                _fb = bool(_quota_fallback)
            except NameError:
                _fb = False
            try:
                _wd = bool(_del_will_delegate)
            except NameError:
                _wd = False
            try:
                _wt = _worker_target
            except NameError:
                _wt = "native"
            _report_console_route_outcome(
                sess.tenant_id, _rm,
                served=(_rm.get("served") or (_wt if (_wd and not _fb) else "native")),
                ok=(rc == 0), started=_route_t0,
                excluded=(_cut_turn_outcome(_peek_cancel_reason(sess.tenant_id, sess.sid))
                          if rc == -1 else None),
            )

    # The two writers above go through the canonical hash chain (``write_event``:
    # a process-wide lock, fsync, anchor work). Called inline from this async
    # generator they blocked the WHOLE event loop for as long as that takes — on
    # an AV-scanned Windows box long enough, together with other GIL load, to
    # wedge the console (2026-11-06: MainThread in ``write_event``, accept backlog
    # full). The off-loop variants are AWAITED, so ordering and audit-first
    # semantics are unchanged: the turn does not continue until the record is
    # written.
    #
    # Cancellation (adversarial review 2026-11-06): the synchronous call had no
    # suspension point, the await has one. A cancel landing there must not change
    # what reaches the chain, so (1) the write always FINISHES before the
    # CancelledError propagates (the thread cannot be interrupted anyway, and a
    # later handler's record must not overtake it), and (2) a turn cut at one of
    # these awaits after its os_turn.started went out gets its paired
    # os_turn.completed(-1) right here (idempotent: a later cancel handler's call is
    # a no-op). Sites where a cut would also strand a resource (the spawned CLI, the
    # final persist) keep the synchronous call.
    async def _finish_off_loop(fn: Any, *args: Any) -> None:
        fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            while not fut.done():
                try:
                    await asyncio.shield(fut)
                except asyncio.CancelledError:
                    pass
            raise

    async def _os_audit_off_loop(event: str, extra: dict[str, Any] | None = None) -> None:
        try:
            await _finish_off_loop(_os_audit, event, extra)
        except asyncio.CancelledError:
            if _os_started_written:
                _os_emit_completed(-1)
            raise

    async def _os_emit_completed_off_loop(rc: int) -> None:
        await _finish_off_loop(_os_emit_completed, rc)

    # Persist the user-side of this turn immediately so a tab refresh
    # mid-turn still shows what the user said.
    _append_turn(sess, "user", [{"kind": "text", "text": prompt}], recovery=recovery)

    # ── ADR-0141 / Layer-Integrity + ADR-0143 / Layer 44 — pre-spawn gates ──
    # Mandatory, fail-closed acceptable-use + security-layer-presence checks that
    # run BEFORE either OS-turn spawn path (the direct `claude -p` subprocess AND
    # the ACS delegation fan-out). The bridge adapter runs these before every
    # OS-turn; the web-chat had neither, leaving an authenticated ungated LLM
    # spawn path — a structural fail-open of a load-bearing EU-AI-Act-Art.5
    # control (CLAUDE.md compliance baseline). We gate the substantive task text
    # (`_task_text` = prompt with any `/delegate` routing prefix stripped) so the
    # same instruction is classified regardless of which spawn path it takes.
    # A blocked turn reuses the engine-unavailable bookkeeping below: it emits
    # os_turn.started + task.failed + web.turn.completed(rc=1), streams the
    # refusal, then `done`. The gate's own house_rules.* / security.* audit event
    # is written to the per-tenant L16 chain INSIDE the check, before we yield.
    # Round-4: route through the shared console pre-spawn chokepoint so the
    # web-chat runs the SAME four fail-closed gates the bridge adapter runs —
    # L44 acceptable-use + ADR-0141 capability presence (round-3) AND now L34
    # data-classification + L35 egress (round-4 finding #3). One call, audit-first
    # on every deny.
    # Resolve the engine that will ACTUALLY run this turn so the gate classifies
    # against the right L34/L35 compliance row (claude_code = us_cloud). Delegation fan-out is
    # classified as "acs"; otherwise the configured OS engine (claude_code | …).
    # ACS-3: fold the Layer-5 repair throttle into the gate's engine
    # classification. The real delegation decision below (`_del_will_delegate`)
    # includes `not _del_throttled`; if the gate omits it, a throttled turn is
    # classified as ACS (engine=DELEGATION_ENGINE_ID) at the gate but actually
    # runs on the OS engine (claude_code), so the pre-spawn L34/L35
    # gate checks the wrong compliance row. Compute the throttle once here and
    # reuse it for the decision below so gate and runtime agree.
    try:
        from .aco.repair import is_acs_throttled as _is_acs_throttled
        _del_throttled = _is_acs_throttled(sess.workdir)
    except Exception:  # noqa: BLE001 — repair module unavailable → no throttle
        _del_throttled = False
    # `not _force_direct` MUST mirror `_del_will_delegate` below (2026-07-24
    # review, D2 class): if the gate classifies as DELEGATION_ENGINE_ID but the
    # turn actually runs on _os_engine (because `/use-engine claude_code`
    # suppressed delegation), the pre-spawn L34/L35 gate would check the wrong
    # compliance row. Keep the two `_will_delegate` computations in lockstep.
    # Read `_delegation_enabled` ONCE here and reuse it at the decision below —
    # the two sites straddle an `await _ccc_dispatch`, and re-reading it there
    # would let a mid-turn tenant.corvin.yaml mtime flip diverge the gate's
    # compliance row from the engine that actually spawns (round-4 review).
    _del_enabled = _delegation_enabled(sess.tenant_id)
    _route_meta = _new_route_meta()
    _route_t0 = time.monotonic()
    # Worker-engine selection (Settings → Engine). Read ONCE here for the same
    # reason `_del_enabled` is: the gate's compliance row and the engine that
    # actually spawns must not diverge across the `await _ccc_dispatch` below.
    _worker_mode = _feature_flags.worker_engine_mode(sess.tenant_id)
    # An explicit `/use-engine tiered_delegation <task>` is the user's engine
    # choice: it never reaches the router (a cleared Phase 2 could otherwise
    # audit a de-escalation the TDE branch below never serves) and is recorded
    # after the fact as what runs, below.
    # The pre-filter only says "delegation-worthy"; the operator's mode decides
    # WHERE it runs, and `native` means the turn stays in-process. Resolved
    # together so the pre-spawn gate below is classified against the engine that
    # will really spawn. The routing record (Skill execution with a 500 ms
    # budget, chained audit, ledger flock) runs OFF the event loop, like the
    # L34 gate below (review DLG-14); `route_phase` is carried into the native
    # branch too (DLG-15).
    _pre_delegate, _worker_target = await _route_console_turn_off_loop(
        sess, prompt, sink=_route_meta, started=_route_t0,
        phase_decision=route_phase,
        pre_gate=(_del_enabled and not _del_throttled
                  and not _force_direct and not _tde_force),
        force_delegate=_force_delegate, worker_mode=_worker_mode,
        explicit_tde=(_tde_force and _worker_mode == "tde"),
    )
    if "routed_engine" in _route_meta:
        # Restart-killed turns (ADR-2092 G1 as amended 2026-10-27): the boot reaper
        # finds the routing turn through this event and records it NOT-JUDGED
        # (``orphaned``). Ids and enums only; never prompt text.
        try:
            tm.record_event(task_id, {
                "event": "task.routing",
                "routing_turn_id": str(_route_meta.get("turn_id") or ""),
                "routing_surface": "console",
                "routed_engine": str(_route_meta.get("routed_engine") or "native"),
            })
        except Exception:  # noqa: BLE001 — the routing link never costs the turn
            pass
    _will_delegate = _pre_delegate and _worker_target != "native"
    # _os_engine already resolved above (before turn.start debug event)
    # Off the event loop: the L44 classifier inside is a model call that takes
    # seconds, and run inline it stalled EVERY chat and request of the console
    # for that long — measured 2026-10-13: a /btw sent at t+0.5 s was answered
    # at t+29.6 s, past the client's 30 s timeout on the first try.
    _gate_delegated = _will_delegate or (_tde_force and _worker_mode == "tde")
    # Only a turn that stays in-process on claude_code can be started on another endpoint
    # (ADR-2268 Decision 3); a delegated turn keeps refusing.
    _l34_route = await _route_off_loop(
        sess, _task_text,
        engine_id=(_spawn_gates.DELEGATION_ENGINE_ID if _gate_delegated else _os_engine),
        switchable=(not _gate_delegated and _os_engine == "claude_code"),
    )
    _gate_refusal = _l34_route.refusal
    if _gate_refusal is not None:
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "blocked by pre-spawn acceptable-use / layer-integrity gate",
        })
        _audit_emit(sess, "web.turn.completed", rc=1,
                    result_chars=len(_gate_refusal), usage=None,
                    reason="pre_spawn_gate_blocked")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(rc=1)
        # Persist the refusal BEFORE the first yield: a client that disconnects
        # mid-stream closes this generator at a yield, and a refusal written
        # after one would be lost — leaving the user line unmarked, so the
        # session ledger would re-supply the refused text (review R4-1).
        touch(sess, increment_turn=True)
        if _cel_discard_pending is not None:
            _cel_discard_pending(sess.tenant_id, sess)
        _append_turn(sess, "assistant", [{"kind": "text", "text": _gate_refusal}],
                     gate_refused="pre_spawn")
        yield {"type": "delta", "text": _gate_refusal}
        yield {"type": "result", "text": _gate_refusal, "usage": None}
        yield {"type": "done"}
        return

    # ── ADR-0168 M1/M2 — CCC entity extraction + command routing ─────────
    # Behind the `ccc_command_routing` feature flag (ships dark; Console →
    # Settings → Features). The legacy `CORVIN_CCC_M1_ENABLED=0` env kill
    # switch still forces it OFF so an existing opt-out keeps working, but it
    # can no longer turn the feature ON — the flag is the single source of
    # truth (CLAUDE.md § Feature Flags).
    # Runs AFTER all pre-spawn gates pass, BEFORE engine spawn, so every
    # gate (L44, L34, L35) has already cleared this turn.
    # Yields a "ccc_action" event to the WebSocket; the LLM turn continues
    # normally — CCC is additive, not a bypass.
    import os as _os_ccc  # noqa: PLC0415 — local import to keep module-level clean
    # An EXPLICIT slash command (/create, /erase) is the user's own instruction and
    # is always dispatched; the flag only governs the implicit per-turn extraction
    # from free text. Without this, the palette's /create and /erase went to the
    # model as plain prose on every install that has the flag at its default.
    try:
        from . import slash_commands as _ccc_sc  # noqa: PLC0415
        _ccc_slash = _ccc_sc.is_ccc(_task_text.strip())
    except Exception:  # noqa: BLE001
        _ccc_slash = False
    if ((_ccc_slash or _feature_flags.is_enabled("ccc_command_routing", sess.tenant_id))
            and _os_ccc.environ.get("CORVIN_CCC_M1_ENABLED", "1") != "0"):
        try:
            from entity_extract import extract as _ccc_extract  # type: ignore  # noqa: PLC0415
            from corvin_console.chat_router import dispatch as _ccc_dispatch  # noqa: PLC0415
            _ccc_plan = _ccc_extract(_task_text)
            # Audit: metadata only — entity_type + confidence, never prompt text.
            await _os_audit_off_loop("ccc.entity_extracted", {
                "entity_type": _ccc_plan.entity_type,
                "confidence":  round(_ccc_plan.confidence, 3),
                "forced":      _ccc_plan.forced,
            })
            if _ccc_plan.is_actionable:
                _ccc_tasks_dir = sess.workdir / "tasks"
                _ccc_result = await _ccc_dispatch(
                    _ccc_plan,
                    tenant_id=sess.tenant_id,
                    tasks_dir=_ccc_tasks_dir,
                )
                await _os_audit_off_loop("ccc.action_dispatched", {
                    "entity_type": _ccc_result.entity_type,
                    "action_id":   _ccc_result.action_id,
                    "entity_id":   _ccc_result.entity_id,
                    "status":      _ccc_result.status,
                })
                # L34 gate: strip payload for CONFIDENTIAL entity types before
                # emitting over WebSocket (mirrors ccc_pubsub._gate_payload).
                # SSOT: entity_extract.CONFIDENTIAL_ENTITY_TYPES, fail-CLOSED to
                # the full set on import error (security review 2026-06-27, C5).
                try:
                    from entity_extract import (
                        CONFIDENTIAL_ENTITY_TYPES as _CCC_CONFIDENTIAL,
                    )
                except Exception:  # noqa: BLE001 — fail closed with the complete set
                    _CCC_CONFIDENTIAL = frozenset(
                        {"erasure_request", "vault_entry", "a2a_session"}
                    )
                _ws_payload = (
                    {
                        "entity_id": _ccc_result.entity_id,
                        "status":    _ccc_result.status,
                    }
                    if _ccc_result.entity_type in _CCC_CONFIDENTIAL
                    else _ccc_result.payload
                )
                yield {
                    "type":        "ccc_action",
                    "action_id":   _ccc_result.action_id,
                    "entity_type": _ccc_result.entity_type,
                    "entity_id":   _ccc_result.entity_id,
                    "status":      _ccc_result.status,
                    "message":     _ccc_result.message,
                    "payload":     _ws_payload,
                }
                # A typed slash command is answered by the command itself: the
                # result IS the reply, no model turn is spent on it. (Before:
                # the reply card was followed by a full LLM turn that "answered"
                # the literal command text; /create workflow|tool|skill even
                # invented queued ids.) Free-text hits stay additive.
                if _ccc_slash:
                    _ccc_msg = _ccc_result.message or (
                        f"{_ccc_result.entity_type}: {_ccc_result.status}")
                    _ccc_ok = _ccc_result.status in ("created", "confirmation_required")
                    await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
                    tm.record_event(task_id, (
                        {"event": "task.completed", "exit_code": 0} if _ccc_ok else
                        {"event": "task.failed", "exit_code": 1,
                         "error": f"ccc command {_ccc_result.status}"}))
                    _audit_emit(sess, "web.turn.completed", rc=0 if _ccc_ok else 1,
                                result_chars=len(_ccc_msg), usage=None,
                                reason="ccc_slash_command")
                    _route_meta["no_engine"] = True
                    await _os_emit_completed_off_loop(0 if _ccc_ok else 1)
                    yield {"type": "delta", "text": _ccc_msg}
                    yield {"type": "result", "text": _ccc_msg, "usage": None}
                    touch(sess, increment_turn=True)
                    _append_turn(sess, "assistant", [{"kind": "text", "text": _ccc_msg}])
                    yield {"type": "done"}
                    return
            elif _ccc_slash:
                # `/create banana`: a typed command nobody handles. Say so; never
                # hand the literal command text to the model as a prompt.
                _ccc_msg = ("Unknown `/create` target. Supported: `/create task "
                            "[name=\"…\"]`. Workflows, tools and skills are created in "
                            "their own panels (**Workflows**, **Forge**, **Skills**).")
                await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
                tm.record_event(task_id, {"event": "task.failed", "exit_code": 1,
                                          "error": "ccc command unknown target"})
                _audit_emit(sess, "web.turn.completed", rc=1,
                            result_chars=len(_ccc_msg), usage=None,
                            reason="ccc_slash_command")
                _route_meta["no_engine"] = True
                await _os_emit_completed_off_loop(1)
                yield {"type": "delta", "text": _ccc_msg}
                yield {"type": "result", "text": _ccc_msg, "usage": None}
                touch(sess, increment_turn=True)
                _append_turn(sess, "assistant", [{"kind": "text", "text": _ccc_msg}])
                yield {"type": "done"}
                return
        except ImportError:
            pass  # entity_extract not installed — skip CCC (degraded mode)
        except Exception as _ccc_err:  # noqa: BLE001
            _log.debug("CCC hook error (non-fatal): %s", _ccc_err)

    # ── ADR-0214 — /use-engine with unknown engine name ──────────────────
    if _ue_unknown is not None:
        _ue_msg = (f"Unbekannte Engine `{_ue_unknown}`. Verfügbar: "
                   "tiered_delegation, acs, claude_code.")
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "unknown engine in /use-engine",
        })
        _audit_emit(sess, "web.turn.completed", rc=1,
                    result_chars=len(_ue_msg), usage=None,
                    reason="use_engine_unknown")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(1)
        yield {"type": "delta", "text": _ue_msg}
        yield {"type": "result", "text": _ue_msg, "usage": None}
        touch(sess, increment_turn=False)
        _append_turn(sess, "assistant", [{"kind": "text", "text": _ue_msg}])
        yield {"type": "done"}
        return

    # ── ADR-0214/ADR-0215 — /debug-engine: show selection signals, run
    # nothing. Previously unreachable (see F3 note above) because this
    # command never made it past slash_commands.py's dispatcher; now that
    # it does, it runs Phase 1 (InitialAnalysis) + Phase 1.5
    # (RobustEngineDetector) and reports the signals as the assistant
    # reply — it never calls EngineRegistry.execute(), so no engine (TDE,
    # ACS, or claude_code) actually runs the task.
    if _debug_engine:
        if not _task_text:
            _dbg_hint = "Bitte Task angeben: /debug-engine <task>"
            await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
            tm.record_event(task_id, {
                "event": "task.failed", "exit_code": 1,
                "error": "debug-engine command without task text",
            })
            _audit_emit(sess, "web.turn.completed", rc=1,
                        result_chars=len(_dbg_hint), usage=None,
                        reason="debug_engine_empty_task")
            _route_meta["no_engine"] = True
            await _os_emit_completed_off_loop(1)
            yield {"type": "delta", "text": _dbg_hint}
            yield {"type": "result", "text": _dbg_hint, "usage": None}
            touch(sess, increment_turn=False)
            _append_turn(sess, "assistant", [{"kind": "text", "text": _dbg_hint}])
            yield {"type": "done"}
            return

        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        try:
            _orch_dir = Path(__file__).resolve().parents[3] / "corvin_operator" / "orchestration"
            if _orch_dir.is_dir() and str(_orch_dir) not in sys.path:
                sys.path.insert(0, str(_orch_dir))
            from tde.analysis_runner import run_initial_analysis_sync  # noqa: PLC0415
            from tde.robust_engine_detector import RobustEngineDetector  # noqa: PLC0415
            from tde.loss_profile_tracker import get_session_tracker  # noqa: PLC0415
            from tde.worker_ipc import ProcHolder  # noqa: PLC0415

            _dbg_holder = ProcHolder()
            _dbg_ctx: dict[str, Any] = {
                "statement": {"task": _task_text}, "task_text": _task_text,
            }
            try:
                _dbg_analysis = await asyncio.to_thread(
                    run_initial_analysis_sync, _task_text, _dbg_ctx,
                    proc_holder=_dbg_holder,
                )
            finally:
                # A cancelled to_thread does NOT stop the running `claude -p`
                # one-shot (ProcHolder's whole reason to exist); without this
                # kill a client disconnect mid-/debug-engine left the analysis
                # subprocess burning a real LM call for up to 180s
                # (adversarial review 2026-07-24; kill() is a no-op when the
                # process already exited).
                _dbg_holder.kill()
            _dbg_detector = RobustEngineDetector(
                loss_tracker=get_session_tracker(session_key=f"{sess.tenant_id}:{sess.sid}")
            )
            _dbg_engine, _dbg_conf, _dbg_signals = _dbg_detector.detect_engine(
                _task_text, _dbg_ctx, _dbg_analysis,
            )
            _dbg_lines = [
                f"**Engine selection (debug):** `{_dbg_engine}` "
                f"({_dbg_conf:.1%} confidence)",
                f"- Task type: `{_dbg_analysis.classification.task_type}` "
                f"/ complexity: `{_dbg_analysis.classification.complexity}`",
                "- Signals:",
            ]
            for _sig_k, _sig_v in _dbg_signals.items():
                _dbg_lines.append(f"  - `{_sig_k}`: {_sig_v}")
            _dbg_lines.append(
                "\n_No engine was run — only the selection signals were "
                "computed. Force one with `/use-engine <name> <task>`._"
            )
            _dbg_msg = "\n".join(_dbg_lines)
        except ImportError as _dbg_imp_err:
            _dbg_msg = f"TDE is not available on this installation (missing module: {_dbg_imp_err})."
        except Exception as _dbg_err:  # noqa: BLE001 — debug command must never 500 the turn
            _log.warning("[/debug-engine] Analyse fehlgeschlagen: %s", _dbg_err)
            _dbg_msg = f"Engine debug analysis failed ({type(_dbg_err).__name__})."

        tm.record_event(task_id, {"event": "task.completed", "exit_code": 0})
        _audit_emit(sess, "web.turn.completed", rc=0,
                    result_chars=len(_dbg_msg), usage=None,
                    reason="debug_engine")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(0)
        yield {"type": "delta", "text": _dbg_msg}
        yield {"type": "result", "text": _dbg_msg, "usage": None}
        touch(sess, increment_turn=True)
        _append_turn(sess, "assistant", [{"kind": "text", "text": _dbg_msg}])
        yield {"type": "done"}
        return

    # ── ADR-0214 — TDE explicit opt-in path ──────────────────────────────
    # Fires on the slash command, and ONLY while the operator has selected the
    # TDE worker engine in Settings → Engine. "TDE off" means off on every
    # path — a slash command that silently starts the engine the operator
    # switched off would make the setting a lie. Say so instead of routing.
    if _tde_force and _worker_mode != "tde":
        _tde_off = (
            "The Tiered Delegation Engine is switched off on this installation "
            f"— active worker engine: `{_worker_mode}`.\n\n"
            "Turn it on in **Settings → Worker Engine** (choose `tde`), or "
            "send the task again without `/use-engine` to run it on the "
            "active engine.\n"
        )
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "tde requested but worker engine is not tde",
        })
        _audit_emit(sess, "web.turn.completed", rc=1,
                    result_chars=len(_tde_off), usage=None,
                    reason="tde_disabled")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(1)
        yield {"type": "delta", "text": _tde_off}
        yield {"type": "result", "text": _tde_off, "usage": None}
        touch(sess, increment_turn=False)
        _append_turn(sess, "assistant", [{"kind": "text", "text": _tde_off}])
        yield {"type": "done"}
        return

    if _tde_force:
        if not _task_text:
            _tde_hint = "Bitte Task angeben: /use-engine tiered_delegation <task>"
            # Full bookkeeping (mirrors the gate-refusal branch): without the
            # task.failed event the pre-created task stays PENDING forever and
            # counts against the per-chat quota (round-2 finding). started
            # MUST precede completed — an unpaired os_turn.completed is the
            # same audit defect in the other direction (round-3 finding).
            await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
            tm.record_event(task_id, {
                "event": "task.failed", "exit_code": 1,
                "error": "tde command without task text",
            })
            _audit_emit(sess, "web.turn.completed", rc=1,
                        result_chars=len(_tde_hint), usage=None,
                        reason="tde_empty_task")
            _route_meta["no_engine"] = True
            await _os_emit_completed_off_loop(1)
            yield {"type": "delta", "text": _tde_hint}
            yield {"type": "result", "text": _tde_hint, "usage": None}
            touch(sess, increment_turn=False)
            _append_turn(sess, "assistant", [{"kind": "text", "text": _tde_hint}])
            yield {"type": "done"}
            return
        _route_meta["served"] = "tde"
        async for _ev in _stream_tde_turn(
            sess, _task_text, tm, task_id,
            os_audit=_os_audit, audit_emit=_audit_emit,
            emit_completed=_os_emit_completed,
            os_model=_os_model, resume=resume,
        ):
            yield _ev
        return

    # ── ADR-0217 — bare `/use-engine claude_code` (no task) ──────────────
    # `_force_direct` with an empty task means the whole message was just the
    # directive; prompt is now "" (stripped, HIGH-2). Without this guard the
    # turn would run the OS engine on an empty prompt — a degenerate LLM call
    # that still burns a chat turn (2026-07-24 round-3 refutation). Give the
    # same hint the other empty-directive branches give, with paired
    # bookkeeping so the pre-created task never lingers PENDING.
    if _force_direct and not _task_text:
        _cc_hint = "Bitte Task angeben: /use-engine claude_code <task>"
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "claude_code command without task text",
        })
        _audit_emit(sess, "web.turn.completed", rc=1,
                    result_chars=len(_cc_hint), usage=None,
                    reason="claude_code_empty_task")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(1)
        yield {"type": "delta", "text": _cc_hint}
        yield {"type": "result", "text": _cc_hint, "usage": None}
        touch(sess, increment_turn=False)
        # Phase 2a: Complete context with error code for this error path
        _exec_ctx = None
        try:
            _exec_ctx_builder.set_exit_code(1)
            _exec_ctx = _exec_ctx_builder.complete()
        except Exception:  # noqa: BLE001 — best-effort
            pass
        _append_turn(sess, "assistant", [{"kind": "text", "text": _cc_hint}],
                     execution_context=_exec_ctx.to_dict() if _exec_ctx else None)
        _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)
        yield {"type": "done"}
        return

    # ── ADR-0114 M1/M2 — delegation path ─────────────────────────────────
    # Tenant opt-in + triage: substantive tasks run on ACS workers (which
    # inherit the user/tenant model per ADR-0112); the OS side only manages.
    # Reuse `_del_enabled` computed at the pre-spawn gate above — NOT a fresh
    # read — so a tenant.corvin.yaml mtime flip during the CCC await cannot
    # diverge the gate's compliance row from this decision (round-4 review).
    _del_heuristic = _should_delegate(prompt, tenant_id=sess.tenant_id)
    # Layer 5 repair throttle (acs_error_rate anomaly) was already resolved into
    # `_del_throttled` above, where it also fed the pre-spawn gate's engine
    # classification (ACS-3). Reuse that single value so the gate and the real
    # decision cannot diverge.
    # `_force_direct` (explicit `/use-engine claude_code`) hard-suppresses
    # delegation — it is mutually exclusive with `_force_delegate`
    # (`/use-engine acs`), so the two flags never conflict (HIGH-1).
    _del_pre_delegate = (_del_enabled and not _del_throttled and not _force_direct
                         and (_force_delegate or _del_heuristic))
    # Reuse `_worker_target` resolved at the pre-spawn gate above — NOT a fresh
    # read — for the same reason `_del_enabled` is reused: a mid-turn settings
    # flip during the CCC await must not send the turn to an engine the gate
    # never evaluated. `native` here means the delegated branch is skipped and
    # the normal Claude Code OS-turn below runs the task.
    _tde_target = _worker_target
    _del_will_delegate = _del_pre_delegate and _tde_target != "native"
    _dbg(sess.workdir, "delegation.decision",
         delegation_enabled=_del_enabled,
         worker_engine=_worker_mode,
         force_delegate=_force_delegate,
         heuristic_match=_del_heuristic,
         repair_throttled=_del_throttled,
         will_delegate=_del_will_delegate,
         prompt_len=len(prompt),
    )

    # Phase 2a: Record delegation decision in execution context.
    # acs_run_id and tde_router_decision will be captured later when available.
    if _del_will_delegate:
        _exec_ctx_builder.set_delegation(
            mode=(DelegationMode.TDE if _tde_target == "tde" else DelegationMode.ACS),
        )

    if _del_will_delegate:
        # ── Worker-engine routing (CLAUDE.md § Worker Engine Selection) ──────
        # `_tde_target` is the shared `delegation_policy.worker_engine_target`
        # verdict: ACS for an explicit /delegate and for big-data-shaped work
        # in every mode, TDE only when the operator selected it and the engine
        # is actually available. The pre-spawn gate above already classified
        # this turn as delegation (DELEGATION_ENGINE_ID covers both engines'
        # spawn class).
        _dbg(sess.workdir, "delegation.engine_choice",
             target=_tde_target,
             worker_engine=_worker_mode,
             force_delegate=_force_delegate,
             big_data=_is_big_data_task(prompt))
        # TDE_ROBUST_USABLE_PLAN Step 1: a `_tde_degraded` sentinel from
        # _stream_tde_turn means TDE declined in-flight (modules missing, shared
        # pool exhausted, or a runtime failure) BEFORE any real content reached
        # the client. The degrade ladder ends at native (never ACS, per
        # CLAUDE.md § Worker Engine Selection), so we swallow the sentinel and
        # fall through into the ACS block already in quota-fallback state — the
        # ACS run is skipped and the inline native OS-turn below runs the task.
        # _stream_tde_turn emits NOTHING to audit on degrade; the native path
        # owns the single os-span close + web.turn.completed with the real rc.
        _tde_degraded_reason: "str | None" = None
        if _tde_target == "tde":
            async for _ev in _stream_tde_turn(
                sess, _task_text, tm, task_id,
                os_audit=_os_audit, audit_emit=_audit_emit,
                emit_completed=_os_emit_completed,
                os_model=_os_model, resume=resume,
            ):
                if isinstance(_ev, dict) and _ev.get("type") == "_tde_degraded":
                    _tde_degraded_reason = _ev.get("reason") or "runtime"
                    continue  # swallow — never leak the sentinel to the client
                yield _ev
            if _tde_degraded_reason is None:
                return
            # else: fall through to native (ACS block no-ops via _quota_fallback)
        task_text = _task_text
        _acs = None
        # Fallback flag: any "no ACS run possible" condition — runtime import
        # failure, empty task, an un-creatable run dir (the Windows ':' path bug),
        # or an exhausted ACS quota below — routes this turn to the NORMAL Claude
        # Code OS-turn instead of failing it. The normal path does its own
        # Task-tool delegation, so the user still gets delegated work, just not
        # via the ACS fan-out. (User requirement: robust — no ACS → normal.)
        # TDE_ROBUST_USABLE_PLAN Step 1: a TDE in-flight degrade enters here
        # already in fallback state, so the ACS run is skipped and the inline
        # native OS-turn below handles the task (ladder ends at native, not ACS).
        _quota_fallback = (_tde_degraded_reason is not None)
        try:
            # Ensure corvin_operator/bridges/shared is in path for spawn_gates and other deps
            # Path: core/console/corvin_console/chat_runtime.py → CorvinOS/corvin_operator/bridges/shared
            _bridge_shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
            if str(_bridge_shared) not in sys.path:
                sys.path.insert(0, str(_bridge_shared))
            import acs_runtime as _acs  # type: ignore  # noqa: PLC0415
        except Exception as _import_err:  # noqa: BLE001
            _log.warning("[delegation] ACS runtime import failed (%s) — falling back to "
                         "normal Claude Code turn", _import_err)
            _acs = None
        if _acs is None or not task_text:
            reason = "empty task" if not task_text else "ACS runtime unavailable"
            _dbg(sess.workdir, "delegation.fallback_to_normal", reason=reason)
            # Do NOT fail the turn — skip the ACS fan-out and let the normal
            # Claude Code OS-turn below handle the prompt.
            _quota_fallback = True

        # ADR-0150 LIC-WEBCHAT-DELEGATE-COMPUTE-01: this branch fans out to ACS
        # workers (1 manager + up to 4 worker `claude -p`) but constructs ACSRuntime
        # DIRECTLY, bypassing run_acs_workflow's compute charge. Charge
        # compute_units_per_day HERE (orthogonal to the route's enforce_chat_turns,
        # which only covers the single OS-turn framing). Fail-CLOSED: a missing
        # license module or an over-quota both deny the fan-out before any spawn.
        # All ACS-specific setup is skipped when we already fell back above.
        _cq_inc = _CQErr = _cq_home = None
        if not _quota_fallback:
            try:
                from license.compute_quota import increment_and_check as _cq_inc  # type: ignore  # noqa: PLC0415
                from license.limits import LicenseLimitError as _CQErr  # type: ignore  # noqa: PLC0415
            except ImportError:
                # ADR-0215 adversarial review (2026-07-24): this early return
                # used to skip touch()/_append_turn() entirely — since the
                # user's prompt was already persisted earlier in this turn
                # (_append_turn for the user message runs before this
                # branch), that left an orphaned user turn with no assistant
                # reply in history and a stale sess.last_active_at. Mirrors
                # the bookkeeping the _gate_refusal branch above already
                # does for the same class of system-level (not user-input)
                # rejection.
                _cq_msg = "compute quota enforcement unavailable (fail-closed)"
                await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
                tm.record_event(task_id, {
                    "event": "task.failed", "exit_code": 1,
                    "error": "compute_quota module unavailable",
                })
                _audit_emit(sess, "web.turn.completed", rc=1,
                            result_chars=len(_cq_msg), usage=None,
                            reason="compute_quota_unavailable")
                _route_meta["no_engine"] = True
                await _os_emit_completed_off_loop(rc=1)
                yield {"type": "error", "code": 402, "message": _cq_msg}
                yield {"type": "result", "text": _cq_msg, "usage": None}
                touch(sess, increment_turn=True)
                # Phase 2a: Complete context with error code for this error path
                _exec_ctx = None
                try:
                    _exec_ctx_builder.set_exit_code(1)
                    _exec_ctx = _exec_ctx_builder.complete()
                except Exception:  # noqa: BLE001 — best-effort
                    pass
                _append_turn(sess, "assistant", [{"kind": "text", "text": _cq_msg}],
                             execution_context=_exec_ctx.to_dict() if _exec_ctx else None)
                _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)
                yield {"type": "done"}
                return
            # Use the CANONICAL resolver (CORVIN_HOME → service.env pin → repo marker
            # → ~/.corvin), NOT a hand-rolled env-or-~/.corvin: the deny-by-default
            # compute gate (ADR-0094) writes the counter via forge.paths.corvin_home()
            # in _compute_license_gate / mcp_server. A direct-env resolver returns
            # ~/.corvin inside a repo where canonical returns <repo>/.corvin → the
            # reader (this counter) and the writer diverge → quota silently miscounted.
            _cq_home = _forge_paths.corvin_home()
            # Robustness pre-flight: the ACS run writes its tree under
            # sess.workdir/acs/runs. If that can't be created (filesystem /
            # permission — including the Windows ':' chat_key path, now fixed at
            # source in acs_runtime._run_dir), fall back to the normal Claude Code
            # OS-turn instead of failing the whole turn.
            try:
                (sess.workdir / "acs" / "runs").mkdir(parents=True, exist_ok=True)
            except OSError as _pf_err:
                _quota_fallback = True
                _log.warning("[delegation] ACS run tree not creatable (%s) — falling back "
                             "to normal Claude Code turn", _pf_err)
                _dbg(sess.workdir, "delegation.fallback_to_normal",
                     reason=f"acs_dir_uncreatable:{type(_pf_err).__name__}")
                yield {"type": "notice", "subtype": "acs_fallback",
                       "message": "ACS-Run nicht möglich — der Task läuft direkt über "
                                  "Claude Code.\n\n"}
        _fb_quota_exceeded = False
        try:
            if not _quota_fallback:
                # Off the event loop (licence review 2026-11-29): the charge takes a
                # blocking flock and reads the licence; on the loop it stalled every
                # console request while another process held the counter.
                await asyncio.to_thread(
                    _cq_inc, _cq_home, channel="web-chat-acs",
                    chat_key=f"web:{sess.tenant_id}:{sess.sid}")
        except _CQErr:  # type: ignore[misc]
            _quota_fallback = True
            _fb_quota_exceeded = True
        except Exception:  # noqa: BLE001 — operational error swallowed by increment_and_check
            pass

        if _quota_fallback:
            # TDE_ROBUST_USABLE_PLAN Step 1: when this fallback was triggered by
            # a TDE in-flight degrade, surface the RIGHT reason before the native
            # OS-turn. reason="quota" reuses the existing shared-pool notice
            # below (_fb_quota_exceeded); import/runtime get a short, honest TDE
            # notice. A genuine ACS quota fallback leaves _tde_degraded_reason
            # None and is unaffected.
            if _tde_degraded_reason == "quota":
                _fb_quota_exceeded = True
            elif _tde_degraded_reason is not None:
                _tde_fb_notice = (
                    "↩ Die Tiered Delegation Engine ist gerade nicht verfügbar "
                    "— dein Task wird über Claude Code (Standard) ausgeführt.\n"
                )
                yield {"type": "notice", "subtype": "tde_fallback",
                       "message": _tde_fb_notice}
                yield {"type": "delta", "text": _tde_fb_notice}
            # L34/L35 fix: re-gate with the ACTUAL fallback engine on EVERY
            # fallback branch (adversarial review D2 — previously only the
            # quota-exhausted branch re-gated; the "ACS runtime unavailable",
            # "empty task" and "acs dir uncreatable" branches flipped to the
            # direct engine ungated). The initial gate (above) was called with
            # engine_id="acs"; after ANY fallback the real engine is _os_engine
            # (claude_code / …). Without this second check,
            # CONFIDENTIAL data could bypass residency policy because the gate
            # never evaluated the engine that will actually spawn. Fail-closed:
            # a refusal ends the turn. The gate runs BEFORE the quota notice so
            # a blocked turn never announces a fallback it will not perform.
            _fb_gate = await _gate_off_loop(sess, _task_text, engine_id=_os_engine)
            if _fb_gate is not None:
                await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
                tm.record_event(task_id, {
                    "event": "task.failed", "exit_code": 1,
                    "error": "fallback engine blocked by pre-spawn gate",
                })
                _audit_emit(sess, "web.turn.completed", rc=1,
                            result_chars=len(_fb_gate), usage=None,
                            reason="pre_spawn_gate_blocked")
                _route_meta["no_engine"] = True
                await _os_emit_completed_off_loop(rc=1)
                # Persisted before the first yield — see the first gate (R4-1).
                touch(sess, increment_turn=True)
                # Phase 2a: Complete context with error code for this error path
                _exec_ctx = None
                try:
                    _exec_ctx_builder.set_exit_code(1)
                    _exec_ctx = _exec_ctx_builder.complete()
                except Exception:  # noqa: BLE001 — best-effort
                    pass
                if _cel_discard_pending is not None:
                    _cel_discard_pending(sess.tenant_id, sess)
                _append_turn(sess, "assistant", [{"kind": "text", "text": _fb_gate}],
                             execution_context=_exec_ctx.to_dict() if _exec_ctx else None,
                             gate_refused="pre_spawn")
                _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)
                yield {"type": "delta", "text": _fb_gate}
                yield {"type": "result", "text": _fb_gate, "usage": None}
                yield {"type": "done"}
                return
            if _fb_quota_exceeded:
                # ADR-0216/0217: the pool is compute_units_per_day (default 10
                # on free tier), SHARED across TDE + ACS + compute runs — not
                # "1 Delegation-Run/Tag". Since ADR-0217 this branch is the
                # central degrade target for ALL delegated traffic, so the text
                # must name the real pool semantics (2026-07-24 review).
                _quota_notice = (
                    "Dein tägliches Agentic-Compute-Kontingent ist ausgeschöpft "
                    "(geteilter Pool für TDE-, ACS- und Compute-Runs im Free-Tier). "
                    "Der Task wird über Claude Code ausgeführt — ohne parallele Worker.\n"
                    "Für ein höheres Kontingent: [Member-Upgrade](https://corvin-labs.com/pricing)\n\n"
                )
                yield {"type": "notice", "subtype": "quota_fallback",
                       "message": _quota_notice}
                yield {"type": "delta", "text": _quota_notice}

        if not _quota_fallback:
            run_id = f"acs-web-{int(time.time())}-{secrets.token_hex(3)}"
            run_dir = sess.workdir / "acs" / "runs" / run_id
            spec_dict = _build_delegation_spec(_engine_prefix + task_text, _delegation_budget(sess.tenant_id))
            _dbg(sess.workdir, "acs.run.start",
                 run_id=run_id, task_len=len(task_text),
                 # No task_preview — see the matching comment on turn.start
                 # above (adversarial review finding, PII in debug log).
                 budget=_delegation_budget(sess.tenant_id))
            rt_kwargs: dict[str, Any] = {
                "tenant_id": sess.tenant_id, "bridge": CHANNEL, "chat": sess.sid,
            }
            if _os_model:  # manager = OS role → adaptive model (ADR-0112)
                rt_kwargs["manager_model"] = _os_model
            # Pass session workdir so ACSRuntime writes acs.worker.* events into
            # chat_debug.jsonl — enables ACO Layer 3 to correlate worker errors.
            rt_kwargs["session_debug_log"] = sess.workdir
            runtime = _acs.ACSRuntime(**rt_kwargs)

            # Lifecycle marker for the delegation path. This turn runs INLINE
            # within the live request (awaited below) and fans out to ACS workers
            # rather than a single tracked `claude` subprocess, so no engine pid is
            # recorded here: if the console dies mid-delegation the task is a
            # genuine orphan and the boot reaper correctly finalizes it.
            tm.record_event(task_id, {
                "event": "task.started", "engine": "acs-delegation",
                "turn": sess.turn_count,
            })
            await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
            # Per-turn agentic-compute badge (frontend takes the LAST engine
            # event of a turn — fallback paths later re-stamp claude).
            yield {"type": "engine", "engine": "acs",
                   "label": "ACS (Agentic Compute Fan-out)"}
            yield {"type": "delta",
                   "text": f"⚙ Delegated to ACS workers (run {run_id})…\n"}

            run_task = asyncio.create_task(runtime.run(spec_dict, run_id=run_id))
            seen_traces: set[str] = set()

            def _new_worker_traces() -> list[str]:
                traces_dir = run_dir / "traces"
                if not traces_dir.is_dir():
                    return []
                fresh: list[str] = []
                for tf in sorted(traces_dir.iterdir()):
                    # ADR-0114 M2: with a WDAT key acs_runtime writes
                    # ``<wid>.json.enc`` — a ``*.json`` glob missed every one.
                    if tf.name in seen_traces or not tf.name.endswith((".json", ".json.enc")):
                        continue
                    seen_traces.add(tf.name)
                    fresh.append(tf.name.split(".json", 1)[0])
                return fresh

            # M2 (ADR-0170) — live artifact streaming.
            # Track file sizes between polls; only emit once the size is stable
            # (unchanged from the previous poll) so partially-written files are
            # never surfaced. ``_live_emitted`` is read by the M1 post-run scan
            # to skip files that were already delivered during the run.
            _live_prev_sizes: dict[Path, int] = {}
            _live_emitted: set[str] = set()
            # M2 persistence: mirror of yielded live artifacts in the "kind" format
            # so they can be added to _turn_parts and persisted to turns.jsonl.
            # Without this, live-delivered artifacts are absent from session history.
            _live_artifact_parts: list[dict[str, Any]] = []

            def _new_live_artifacts() -> list[dict[str, Any]]:
                if not run_dir.is_dir():
                    return []
                results: list[dict[str, Any]] = []
                for _fp in sorted(run_dir.rglob("*")):
                    if not _fp.is_file() or _fp.name.startswith("."):
                        continue
                    if _fp.suffix == ".jsonl":
                        continue
                    try:
                        _rel_parts = _fp.relative_to(run_dir).parts
                    except ValueError:
                        continue
                    if _rel_parts and _rel_parts[0] in _ACS_SKIP_DIRS:
                        continue
                    if _rel_parts in _ACS_SKIP_RUN_FILES:
                        continue
                    if _fp.parent == run_dir and _fp.name in _ACS_SKIP_ROOT_FILES:
                        continue
                    _key = str(_fp)
                    if _key in _live_emitted:
                        continue
                    try:
                        _sz = _fp.stat().st_size
                    except OSError:
                        continue
                    _prev = _live_prev_sizes.get(_fp)
                    if _prev is None:
                        _live_prev_sizes[_fp] = _sz  # first sighting, wait one poll
                        continue
                    if _prev != _sz:
                        _live_prev_sizes[_fp] = _sz  # still growing, wait
                        continue
                    # Size stable — file is fully written
                    _mime = _artifact_mime(_fp)
                    if _mime is None:
                        continue
                    try:
                        _relpath = _fp.relative_to(sess.workdir)
                    except ValueError:
                        _relpath = _fp.relative_to(run_dir)
                    _live_emitted.add(_key)
                    _live_label = _acs_artifact_label(_fp, run_dir)
                    _evt: dict[str, Any] = {
                        "type": "artifact", "name": _fp.name,
                        "path": _relpath.as_posix(), "mime": _mime, "size": _sz,
                    }
                    if _live_label:
                        _evt["label"] = _live_label
                    else:
                        _evt["label"] = "live"
                    results.append(_evt)
                    # Persist alongside the text turn so the artifact survives reload.
                    _persist: dict[str, Any] = {
                        "kind": "artifact", "name": _fp.name,
                        "path": _relpath.as_posix(), "mime": _mime, "size": _sz,
                    }
                    if _live_label:
                        _persist["label"] = _live_label
                    else:
                        _persist["label"] = "live"
                    _live_artifact_parts.append(_persist)
                return results

            res = None
            try:
                while not run_task.done():
                    await asyncio.sleep(2.0)
                    for worker in _new_worker_traces():
                        yield {"type": "delta",
                               "text": f"{_status_icon('done')} Worker {worker} finished\n"}
                    for _la in _new_live_artifacts():
                        yield _la
                # Final poll — catch workers/artifacts that landed in the last window.
                for worker in _new_worker_traces():
                    yield {"type": "delta",
                           "text": f"{_status_icon('done')} Worker {worker} finished\n"}
                for _la in _new_live_artifacts():
                    yield _la
                # Await the result — may raise if ACSRuntime encountered an error
                res = await run_task
            except (asyncio.CancelledError, GeneratorExit):
                # Client gone mid-run — mirror v1 semantics (no orphaned work).
                # No await after GeneratorExit; retrieve the task's outcome via
                # callback so asyncio doesn't log "exception was never retrieved".
                run_task.cancel()
                run_task.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception())
                _audit_emit(sess, "web.turn.cancelled", delegated_run_id=run_id)
                _os_emit_completed(rc=-1)
                raise
            except Exception as exc:
                # ACS runtime or other unexpected error — capture and return as failed result
                import traceback
                error_msg = f"{type(exc).__name__}: {str(exc)[:200]}"
                tb_lines = traceback.format_exc().split('\n')[-4:-1]  # Last 3 lines of traceback
                error_detail = " | ".join(line.strip() for line in tb_lines if line.strip())
                _log.exception("[delegation] Unexpected error in ACS run: %s", error_msg)
                res = _acs.ACSResult(
                    run_id=run_id, workflow_id="unknown", status="failed",
                    error=error_msg, summary=f"Unexpected error: {error_detail}",
                    run_dir=run_dir,
                )

            if res is None:
                # Fallback — should not happen but guard against empty result
                res = _acs.ACSResult(
                    run_id=run_id, workflow_id="unknown", status="failed",
                    error="No result returned from ACS runtime",
                    run_dir=run_dir,
                )
            ok = res.status == "success"
            # Reaching a budget is a BOUNDED STOP, not a failure — it gets its
            # own outcome end-to-end (chat text, audit rc, task event, artifact
            # scan) so the chat cannot say "not an error" while the activity
            # views record a crash.
            bounded_stop = res.status == "budget_exhausted"
            # Status messages follow the language of the user's own prompt —
            # the final result text is also SPOKEN by the voice pipeline, and a
            # hard-German message switched the voice language mid-session for
            # English users (review 2026-07-17).
            _msg_de = _prompt_is_german(prompt)
            final = (res.summary or "").strip()

            # Safety net: raw HTML error pages (Cloudflare 50x, nginx, …) that
            # slip through the ACS layer must never appear verbatim in the chat.
            if final and final.lstrip().startswith(("<!DOCTYPE", "<!doctype", "<html", "<HTML")):
                import re as _re_html
                _t = _re_html.search(r"<title[^>]*>([^<]{1,120})</title>",
                                     final, _re_html.IGNORECASE)
                _label = _t.group(1).strip() if _t else ("HTTP-Fehlerseite" if _msg_de
                                                         else "HTTP error page")
                final = (f"Fehler: Der Server hat \"{_label}\" zurückgegeben. Bitte versuche es erneut."
                         if _msg_de else
                         f"Error: the server returned \"{_label}\". Please try again.")
                ok = False

            if bounded_stop:
                # It used to fall through to "Delegation fehlgeschlagen: ACS
                # workflow failed with status 'budget_exhausted' (N iteration(s))",
                # which reads as a crash to someone who has never seen these
                # numbers. ACS already reports WHICH limit was met
                # (budget_breach); say so, and say where to change it. Placed
                # OUTSIDE the `if not final:` fallback so a future ACS summary
                # on budget stops cannot silently hide the explanation — the
                # note is appended to whatever summary exists.
                _stop_note = _budget_stop_message(
                    getattr(res, "budget_breach", "") or "",
                    getattr(res, "iterations", None),
                    getattr(res, "workers_spawned", None),
                    german=_msg_de,
                )
                final = f"{final}\n\n{_stop_note}" if final else _stop_note
            elif not final:
                # Debug: log the actual result state
                _log.debug(
                    "[delegation] Final result: status=%s, error=%s, summary=%s",
                    res.status, repr(res.error), repr(res.summary)
                )
                # Use best available error message (prefer error, then summary, then construct from status)
                if res.error:
                    error_msg = res.error
                elif res.summary:
                    error_msg = res.summary
                else:
                    # Fallback: construct message from status and iterations/workers
                    details = []
                    if hasattr(res, "iterations") and res.iterations:
                        details.append(f"{res.iterations} iteration(s)")
                    if hasattr(res, "workers_spawned") and res.workers_spawned:
                        details.append(f"{res.workers_spawned} worker(s)")
                    detail_str = f" ({', '.join(details)})" if details else ""
                    error_msg = f"ACS workflow failed with status '{res.status}'{detail_str}"

                if ok:
                    final = "Delegation abgeschlossen." if _msg_de else "Delegation completed."
                else:
                    final = ((f"Delegation fehlgeschlagen: {error_msg[:250]}") if _msg_de
                             else f"Delegation failed: {error_msg[:250]}")
            # The user sees WHY the fan-out ran and how it ended, not only the answer.
            # A summary that cannot be built must never cost the delegated answer.
            try:
                from delegation_policy import acs_trigger_label as _acs_trigger  # noqa: PLC0415
                _summary = _acs.format_acs_run_summary(
                    res,
                    trigger=_acs_trigger(force_delegate=_force_delegate,
                                         is_big_data=_is_big_data_task(prompt),
                                         mode=_worker_mode, german=_msg_de),
                    german=_msg_de,
                )
                # The console cannot stream the steps, so the step lines go in the answer
                # before the run summary (same order as the bridge's live lines + summary).
                _steps = _acs.format_acs_steps(getattr(res, "steps", None) or [], german=_msg_de)
                _tail = f"{_steps}\n\n{_summary}" if _steps else _summary
                final = f"{final}\n\n{_tail}" if final else _tail
            except Exception as _sum_exc:  # noqa: BLE001
                _log.warning("[delegation] run summary skipped (%s) — answer sent without it",
                             _sum_exc)
            _dbg(sess.workdir, "acs.run.done",
                 run_id=getattr(res, "run_id", run_id),
                 status=res.status,
                 ok=ok,
                 elapsed_s=getattr(res, "elapsed_s", None),
                 iterations=getattr(res, "iterations", None),
                 workers_spawned=getattr(res, "workers_spawned", None),
                 budget_breach=getattr(res, "budget_breach", None),
                 error=getattr(res, "error", None),
                 summary_len=len(final),
                 elapsed_total_ms=int((time.monotonic() - _dbg_t0) * 1000),
            )

            # M3 (ADR-0170) — render delegation topology graph.
            # Run in a thread pool so matplotlib file I/O + PNG encoding do not
            # block the asyncio event loop (confirmed blocking bug: code-review
            # 2026-06-27). Best-effort: any error is silently suppressed.
            _scan_root_m3 = Path(res.run_dir) if res.run_dir else run_dir
            try:
                await asyncio.to_thread(_render_acs_graph, _scan_root_m3)
            except Exception:  # noqa: BLE001
                pass

            # #4 — surface the chat-triggered ACS run under Agentic Compute.
            # ACSRuntime writes its run data (manifest, iterations, workers,
            # gate_results, output) into a SESSION-scoped run_dir; the console's
            # list_acs_runs/get_acs_run (acs_engine_adapter.py) scan the
            # TENANT-GLOBAL index at <tenant>/global/acs/runs/<run_id>/manifest.json
            # and follow its "run_dir" pointer to the session data. This branch
            # builds ACSRuntime directly (compute-charge bypass — kept intact, charged
            # above), so run_acs_workflow's global-index write never fires and the
            # run stays invisible. Mirror that thin manifest here — index write ONLY,
            # no second compute charge. Path matches _acs_runs_dir() exactly so the
            # reader finds it. Best-effort: a failed index write never breaks the chat.
            _acs_actual_run_dir = Path(res.run_dir) if res.run_dir else run_dir
            try:
                _acs_global_index = (
                    _forge_paths.tenant_global_dir(sess.tenant_id)
                    / "acs" / "runs" / res.run_id
                )
                _acs_manifest = {
                    "run_id": res.run_id,
                    "workflow_id": res.workflow_id,
                    "status": res.status,
                    "engine": "acs",
                    "started_at": _os_turn_start_wall,
                    "completed_at": time.time(),
                    "duration_s": round(res.elapsed_s, 3),
                    "iterations": res.iterations,
                    "workers_spawned": res.workers_spawned,
                    "budget_breach": res.budget_breach,
                    "run_dir": str(_acs_actual_run_dir),
                    "source": "web-chat-delegation",
                }
                _acs_global_index.mkdir(parents=True, exist_ok=True)
                _acs_idx_tmp = _acs_global_index / "manifest.json.tmp"
                _acs_idx_fd = os.open(
                    _acs_idx_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
                )
                try:
                    os.write(
                        _acs_idx_fd,
                        (json.dumps(_acs_manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                    )
                    os.fsync(_acs_idx_fd)
                finally:
                    os.close(_acs_idx_fd)
                _acs_idx_tmp.replace(_acs_global_index / "manifest.json")

                # Also drop a result.json beside the session run data so the
                # console detail view (get_acs_run follows run_dir → result.json)
                # renders the summary instead of an empty body. ACSRuntime itself
                # does not write result.json — only run_acs_workflow does.
                if _acs_actual_run_dir.is_dir():
                    _acs_result = {
                        "run_id": res.run_id,
                        "workflow_id": res.workflow_id,
                        "status": res.status,
                        "summary": res.summary,
                        "final_output": res.final_output,
                        "error": res.error,
                        "iterations": res.iterations,
                        "workers_spawned": res.workers_spawned,
                        "budget_breach": res.budget_breach,
                        "elapsed_s": res.elapsed_s,
                    }
                    _acs_res_tmp = _acs_actual_run_dir / "result.json.tmp"
                    _acs_res_fd = os.open(
                        _acs_res_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
                    )
                    try:
                        os.write(
                            _acs_res_fd,
                            (json.dumps(_acs_result, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                        )
                        os.fsync(_acs_res_fd)
                    finally:
                        os.close(_acs_res_fd)
                    _acs_res_tmp.replace(_acs_actual_run_dir / "result.json")
            except OSError:
                pass  # index surfacing is best-effort; the chat reply already streamed

            # M1 post-run artifact scan (ADR-0114 M2.1 + ADR-0170).
            # Covers every qualifying file in run_dir that was NOT already surfaced
            # by the M2 live poll (_live_emitted deduplication).
            # _ACS_SKIP_DIRS / _ACS_SKIP_ROOT_FILES are module-level constants.
            _acs_artifact_parts: list[dict[str, Any]] = []
            _acs_candidates: list[tuple[Path, int, dict[str, Any]]] = []
            _acs_suppressed_artifacts = 0
            _scan_root = Path(res.run_dir) if res.run_dir else run_dir
            # Scan on EVERY status, not only ok/bounded_stop (ADR-0114 M2.1 gap,
            # delegation-routing.md §7b): a failed run's worker may have written a
            # deliverable that the live poll never saw as stable, and the file is
            # on disk either way. Scan root stays run_dir, not run_dir/output:
            # workers also write outside output/, and narrowing would drop them
            # (§7b). Bookkeeping is excluded by the skip sets, and the
            # _live_emitted check keeps a file the live poll already sent from
            # being registered twice.
            if _scan_root.is_dir():
                for _fpath in sorted(_scan_root.rglob("*")):
                    if not _fpath.is_file() or _fpath.name.startswith("."):
                        continue
                    if _fpath.suffix == ".jsonl":
                        continue
                    try:
                        _parts = _fpath.relative_to(_scan_root).parts
                    except ValueError:
                        continue
                    if _parts and _parts[0] in _ACS_SKIP_DIRS:
                        continue
                    if _parts in _ACS_SKIP_RUN_FILES:
                        continue
                    if _fpath.parent == _scan_root and _fpath.name in _ACS_SKIP_ROOT_FILES:
                        continue
                    # M2 dedup: skip files already delivered live during the run.
                    if str(_fpath) in _live_emitted:
                        continue
                    _mime = _artifact_mime(_fpath)
                    if _mime is None:
                        continue
                    try:
                        _rel = _fpath.relative_to(sess.workdir)
                    except ValueError:
                        _rel = _fpath.relative_to(_scan_root)
                    try:
                        _size = _fpath.stat().st_size
                    except OSError:
                        continue
                    # M5 provenance label
                    _label = _acs_artifact_label(_fpath, _scan_root)
                    _part: dict[str, Any] = {
                        "kind": "artifact",
                        "name": _fpath.name,
                        "path": _rel.as_posix(),
                        "mime": _mime,
                        "size": _size,
                    }
                    if _label:
                        _part["label"] = _label
                    _acs_candidates.append((_fpath, _size, _part))

            # Stability re-check (RT-02): the candidates were sized once, while the
            # run may still have been writing them. Re-read after a short window and
            # keep only files whose size did not change, then apply the chip cap.
            if _acs_candidates:
                await asyncio.sleep(_POST_RUN_STABLE_WINDOW_S)
            for _fpath, _size, _part in _acs_candidates:
                try:
                    if _fpath.stat().st_size != _size:
                        continue  # still being written: not a finished deliverable
                except OSError:
                    continue
                if len(_acs_artifact_parts) >= _MAX_TURN_ARTIFACTS:
                    # Same per-turn chip cap as the direct-turn scan — one
                    # bound, both branches, so a run that writes hundreds of
                    # renderable files cannot flood the chat here either.
                    # COUNT the rest instead of `break`-ing: the cap is
                    # announced, never silent (see _MAX_TURN_ARTIFACTS), and
                    # a bare break made this branch the one place where a
                    # dropped artifact read as "the run produced nothing".
                    _acs_suppressed_artifacts += 1
                    continue
                _acs_artifact_parts.append(_part)

            yield {"type": "result", "text": final, "usage": None}

            for _ap in _acs_artifact_parts:
                _ae: dict[str, Any] = {
                    "type": "artifact", "name": _ap["name"], "path": _ap["path"],
                    "mime": _ap["mime"], "size": _ap["size"],
                }
                if "label" in _ap:
                    _ae["label"] = _ap["label"]
                yield _ae

            if _acs_suppressed_artifacts:
                yield _artifacts_truncated_notice(
                    emitted=len(_acs_artifact_parts),
                    suppressed=_acs_suppressed_artifacts,
                )

            _turn_parts: list[dict[str, Any]] = [{"kind": "text", "text": final}]
            # M2 live-delivered artifacts must be persisted so they survive reload.
            # Without this, _live_emitted dedup removes them from _acs_artifact_parts
            # and _append_turn would write a history entry with no artifacts.
            _turn_parts.extend(_live_artifact_parts)
            _turn_parts.extend(_acs_artifact_parts)

            # bounded_stop records rc=0 + task.completed: the chat tells the
            # user "this is not an error", so the audit trail and activity
            # views must not contradict it with a failed-run record.
            _audit_emit(sess, "web.turn.completed", rc=0 if (ok or bounded_stop) else 1,
                        result_chars=len(final), usage=None, delegated_run_id=run_id,
                        artifacts=len(_live_artifact_parts) + len(_acs_artifact_parts))
            if ok:
                tm.record_event(task_id, {
                    "event": "task.completed", "exit_code": 0,
                    "summary": f"delegated to ACS run {run_id}: {len(final)} chars output",
                })
            elif bounded_stop:
                tm.record_event(task_id, {
                    "event": "task.completed", "exit_code": 0,
                    "summary": (f"delegated to ACS run {run_id}: bounded stop "
                                f"({getattr(res, 'budget_breach', '') or 'budget reached'})"),
                })
            else:
                tm.record_event(task_id, {"event": "task.failed", "exit_code": 1})

            # ADR-0213 — write the ACS result into the REAL claude CLI
            # transcript before advancing turn_count. This branch never
            # calls `claude -p` for the OS role (only ACSRuntime's own
            # manager/worker subprocesses), so without this the next
            # `--continue` turn would resume a transcript that never saw
            # this delegation — see ADR-0213 for the full root cause.
            # Behind the `acs_context_sync` feature flag (ships dark). Off =
            # the pre-ADR-0213 behavior — no extra `claude -p`, `_sync_ok`
            # stays False and the C1 fallback below keeps turn_count where it
            # is, so no later turn resumes an unrecorded transcript.
            _sync_ok = False
            if _feature_flags.is_enabled("acs_context_sync", sess.tenant_id):
                _sync_holder = _ContextSyncProcHolder()
                try:
                    _sync_ok = await asyncio.to_thread(
                        _sync_acs_result_to_transcript, sess, res, run_id,
                        task_text, model=_os_model, resume=resume,
                        proc_holder=_sync_holder,
                    )
                except (asyncio.CancelledError, GeneratorExit):
                    # Client gone mid-sync — kill the subprocess synchronously
                    # (asyncio.to_thread cannot interrupt the blocking thread
                    # itself) before propagating, same bug class the ACS
                    # worker/manager calls already fixed via _WorkerProcessHolder.
                    _sync_holder.kill()
                    raise
                except Exception:  # noqa: BLE001 — best-effort; C1 fallback below covers it
                    _sync_ok = False
            await _os_audit_off_loop("os_turn.context_sync", {
                "delegated_run_id": run_id, "synced": _sync_ok,
            })
            await _os_emit_completed_off_loop(0 if (ok or bounded_stop) else 1)
            # C1 fallback (ADR-0213): only advance turn_count when the
            # transcript actually advanced — otherwise the next turn's
            # `resume = turn_count > 0` would append --continue onto a
            # transcript that never recorded this turn, reproducing the
            # original bug (turn-count increment with no transcript write)
            # in the failure path.
            touch(sess, increment_turn=_sync_ok)
            # Phase 2a: Complete context for delegation path (TDE/ACS)
            _exec_ctx = None
            try:
                _exec_ctx_builder.set_exit_code(0 if (ok or bounded_stop) else 1)
                _exec_ctx = _exec_ctx_builder.complete()
            except Exception:  # noqa: BLE001 — best-effort
                pass
            _append_turn(sess, "assistant", _turn_parts,
                        execution_context=_exec_ctx.to_dict() if _exec_ctx else None)
            _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)
            # Close the CEL outcome loop for delegated turns too. The CEL stages
            # ran before this branch, but the hook at the end of the function is
            # never reached from here. The signal is the run's real result, not
            # a constant True. Best-effort, never raises.
            try:
                if (_cel_record_outcome is not None and _cel_ran_stage_ids
                        and _feature_flags.is_enabled("outcome_feedback_loop", sess.tenant_id)):
                    _cel_record_outcome(sess.tenant_id, _cel_ran_stage_ids,
                                        bool(ok or bounded_stop))
            except Exception:  # noqa: BLE001 — the loop never breaks a turn
                pass
            yield {"type": "done"}
            return

    # #8 — engine-respect guard.
    # The console web-chat drives one OS engine: claude_code (the direct
    # `claude -p` subprocess path below). If the tenant selected a different
    # engine in Setup (opencode / codex / copilot), or the claude binary is
    # missing / not signed in for a claude_code tenant, surface a clear chat message naming the configured
    # engine and pointing to the Engines page — never a raw "claude binary not
    # found". The delegation branch above is engine-independent (ACS workers
    # inherit the user/tenant model, ADR-0112) and is intentionally NOT gated.
    _engine_msg = _engine_unavailable_message(_os_engine)
    if _engine_msg is not None:
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "configured engine not drivable by web-chat",
        })
        _audit_emit(sess, "web.turn.completed", rc=1, result_chars=len(_engine_msg),
                    usage=None, reason="engine_not_drivable")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(rc=1)
        yield {"type": "delta", "text": _engine_msg}
        yield {"type": "result", "text": _engine_msg, "usage": None}
        touch(sess, increment_turn=True)
        # Phase 2a: Complete context with error code for this error path
        _exec_ctx = None
        try:
            _exec_ctx_builder.set_exit_code(1)
            _exec_ctx = _exec_ctx_builder.complete()
        except Exception:  # noqa: BLE001 — best-effort
            pass
        _append_turn(sess, "assistant", [{"kind": "text", "text": _engine_msg}],
                     execution_context=_exec_ctx.to_dict() if _exec_ctx else None)
        _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)
        yield {"type": "done"}
        return

    # Snapshot workdir before subprocess so we can detect new output files.
    _before_files: set[Path] = set(sess.workdir.rglob("*")) if sess.workdir.exists() else set()
    # Inject CORVIN_SESSION_DIR so the delegation MCP server can locate the
    # session workdir and write WDAT run directories for the Audit graph.
    # Per-subprocess env copy keeps concurrent sessions isolated.
    # The worker and every MCP server it starts act for THIS session's tenant: the
    # orchestration MCP server reads CORVIN_TENANT_ID (d7f9cbb77 took it from the env instead
    # of a caller-supplied id); without it a tenant-B chat ran and resumed tenant _default's
    # workflows on a multi-tenant host (review 2026-10-21).
    # The console's own stored secrets never pass through here: the CorvinTV route hands its
    # stored OpenAI TTS key to the video JOB process only (``video_producer_api._job_env``), so
    # ``os.environ`` carries nothing to strip (review 2026-10-21, T-0245).
    _spawn_env = {**os.environ, "CORVIN_SESSION_DIR": str(sess.workdir), "CORVIN_TENANT_ID": str(sess.tenant_id)}
    # Review R2-3: the console chat is the operator's (local-login: localhost only, credential-less), so its worker is
    # marked as the owner's turn. The corvin-plugin-from-idea script decides POSITIVELY on this marker - a process
    # without it (gateway run, scheduler, A2A, console /task pool, a hand-started CLI) is refused. A bridge variable
    # inherited by the console process must not make the turn look like a chat of someone else.
    _spawn_env["CORVIN_SENDER_ROLE"] = "owner"
    _spawn_env.pop("CORVIN_CHANNEL_ID", None)
    # A script the worker runs (corvin-plugin-from-idea) must reach THIS console: its default is :8765, so on a console
    # with another port it created the project in whatever other Corvin was running there (measured 2026-12-10).
    # An operator's CORVIN_URL stays only where the console does not know its own address; one inherited from the worker of
    # another console must not win.
    if any(os.environ.get(k, "").strip() for k in ("CORVIN_CONSOLE_BASE_URL", "CORVIN_CONSOLE_PORT")) or not _spawn_env.get("CORVIN_URL"):
        _spawn_env["CORVIN_URL"] = _console_base_url()
    # ADR-2236: without this the CLI stops a background sub-agent 600 s after the
    # model's last answer, whatever the scope cap says (bg_scope.cli_env).
    if (_bgs_env := _load_bg_scope()) is not None and hasattr(_bgs_env, "cli_env"):
        _spawn_env.update(_bgs_env.cli_env(_spawn_env))
    _att_parts = _project_attachment_parts(sess)          # ADR-2317: project rules reach the context, the project is never the cwd
    if _att_parts:
        _spawn_env.update(_att_parts["env"])
    # T-0230 — the spawn must go where the L35 gate looked. `check_console_spawn_or_refusal`
    # validates the host of the provider assigned to claude_code, so the env carries that
    # provider's route (the bridge does the same through the same function) and an inherited
    # ANTHROPIC_BASE_URL can no longer send the turn somewhere else. A provider that is
    # assigned but whose route cannot be built refuses the turn instead of falling back to
    # the default endpoint, which the egress policy may forbid.
    _route_problem: "str | None" = None
    if _l34_route.rerouted:
        # ADR-2268: a sensitive turn runs on the operator-declared provider. The env is built
        # strictly (never degrades to the default endpoint, host checked against the declaration
        # AND against the host L35 judged), and the model goes verbatim: normalise_pin() would
        # alter an id the declaration lists, and the OS-model resolver knows nothing of it.
        try:
            from engine_models import (  # noqa: PLC0415
                ProviderRouteError as _RouteErr, resolve_provider_env_strict as _strict_env,
            )
            from spawn_gates import _provider_current_host as _route_host  # noqa: PLC0415
            _strict, _verified = _strict_env(
                str(sess.tenant_id), _l34_route.provider, _l34_route.model_id,
                base_env=_spawn_env)
            if _verified != _route_host(str(sess.tenant_id), _l34_route.provider, None):
                raise _RouteErr("host_mismatch", _l34_route.provider)
            _spawn_env.clear()
            _spawn_env.update(_strict)
            if "--model" in args:
                args[args.index("--model") + 1] = _l34_route.model_id
            else:
                args += ["--model", _l34_route.model_id]
        except Exception as _exc:  # noqa: BLE001 — a route that cannot be built refuses the turn
            _route_problem = (
                "[security] The sensitive-data route could not be built "
                f"({getattr(_exc, 'code', type(_exc).__name__)}) — request blocked.")
    elif _os_engine == "claude_code":
        try:
            from engine_models import apply_claude_code_provider_env as _apply_route  # noqa: PLC0415
        except ImportError:  # stripped layout: no providers, nothing to agree with
            _apply_route = None  # type: ignore[assignment]
        if _apply_route is not None:
            _route_problem = _apply_route(
                _spawn_env, str(sess.tenant_id), task_input=_task_text)
    if _route_problem is not None:
        await _os_audit_off_loop("os_turn.started", {"model": _os_model_used})
        tm.record_event(task_id, {
            "event": "task.failed", "exit_code": 1,
            "error": "provider route could not be built",
        })
        _audit_emit(sess, "web.turn.completed", rc=1, result_chars=len(_route_problem),
                    usage=None, reason="provider_route_unavailable")
        _route_meta["no_engine"] = True
        await _os_emit_completed_off_loop(rc=1)
        yield {"type": "delta", "text": _route_problem}
        yield {"type": "result", "text": _route_problem, "usage": None}
        touch(sess, increment_turn=True)
        _append_turn(sess, "assistant", [{"kind": "text", "text": _route_problem}])
        yield {"type": "done"}
        return
    # ADR-2268: one claude session per endpoint. The CLI resumes (`--continue`) whatever session
    # sits under its cwd, so a rerouted exchange in the session workdir would be replayed to the
    # DEFAULT endpoint by the next native turn, and a rerouted turn would resume a native session
    # the provider is not cleared to read. A rerouted turn runs in `<workdir>/.route-<provider>/`;
    # `<workdir>/.cli_session` / `<route dir>/.cli_session` record that a CLI session exists there.
    # A native turn resumes only when no route session exists in this chat or the native session
    # itself is recorded (sessions from before this change carry no marker and no route dir).
    _cli_cwd = sess.workdir
    _cont_wanted = "--continue" in args
    try:
        from session_state import route_session_dir as _route_dir  # noqa: PLC0415
        if _l34_route.rerouted:
            _cli_cwd = _route_dir(sess.workdir, str(_l34_route.provider or "route"))
            _cli_cwd.mkdir(parents=True, exist_ok=True)
            _view = Path(sess.workdir) / ".corvin-history.md"
            if _view.is_file():
                shutil.copyfile(_view, _cli_cwd / ".corvin-history.md")
            _cont_wanted = _cont_wanted and (_cli_cwd / ".cli_session").exists()
        else:
            _has_route = any(p.is_dir() for p in Path(sess.workdir).glob(".route-*"))
            _cont_wanted = _cont_wanted and (
                not _has_route or (Path(sess.workdir) / ".cli_session").exists())
        (_cli_cwd / ".cli_session").touch()
    except Exception:  # noqa: BLE001 — never resume across routes if the isolation cannot be set up
        if _l34_route.rerouted:
            _route_problem_iso = ("[security] The sensitive-data route could not be built "
                                  "(session_isolation) — request blocked.")
            yield {"type": "delta", "text": _route_problem_iso}
            yield {"type": "result", "text": _route_problem_iso, "usage": None}
            touch(sess, increment_turn=True)
            _append_turn(sess, "assistant", [{"kind": "text", "text": _route_problem_iso}])
            yield {"type": "done"}
            return
        _cont_wanted = False
    if not _cont_wanted:
        args[:] = [a for a in args if a != "--continue"]
    # ADR-2241 amendment: a PreToolUse hook on Bash snapshots the files a command
    # names BEFORE it runs, so its card can show what it changed. Per-turn dir,
    # removed in the turn's `finally`; a failure here only means "no Bash diff".
    _bash_snap = ""
    try:
        from . import bash_diff as _bash_diff  # noqa: PLC0415
        _bash_snap = _bash_diff.make_snap_dir()
        _bash_settings = Path(_bash_snap) / "hook-settings.json"
        _bash_settings.write_text(_bash_diff.hook_settings_json(), encoding="utf-8")
        args += ["--settings", str(_bash_settings)]
        _spawn_env[_bash_diff.SNAP_ENV] = _bash_snap
    except Exception:  # noqa: BLE001
        if _bash_snap:
            _bash_diff.remove_snap_dir(_bash_snap)
        _bash_snap = ""
    _spawn_kwargs: dict[str, Any] = dict(
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(_cli_cwd),
        env=_spawn_env,
        limit=8 * 1024 * 1024,  # 8 MB — default 64 KB is too small for large tool results
    )
    # Windows .cmd/.bat shim: spawn through cmd.exe with _win_shim's
    # cmd.exe-safe quoting (doubled inner quotes) instead of letting
    # create_subprocess_exec's list2cmdline hand untrusted argv to cmd's
    # re-parser. POSIX and direct .exe launches keep create_subprocess_exec
    # byte-for-byte (Linux/macOS behaviour unchanged).
    _is_win_cmd_shim = (
        sys.platform == "win32" and args
        and isinstance(args[0], str)
        and args[0].lower().endswith((".cmd", ".bat"))
    )
    try:
        if _is_win_cmd_shim:
            from agents._win_shim import cmd_quote  # noqa: PLC0415
            _cmd_line = " ".join(cmd_quote(a) for a in args)
            proc = await asyncio.create_subprocess_shell(_cmd_line, **_spawn_kwargs)
        else:
            proc = await asyncio.create_subprocess_exec(*args, **_spawn_kwargs)
    except FileNotFoundError as e:
        binary = _claude_binary()
        if e.filename and str(e.filename) != binary and binary not in str(e.filename or ""):
            msg = f"workdir missing: {sess.workdir}"
        else:
            msg = (
                f"Claude Code CLI not found ({binary!r}). "
                "To fix: install it from https://claude.ai/code, then restart the server, "
                "and check the engine setup on Setup → Engines."
            )
        if _bash_snap:
            _bash_diff.remove_snap_dir(_bash_snap)
        yield {"type": "error", "message": msg}
        yield {"type": "done"}
        return
    except OSError as e:
        if _bash_snap:
            _bash_diff.remove_snap_dir(_bash_snap)
        yield {"type": "error", "message": f"subprocess spawn failed: {e}"}
        yield {"type": "done"}
        return

    # Subprocess materialized → the turn is real; paired completed is
    # guaranteed via _os_emit_completed on every exit path below. Carries
    # the requested model so a RUNNING turn is already attributable
    # (EU AI Act Art. 12); completed overwrites with the subprocess-
    # confirmed model.
    # Record task.started ONLY now, carrying the real `claude` subprocess pid:
    # the boot stale-task reaper (TaskManager._task_pid_alive) probes this pid
    # with os.kill(pid, 0) and confirms it is a `claude` engine via
    # /proc/<pid>/cmdline. Without a recorded pid the reaper treated every live
    # console turn as an orphan and could falsely finalize a running turn.
    tm.record_event(task_id, {
        "event": "task.started", "engine": "claude",
        "turn": sess.turn_count, "pid": proc.pid,
    })
    if _fg_injected and _fg_block and _fg_block in _cel_brief_text:
        try:  # follow-up grading: THIS engine received these skills; the next prompt grades them
            from . import followup_grading as _fg  # noqa: PLC0415
            _fg.record_turn_skills(sess.tenant_id, sess.chat_key, tasks_dir=tasks_dir,
                                   run_id=task_id, skill_names=_fg_injected)
        except Exception:  # noqa: BLE001 — grading bookkeeping never breaks a turn
            pass
    # synchronous on purpose: the CLI process is already spawned and the try that kills
    # it on a cancel starts below — an await here could strand it (review 2026-11-06)
    _os_audit("os_turn.started", {"model": _os_model_used})
    # routed_model: the selector's choice, known before the spawn, so the chat can name
    # the model of a running turn. The confirmed model arrives only on turn_usage.
    yield {"type": "engine", "engine": _os_engine or "claude_code",
           "label": "Claude Code (OS-Engine)", "routed_model": _os_model or None}

    _facts = _turn_facts(sess, prompt, resume=resume)
    # Feed the prompt as the FIRST framed `--input-format stream-json` user
    # message, and — ADR-2220 — leave stdin OPEN and registered for `/btw`
    # instead of closing it immediately: closing here is exactly what made
    # mid-stream `/btw` impossible in the web console before this change
    # (chat_runtime.py's own docstring used to list it under "What is NOT in
    # v1"). The pipe is unregistered + closed the moment the first `result`
    # event arrives below, or on any abnormal exit (see the CancelledError
    # handler and the `finally` block) — never left open past the turn.
    assert proc.stdin is not None
    _btw_stdin_registered = False
    _btw_written: list[dict[str, Any]] = []
    _btw_rest: list[dict[str, Any]] = []
    try:
        # ADR-0395: when cache-stable CEL is on, the volatile context rides here (in the
        # user message), not in the cached system prompt. Prefix it to the real prompt.
        # R2-E1 (2026-09-07): byte 0 of the stdin user text is ALWAYS the
        # shared non-slash sentinel (agents.claude_code.guard_prompt_head) —
        # `claude -p` expands a leading "/name" into a slash command / skill
        # on the stdin transport too, and the CEL prefix is conditional.
        from agents.claude_code import guard_prompt_head as _guard_prompt_head  # noqa: PLC0415
        _user_prefix = "\n\n".join(x for x in (_volatile_user_prefix, _facts) if x)
        _worker_prompt = _guard_prompt_head((_user_prefix + "\n\n" + _engine_prefix + prompt)
                                            if _user_prefix else _engine_prefix + prompt)
        _init_payload = {"type": "user", "message": {"role": "user", "content": _worker_prompt}}
        proc.stdin.write((json.dumps(_init_payload, ensure_ascii=False) + "\n").encode("utf-8"))
        await proc.stdin.drain()
        # Registered AFTER the initial write+drain succeeds — a racing /btw
        # can never land ahead of the turn's own first message (mirrors
        # ClaudeCodeEngine.spawn()'s "feed the initial user message before
        # yielding any events" ordering). Notes queued during the pre-spawn
        # window are written first, synchronously, so a direct /btw cannot
        # overtake them (CONCEPT-0107).
        _btw_written, _btw_rest = _btw_write_pending(proc.stdin, sess.chat_key)
        if _btw_written:
            _btw_flushing[sess.chat_key] = asyncio.Event()
        _register_stdin_web(sess.chat_key, proc.stdin)
        _btw_stdin_registered = True
        if _btw_written:
            await proc.stdin.drain()
    except (OSError, BrokenPipeError):
        # The pipe is gone: nothing written in this block reached the CLI.
        _btw_rest = _btw_rest + _btw_written
        _btw_written = []
    except BaseException:
        # Cancelled mid-flush: the turn is going away. Record what was taken
        # from the queue (it must not vanish), stop routing notes to this
        # stdin, and do not leave the CLI behind.
        _btw_record(sess, _btw_rest + _btw_written, "undelivered")
        if _btw_stdin_registered:
            _unregister_stdin_web(sess.chat_key)
            _btw_stdin_registered = False
        _ev_flush = _btw_flushing.pop(sess.chat_key, None)
        if _ev_flush is not None:
            _ev_flush.set()
        with contextlib.suppress(Exception):
            _kill_proc_tree(proc, "btw_flush_cancelled")
        raise
    _btw_flush_events = (_btw_record(sess, _btw_written, "injected")
                         + _btw_record(sess, _btw_rest, "undelivered"))
    _ev_flush = _btw_flushing.pop(sess.chat_key, None)
    if _ev_flush is not None:
        _ev_flush.set()     # direct notes waiting behind the flush may go now
    for _ev in _btw_flush_events:
        yield _ev

    assert proc.stdout is not None
    final_text_parts: list[str] = []
    # Mirror of the parts we yield to the client, in the same shape the
    # frontend's MessagePart union expects — so the turns.jsonl can be
    # replayed verbatim on re-open.
    assistant_parts: list[dict[str, Any]] = []
    _diff_parts: dict[str, dict[str, Any]] = {}  # ADR-2241: tool_use id -> its card
    _bash_ids: set[str] = set()                  # ADR-2241 amendment: ids of Bash cards
    _diff_budget = _DIFF_TURN_BUDGET
    # `last_usage` is initialised at the top of this function (see the comment
    # there) — it must NOT be re-bound here, or the early-emit paths above go
    # back to raising NameError.
    result_text: str = ""
    # Set at the result event; must exist even if the turn produces none (error,
    # kill, no output), because the final-result emit below reads it.
    _ann_pending: bool = False
    saw_any_event = False

    # Flag: True only when stdout is fully drained normally. Used in the
    # finally block to decide whether to kill the subprocess — we must not
    # kill on normal completion, but must kill on CancelledError, GeneratorExit,
    # or any other abnormal exit (prevents orphaned subprocesses when the
    # WebSocket client disconnects mid-turn).
    _stdout_drained_normally = False
    # ADR-2236: background children of this turn (Bash/Monitor/Agent run_in_background).
    # The CLI keeps the process alive until they end and emits one `result` per wake-up,
    # so the FIRST result is not the end of the turn. No children => every line below is
    # inert and the turn is byte-identical to before.
    _bgs = _load_bg_scope()                                                  # ADR-2236
    _bg = _bgs.ScopeTracker(scope_id=_os_turn_id, tenant_id=sess.tenant_id) if _bgs else None  # ADR-2236
    _bg_held = ""            # ADR-2236 delay-by-one: newest result seen while NO child was open
    _bg_last_interim = ""    # ADR-2236
    _bg_cut: str | None = None   # ADR-2236 "child_cap" | "wakeup_cap"
    _bg_stdin_held = False   # ADR-2236 stdin kept open while a background child runs
    _bg_watch = None         # ADR-2236 cap watchdog task
    _bg_t0 = time.time()     # ADR-2236
    if _bg is not None:      # ADR-2236
        async def _bg_cap_watch() -> None:
            nonlocal _bg_cut
            cap = _bgs.child_max_s()
            while proc.returncode is None:
                await asyncio.sleep(1.0)
                if _bg.open_children and _bg.oldest_open_age() > cap:
                    _bgs.emit_audit("bgscope.child_cap_exceeded", tenant_id=_bg.tenant_id,
                                    scope_id=_bg.scope_id, children_open=len(_bg.open_children),
                                    limit_s=int(cap), age_s=int(_bg.oldest_open_age()))
                    _bg_cut = "child_cap"
                    _stop_proc(proc, reason="child_cap", tenant_id=sess.tenant_id,
                               sid_fingerprint=sid_fingerprint)
                    return
        _bg_watch = asyncio.create_task(_bg_cap_watch())
    try:
        async for raw in proc.stdout:
            saw_any_event = True
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type")
            if etype in ("assistant", "result"):
                # ADR-0001 (Child Safety): a PreResponse layer may replace the model's text BEFORE it is recorded,
                # shown or spoken. Without such a layer this is one cached check.
                from core.child_safety import response as _cs_resp  # noqa: PLC0415
                if _cs_resp.active(sess.tenant_id):
                    evt = await asyncio.to_thread(_cs_resp.filter_event, sess.tenant_id, evt)
            if _bg is not None and etype == "system":                          # ADR-2236
                _bg_trs = _bg.feed(evt, time.time())                            # ADR-2236
                for _tr in _bg_trs:                                             # ADR-2236
                    _bgs.audit_transition(_bg, _tr)                             # ADR-2236
                if _bg_trs:                                                     # ADR-2236
                    yield _bg_status_event(_bgs, _bg)                           # ADR-2236
                if _bg_stdin_held and not _bg.open_children:                    # ADR-2236
                    _bg_stdin_held = False                                      # last child ended: let the CLI EOF
                    with contextlib.suppress(OSError, BrokenPipeError, RuntimeError):
                        proc.stdin.close()
            if etype == "system" and evt.get("subtype") == "init":
                # Subprocess-confirmed model — authoritative over the
                # requested one (CLI may alias/upgrade model ids).
                if evt.get("model"):
                    _os_model_used = str(evt["model"])
                    _turn_model_confirmed = _os_model_used
            elif etype == "rate_limit_event":
                # Provider quota windows (five_hour / seven_day reset instants).
                from . import rate_limit_windows as _rlw  # noqa: PLC0415
                _rlw.record(sess.tenant_id, evt)
            elif etype == "assistant":
                # Stream-json assistant event — extract text deltas.
                msg = evt.get("message") or {}
                # A sub-agent's own messages carry parent_tool_use_id: its narration is not
                # the answer, so it is neither streamed nor saved as the main model's text
                # (its tool calls still are: visibility and the turn-recovery effect class).
                _from_subagent = bool(evt.get("parent_tool_use_id"))
                for block in (msg.get("content") or []):
                    if isinstance(block, dict):
                        btype = block.get("type")
                        if btype == "text" and block.get("text") and not _from_subagent:
                            text = str(block["text"])
                            final_text_parts.append(text)
                            assistant_parts.append({"kind": "text", "text": text})
                            tm.record_event(task_id, {"event": "stream_token", "chunk": text})
                            yield {"type": "delta", "text": text}
                        elif btype == "tool_use":
                            tname = block.get("name") or ""
                            if _bg is not None:                                 # ADR-2236
                                _bg.note_tool_use(block.get("id") or "", tname)  # ADR-2236
                            tinput = block.get("input") or {}
                            # Sanitize tool input for UI display + persistence: extract only safe,
                            # non-sensitive parameters (GDPR Art. 5 data-minimisation).
                            # The raw input never leaves the server. Safe params only: cmd name,
                            # file name (not full path), URLs, patterns — no secrets exposed.
                            # (An EXECUTED file tool's diff is shown from its RESULT instead,
                            # bounded and credential-gated — ADR-2241, see _tool_result_diff.)
                            safe_input = _sanitize_tool_input(tname, tinput)

                            tool_id = str(block.get("id") or "")
                            # turn_recovery idempotency (ADR-2261): a Bash command whose first word
                            # is a sender (git push, curl, gh, mail, ssh …) makes the turn
                            # non-rerunnable. Only a closed class is recorded, never the command.
                            _effect_class = _bash_effect_class(tinput) if tname == "Bash" else None
                            event_payload = {"kind": "tool", "name": tname, "input": safe_input}
                            if tool_id and tname in _DIFF_TOOLS:
                                # ADR-2241: the card's diff arrives with the tool's
                                # result (user event below), keyed by this id.
                                event_payload["id"] = tool_id
                                _diff_parts[tool_id] = event_payload
                            elif tool_id and tname == "Bash" and _bash_snap:
                                # ADR-2241 amendment: its diff is rebuilt from the
                                # hook's pre-run snapshot of the files it names.
                                event_payload["id"] = tool_id
                                _diff_parts[tool_id] = event_payload
                                _bash_ids.add(tool_id)
                            assistant_parts.append(event_payload)
                            # GDPR Art. 5 data-minimisation: record tool name only,
                            # never tool input (may contain paths, vault secrets).
                            tm.record_event(task_id, {
                                "event": "tool_use",
                                "tool_name": tname,
                                **({"effect_class": _effect_class} if _effect_class else {}),
                            })
                            _os_tools_called += 1
                            _os_tool_seq += 1
                            # Phase 2a: Track tool call in execution context
                            _exec_ctx_builder.add_tool_call()
                            # Chain: tool name + seq only, never inputs (GDPR Art. 5)
                            await _os_audit_off_loop("os_turn.tool_called", {
                                "tool_name": tname, "seq": _os_tool_seq,
                            })
                            if sess.activity_turn is not None:       # CONCEPT-0128: the explorer's own derived detail, never the input
                                sess.activity_turn.tool(tname, tinput, tool_id=tool_id, sub=_from_subagent)
                            yield {
                                "type": "tool_use",
                                "name": tname,
                                "input": safe_input,
                                **({"id": event_payload["id"]} if "id" in event_payload else {}),
                            }
            elif etype == "user" and _diff_parts:
                # ADR-2241: an EXECUTED Edit/MultiEdit/Write carries the CLI's own
                # structuredPatch here; a denied/failed one carries an error string.
                _tr_ids = [b.get("tool_use_id") for b in ((evt.get("message") or {}).get("content") or [])
                           if isinstance(b, dict) and b.get("type") == "tool_result"]
                _part = _diff_parts.pop(_tr_ids[0], None) if len(_tr_ids) == 1 else None
                if _part is not None and _tr_ids[0] in _bash_ids:
                    # Bash: file IO + difflib off the event loop (a stalled loop
                    # stalls every chat); same bound + credential gate as Edit.
                    _bash_ids.discard(_tr_ids[0])
                    _bl = await asyncio.to_thread(_bash_diff.diff_from_snapshot, _bash_snap, _tr_ids[0])
                    _fields = _finalize_diff_lines(_bl) if _bl else None
                else:
                    _fields = _tool_result_diff(evt.get("tool_use_result")) if _part is not None else None
                if _fields and len(_fields.get("diff", "")) > _diff_budget:
                    _fields = {"diff_withheld": "turn_budget"}
                if _fields:
                    _diff_budget -= len(_fields.get("diff", ""))
                    _part.update(_fields)
                    yield {"type": "tool_diff", "id": _part["id"], **_fields}
            elif etype == "result":
                # ADR-2220: unregister + close stdin the moment the first
                # `result` event arrives — mirrors the bridge adapter's
                # `_unregister_stdin` call at the identical point. A /btw
                # racing in after this gets "no_active_stream" (checked via
                # the registry, which is now empty) rather than writing into
                # a pipe whose reader is about to exit.
                if _btw_stdin_registered:
                    _unregister_stdin_web(sess.chat_key)
                    _btw_stdin_registered = False
                    with _running_stdins_web_guard:
                        _btw_stdin_closed.add(sess.chat_key)
                    # With a child still running stdin stays open and is closed below once
                    # the last child has ended. (The 600 s cut measured on 2026-10-21 is the
                    # CLI's print-mode background-wait ceiling, counted from the last turn,
                    # not from stdin EOF; _spawn_env aligns it with the scope cap.)
                    if _bg is not None and _bg.open_children:
                        _bg_stdin_held = True
                    else:
                        with contextlib.suppress(OSError, BrokenPipeError, RuntimeError):
                            proc.stdin.close()
                    # The reply may keep streaming (annotation, background
                    # children), but it can no longer be steered: say so, so
                    # the composer stops offering it (CONCEPT-0107).
                    yield {"type": "btw_window_closed"}
                # An injected /btw yields a SECOND result after the turn's own
                # one; accumulate so TTS and the ledger keep the main answer.
                _this_result = evt.get("result") or ""
                if _fg_injected and evt.get("is_error"):
                    # An error answer is not an outcome the skills produced: no follow-up grade.
                    with contextlib.suppress(Exception):
                        from . import followup_grading as _fg  # noqa: PLC0415
                        _fg.forget_chat(sess.tenant_id, sess.chat_key)
                if _bg is not None:                                              # ADR-2236
                    _bg.note_result(evt)                                         # ADR-2236
                    for _tr in _bg.flush():                                      # ADR-2236
                        _bgs.audit_transition(_bg, _tr)                          # ADR-2236
                if _bg is not None and (_bg.open_children or _bg.all_children):  # ADR-2236
                    last_usage = evt.get("usage") or {}                          # ADR-2236
                    _cli_cost = _chat_cost_from_result(evt) or _cli_cost
                    _exec_ctx_builder.set_usage(last_usage)                      # ADR-2236
                    if _bg_held and _this_result.strip():                        # ADR-2236
                        _bg_last_interim = _bg_held                              # ADR-2236
                        yield {"type": "result", "text": _bg_held, "usage": last_usage,  # ADR-2236
                               "annotation_pending": False, "interim": True,     # ADR-2236
                               "pending_children": len(_bg.open_children)}       # ADR-2236
                        _bg_held = ""                                            # ADR-2236
                    if _this_result.strip():                                     # ADR-2236
                        if _bg.open_children:                                    # ADR-2236
                            _bg_last_interim = _this_result                      # ADR-2236
                            yield {"type": "result", "text": _this_result,       # ADR-2236
                                   "usage": last_usage, "annotation_pending": False,  # ADR-2236
                                   "interim": True,                              # ADR-2236
                                   "pending_children": len(_bg.open_children)}   # ADR-2236
                        else:                                                    # ADR-2236
                            _bg_held = _this_result                              # ADR-2236
                    if _bg.open_children and _bg.results_seen == 1:              # ADR-2236
                        _bgs.emit_audit("bgscope.waiting", tenant_id=_bg.tenant_id,  # ADR-2236
                                        scope_id=_bg.scope_id,                   # ADR-2236
                                        children_open=len(_bg.open_children),    # ADR-2236
                                        wakeups=_bg.wakeups)                     # ADR-2236
                    if _bg.wakeups > _bgs.wakeup_max() and _bg.open_children:    # ADR-2236
                        _bgs.emit_audit("bgscope.wakeup_cap_exceeded",           # ADR-2236
                                        tenant_id=_bg.tenant_id, scope_id=_bg.scope_id,  # ADR-2236
                                        children_open=len(_bg.open_children),    # ADR-2236
                                        wakeups=_bg.wakeups, limit=_bgs.wakeup_max())  # ADR-2236
                        _bg_cut = "wakeup_cap"                                   # ADR-2236
                        _stop_proc(proc, reason="wakeup_cap", tenant_id=sess.tenant_id,  # ADR-2236
                                   sid_fingerprint=sid_fingerprint)
                        break                                                    # ADR-2236
                    continue                                                     # ADR-2236
                if result_text and _this_result:
                    result_text = result_text + "\n\n" + _this_result
                else:
                    result_text = result_text or _this_result or "".join(final_text_parts)
                last_usage = evt.get("usage") or {}
                _cli_cost = _chat_cost_from_result(evt) or _cli_cost
                # Phase 2a: Extract token usage from stream-json result event
                _exec_ctx_builder.set_usage(last_usage)
                # annotation_pending tells the client "a second, final result
                # event is coming — render this text but do NOT speak it yet".
                # Without it the client spoke both events and paid for two full
                # server-side syntheses per annotated turn. Whenever this is
                # True a final result event is GUARANTEED below, even if the
                # annotation comes back empty — otherwise the turn would never
                # be spoken at all.
                _ann_pending = bool(result_text.strip()) and _annotation_enabled()
                # outcome (T-0250): a result with no background scope is a clean finish.
                # The web client renders "cut" / "process_died" on the turn (chat-registry
                # -> turn-outcome.ts); "ok" is what every closing result of a CLI turn says.
                yield {
                    "type":   "result",
                    "text":   result_text,
                    "usage":  last_usage,
                    "annotation_pending": _ann_pending,
                    "outcome": "ok",
                }
        _stdout_drained_normally = True
    except (asyncio.CancelledError, GeneratorExit):
        # GeneratorExit (consumer aclose() on a client mid-turn disconnect) is a
        # BaseException sibling of CancelledError and was NOT caught here — so the
        # claude OS path orphaned its engine.span.start / os_turn.started with no
        # matching end (ADR-0171 pairing invariant; the delegation path
        # already catches both). Emit the paired completion before re-raising.
        _audit_emit(sess, "web.turn.cancelled")
        _os_emit_completed(rc=-1)
        # Was the ANSWER already delivered? `result_text` is set when the closing
        # result was yielded; `_bg_last_interim` when the answer went out as an
        # interim result with background children still open (ADR-2236). Then the
        # text is complete — mark only what was really cut (the background work),
        # and tell the finaliser so turn recovery does not re-run the request
        # (round 2, 2026-10-21: a restart inside a background scope repeated the
        # answer and started the background job a second time).
        # (`open_children` is NOT consulted: the restart's SIGTERM reaches the
        # background child first, the CLI reports it finished and the set is
        # already empty when this handler runs — measured on the fresh system.)
        if result_text.strip():
            sess.in_flight_answered = "final"
            _cut_marker = ""
        elif _bg_last_interim.strip():
            sess.in_flight_answered = "children_open"
            _cut_marker = "\n[background work interrupted here]"
        else:
            _cut_marker = "\n[answer cancelled here]"
        # The user already saw the streamed part of the answer: keep it, marked,
        # so the session ledger re-supplies what was said instead of "(no text
        # answer)" (review R5-7). Synchronous file I/O — no await after a cancel.
        if final_text_parts:
            try:
                _append_turn(sess, "assistant",
                             [{"kind": "text",
                               "text": "".join(final_text_parts) + _cut_marker}],
                             cli_spawned=True)
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        # ADR-2220: idempotent safety net — covers CancelledError/
        # GeneratorExit, any other exception, AND the (rare) normal-
        # completion path where the subprocess exited with no `result`
        # event at all (e.g. error-before-first-token). Without this a
        # killed/aborted turn would leave a stale, now-dead stdin pointer
        # registered, and the NEXT turn for the same chat_key would silently
        # inherit it until overwritten by its own _register_stdin_web call —
        # harmless in practice (stale pipe write just fails closed →
        # "no_active_stream"), but leaving it unregistered immediately is
        # the honest invariant to keep.
        if _bg_watch is not None:                                                # ADR-2236
            _bg_watch.cancel()                                                   # ADR-2236
        if _bg_stdin_held and proc.stdin is not None:                            # ADR-2236
            with contextlib.suppress(OSError, BrokenPipeError, RuntimeError):
                proc.stdin.close()
        if _bash_snap:
            _bash_diff.remove_snap_dir(_bash_snap)   # ADR-2241 amendment
        if _btw_stdin_registered:
            _unregister_stdin_web(sess.chat_key)
        if not _stdout_drained_normally:
            # Abnormal exit (CancelledError, GeneratorExit from aclose(), or
            # any other exception). Kill the subprocess so it does not become
            # an orphan that blocks on a full stdout pipe.
            try:
                # The reason is the operator's cancel if one was noted, else the abnormal exit itself.
                _why = _peek_cancel_reason(sess.tenant_id, sess.sid) or "turn_aborted"
                if _bg is not None and _bg.open_children:                        # ADR-2236
                    _stop_proc(proc, reason=_why, tenant_id=sess.tenant_id,  # SIGKILL would orphan the children
                               sid_fingerprint=sid_fingerprint)              # ADR-2236
                else:
                    from corvin_core.process_signals import hard_kill  # noqa: PLC0415
                    hard_kill(proc, reason=_why, tenant_id=sess.tenant_id, sid_fingerprint=sid_fingerprint)
            except (ProcessLookupError, OSError):
                pass

    rc = await proc.wait()
    if _bg_watch is not None:                                                    # ADR-2236
        _bg_watch.cancel()                                                       # ADR-2236
        with contextlib.suppress(asyncio.CancelledError, Exception):             # ADR-2236
            await _bg_watch                                                      # ADR-2236
    if _bg is not None:                                                          # ADR-2236
        for _tr in _bg.finalize(time.time()):                                    # ADR-2236
            _bgs.audit_transition(_bg, _tr)                                      # ADR-2236
        if _bg.all_children:                                                     # ADR-2236
            if _bg_cut:                                                          # ADR-2236
                # We ended it on purpose: not a failure, and the user is told what was cut.
                rc = 0                                                           # ADR-2236
                _cut = _bgs.cut_message(                                         # ADR-2236
                    _bg_cut, _bg.open_children,                                  # ADR-2236
                    limit=_bgs.child_max_s() if _bg_cut == "child_cap" else float(_bgs.wakeup_max()),  # ADR-2236
                    partial=_bg_held)                                            # ADR-2236
                final_text_parts.append("\n\n" + _cut)                          # ADR-2236
                assistant_parts.append({"kind": "text", "text": "\n\n" + _cut})
                yield {"type": "delta", "text": "\n\n" + _cut}                   # ADR-2236
                result_text = _cut                                               # ADR-2236
            elif _bg.open_children and rc != 0:                                  # ADR-2236
                # EOF with a child still open and a non-zero exit: the CLI only exits AFTER
                # its children end, so this was a kill or a crash — never a clean finish.
                _died = _bgs.died_message(_bg.open_children, partial=_bg_held)   # ADR-2236
                _bgs.emit_audit("bgscope.cancelled", tenant_id=_bg.tenant_id,    # ADR-2236
                                scope_id=_bg.scope_id,                           # ADR-2236
                                children_open=len(_bg.open_children),            # ADR-2236
                                reason_code="process_died")                      # ADR-2236
                _bg_cut = "process_died"                                         # ADR-2236
                final_text_parts.append("\n\n" + _died)                         # ADR-2236
                assistant_parts.append({"kind": "text", "text": "\n\n" + _died})
                yield {"type": "delta", "text": "\n\n" + _died}                  # ADR-2236
                result_text = _died                                              # ADR-2236
            else:                                                                # ADR-2236
                # The closing message is the newest result seen while no child was open;
                # if the model produced none, a deterministic line (never the first answer again).
                if _bg_held:                                                             # ADR-2236
                    result_text = _bg_held                                               # ADR-2236
                elif _bg_last_interim:                                                   # ADR-2236
                    # No closing answer from the model (a child was cut and the CLI exited
                    # without a wake-up result): the deterministic line is part of the turn,
                    # so it is persisted and spoken like any other text - a final event alone
                    # left the saved chat ending on the stale "still running" message.
                    _closing = _bgs.closing_line(_bgs.children_facts(_bg))               # ADR-2236
                    final_text_parts.append("\n\n" + _closing)                          # ADR-2236
                    assistant_parts.append({"kind": "text", "text": "\n\n" + _closing})
                    yield {"type": "delta", "text": "\n\n" + _closing}                   # ADR-2236
                    result_text = _closing                                               # ADR-2236
            yield _bg_status_event(_bgs, _bg)                                    # ADR-2236
            _ann_pending = bool(result_text.strip()) and _annotation_enabled()   # ADR-2236
            # outcome (P1): "process_died" = the CLI was killed with children open, so this
            # text is a failure notice, not an answer; "cut" = we ended it on purpose; "ok" = clean.
            _outcome = "process_died" if _bg_cut == "process_died" else ("cut" if _bg_cut else "ok")
            yield {"type": "result", "text": result_text, "usage": last_usage,   # ADR-2236
                   "annotation_pending": _ann_pending, "final": True,            # ADR-2236
                   "pending_children": 0, "outcome": _outcome}                   # ADR-2236
            for _tr in _bg.end_all(time.time()):                                 # ADR-2236
                _bgs.audit_transition(_bg, _tr)                                  # ADR-2236
            _bgs.emit_audit("bgscope.completed", tenant_id=_bg.tenant_id,        # ADR-2236
                            scope_id=_bg.scope_id, children_total=len(_bg.all_children),  # ADR-2236
                            wakeups=_bg.wakeups,                                 # ADR-2236
                            duration_ms=int((time.time() - _bg_t0) * 1000),      # ADR-2236
                            end_reason=_bg_cut or "quiescent")                   # ADR-2236
    # synchronous on purpose: the answer was already yielded; a cancel at an await here
    # would skip persisting it below (review 2026-11-06)
    _os_emit_completed(rc)
    if rc != 0 and not saw_any_event:
        stderr_bytes = await (proc.stderr.read() if proc.stderr else asyncio.sleep(0, b""))
        msg = (stderr_bytes or b"").decode("utf-8", errors="replace")[-400:]
        yield {"type": "error", "message": f"claude exited {rc}: {msg.strip() or 'no stderr'}"}

    # Voice annotation suffix: LERN-ZUGABE + METAPHER, mirroring the
    # adapter.py voice pipeline used by Discord/WhatsApp.  Appended as a
    # delta so the chat bubble grows naturally; a second result event
    # updates latestResultText so TTS speaks the annotated version.
    # Gated on _ann_pending: a suffix the
    # client was never told to wait for would be persisted + voice_key'd but
    # never spoken, orphaning the turn's archived audio on a mid-turn toggle.
    _ann_suffix = ""
    if rc == 0 and result_text and _ann_pending:
        _ann_suffix = await _compute_web_annotation_suffix(result_text, sess.tenant_id)
    if _ann_suffix:
        yield {"type": "delta", "text": "\n\n" + _ann_suffix}
    # Emit the FINAL result whenever the first one was flagged annotation_pending
    # — including when the annotation came back empty (LLM skipped it, budget
    # spent, both backends down). The client is holding its voice waiting for
    # exactly this event; skipping it on the empty path would leave the turn
    # permanently unspoken.
    if _ann_pending:
        # Same outcome rule as the scope-end result: a killed turn's failure notice is not an answer.
        _ann_outcome = "process_died" if _bg_cut == "process_died" else ("cut" if _bg_cut else "ok")
        yield {"type": "result",
               "text": (result_text + "\n\n" + _ann_suffix) if _ann_suffix else result_text,
               "usage": last_usage,
               "annotation_pending": False,
               "outcome": _ann_outcome}

    # What actually served this turn: the model the CLI confirmed in its `init`
    # event and the raw `usage` of its `result` event. Nothing is estimated —
    # a turn without a usage object reports None and the UI says "unknown".
    # A field the CLI did not report stays None: a 0 here would read as a measured
    # zero in the UI, which is an estimate by another name.
    def _raw_count(key: str) -> int | None:
        v = last_usage.get(key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    # ``routed_model`` is what the selector chose before the spawn (the Models
    # page's binding choice); ``model`` is what the CLI confirmed. The UI shows
    # the confirmed one and names the routed one only when they differ.
    _turn_usage = {"model": _turn_model_confirmed or None,
                   "routed_model": _os_model or None,
                   "usage": ({
                       "input_tokens": _raw_count("input_tokens"),
                       "output_tokens": _raw_count("output_tokens"),
                       "cache_read_input_tokens": _raw_count("cache_read_input_tokens"),
                       "cache_creation_input_tokens": _raw_count("cache_creation_input_tokens"),
                   } if last_usage else None)}
    if _cli_cost:
        _turn_usage["cli_cost"] = _cli_cost
    yield {"type": "turn_usage", **_turn_usage}
    # ADR-0365 token metrics: the same measured usage, per session, in the tenant's own
    # <tenant_home>/learning/token_metrics.db (the Vibe dashboard's token panel). Imported
    # here since the hook existed and never called, so that panel read an empty table
    # (review 2026-11-05 LRN-14). Synchronous and non-blocking (queue + DB task).
    if _TOKEN_MEASUREMENT_AVAILABLE and last_usage:
        try:
            # user_id: the turn's consent subject - a console turn is the local
            # operator's, as browser/internal_auth's tool record states - so an
            # Art. 17 erasure by user finds the row, not only one by sid (RL-8).
            record_turn_metrics(turn_id=_os_turn_id, session_id=sess.sid,
                                tenant_id=sess.tenant_id,
                                input_tokens=_raw_count("input_tokens") or 0,
                                output_tokens=_raw_count("output_tokens") or 0,
                                user_id="local-operator:" + sess.tenant_id)
        except Exception as exc:  # noqa: BLE001 - telemetry never breaks a turn
            _log.warning("token metrics for turn %s not recorded: %s", _os_turn_id, exc)

    touch(sess, increment_turn=True)

    # G4 (ADR-0269 Phase-4b): close the outcome-feedback loop. This turn reached the
    # completion point, so success=True; attribute it to the stages that actually ran.
    # Ship-dark behind `outcome_feedback_loop` (default off): the grades are advisory
    # (grader="__loop__", non-promoting), so this NEVER changes which stage is default-
    # eligible — only an operator grade (G3) does that. Best-effort, never raises.
    try:
        if (_cel_record_outcome is not None and _cel_ran_stage_ids
                and _feature_flags.is_enabled("outcome_feedback_loop", sess.tenant_id)):
            _cel_record_outcome(sess.tenant_id, _cel_ran_stage_ids, True)
    except Exception:  # noqa: BLE001 — the loop never breaks a turn
        pass

    # ADR-0366: install any Console panels the worker generated this turn (it writes
    # them to corvin-panel*.html per the system prompt). Done here, in-console, so the
    # panel lands in the store with the tenant's own authority. Best-effort.
    _discarded_panels: list[str] = []
    try:
        _installed_panels = []
        # the CLI's own folder: a turn rerouted for sensitive data (ADR-2268) runs in a subfolder of the workdir
        for _pdir in dict.fromkeys((Path(sess.workdir), Path(_cli_cwd))):
            if any(_pdir.glob("corvin-panel*.html")):      # the history is read only when there is a file
                _installed_panels += _install_generated_panels(sess.tenant_id, _pdir,
                                                               requested=panel_wanted(sess, prompt),
                                                               discarded=_discarded_panels)
    except Exception:  # noqa: BLE001 — never let a panel install break the turn
        _installed_panels = []
    if _discarded_panels:
        # shown now AND kept in the stored answer, so a reload still says it (the worker's own text may claim a panel)
        final_text_parts.append(PANEL_DISCARDED_NOTE)
        yield {"type": "delta", "text": PANEL_DISCARDED_NOTE}
    for _p in _installed_panels:
        yield {"type": "delta",
               "text": f"\n\n✨ I built a panel — **{_p.get('title', 'Panel')}** — "
                       "it is already in the sidebar under **Plugins**."}

    # Persist the assistant turn (combined text-delta-runs + any
    # tool-use cards). The frontend's `<MessageBubble>` consumes the
    # same shape on rehydrate.
    combined_text = "".join(final_text_parts).strip()
    if _ann_suffix:
        combined_text = (combined_text + "\n\n" + _ann_suffix).strip()

    # ADR-0407 amendment — decision-point capture (OUTBOUND). If this final reply
    # offered the user a choice, persist it verbatim so a later "Option N" still
    # resolves after context compression. Ship-dark: the wrapper re-checks the
    # cel_load_bearing_anchor flag (OFF by default ⇒ no store write, no-op) and
    # never raises. Same (tenant, session_key) the inbound anchor uses via
    # pipeline._session_key_of(sess, …).
    if _cel_capture_decision is not None and combined_text:
        try:
            _cel_capture_decision(combined_text, sess.tenant_id, sess, answered_task=prompt)
        except Exception:  # noqa: BLE001 — never break a turn on the way out
            pass
        # PLAN-0931 / ADR-2101 P3 — goal-drift alert. Mirrors the bridge call
        # site in adapter.py: ship-dark behind goal_drift_monitor_enabled
        # (re-checked inside the hook), reuses the SAME (tenant, session_key)
        # the anchor capture above just wrote to. Only an answered turn
        # (combined_text non-empty) has real "current work" worth comparing,
        # same discipline as the decision capture it is nested beside. Never
        # raises, never consumes a turn.
        try:
            from goal_drift_hook import maybe_check_goal_drift  # noqa: PLC0415
            maybe_check_goal_drift(
                sess.tenant_id, str(getattr(sess, "sid", "") or ""), str(task_id), prompt,
            )
        except Exception:  # noqa: BLE001 — never break a turn on the way out
            pass
    # ADR-0194 Phase 1: the exact string the client will hand to /voice/tts —
    # i.e. the text of the LAST `result` event yielded above. It is NOT
    # combined_text: `result_text` is the CLI's final assistant message, while
    # combined_text concatenates EVERY assistant text block of the turn. On a
    # tool-using turn ("Ich schaue nach." -> tool_use -> "Die Datei enthält X.")
    # the two diverge, so the writer (/voice/tts, hashing what it was sent) and
    # the reader (rehydrate, hashing the persisted turn) landed on different
    # voice_keys and the archived audio was orphaned — no player, ever. In an
    # agentic console tool-using turns are the COMMON case, so the Phase-1
    # archive silently didn't rehydrate for most turns (reproduced against the
    # live archive: every single-block turn had a player, the one browser-tool
    # turn had none). Pinning the key at persist time — where the server holds
    # BOTH strings — removes the guess entirely instead of trying to keep two
    # derivations byte-identical forever.
    _spoken_text = (result_text + "\n\n" + _ann_suffix) if _ann_suffix else result_text
    parts_persisted: list[dict[str, Any]] = []
    _ordered = _ordered_turn_parts(assistant_parts, final_text_parts, _ann_suffix)
    if _ordered is not None:
        parts_persisted.extend(_ordered)
    else:
        if combined_text:
            parts_persisted.append({"kind": "text", "text": combined_text})
        parts_persisted.extend(p for p in assistant_parts if p.get("kind") == "tool")
    # Artifact parts are added after the subprocess scan below; collect them here
    # and append to the turn after emitting the artifact events.
    _artifact_parts_buf: list[dict[str, Any]] = []

    _audit_emit(
        sess,
        "web.turn.completed",
        rc=rc,
        result_chars=sum(len(p) for p in final_text_parts),
        usage=last_usage,
    )
    _dbg(sess.workdir, "turn.done",
         rc=rc,
         result_chars=sum(len(p) for p in final_text_parts),
         elapsed_ms=int((time.monotonic() - _dbg_t0) * 1000),
         usage=last_usage,
         session_id=_captured_session_id if "_captured_session_id" in dir() else None,
    )

    # ADR-0080 M1 — record task completion
    if rc == 0:
        try:
            tm.record_event(task_id, {
                "event": "task.completed",
                "exit_code": 0,
                "summary": f"{sum(len(p) for p in final_text_parts)} chars output",
                "children_open": len(_bg.open_children) if _bg is not None else 0,  # ADR-2236 D4
            })
        except ValueError as _te:  # InvalidTransitionError: task was reaped/interrupted mid-turn
            # The answer already exists — bookkeeping must not turn a finished turn into
            # "The turn failed unexpectedly".
            _log.warning("task.completed not recorded for %s: %s", task_id, _te)
    else:
        try:
            tm.record_event(task_id, {
                "event": "task.failed",
                "exit_code": rc,
            })
        except ValueError as _te:  # InvalidTransitionError: cancelled/interrupted -> failed is refused
            # The task was already ended by the operator's cancel or a reaper; the streamed text
            # must still be persisted below instead of ending in "The turn failed unexpectedly".
            _log.warning("task.failed not recorded for %s: %s", task_id, _te)

    # Emit artifact events for files Claude created during this turn.
    if sess.workdir.exists():
        _new_parts, _suppressed_artifacts = _scan_turn_artifacts(
            sess.workdir, _before_files)
        for _part in _new_parts:
            _artifact_parts_buf.append(_part)
            yield {"type": "artifact", "name": _part["name"],
                   "path": _part["path"], "mime": _part["mime"],
                   "size": _part["size"]}
        if _suppressed_artifacts:
            # Announced, never silent (see _MAX_TURN_ARTIFACTS).
            _dbg(sess.workdir, "artifacts.truncated",
                 emitted=len(_new_parts), suppressed=_suppressed_artifacts)
            yield _artifacts_truncated_notice(
                emitted=len(_new_parts), suppressed=_suppressed_artifacts)

    # Persist turn including artifact parts.
    parts_persisted.extend(_artifact_parts_buf)
    # Always write at least a placeholder so the turn appears in history.
    # An empty parts list would silently drop the turn, causing chat history
    # to lose context on revisit (tool-only or image-only responses).
    if not parts_persisted:
        parts_persisted = [{"kind": "text", "text": ""}]

    # Phase 2a: Complete execution context with final exit code
    _exec_ctx = None
    try:
        _exec_ctx_builder.set_exit_code(rc)
        _exec_ctx = _exec_ctx_builder.complete()
    except Exception:  # noqa: BLE001 — best-effort context capture
        pass

    _append_turn(sess, "assistant", parts_persisted,
                 voice_key_hint=voice_key(_spoken_text) if _spoken_text.strip() else None,
                 execution_context=_exec_ctx.to_dict() if _exec_ctx else None,
                 cli_spawned=True, turn_usage=_turn_usage)

    # Phase 2b: Emit execution context to L16 audit chain
    _emit_execution_context_event(_exec_ctx, _os_turn_id, sess)

    # TDE_ROBUST_USABLE_PLAN Step 3: risk-free shadow measurement. The user now
    # has the NATIVE answer above; if sampling is on (TDE_MEASUREMENT_ENABLED=1)
    # AND the ships-dark flag is enabled, fire a detached shadow job that runs
    # the tool-less {direct, tier, tde} arms (orchestrate_shadow) so the ADR-0222
    # gate gets real per-band evidence WITHOUT ever showing the user a TDE
    # answer. The native answer is ONLY the trigger — never a measured arm (it
    # runs with tools/repo context; the direct arm is deliberately tool-less).
    # Detached + concurrency-1-gated; a shutdown mid-measurement just loses the
    # sample (best-effort). The TDE arm books the shared pool only when there is
    # headroom (self-limiting), so this never starves the operator's own quota.
    if (rc == 0 and _measurement_should_sample()
            and _feature_flags.is_enabled("tde_shadow_measurement", sess.tenant_id)):
        _spawn_shadow_measurement({
            "task_id": f"shadow-{int(time.time())}-{secrets.token_hex(4)}",
            "task_text": _task_text,
            "session_key": f"{sess.tenant_id}:{sess.sid}",
            "tenant_id": sess.tenant_id,
            "user_model": _os_model_used,
        })

    # The voice recaps (chat-level + per task) are NOT spawned here: this is only
    # one of several success exits (TDE and ACS-delegated turns end elsewhere),
    # and a consumer that closes at the last yield never reaches code after it.
    # stream_turn()'s finally spawns them for every completed task.
    if rc == 0:
        # Swap the instant first-words title for a real topic title.
        _spawn_session_title_upgrade(sess)

    # ADR-0222 k=3: native-arm-only DECISION collection (ship-dark, zero-cost).
    # We reached this native completion, so the arm that ACTUALLY ran is native.
    # Record what the delegation heuristic decided (_del_heuristic) plus this
    # turn's real outcome (rc, latency) as an honest native-only counterfactual —
    # NO baseline turns, NO judge, no LLM. Off (default) = no sample, turn
    # byte-identical. Gated ONLY by the flag, wrapped so a recording fault can
    # never break the turn. The delegated arm is NEVER fabricated, so this can
    # never open the 3-arm decision gate (ADR-0222 honesty invariant).
    if _feature_flags.is_enabled("tde_measurement_collection", sess.tenant_id):
        try:
            from core.paths.tenant import tenant_home  # noqa: PLC0415
            _decision_log = str(
                tenant_home(sess.tenant_id) / "measurement-week"
                / "decision_samples.jsonl")
            _spawn_decision_measurement({
                "task_id": f"decision-{int(time.time())}-{secrets.token_hex(4)}",
                "decision_log_path": _decision_log,
                "would_delegate": bool(_del_heuristic),
                "native_rc": rc,
                "native_latency_ms": int((time.monotonic() - _dbg_t0) * 1000),
                "prompt_chars": len(prompt or ""),
                "worker_engine_mode": _worker_mode,
            })
        except Exception:  # noqa: BLE001 — collection never breaks a turn
            _log.warning("decision measurement not scheduled", exc_info=True)

    # FIX #9: Envelope Consumer Wiring — Yield session state snapshot before done
    try:
        # Build session context snapshot with final turn state
        from core.infinite_session.session_bridge_producer import (
            SessionBridgeProducer,
        )

        producer = SessionBridgeProducer()

        # Create snapshot of final session context (GDPR-safe: metadata only)
        snapshot = producer.create_snapshot(
            tenant_id=sess.tenant_id,
            task_id=task_id,
            session_id=sess.sid,
            last_message_hash="",  # Would be SHA256 of last message in real use
            conversation_turn_count=sess.turn_count,
            worktree_path=str(sess.workdir) if sess.workdir else "",
            base_commit="",  # Would be git commit SHA in real use
            phase_name="",  # Would be current phase name
            active_subtasks=[],
            plan_id="",
            plan_current_step=0,
            plan_total_steps=0,
        )

        # Yield envelope containing session state (for Session N+1 recovery)
        if snapshot is not None:
            envelope = {
                "type": "session_envelope",
                "session_state": snapshot.to_dict(),
                "exit_code": rc,
            }
            yield envelope
    except Exception as _envelope_err:  # noqa: BLE001 — envelope is best-effort
        _log.debug("Session envelope creation failed (non-fatal): %s", _envelope_err)

    yield {"type": "done"}
