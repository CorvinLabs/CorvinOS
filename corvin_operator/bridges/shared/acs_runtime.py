"""acs_runtime.py — ADR-0104 M2/M3/M4: ACS Manager Loop Engine.

Implements the Autonomous Compute Shell runtime:
  M2: Manager Loop Engine (A2) — DELEGATE / COMPLETE / FAIL decisions
  M3: A3 Self-Tooling — forge.create_tool / skillforge.create_skill injection
  M4: A4 Recursive Delegation — max_depth enforcement + budget fractions

Architecture:
  - Manager runs as ``claude -p`` subprocess (like helper_model.py)
  - Workers run as ``claude -p`` subprocesses spawned by ``_call_worker_sync``
    (subprocess.Popen, JSON output), NOT through the L22 WorkerEngine classes
    (ClaudeCodeEngine and friends). ``_resolve_worker_engine`` only picks the
    engine id and model; the "M3 WorkerEngine fold-in" never happened (T-0237).
  - Budget envelope: hard abort on any limit breach
  - L16 audit events wired via shared audit.py (best-effort, never blocks)
  - L34 gate called before every worker engine spawn

Coexists alongside L25 Compute Worker (compute_worker.py); this is a
NEW component, not a replacement. L25 handles parameter sweeps; ACS
handles agentic decision loops.

MUST NOT import anthropic — CI AST lint enforces.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import logging
import os
import signal
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ── shared `claude -p` prompt guard (ADR-0648 / adversarial review R4) ─────
# Every payload handed to the claude CLI goes through the ONE shared
# neutraliser: a non-slash sentinel at byte 0 (kills the client-side `/`, `!`,
# `#` handlers) plus a zero-width U+2060 before every `@` that could start a
# client-side `@<path>` file expansion. Both fire INSIDE the CLI before the
# model runs, so no tool policy or permission mode restricts them.
# Fail-closed: `guard_prompt_head` RAISES when the helper is unimportable, so
# there is no code path that spawns on raw text.
try:
    from prompt_guard import guard_prompt_head as _guard_prompt_head  # type: ignore
except ImportError:  # pragma: no cover - flat-module vs package import shape
    import os as _pg_os, sys as _pg_sys
    _pg_sys.path.insert(0, _pg_os.path.dirname(_pg_os.path.abspath(__file__)))
    from prompt_guard import guard_prompt_head as _guard_prompt_head  # type: ignore

log = logging.getLogger(__name__)

# Ensure shared/ is importable when running standalone (e.g. from project root).
# MUST come first — engine_span (same dir) is imported right below.
_SHARED = Path(__file__).resolve().parent
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

# Vibe Engineering (ADR-0275) — Context Engineering Layer, loaded by file path
# (operator/ is not on the ACS PYTHONPATH; a sys.path insert would re-open the
# stdlib `operator` shadow trap). Injected into the MANAGER prompt only — never
# per worker: the manager holds the whole-task view, the workers keep their
# deliberate context isolation (ADR-0217). Flag-gated + fail-safe.
_CEL_AVAILABLE = False
_cel_build_brief = _cel_render = None
try:
    import importlib.util as _ilu  # noqa: PLC0415
    _cel_dir = Path(__file__).resolve().parents[2] / "context_engineering"
    _cel_spec = _ilu.spec_from_file_location(
        "context_engineering", str(_cel_dir / "__init__.py"),
        submodule_search_locations=[str(_cel_dir)])
    if _cel_spec and _cel_spec.loader:
        _cel_mod = _ilu.module_from_spec(_cel_spec)
        sys.modules["context_engineering"] = _cel_mod
        _cel_spec.loader.exec_module(_cel_mod)
        _cel_build_brief = _cel_mod.build_brief
        _cel_render = _cel_mod.render_brief_to_text
        # ADR-0279 reach boundary, ENFORCED (review R6): the ACS fan-out is an
        # isolation boundary, so the manager brief must carry TEXT only — never a
        # local tool/skill binding. `build_brief` happens to return no bundle
        # today, which made the invariant vacuous; going through `build_context` +
        # `strip_for_remote` makes it structural, so a later switch to the active
        # pipeline here cannot silently start shipping local capabilities across it.
        _cel_build_context = _cel_mod.build_context
        _cel_strip_for_remote = _cel_mod.strip_for_remote
        _CEL_AVAILABLE = True
except Exception:  # noqa: BLE001 — CEL absent → feature off, manager unchanged
    _CEL_AVAILABLE = False

# ADR-0171 — universal engine-span audit. Best-effort import (same dir); a missing
# module must never break a worker spawn — spans are additive observability.
try:
    import engine_span as _espan  # type: ignore
except Exception:  # noqa: BLE001
    _espan = None  # type: ignore

# ADR-0759 — the span closes on the model the ENGINE reported, read from the CLI
# frame by the same helper the A2A and gateway paths use (never from config).
try:
    from agents import SpawnResult as _SpawnResult, StreamEvent as _StreamEvent  # type: ignore
    from agents import attested_model as _attested_model  # type: ignore
except Exception:  # noqa: BLE001 — a missing helper degrades to an unpriced span
    _SpawnResult = _StreamEvent = _attested_model = None  # type: ignore

# ADR-2091 — stored legacy engine ids (hermes, local, ...) map to claude_code.
try:
    from engine_registry import normalize_legacy_engine_id as _normalize_legacy_engine_id  # type: ignore
except Exception:  # noqa: BLE001 — pragma: no cover
    def _normalize_legacy_engine_id(engine_id):  # type: ignore[no-redef]
        return engine_id

# ADR-0172 M1 — worker-trace observability. Best-effort import; absent module
# must never block a spawn. Sets trace_available=False on all spans.
try:
    import worker_trace as _wtrace  # type: ignore
except Exception:  # noqa: BLE001
    _wtrace = None  # type: ignore

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_MODEL_MANAGER = "claude-sonnet-5"
_DEFAULT_MODEL_WORKER = "claude-haiku-4-5-20251001"  # fallback ONLY — see _default_worker_model()
_MANAGER_OUTPUT_CAP = 65536   # 64 KB max manager JSON response
_WORKER_OUTPUT_CAP = 131072   # 128 KB max worker response

# ACS timeouts (in seconds) — generous to allow complex workflows
_MANAGER_TIMEOUT = 1800   # 30 min for manager decisions
# Maintainer decision 2026-07-20: unconfigured budgets default to the ceilings
# (see chat_runtime._DELEGATION_BUDGET_DEFAULTS) so a task never stops on a
# default nobody chose. A worker with no configured timeout is still deadlined
# against the envelope's REMAINING wall time in _worker_budget_for_spawn.
_DEFAULT_BUDGET_TIMEOUT = 86400  # 24 h when not configured (was 600)
_DEFAULT_WORKER_TURNS = 5000     # per-worker turn cap when not configured (was 20)
# Hard cap on a CONFIGURED per-worker timeout_seconds — matches the Settings
# validation max (routes/settings.py::_BUDGET_KEYS). Until 2026-07-17 workers
# were hard-clamped to 1800/3600 seconds (per engine) regardless of the budget,
# which silently made every raised "Worker timeout" setting a no-op — the UI
# promised a knob the runtime threw away. The overall delegation stays bounded
# by max_wall_time (BudgetEnvelope), so honoring the knob does not reopen the
# worker-hours quota-defeat axis.
_WORKER_TIMEOUT_CEILING = 86400


def _default_manager_model(tenant_id: str | None = None) -> str:
    """ACS manager model when the caller names none: the operator's Console OS
    pin (``os_model``), else the Console ``MEDIUM`` choice, else the newest
    Sonnet (ADR-2090 lineage); the constant above only if the registry is
    unreadable."""
    try:
        try:
            from console_selection import pinned_model, saved_tier_model  # type: ignore  # noqa: PLC0415
        except ImportError:
            from .console_selection import pinned_model, saved_tier_model  # type: ignore  # noqa: PLC0415
        chosen = pinned_model("os_model", tenant_id=tenant_id) or saved_tier_model("MEDIUM", tenant_id=tenant_id)
        if chosen:
            return chosen
    except Exception:  # noqa: BLE001
        pass
    try:
        try:
            from model_lineage import latest  # type: ignore  # noqa: PLC0415
        except ImportError:
            from .model_lineage import latest  # type: ignore  # noqa: PLC0415
        return latest("sonnet") or _DEFAULT_MODEL_MANAGER
    except Exception:  # noqa: BLE001
        return _DEFAULT_MODEL_MANAGER


def _default_worker_model(tenant_id: str | None = None) -> str:
    """Worker default when nothing pins it: the operator's Console ``SIMPLE``
    choice, else the newest Haiku (ADR-2090 lineage); the constant above only
    when the registry cannot be read."""
    try:
        try:
            from console_selection import saved_tier_model  # type: ignore  # noqa: PLC0415
        except ImportError:
            from .console_selection import saved_tier_model  # type: ignore  # noqa: PLC0415
        chosen = saved_tier_model("SIMPLE", tenant_id=tenant_id)
        if chosen:
            return chosen
    except Exception:  # noqa: BLE001
        pass
    try:
        try:
            from model_lineage import latest  # type: ignore  # noqa: PLC0415
        except ImportError:
            from .model_lineage import latest  # type: ignore  # noqa: PLC0415
        return latest("haiku") or _DEFAULT_MODEL_WORKER
    except Exception:  # noqa: BLE001
        return _DEFAULT_MODEL_WORKER


def _effective_worker_timeout(budget: dict) -> int:
    """The per-worker subprocess timeout the Settings UI promises ("Max
    seconds a single worker subprocess may run")."""
    return min(int(budget.get("timeout_seconds", _DEFAULT_BUDGET_TIMEOUT)),
               _WORKER_TIMEOUT_CEILING)


def _worker_budget_for_spawn(envelope: "BudgetEnvelope", alloc: dict,
                             root: "BudgetEnvelope | None" = None) -> dict:
    """Merge the manager-LLM's per-subtask ``budget_allocation`` into the
    operator's spec budget for one worker spawn.

    ``budget_allocation`` is LLM output (the same trust level as st["id"],
    which _run_one sanitizes for traversal) — it may only LOWER the
    operator's per-call bounds, never raise them: a prompt-injected manager
    that emits ``timeout_seconds: 86400`` must not buy a hung worker 24 h of
    slot + spend. The spawn is additionally deadlined against the REMAINING
    wall time: BudgetEnvelope.check() only runs between manager loops, so
    without this a worker spawned late in the run could overshoot
    max_wall_time by its full own timeout (refutation finding 2026-07-17).
    ``root`` must be the run's ROOT envelope when recursion is in play:
    .fraction() children get a FRESH start_time, so a sub-manager spawned
    late in the run would otherwise deadline its workers against a clock the
    root has long exhausted (second refutation round, same date).
    """
    out = dict(alloc)

    def _pos_int(val: Any) -> int:
        # bool is an int subclass — a manager emitting `true` for a numeric
        # field must read as garbage (0), not as "1 turn".
        if isinstance(val, bool):
            return 0
        try:
            n = int(val or 0)
        except (TypeError, ValueError):
            return 0
        return n if n > 0 else 0

    def _remaining(env: "BudgetEnvelope") -> int | None:
        if env.max_wall_time <= 0:
            return None
        # floor the ELAPSED side, not the remaining side: a fresh envelope
        # must yield remaining == max_wall_time exactly, not one second less.
        return env.max_wall_time - int(time.monotonic() - env.start_time)

    spec_timeout = envelope.timeout_seconds or _DEFAULT_BUDGET_TIMEOUT
    alloc_timeout = _pos_int(alloc.get("timeout_seconds"))
    timeout = min(spec_timeout, alloc_timeout) if alloc_timeout else spec_timeout
    remainings = [r for r in (_remaining(envelope),
                              _remaining(root) if root is not None else None)
                  if r is not None]
    if remainings:
        # 60 s floor: with less wall time than that left, the run is about to
        # budget-stop anyway — a spawn that cannot even start is worse than
        # one that gets a final short slice.
        timeout = min(timeout, max(60, min(remainings)))
    out["timeout_seconds"] = max(30, timeout)

    spec_turns = envelope.max_worker_turns or _DEFAULT_WORKER_TURNS
    alloc_turns = _pos_int(alloc.get("max_worker_turns"))
    out["max_worker_turns"] = (min(spec_turns, alloc_turns)
                               if alloc_turns else spec_turns)
    return out

_MANAGER_SYSTEM = """\
You are an ACS Manager Agent running inside CorvinOS. Your role is to
direct a team of worker agents to complete a complex workflow.

At each iteration you MUST return a JSON object — nothing else — with the
EXACT Manager Decision schema:

{
  "decision": "DELEGATE" | "COMPLETE" | "FAIL",
  "reasoning": "<string>",
  "subtasks": [           // only when decision="DELEGATE"
    {
      "id": "<snake_case_id>",
      "instructions": "<what the worker should do>",
      "expected_output": { <JSON Schema> },
      "success_criteria": "<string>",
      "priority": "normal",
      "budget_allocation": { "max_tokens": <int>, "max_tool_calls": <int> }
    }
  ],
  "complete_artifacts": { // only when decision="COMPLETE"
    "summary": "<string>",
    "output_paths": ["<path relative to run dir>", ...],  // ALL files created by workers (charts, PDFs, CSVs, …)
    "quality_score": <float 0–1>
  },
  "fail_reason": "<string>"  // only when decision="FAIL"
}

Rules:
- Return ONLY JSON. No explanations, no markdown, no code fences.
- DELEGATE to workers when the task is not yet complete.
- COMPLETE only when you are confident all goals are satisfied.
- FAIL when the task is structurally impossible given the constraints.
- Budget is hard — do not ignore it.
- Collect every file path from worker "artifacts" arrays and list them in output_paths.
  These paths are surfaced inline in the console so the user sees all charts and files.
"""

_WORKER_SYSTEM_BASE = """\
You are an ACS Worker Agent running inside CorvinOS. You have been assigned
a specific subtask by the Manager Agent.

Complete your assigned task and return ONLY a JSON object matching the
Worker Output schema:

{
  "status": "success" | "partial" | "failed",
  "result": { <output fields matching expected_output> },
  "artifacts": ["<relative path to any file you created>", ...],
  "confidence": <float 0–1>,
  "error": "<string, only if status=failed>",
  "usage": { "llm_tokens": <int>, "tool_calls": <int> }
}

Rules:
- Return ONLY JSON. No explanations, no markdown, no code fences.
- Confidence 1.0 = fully completed; 0.0 = completely failed.
- Set status="partial" for degraded but useful output.
- If you generate any files (charts, images, PDFs, CSVs), save them to the
  ./output/ subdirectory and list their relative paths in "artifacts".
  The console will display these files inline to the user.
"""

_DELEGATE_WORKER_SYSTEM_SUFFIX = """

You are also authorized to act as a sub-manager (A4 recursive delegation).
If the assigned task is too complex for a single worker turn, you may return a
DELEGATE decision instead of a normal Worker Output. Use the same Manager Decision
JSON schema as the top-level manager, but honour your sub-budget strictly.
"""

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

# The only BudgetEnvelope fields a caller (HTTP budget_override, workflow YAML)
# may ever set. Deliberately excludes the accumulated/internal-state fields
# (loops_used, tokens_used, workers_used, tool_calls_used,
# rejected_completions, start_time) — those are runtime bookkeeping, not caps,
# and letting a caller set e.g. start_time in the future would permanently
# defeat the max_wall_time check (adversarial review finding).
_BUDGET_OVERRIDE_ALLOWED_FIELDS = frozenset({
    "max_loops", "max_total_tokens", "max_wall_time", "max_total_workers",
    "max_tool_calls", "max_depth", "max_workers_per_iteration",
    "max_rejected_completions",
    # Per-worker-call bounds (2026-07-17) — without these here, an MCP/CLI
    # budget_override carrying them was silently dropped: the same
    # promised-knob-thrown-away class the BudgetEnvelope fields fix.
    "timeout_seconds", "max_worker_turns",
})


@dataclass
class BudgetEnvelope:
    # Defaults sit at the settings/validator ceilings (maintainer decision
    # 2026-07-20, aligned with chat_runtime._DELEGATION_BUDGET_DEFAULTS): an
    # ACS run whose spec carries no budget must not stop on a limit nobody
    # chose. acs_validator R32/R35/R36 still reject anything ABOVE these.
    max_loops: int = 100
    max_total_tokens: int = 0        # 0 = unbounded
    max_wall_time: int = 86400       # seconds (= R36 ceiling; was 3600)
    max_total_workers: int = 64      # = R35 ceiling; was 8
    max_tool_calls: int = 0          # 0 = unbounded
    max_depth: int = 4               # fan-out exponent — deliberately NOT at the R32 ceiling
    max_workers_per_iteration: int = 6
    max_rejected_completions: int = 2
    # Per-worker-call bounds (NOT aggregates — check() never looks at them).
    # Carried on the envelope so the operator's Settings values actually reach
    # _call_worker_sync: until 2026-07-17 the worker spawn read both from the
    # manager-LLM's per-subtask budget_allocation dict, so the Settings knobs
    # "Worker timeout" and "max worker turns" never arrived — the runtime
    # silently used its own defaults. 0 = "not configured, use the default".
    timeout_seconds: int = 0
    max_worker_turns: int = 0

    # Accumulated
    loops_used: int = 0
    tokens_used: int = 0
    workers_used: int = 0
    tool_calls_used: int = 0
    rejected_completions: int = 0
    start_time: float = field(default_factory=time.monotonic)

    def check(self) -> str | None:
        """Return a breach description, or None if within budget."""
        if self.max_loops > 0 and self.loops_used >= self.max_loops:
            return f"max_loops={self.max_loops} reached"
        if self.max_total_tokens > 0 and self.tokens_used >= self.max_total_tokens:
            return f"max_total_tokens={self.max_total_tokens} reached ({self.tokens_used} used)"
        if self.max_total_workers > 0 and self.workers_used >= self.max_total_workers:
            return f"max_total_workers={self.max_total_workers} reached"
        if self.max_tool_calls > 0 and self.tool_calls_used >= self.max_tool_calls:
            return f"max_tool_calls={self.max_tool_calls} reached"
        elapsed = time.monotonic() - self.start_time
        if elapsed > self.max_wall_time:
            return f"max_wall_time={self.max_wall_time}s reached ({elapsed:.0f}s elapsed)"
        return None

    def fraction(self, f: float) -> "BudgetEnvelope":
        """Return a child budget that is fraction f of this budget (A4 delegation)."""
        return BudgetEnvelope(
            max_loops=max(1, int(self.max_loops * f)),
            max_total_tokens=int(self.max_total_tokens * f) if self.max_total_tokens else 0,
            max_wall_time=int(self.max_wall_time * f),
            max_total_workers=max(1, int(self.max_total_workers * f)),
            max_tool_calls=int(self.max_tool_calls * f) if self.max_tool_calls else 0,
            max_depth=max(0, self.max_depth - 1),
            max_workers_per_iteration=self.max_workers_per_iteration,
            max_rejected_completions=self.max_rejected_completions,
            # Per-call bounds don't scale with the fraction — a sub-tree's
            # workers still make single calls of the same shape.
            timeout_seconds=self.timeout_seconds,
            max_worker_turns=self.max_worker_turns,
        )


@dataclass
class WorkerResult:
    worker_id: str
    status: str          # success | partial | failed
    result: dict
    confidence: float = 0.0
    error: str = ""
    artifacts: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)


@dataclass
class ACSResult:
    run_id: str
    workflow_id: str
    status: str           # success | failed | budget_exhausted
    final_output: dict = field(default_factory=dict)
    summary: str = ""
    iterations: int = 0
    workers_spawned: int = 0
    budget_breach: str = ""
    error: str = ""
    run_dir: Path | None = None
    elapsed_s: float = 0.0
    # Per-run trace (RunTrace): one dict per step and the loss after each gated COMPLETE.
    steps: list = field(default_factory=list)
    loss_history: list = field(default_factory=list)
    # Refutation RD-6: the FIRST inner pre-spawn gate refusal of a run that did not succeed
    # (``manager_l34_blocked`` / ``worker_l35_blocked`` / ``*_gates_unavailable`` …), "" when
    # none. A caller judging the delegated engine reads it as "not judged" (no_engine): the
    # engine never ran for that part, a gate decided — never an engine failure.
    gate_refusal: str = ""


_STEP_DECISIONS = ("DELEGATE", "COMPLETE", "FAIL", "INVALID")
_STEP_WORKER_STATES = ("success", "partial", "failed")


def _finite(value, default=None):
    """A finite float, or *default*. NaN/inf/None/strings never reach a step or a line."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _count(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _clean_step(kind: str, fields: dict) -> dict:
    """Reduce a step to known fields of fixed types and value sets.

    The manager's decision word and a worker's status come from model output. Copied through
    they put a model-written line (a link, an instruction) into the chat and into the
    console's stored answer, so this is where they stop being text: anything outside the
    known sets becomes ``INVALID`` / ``unknown``, numbers become finite numbers.
    """
    if kind == "decision":
        dec = str(fields.get("decision", "")).upper()
        return {"kind": "decision", "iteration": _count(fields.get("iteration")),
                "decision": dec if dec in _STEP_DECISIONS else "INVALID",
                "n_subtasks": _count(fields.get("n_subtasks"))}
    if kind == "worker":
        status = str(fields.get("status", ""))
        return {"kind": "worker", "iteration": _count(fields.get("iteration")),
                "index": _count(fields.get("index")), "of": _count(fields.get("of")),
                "status": status if status in _STEP_WORKER_STATES else "unknown",
                "confidence": round(min(1.0, max(0.0, _finite(fields.get("confidence"), 0.0))), 2)}
    if kind == "gate":
        return {"kind": "gate", "iteration": _count(fields.get("iteration")),
                "passed": bool(fields.get("passed")),
                "loss": _finite(fields.get("loss")), "delta": _finite(fields.get("delta"))}
    return {"kind": "other"}


class RunTrace:
    """What one run did, step by step — shown to the user, stored with the result.

    A step is a plain dict (``kind`` plus counts, statuses and loss values). It never
    carries prompt, worker or result text. The observer is best-effort: an observer that
    raises must never change the run.
    """

    def __init__(self, on_step=None) -> None:
        self.steps: list[dict] = []
        self.losses: list[float] = []
        self._on_step = on_step

    def emit(self, kind: str, **fields) -> None:
        step = _clean_step(kind, fields)
        self.steps.append(step)
        if self._on_step is not None:
            try:
                self._on_step(step)
            except Exception as exc:  # noqa: BLE001 — observer failure never changes the run
                log.debug("acs: run observer failed: %r", exc)


_WORKER_STATUS_DE = {"success": "erfolgreich", "partial": "teilweise", "failed": "fehlgeschlagen", "unknown": "unbekannt"}

_RUN_STATUS_LABEL = {
    "success": ("abgeschlossen", "completed"),
    "budget_exhausted": ("Budget erschöpft, Abbruch", "budget exhausted, stopped early"),
    "failed": ("fehlgeschlagen", "failed"),
}


def _status_icon(name: str) -> str:
    """Status icon from the one shared vocabulary (``status_markers.icon``, ADR-2269)."""
    try:
        from . import status_markers as _sm  # type: ignore  # noqa: PLC0415
    except ImportError:
        try:
            import status_markers as _sm  # type: ignore  # noqa: PLC0415
        except ImportError:
            return ""
    return _sm.icon(name)


def format_acs_step(step: dict, *, german: bool = True) -> str:
    """One interim status line for a run step, in the native worker's style (🤖 / 📖 …).

    Shown live while the run is going, so the user sees what the manager decided and
    what each worker returned, not only the final answer. The compass / robot / wrench
    glyphs name the step KIND (manager decision, worker, other) and are not statuses; a
    gate line is a verdict, so its icon is the shared ``done`` / ``failed`` marker (T-0249).
    """
    kind = step.get("kind")
    it = step.get("iteration", "?")
    if kind == "decision":
        dec = str(step.get("decision", "")).upper()
        n = step.get("n_subtasks", 0)
        if dec == "DELEGATE" and n:
            return (f"🧭 Iteration {it}: Manager teilt in {n} Teilaufgaben auf" if german
                    else f"🧭 Iteration {it}: manager splits into {n} subtasks")
        if dec == "DELEGATE":
            return (f"🧭 Iteration {it}: Plan des Managers unbrauchbar" if german
                    else f"🧭 Iteration {it}: unusable manager plan")
        if dec == "COMPLETE":
            return (f"🧭 Iteration {it}: Manager meldet Abschluss" if german
                    else f"🧭 Iteration {it}: manager reports completion")
        if dec == "FAIL":
            return (f"🧭 Iteration {it}: Manager bricht ab" if german
                    else f"🧭 Iteration {it}: manager gives up")
        return (f"🧭 Iteration {it}: Antwort des Managers unbrauchbar" if german
                else f"🧭 Iteration {it}: unusable manager answer")
    if kind == "worker":
        idx, of = step.get("index", "?"), step.get("of", "?")
        raw, conf = str(step.get("status", "?")), step.get("confidence", 0.0)
        status = _WORKER_STATUS_DE.get(raw, raw) if german else raw
        return (f"🤖 Worker {idx}/{of}: {status} (Konfidenz {conf})" if german
                else f"🤖 Worker {idx}/{of}: {status} (confidence {conf})")
    if kind == "gate":
        passed = bool(step.get("passed"))
        loss = step.get("loss")
        loss_txt = f"{loss:.3f}" if isinstance(loss, (int, float)) else "–"
        mark = _status_icon("done" if passed else "failed")
        if german:
            verdict = "bestanden" if passed else "nicht bestanden"
            return f"{mark} Gate Iteration {it}: {verdict}, Loss-Score {loss_txt} (höher = besser)"
        verdict = "passed" if passed else "not passed"
        return f"{mark} Gate iteration {it}: {verdict}, loss score {loss_txt} (higher is better)"
    return f"🔧 {kind}"


def format_acs_steps(steps: list, *, german: bool = True) -> str:
    """The run's step lines as one block (for surfaces that cannot stream them live)."""
    if not steps:
        return ""
    heading = "Verlauf" if german else "Steps"
    return "\n".join([heading] + [format_acs_step(st, german=german) for st in steps])


def format_acs_run_summary(res: "ACSResult", *, trigger: str, german: bool = True) -> str:
    """A short, user-facing account of one ACS run: why it ran, what it did, how it ended.

    Appended to the delegated answer on every surface (console and bridge), so the
    user can read the outcome without knowing what a manager/worker loop is. Error
    and budget-breach text is NOT repeated here: the console already explains a
    budget stop, and an error reaches the user through the failure message.
    """
    idx = 0 if german else 1
    raw_status = str(getattr(res, "status", "") or "")
    status = _RUN_STATUS_LABEL.get(raw_status, (raw_status, raw_status))[idx]
    secs = _finite(getattr(res, "elapsed_s", 0.0), 0.0) or 0.0
    duration = f"{secs:.0f} s" if secs < 90 else f"{secs / 60:.0f} min"
    # Manager decision rounds: the completing COMPLETE is a round too, and
    # ``res.iterations`` (the budget counter) does not count it, so the step trace is
    # the number the user should read. ``res.iterations`` only when no trace exists.
    _decisions = [st for st in (getattr(res, "steps", None) or []) if st.get("kind") == "decision"]
    iterations = len(_decisions) if _decisions else int(getattr(res, "iterations", 0) or 0)
    workers = int(getattr(res, "workers_spawned", 0) or 0)
    losses = [v for v in (_finite(x) for x in (getattr(res, "loss_history", None) or [])) if v is not None]
    if losses:
        trajectory = " → ".join(f"{v:.3f}" for v in losses)
        loss_de = f"{losses[-1]:.3f} (Verlauf {trajectory})"
        loss_en = f"{losses[-1]:.3f} (trajectory {trajectory})"
    else:
        loss_de = "nicht gemessen (kein abgeschlossener Gate-Schritt)"
        loss_en = "not measured (no completed gate step)"
    if german:
        lines = [
            "ACS-Lauf",
            f"- Auslöser: {trigger}",
            f"- Ergebnis: {status}",
            f"- Schritte: {iterations} Iteration(en), {workers} Worker",
            f"- Loss-Score (höher = besser): {loss_de}",
            f"- Dauer: {duration}",
        ]
    else:
        lines = [
            "ACS run",
            f"- Trigger: {trigger}",
            f"- Outcome: {status}",
            f"- Steps: {iterations} iteration(s), {workers} worker(s)",
            f"- Loss score (higher is better): {loss_en}",
            f"- Duration: {duration}",
        ]
    return "\n".join(lines)


@dataclass
class RunContext:
    run_id: str
    workflow_id: str
    workflow_spec: dict
    budget: BudgetEnvelope
    run_dir: Path
    state: dict = field(default_factory=dict)
    iteration: int = 0
    worker_results: list[WorkerResult] = field(default_factory=list)
    prev_output_hash: int | None = None
    tenant_id: str = "_default"
    depth: int = 0
    dynamic_tools: dict = field(default_factory=dict)     # tool_id → source
    loss_history: list = field(default_factory=list)        # list[WorkflowLoss] — ADR-0105 M1
    loss_profile: Any | None = None                        # LossProfile | None — ADR-0105 M2
    m4_base_workers: int = 0                               # original max_workers_per_iteration — ADR-0105 M4
    worker_attributions: list = field(default_factory=list)  # list[dict] per-iteration — ADR-0105 M4
    datasource_env: dict = field(default_factory=dict)     # ADR-0127 — DSI conn env for ClaudeCode workers
    trace: RunTrace = field(default_factory=RunTrace)      # per-step record for the user
    # Runtime forging (acs_forge.RunForge) — None unless the workflow opts in with `dynamic_tools.enabled`
    # and/or `dynamic_skills.{enabled,forge}`. Shared by reference through every `dataclasses.replace`
    # (recursive sub-budgets), so a tool forged once is visible to the whole tree.
    run_forge: Any | None = None
    forge_feedback: list = field(default_factory=list)     # results of the manager's last `forge` request
    # ADR-0759 — what the MANAGER engine reported across its turns: the model id
    # (last non-empty) and the summed four-way token split, for the manager span.
    manager_reported_model: str = ""
    manager_usage: dict = field(default_factory=dict)
    # Refutation RD-6: every inner pre-spawn gate refusal of this run, in order (shared by
    # reference through ``dataclasses.replace``, like ``forge_feedback``).
    gate_refusals: list = field(default_factory=list)
    # Adversarial review finding: BudgetEnvelope.check() was called ONLY at
    # the top-level manager loop, against the ROOT budget. Recursive
    # delegation (_dispatch_workers → _run_one → DELEGATE → _dispatch_workers
    # again) gives each sub-tree its OWN independent budget via .fraction(),
    # whose workers_used/tokens_used counters are incremented but NEVER
    # checked against anything — so the real aggregate worker count across
    # the whole recursion tree could vastly exceed the operator-configured
    # max_total_workers (a genuine resource-exhaustion / DoS surface, not
    # just an accounting quirk). root_budget always points at the SAME
    # BudgetEnvelope object as the run's top-level ctx.budget (dataclasses
    # .replace() preserves it verbatim through every .fraction() descent,
    # since only `budget=` is overridden there) — giving every branch, at
    # any depth, a shared handle to check and increment the true root
    # ceilings alongside its own local, fractioned budget.
    root_budget: "BudgetEnvelope | None" = None

    def __post_init__(self) -> None:
        if self.root_budget is None:
            self.root_budget = self.budget


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _corvin_home() -> Path:
    env = os.environ.get("CORVIN_HOME")
    if env:
        return Path(env)
    # Prefer forge.paths repo-root discovery so the same .corvin/ tree is used
    # regardless of which process invokes acs_runtime (uvicorn, adapter, CLI).
    # forge is always on PYTHONPATH in a running CorvinOS instance.
    try:
        return _forge_module("paths").corvin_home()
    except Exception:  # noqa: BLE001
        pass
    return Path.home() / ".corvin"


def _claude_binary() -> str:
    """Resolve the claude CLI path: CORVIN_CLAUDE_BIN env → shutil.which →
    known install locations → bare name.

    systemd-managed services run with a restricted PATH that may not include
    ~/.local/bin.  CORVIN_CLAUDE_BIN is the canonical override knob and is
    injected by bridge.sh / the gateway service file — but when it is absent
    (e.g. the adapter spawned without it, as seen in /proc/<pid>/environ) a bare
    ``shutil.which("claude")`` returns None under the stripped PATH and we would
    fall back to the bare name → ``FileNotFoundError`` on spawn. Delegating to
    the canonical ``helper_model.resolve_claude_bin`` (which probes the known
    install locations) keeps this resolver consistent with the WorkerEngine and
    every helper spawn hardened in commit 79de989. Best-effort; never raises.
    """
    explicit = os.environ.get("CORVIN_CLAUDE_BIN", "").strip()
    if explicit:
        return explicit
    try:
        import helper_model as _hm  # type: ignore
        return _hm.resolve_claude_bin()
    except Exception:  # noqa: BLE001 — resolver optional; fall back to PATH probe
        found = shutil.which("claude")
        return found or "claude"


def _run_dir(tenant_id: str, bridge: str, chat: str, run_id: str) -> Path:
    # The session component is the chat_key ``<bridge>:<chat>`` (e.g. "web:<sid>").
    # The ``:`` is legal on POSIX but ILLEGAL in a Windows path component → a raw
    # ``sessions/web:<sid>`` made os.mkdir raise ``WinError 123`` and killed every
    # ACS run on Windows 11. Route it through the SAME SSOT the main web session
    # workdir uses (chat_runtime._workdir → safe_session_subdir), so the ACS run
    # dir lands UNDER the real (sanitised ``web_<sid>``) session dir instead of a
    # divergent one — sanitises the ``:`` on Windows AND stays a POSIX no-op that
    # honours any pre-existing legacy ``web:<sid>`` dir (no reader≠writer drift).
    sessions_base = _corvin_home() / "tenants" / tenant_id / "sessions"
    try:
        session_dir = _forge_module("paths").safe_session_subdir(sessions_base, f"{bridge}:{chat}")
    except Exception:  # noqa: BLE001 — forge.paths always present in a live instance
        # Same rule without forge: ':' is illegal in a Windows path component.
        sep = "_" if os.name == "nt" else ":"
        session_dir = sessions_base / (str(bridge) + sep + str(chat))
    return session_dir / "acs" / "runs" / run_id


_FORGE_PATH = str(Path(__file__).resolve().parents[2] / "forge")


def _forge_module(name: str):
    """``forge.<name>`` from the REAL forge package (refutation RD-2 — see ``_forge_imports``).

    A plain ``from forge import X`` fails in a process that bound ``forge`` to the namespace
    package ``corvin_operator/forge/``; this heals that binding instead.
    """
    try:
        from _forge_imports import forge_module  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError:
        from ._forge_imports import forge_module  # type: ignore[no-redef]  # noqa: PLC0415
    return forge_module(name)


def _audit_path(tenant_id: str) -> Path:
    """The ONE hash-chained audit file for this tenant (ADR-0007 / ADR-0650).

    Resolved through the shared ``tenant_audit_chain()`` helper, never composed
    by hand. This function DID compose it by hand — ``<home>/tenants/<tid>/
    global/audit.jsonl`` — one directory above the canonical
    ``…/global/forge/audit.jsonl``, so every ACS manager/worker record (span
    start/end, WDAT worker traces, delegation decisions) landed in a second,
    parallel chain. Nothing reads that file: the ADR-0232 boot tripwire, the
    console's model-usage roll-up and every compliance report verify the
    canonical one, so a delegated turn was auditable in principle and invisible
    in practice. Measured on this install 2026-09-15: 2.0 MB of ACS records off
    the trail while the canonical chain held 44 MB of OS records.

    The historical file is NOT merged, rewritten or deleted (CLAUDE.md is
    explicit); it stays as an append-only historical chain and the boot seam
    links it. Only new writes move.
    """
    try:
        sys.path.insert(0, _FORGE_PATH) if _FORGE_PATH not in sys.path else None
        from corvin_operator.forge.forge.paths import tenant_audit_chain  # type: ignore[import]  # noqa: PLC0415
        return tenant_audit_chain(tenant_id)
    except Exception:  # noqa: BLE001
        # Fail to the CANONICAL layout, not to the legacy one: a resolver that
        # cannot be imported must not silently reopen the split this docstring
        # describes.
        return _corvin_home() / "tenants" / tenant_id / "global" / "forge" / "audit.jsonl"


def _resolve_worker_model(explicit: str | None, tenant_id: str) -> str:
    """ADR-0112 M1 / ADR-0119: ACS worker model resolution.
    Priority:
    1. explicit per-call override (e.g. workflow body field)
    2. CORVIN_ACS_WORKER_MODEL env  (bridge injects from persona.engine_models or acs_worker_model)
    3. Console pin tenant.corvin.yaml::spec.engine_models.<engine_id>.worker_model
    4. Console default tenant.corvin.yaml::spec.default_worker_model
       (legacy: spec.acs.default_worker_model)
    5. ANTHROPIC_MODEL env          (inherits the OS-layer engine's model)
    6. _default_worker_model()      (Console SIMPLE choice, else newest Haiku)

    The Console pins (3, 4) outrank ANTHROPIC_MODEL: that variable is set by the
    OS-layer engine for ITS turn and is not a worker override, so letting it win
    meant the worker model chosen on the Models page was ignored whenever the
    parent turn carried one (operator rule 2026-10-13: the Console selection is
    always the one used).
    """
    if explicit:
        return explicit
    if m := os.environ.get("CORVIN_ACS_WORKER_MODEL", "").strip():
        return m
    try:
        try:
            from console_selection import pinned_model, _normalise  # type: ignore  # noqa: PLC0415
        except ImportError:
            from .console_selection import pinned_model, _normalise  # type: ignore  # noqa: PLC0415
        engine_id = os.environ.get("CORVIN_ENGINE_ID", "claude_code")
        # Step 3: per-engine tenant pin (ADR-0119), normalised (the Console
        # persists it provider-qualified, which the CLI rejects).
        if per_engine := pinned_model("worker_model", tenant_id=tenant_id, engine_id=engine_id):
            return per_engine
        import yaml  # type: ignore[import-untyped]  # noqa: PLC0415
        cfg = _corvin_home() / "tenants" / tenant_id / "global" / "tenant.corvin.yaml"
        if cfg.is_file():
            spec = (yaml.safe_load(cfg.read_text("utf-8")) or {}).get("spec") or {}
            # Step 4: global tenant default - spec.default_worker_model is written
            # by PUT /api/engine (console UI); spec.acs.default_worker_model is
            # the legacy ACS-specific key (ADR-0112).
            raw_val = spec.get("default_worker_model") or (spec.get("acs") or {}).get("default_worker_model")
            # Guard against null/non-string YAML values (e.g. `default_worker_model: ~`)
            if isinstance(raw_val, str) and raw_val.strip():
                return _normalise(raw_val, engine_id) or raw_val.strip()
    except Exception:  # noqa: BLE001
        pass
    if m := os.environ.get("ANTHROPIC_MODEL", "").strip():
        # ANTHROPIC_MODEL is set by the outer OS-layer engine and is NOT a dedicated
        # ACS worker model override. Log so cost surprises are visible in the adapter log.
        log.warning(
            "_resolve_worker_model: falling through to ANTHROPIC_MODEL=%r for "
            "ACS workers (tenant=%s). Pin a worker model on the Models page "
            "(or set CORVIN_ACS_WORKER_MODEL) to choose it independently of the "
            "OS-turn model.",
            m, tenant_id,
        )
        return m
    return _default_worker_model(tenant_id)


def _write_audit(tenant_id: str, event_type: str, details: dict) -> None:
    """Best-effort L16 audit write. Never raises into caller."""
    try:
        _sec = _forge_module("security_events")
        # Tenant attribution: CLAUDE.md requires every event to carry tenant_id, and
        # the ACS records carried none (the chain file was the only binding). Tag it
        # ONLY for the process's own tenant: write_event refuses a foreign tenant_id
        # (AuditTenantMismatch), and a multi-tenant process must not lose another
        # tenant's records to that refusal. An unresolvable process tenant leaves the
        # record untagged, as before: untagged beats lost.
        if tenant_id and "tenant_id" not in details:
            try:
                if tenant_id == _forge_module("tenants").current_tenant():
                    details = {**details, "tenant_id": tenant_id}
            except Exception:  # noqa: BLE001
                pass
        _sec.write_event(_audit_path(tenant_id), event_type, details=details)
    except Exception as exc:  # noqa: BLE001
        log.debug("acs_runtime: audit write failed (%s): %s", event_type, exc)


# ---------------------------------------------------------------------------
# ADR-0109: Worker Decision Audit Trail (WDAT) helpers
# ---------------------------------------------------------------------------

def _sha256(text: str) -> str:
    """Return full SHA-256 hex digest of text (UTF-8). Used for WDAT integrity binding."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


# ---------------------------------------------------------------------------
# ADR-0109 M4: Content Store encryption
# ---------------------------------------------------------------------------

def _wdat_load_key() -> "bytes | None":
    """Return the 32-byte AES-256 WDAT key, or None if not configured.

    Resolution order:
      1. CORVIN_WDAT_KEY env var (64-char hex string)
      2. vault item "wdat_key" (hex string stored via /vault set wdat_key <hex>)
    Plaintext fallback is used silently when neither is available.
    """
    hex_key = os.environ.get("CORVIN_WDAT_KEY", "").strip()
    if hex_key:
        try:
            key = bytes.fromhex(hex_key)
            if len(key) == 32:
                return key
            log.warning("acs: CORVIN_WDAT_KEY length wrong (%d bytes); need 32", len(key))
        except ValueError:
            log.warning("acs: CORVIN_WDAT_KEY is not valid hex; ignoring")
    try:
        if _FORGE_PATH not in sys.path:
            sys.path.insert(0, _FORGE_PATH)
        from vault import get_item as _vault_get  # type: ignore[import-untyped]
        val = str(_vault_get("wdat_key", source="wdat")).strip()
        key = bytes.fromhex(val)
        if len(key) == 32:
            return key
    except Exception:
        pass
    return None


def _wdat_encrypt_content(plaintext: bytes, key: bytes) -> bytes:
    """AES-256-GCM encrypt. Returns nonce(12 bytes) || ciphertext."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def _wdat_record_completion(
    ctx: "RunContext",
    wid: str,
    wr: "WorkerResult",
    raw_prompt: str,
    raw_output: str,
    tok: int,
    duration_ms: int,
    spawn_nonce: "str | None",
    attestation: dict,
) -> None:
    """ADR-0109 M1+M3+M4: emit acs.worker_traced (Tier 1) + write content store (Tier 2).

    Tier 1 — L16 hash chain: hashes + attestation only, never content (GDPR Art. 5).
    Tier 2 — traces/<worker_id>.json[.enc]: instruction + output, mode 0600.
              Encrypted with AES-256-GCM when WDAT key configured (M4); plaintext
              fallback otherwise. Writes are best-effort and never block or fail worker.
    """
    _write_audit(ctx.tenant_id, "acs.worker_traced", {
        "run_id": ctx.run_id,
        "worker_id": wid,
        "status": wr.status,
        "confidence": round(wr.confidence, 3),
        "output_hash": _sha256(raw_output),
        "duration_ms": duration_ms,
        "tokens_used": tok,
        "spawn_nonce": spawn_nonce,
        "engine_attestation": {
            "engine_id": attestation.get("engine_id", "claude_code"),
            "model_id": attestation.get("model_id", "unknown"),
            "locality": attestation.get(
                "locality",
                _engine_locality(attestation.get("engine_id", "claude_code")),
            ),  # M9: default matches engine_id (claude_code → us_cloud)
        },
    })
    # Tier 2: content store — best-effort, never raises
    try:
        traces_dir = ctx.run_dir / "traces"
        traces_dir.mkdir(exist_ok=True)
        payload: dict = {
            "worker_id": wid,
            "instruction_hash": _sha256(raw_prompt),
            "output_hash": _sha256(raw_output),
            "instruction": raw_prompt[:8000],
            "output": raw_output[:8000],
            "engine_meta": {
                "engine_id": attestation.get("engine_id", "claude_code"),
                "model_id": attestation.get("model_id", "unknown"),
                "attested": attestation.get("attested", False),
                **({"session_id": attestation["session_id"]} if "session_id" in attestation else {}),
            },
        }
        payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        wdat_key = _wdat_load_key()
        if wdat_key is not None:
            trace_file = traces_dir / f"{wid}.json.enc"
            trace_file.write_bytes(_wdat_encrypt_content(payload_bytes, wdat_key))
        else:
            trace_file = traces_dir / f"{wid}.json"
            trace_file.write_bytes(payload_bytes)
        trace_file.chmod(0o600)
    except Exception as _exc:
        log.debug("acs: wdat content store write failed for %s: %s", wid, _exc)


def _clamp_positive_cap(value: int, default: int, ceiling: int) -> int:
    """Clamp a budget cap to [1, ceiling]. BudgetEnvelope.check() treats any
    value <= 0 as "unbounded" for max_loops/max_total_workers (`if self.max_X
    > 0 and ...`) — a workflow YAML or budget_override setting either to 0 or
    negative silently disables that specific enforcement, not "uses the
    default" (adversarial review finding). Values above ceiling are clamped,
    not rejected, so a legitimately large workflow still runs — just bounded."""
    if value <= 0:
        return default
    return min(value, ceiling)


def _budget_from_spec(spec: dict) -> BudgetEnvelope:
    b = (
        spec.get("orchestration", {})
        .get("delegation_loop", {})
        .get("budget", {})
    ) or {}
    return BudgetEnvelope(
        max_loops=_clamp_positive_cap(int(b.get("max_loops") or 100), 100, 5000),
        max_total_tokens=int(b.get("max_total_tokens") or 0),
        # Unlike max_loops/max_total_workers/max_workers_per_iteration below,
        # this had NO ceiling — a workflow YAML or the caller-controllable
        # budget_override (max_wall_time IS in _BUDGET_OVERRIDE_ALLOWED_FIELDS)
        # could set an arbitrarily large value, giving a run more wall-clock
        # time to compound the per-worker/per-batch resource growth this
        # module now bounds elsewhere (found investigating a Windows/64GB-RAM
        # crash on a large ACS workflow, 2026-07-14). 86400s (24h) is
        # generous — legitimately long-running workflows still complete,
        # just bounded rather than unlimited.
        # Unconfigured = ceiling (maintainer decision 2026-07-20): a spec that
        # carries no budget must not stop mid-run on a limit nobody chose.
        max_wall_time=_clamp_positive_cap(int(b.get("max_wall_time") or 86400), 86400, 86400),
        max_total_workers=_clamp_positive_cap(int(b.get("max_total_workers") or 64), 64, 64),
        max_tool_calls=int(b.get("max_tool_calls") or 0),
        max_depth=int(b.get("max_depth") or 4),
        # Unlike max_loops/max_total_workers above, this had NO clamp and NO
        # validator rule at all (only max_depth gets an R31/R32 ceiling) —
        # and it is also in the caller-controllable budget_override
        # allow-list, so an HTTP/CLI caller could set it to an arbitrary
        # integer with zero validation, fanning out that many CONCURRENT
        # worker subprocesses in a single iteration at any recursion depth
        # (adversarial review finding).
        max_workers_per_iteration=_clamp_positive_cap(
            int(b.get("max_workers_per_iteration") or 6), 6, 100),
        max_rejected_completions=int(b.get("max_rejected_completions") or 2),
        # Per-worker-call bounds — see BudgetEnvelope. Ceilings match the
        # Settings validation maxima (routes/settings.py::_BUDGET_KEYS).
        timeout_seconds=_clamp_positive_cap(
            int(b.get("timeout_seconds") or 0), 0, _WORKER_TIMEOUT_CEILING),
        max_worker_turns=_clamp_positive_cap(
            int(b.get("max_worker_turns") or 0), 0, 5000),
    )


def _make_run_dir(run_dir: Path) -> None:
    for sub in ("workers", "iterations", "gate_results", "dynamic_tools", "output"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    try:
        (run_dir / "output" / "FINAL").mkdir(exist_ok=True)
    except OSError:
        pass


def _write_json_safe(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{secrets.token_hex(4)}")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _publish_run_index(
    tenant_id: str, run_id: str, workflow_id: str, status: str,
    started_at: float, run_dir: Path, *, bridge: str, **extra: Any,
) -> None:
    """Mirror a thin manifest into the tenant-global run index.

    The console's Agentic Compute list (``acs_engine_adapter.list_acs_runs``)
    scans ``<tenant>/global/acs/runs/<run_id>/manifest.json`` and follows its
    ``run_dir`` pointer. ``ACSRuntime`` itself writes only into the SESSION-scoped
    ``run_dir``, and the callers that build the runtime directly (bridge adapter,
    console chat) never reached ``run_acs_workflow``'s index write — so a bridge
    run was invisible for good, and a console-chat run until it had finished.
    Publishing here covers every surface, and at run START, so a live run shows.
    Best-effort: an index failure never costs the run.
    """
    try:
        idx = _corvin_home() / "tenants" / tenant_id / "global" / "acs" / "runs" / run_id
        _write_json_safe(idx / "manifest.json", {
            "run_id": run_id, "workflow_id": workflow_id, "status": status,
            "engine": "acs", "started_at": started_at, "run_dir": str(run_dir),
            "source": f"{bridge}-delegation", **extra,
        })
    except Exception:  # noqa: BLE001
        log.warning("acs: global run-index write failed for %s", run_id, exc_info=True)


def _truncate(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + "\n...[truncated]"


# ---------------------------------------------------------------------------
# Manager spawn (M2)
# ---------------------------------------------------------------------------

def _format_loss_context(
    history: list,
    profile: Any,
    worker_attributions: "list | None" = None,
) -> str:
    """Format the ADR-0105 M2/M4 Loss Trajectory + attribution block for manager prompt."""
    if not history:
        return ""

    sep = "─" * 68
    lines = [f"── Quality Loss Trajectory {sep[26:]}"]

    for i, entry in enumerate(history):
        delta_str = ""
        trend = ""
        if entry.delta is not None:
            if entry.delta > 0.01:
                delta_str = f"  Δ=+{entry.delta:.3f}"
                trend = " ↑ (improving)"
            elif entry.delta < -0.01:
                delta_str = f"  Δ={entry.delta:.3f}"
                trend = " ↓ (regression)"
            else:
                delta_str = f"  Δ≈{entry.delta:.3f}"
                trend = " ≈ (stalled)"
        label = "(baseline)" if entry.delta is None else trend.strip()
        lines.append(f"Iteration {entry.iteration + 1}  L={entry.total:.3f}{delta_str}  {label}")

        prev_entry = history[i - 1] if i > 0 else None

        def _dim(name: str, val: float, _prev: Any = prev_entry) -> str:
            arrow = ""
            if _prev is not None:
                prev = getattr(_prev, name, None)
                if prev is not None:
                    diff = val - prev
                    if diff > 0.02:
                        arrow = " ↑" if diff < 0.08 else " ↑↑"
                    elif diff < -0.02:
                        arrow = " ↘"
                    else:
                        arrow = " ≈"
            check = " ✓" if val >= 0.80 else ""
            return f"  {name:13s}: {val:.2f}{check}{arrow}"

        lines.append(_dim("completeness", entry.L_completeness))
        lines.append(_dim("novelty",      entry.L_novelty))
        lines.append(_dim("quality",      entry.L_quality))
        lines.append(_dim("metrics",      entry.L_metrics))
        lines.append(_dim("confidence",   entry.L_confidence))

    # Summary line
    latest = history[-1]
    target = getattr(profile, "target", 0.0) if profile else 0.0
    gap = max(0.0, target - latest.total)
    if gap < 0.001:
        trend_word = "target reached"
    elif len(history) >= 2 and latest.delta is not None and latest.delta > 0.005:
        trend_word = "converging"
    elif len(history) >= 2 and latest.delta is not None and abs(latest.delta) <= 0.005:
        trend_word = "plateau"
    else:
        trend_word = "diverging" if (latest.delta or 0) < -0.01 else "in progress"

    lines.append(f"Current target : L ≥ {target:.2f}  |  Gap : {gap:.3f}  |  Trend : {trend_word}")

    # Bottleneck: dimension with highest weight × gap
    if profile:
        w = profile.weights
        dims = [
            ("completeness", latest.L_completeness, w.completeness),
            ("novelty",      latest.L_novelty,      w.novelty),
            ("quality",      latest.L_quality,      w.quality),
            ("metrics",      latest.L_metrics,      w.metrics),
            ("confidence",   latest.L_confidence,   w.confidence),
        ]
        bottleneck = max(dims, key=lambda t: t[2] * max(0.0, 1.0 - t[1]))
        name, val, wt = bottleneck
        lines.append(
            f"Bottleneck     : {name} ({val:.2f}) — accounts for "
            f"{int(wt * 100)}% of loss weight"
        )

    # ADR-0105 M4: per-worker attribution (last delegation only)
    if worker_attributions:
        latest_attr = worker_attributions[-1]
        top = latest_attr.get("workers", [])[:3]
        if top:
            lines.append("Worker Attribution (last delegation):")
            for w in top:
                sign = "+" if w["attribution"] >= 0 else ""
                lines.append(
                    f"  [{w['worker_id']}]  {sign}{w['attribution']:.4f}"
                    f"  ({w['status']}, conf={w['confidence']:.2f})"
                )

    lines.append(sep)
    return "\n".join(lines)


def _compute_worker_attributions(
    workers: "list[WorkerResult]",
    loss_delta: "float | None",
    iteration: int,
) -> dict:
    """ADR-0105 M4: Estimate per-worker quality contribution (state-diff proxy).

    Distributes loss_delta proportionally across workers by confidence ×
    status weight × result novelty. Returns a dict suitable for appending
    to ctx.worker_attributions.
    """
    if not workers:
        return {}

    _status_weight = {"success": 1.0, "partial": 0.4, "failed": 0.0}

    def _proxy(wr: "WorkerResult") -> float:
        sw = _status_weight.get(wr.status, 0.0)
        if sw == 0.0:  # failed workers contribute nothing
            return 0.0
        result_size = len(json.dumps(wr.result, default=str))
        novelty_bonus = min(0.4, result_size / 2500)
        return wr.confidence * sw + novelty_bonus

    proxies = [_proxy(wr) for wr in workers]
    total_proxy = sum(proxies) or 1.0

    entries = []
    for wr, proxy in zip(workers, proxies):
        if loss_delta is not None:
            contrib = (proxy / total_proxy) * loss_delta
        else:
            contrib = proxy / total_proxy
        entries.append({
            "worker_id": wr.worker_id,
            "status": wr.status,
            "confidence": round(wr.confidence, 3),
            "attribution": round(contrib, 4),
        })

    return {
        "iteration": iteration,
        "workers": sorted(entries, key=lambda x: x["attribution"], reverse=True),
        "loss_delta": round(loss_delta, 4) if loss_delta is not None else None,
    }


def _build_manager_prompt(ctx: RunContext) -> str:
    """Build the manager prompt for one iteration."""
    spec = ctx.workflow_spec
    wf_name = spec.get("workflow", {}).get("name", ctx.workflow_id)
    description = spec.get("workflow", {}).get("description", "")
    b = ctx.budget

    lines = [
        f"WORKFLOW: {wf_name}",
        f"DESCRIPTION: {description}",
        f"ITERATION: {ctx.iteration + 1} / {b.max_loops}",
        "",
        f"BUDGET REMAINING:",
        f"  loops: {b.max_loops - b.loops_used - 1}",
        f"  tokens: {'unlimited' if not b.max_total_tokens else b.max_total_tokens - b.tokens_used}",
        f"  workers: {b.max_total_workers - b.workers_used}",
        f"  wall_time_s: {b.max_wall_time - int(time.monotonic() - b.start_time):.0f}",
        "",
    ]

    # Vibe Engineering (ADR-0275) — CEL brief for the MANAGER on iteration 0:
    # gives the decomposition step the memory/graph/skill context + the
    # constraint blockers, WITHOUT touching the workers' deliberate isolation
    # (ADR-0217). Injected once; later iterations already carry ctx.state.
    if _CEL_AVAILABLE and ctx.iteration == 0:
        try:
            from corvin_core import feature_flags as _cel_ff  # noqa: PLC0415
            if _cel_ff.is_enabled("vibe_engineering", ctx.tenant_id):
                _cbundle, _ = _cel_build_context(
                    f"{wf_name}. {description}".strip(), ctx.tenant_id, None)
                # ADR-0279: strip + audit BEFORE anything is rendered into a prompt
                # that crosses the isolation boundary.
                if _cbundle is not None and _cel_strip_for_remote(_cbundle):
                    log.warning("CEL: stripped local tool/skill bindings before the "
                                "ACS manager prompt (ADR-0279 reach boundary)")
                _ctext = (_cel_render(getattr(_cbundle, "brief", None)
                                      if _cbundle else None) or "").strip()
                if _ctext:
                    lines += [_ctext, ""]
        except Exception:  # noqa: BLE001 — CEL failure never breaks the manager
            pass

    # ADR-0105 M2/M4: inject loss trajectory + worker attribution
    if ctx.loss_history:
        loss_block = _format_loss_context(
            ctx.loss_history, ctx.loss_profile, ctx.worker_attributions
        )
        if loss_block:
            lines += [loss_block, ""]

    if ctx.state:
        state_json = json.dumps(ctx.state, indent=2, default=str)
        lines += ["CURRENT STATE:", _truncate(state_json, 8000), ""]

    if ctx.worker_results:
        lines += ["WORKER RESULTS FROM PREVIOUS ITERATION:"]
        for wr in ctx.worker_results[-10:]:  # last 10 workers
            result_json = json.dumps(wr.result, default=str)
            lines.append(
                f"  [{wr.worker_id}] status={wr.status} confidence={wr.confidence:.2f} "
                f"result={_truncate(result_json, 500)}"
            )
        lines.append("")

    if ctx.iteration == 0 and ctx.workflow_spec.get("state", {}).get("initial"):
        initial = json.dumps(ctx.workflow_spec["state"]["initial"], indent=2)
        lines += ["INITIAL STATE:", _truncate(initial, 2000), ""]

    # Runtime forging: teach the protocol and report what happened to the last request. Absent for a
    # workflow that did not opt in, so its manager prompt stays byte-identical.
    _run_forge = getattr(ctx, "run_forge", None)
    if _run_forge is not None:
        lines += [_run_forge.manager_protocol(), ""]
        _fb = _run_forge.feedback_block(getattr(ctx, "forge_feedback", []))
        if _fb:
            lines += [_fb, ""]

    lines += ["Return your Manager Decision as JSON now."]
    return "\n".join(lines)


def _is_valid_subtask_list(subtasks: Any) -> bool:
    """True iff `subtasks` is a `list` of `dict`s — the only shape
    `_dispatch_workers`/the subtask-persistence code can safely handle.
    A manager decision's "subtasks" field is only prose-documented (not
    schema-validated), so a hallucinated non-list shape (e.g. a JSON
    object) is a plausible LLM output — this must be rejected explicitly
    rather than let a dict-shaped value pass a bare truthiness check."""
    return isinstance(subtasks, list) and all(isinstance(st, dict) for st in subtasks)


def _extract_json_object(text: str) -> dict | None:
    """Extract and parse the first top-level JSON object from LLM output.

    Uses bracket-counting to handle arbitrary nesting depth — a single-level
    regex (``\\{[^{}]*(?:\\{[^{}]*\\}[^{}]*)*\\}``) cannot match a real result
    object nested 3+ levels deep (e.g. ``{"result": {"top5": [{...}, ...]}}``),
    and silently matches an inner leaf object instead. Shared by
    ``_parse_manager_decision`` (DELEGATE subtasks are 3+ levels deep) and
    ``_parse_worker_output`` (worker results with nested arrays/objects hit
    the exact same failure mode — see WA-11).
    """
    import re as _re
    text = text.strip()
    # Strip markdown code fences first
    fence = _re.search(r"```(?:json)?\s*([\s\S]+?)```", text)
    if fence:
        text = fence.group(1).strip()
    # Find the outermost {...} by counting brackets
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape_next = False
    for i, ch in enumerate(text[start:], start):
        if escape_next:
            escape_next = False
            continue
        if ch == "\\" and in_string:
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError:
                    # Try the next "{" after this failed block
                    next_start = text.find("{", i + 1)
                    if next_start == -1:
                        return None
                    start = next_start
                    depth = 0
    return None


def _parse_manager_decision(text: str) -> dict | None:
    """Extract and parse the first JSON object from manager output.

    Uses bracket-counting to handle arbitrary nesting depth, which the old
    single-level regex could not do (DELEGATE subtasks are 3+ levels deep).
    """
    return _extract_json_object(text)


# ---------------------------------------------------------------------------
# ADR-0127 — engine selection + datasource binding for ACS workers. ADR-2091
# removed the local-Ollama (Hermes) engine: every ACS worker/manager runs on
# Claude Code. Workers still reason over LIVE data fetched from a registered
# DSI v1 connection.
# ---------------------------------------------------------------------------

def _engine_locality(engine_id: str) -> str:
    """Compliance locality ("local" | "eu_cloud" | "us_cloud") for a resolved
    worker engine_id — used in the GDPR Art. 30 audit trail + engine attestation.

    M9: claude_code executes against api.anthropic.com (US jurisdiction), so its
    locality is ``us_cloud`` — NOT ``eu_cloud``. The prior hardcoded ``eu_cloud``
    default systematically mislabelled US-cloud processing as EU in the audit log.

    Canonical source is data_classification.DEFAULT_ENGINE_COMPLIANCE (the L34
    compliance registry / SSOT). Fallback for an unknown cloud engine is the
    conservative/safe direction ``us_cloud`` — never under-claim US processing as
    EU.
    """
    try:
        from data_classification import DEFAULT_ENGINE_COMPLIANCE  # type: ignore
        prof = DEFAULT_ENGINE_COMPLIANCE.get(engine_id)
        if prof is not None and getattr(prof, "locality", None):
            return prof.locality
    except Exception:  # noqa: BLE001 — never let audit locality resolution crash a run
        pass
    return "us_cloud"


def _resolve_worker_engine(model: str, tenant_id: str | None = None) -> tuple[str, str]:
    """Map a worker/manager model string to (engine_id, resolved_model).

    engine_id is always ``"claude_code"`` since ADR-2091 removed the local
    Ollama (Hermes) engine. A model name shaped like a local ``family:tag``
    no longer routes anywhere else — it is passed through to Claude Code
    unchanged. Stored legacy engine ids (``hermes``, ``local``, ...) are
    mapped via ``engine_registry.normalize_legacy_engine_id``.

    Resolution order (kept for the invalid-value warning + future engines):
    1. CORVIN_ACS_WORKER_ENGINE env var (per-spawn override from adapter)
    2. tenant.corvin.yaml::spec.default_worker_engine (console-configurable global)
    """
    forced = (os.environ.get("CORVIN_ACS_WORKER_ENGINE") or "").strip().lower()
    if not forced:
        # Step 2: read the console-configurable global from tenant YAML.
        # ADR-0007: tenant_id MUST come from the caller (RunContext.tenant_id),
        # NOT from CORVIN_TENANT_ID env. This resolver runs IN-PROCESS in the
        # console (multi-tenant uvicorn), where the console never sets a per-request
        # env tenant — reading env here resolved every tenant to `_default` and
        # silently dropped their console-configured default_worker_engine (and
        # could bleed config across tenants). The env-var fallback only applies
        # when no tenant_id is supplied (legacy CLI callers). (security review 2026-06-27)
        _tid = tenant_id if tenant_id is not None else os.environ.get("CORVIN_TENANT_ID", "_default")
        try:
            import yaml  # noqa: PLC0415
            _cfg = _corvin_home() / "tenants" / _tid / "global" / "tenant.corvin.yaml"
            if _cfg.is_file():
                _raw = yaml.safe_load(_cfg.read_text("utf-8")) or {}
                _val = ((_raw.get("spec") or {}).get("default_worker_engine") or "").strip().lower()
                _val = (_normalize_legacy_engine_id(_val) or "") if _val else _val
                if _val and _val not in ("claude_code", "claude"):
                    # Invalid console/YAML value — log and ignore (fall through to
                    # heuristics) instead of silently dropping it (acs_runtime #2).
                    log.warning(
                        "_resolve_worker_engine: ignoring invalid "
                        "spec.default_worker_engine=%r (tenant=%s) — expected "
                        "claude_code", _val, _tid,
                    )
                    _val = ""
                if _val:
                    forced = _val
        except Exception as _exc:  # noqa: BLE001
            log.warning("_resolve_worker_engine: tenant.corvin.yaml read failed "
                        "(tenant=%s): %s", _tid, _exc)
    forced = _normalize_legacy_engine_id(forced) or forced
    m = (model or "").strip()
    if forced and forced not in ("claude_code", "claude"):
        log.warning("_resolve_worker_engine: ignoring unknown worker engine %r",
                    forced)
    return "claude_code", m


_DS_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


def _resolve_acs_datasources(tenant_id: str, names: list[str],
                             run_id: str | None = None) -> tuple[str, dict]:
    """Resolve DSI v1 connection(s) → (live data-context text, conn env).

    For each declared connection: validate the name (no traversal), read the
    manifest, build standard driver env (PG*/MYSQL*), and — for postgresql —
    run a small LIVE query so workers reason over REAL rows regardless of
    engine. A ClaudeCode worker additionally gets the env to run its own live
    queries.
    Fail-closed on a declared-but-unresolvable name.

    ADR-0127 review (G3/G4): emits a metadata-only ``acs.datasource_snapshot``
    audit event per connection (NEVER the rows), and REFUSES to take a live
    plaintext snapshot of CONFIDENTIAL/SECRET data unless an at-rest WDAT key
    is configured — otherwise real sensitive rows would land plaintext in the
    Tier-2 worker-trace store.

    The "is a WDAT key configured" check MUST use ``_wdat_load_key()`` — the
    same real hex-decode + 32-byte-length validator the Tier-2 content-store
    write path (``_wdat_record_completion``) uses to decide `.json` vs
    `.json.enc`. A bare ``bool(os.environ.get("CORVIN_WDAT_KEY"))`` presence
    check would treat an invalid or whitespace-only value as "configured"
    here, embed a live CONFIDENTIAL/SECRET snapshot into the worker
    prompt/trace on that belief, while the write path's real validator
    independently rejects the same value and silently falls back to writing
    that exact content UNENCRYPTED to disk — a GDPR Art. 32 encryption-at-rest
    gap where the embed-gate and the write-path disagree about the same env
    var (adversarial review finding).
    """
    if not names:
        return "", {}
    home = _corvin_home()
    conn_dir = (home / "tenants" / tenant_id / "datasource_connections").resolve()
    wdat_key_set = _wdat_load_key() is not None
    blocks: list[str] = []
    env: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str) or not _DS_NAME_RE.match(name) \
                or ".." in name or "/" in name or "\\" in name:
            raise ValueError(f"invalid datasource name: {name!r}")
        path = (conn_dir / f"{name}.json").resolve()
        if conn_dir not in path.parents:
            raise ValueError(f"datasource path escaped connections dir: {name!r}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        adapter = str(raw.get("adapter", "")).lower()
        # Licence adapter allowlist (Free: local_file only) — `datasource_query` and
        # the console routes enforce it; this path built the connection env and a
        # live row snapshot for ANY adapter (adversarial review 2026-11-06).
        if not _acs_adapter_licensed(adapter):
            raise ValueError(
                f"datasource '{name}': the '{adapter}' adapter requires a Member licence "
                "(the Free tier binds local_file connections only)")
        cfg = raw.get("config") or {}
        classification = str(raw.get("data_classification", "INTERNAL")).upper()
        # G4 — do not snapshot sensitive rows into a plaintext trace store.
        sensitive = classification in ("CONFIDENTIAL", "SECRET")
        # data_residency=local: rows must not reach a chat engine. ACS workers ARE
        # chat engines, and this path embedded a live row snapshot in their
        # prompt AND handed them the connection env to query on their own — the
        # exact flow `datasource_query` refuses for the same connection
        # (`residency_local`, forge mcp_server). Withhold both; the residency-
        # respecting path is a sandboxed tool via compute_run(datasources=[name]),
        # which returns only what the tool computes. (Adversarial review 2026-11-06.)
        residency_local = str(raw.get("data_residency", "any")).lower() == "local"
        snapshot = ""
        snapshot_taken = False
        if residency_local:
            snapshot = ("(rows withheld: data_residency=local — this connection's rows must not "
                        "reach a chat engine, and its connection env is not given to workers. "
                        "Compute over it with a sandboxed forge tool: compute_run / "
                        f"compute_submit with datasources=[\"{name}\"].)")
        elif adapter in ("postgresql", "postgres"):
            host = str(cfg.get("host", "localhost"))
            port = int(cfg.get("port", 5432))
            db = str(cfg.get("dbname") or cfg.get("database") or "")
            user = str(cfg.get("user", ""))
            env.update({"PGHOST": host, "PGPORT": str(port),
                        "PGDATABASE": db, "PGUSER": user})
            if sensitive and not wdat_key_set:
                snapshot = (f"(live snapshot withheld: {classification} data and "
                            "CORVIN_WDAT_KEY not set — rows are not embedded in the "
                            "worker trace; the worker engine receives the connection "
                            "env to query under the L34 gate instead)")
            else:
                snapshot = _pg_live_snapshot(host, port, db, user, name)
                snapshot_taken = snapshot.startswith("LIVE DATA")
        block = (f"datasource '{name}' (adapter={adapter or 'unknown'}, "
                 f"classification={classification})")
        if snapshot:
            block += "\n" + snapshot
        blocks.append(block)
        # G3 — metadata-only audit: NEVER the rows, only counts/labels.
        _write_audit(tenant_id, "acs.datasource_snapshot", {
            "run_id": run_id,
            "datasource": name,
            "adapter": adapter or "unknown",
            "classification": classification,
            "snapshot_taken": snapshot_taken,
            "snapshot_bytes": len(snapshot) if snapshot_taken else 0,
            "withheld_sensitive": bool(sensitive and not wdat_key_set),
            "withheld_residency": residency_local,
        })
    return "\n\n".join(blocks), env


def _acs_adapter_licensed(adapter: str) -> bool:
    """``license.validator.datasource_adapter_allowed``; the Free allowance when unreachable."""
    try:
        _op = str(Path(__file__).resolve().parents[2])  # corvin_operator/
        if _op not in sys.path:
            sys.path.insert(0, _op)
        from license.validator import datasource_adapter_allowed  # type: ignore[import]
        return bool(datasource_adapter_allowed(adapter))
    except Exception:  # noqa: BLE001 — no verdict means the Free allowance
        return adapter == "local_file"


_CLASS_ORDER = ("public", "internal", "confidential", "secret")


def _strongest_datasource_class(tenant_id: str, names: list[str], declared: str) -> str:
    """The strictest of the run's declared class and every bound connection's class.

    The worker/manager L34 gate (``spawn_gates.check_l34``, engine-aware) used
    only the workflow's declared class, which ``acs_delegate`` never sets
    ("internal"): a CONFIDENTIAL/SECRET connection's rows (snapshot) or env
    reached a cloud worker that the same gate refuses for that class
    (adversarial review 2026-11-06). Folding the connection class in lets the
    existing per-engine gate decide. Unknown/unreadable => "secret" (fail-closed).
    """
    rank = {c: i for i, c in enumerate(_CLASS_ORDER)}
    best = declared.lower() if declared.lower() in rank else "secret"
    home = _corvin_home()
    conn_dir = (home / "tenants" / tenant_id / "datasource_connections").resolve()
    for name in names:
        try:
            raw = json.loads((conn_dir / f"{name}.json").read_text(encoding="utf-8"))
            cls = str(raw.get("data_classification", "INTERNAL")).lower()
        except Exception:  # noqa: BLE001
            cls = "secret"
        if cls not in rank:
            cls = "secret"
        if rank[cls] > rank[best]:
            best = cls
    return best


def _pg_live_snapshot(host: str, port: int, db: str, user: str, name: str) -> str:
    """Run a few read-only probes against the live PG and return a compact
    text snapshot. Best-effort: returns a note if psycopg2 / the DB is
    unavailable (the worker still gets the connection metadata)."""
    try:
        import psycopg2  # type: ignore
    except Exception:  # noqa: BLE001
        return "(live snapshot unavailable: psycopg2 not installed in this interpreter)"
    conn = None
    try:
        conn = psycopg2.connect(host=host, port=port, dbname=db, user=user,
                                password=os.environ.get("PGPASSWORD") or None,
                                connect_timeout=5)
        cur = conn.cursor()
        lines: list[str] = []
        cur.execute("""SELECT table_name FROM information_schema.tables
                       WHERE table_schema='public' ORDER BY table_name LIMIT 12""")
        tables = [r[0] for r in cur.fetchall()]
        lines.append("tables: " + ", ".join(tables))
        if "spotify_charts" in tables:
            cur.execute("SELECT COUNT(*) FROM spotify_charts")
            lines.append(f"spotify_charts rows: {cur.fetchone()[0]}")
            cur.execute("""SELECT t.track_name, t.artist, MAX(c.streams_p50) AS peak
                           FROM spotify_charts c JOIN tracks t ON t.track_id=c.track_id
                           GROUP BY t.track_name, t.artist ORDER BY peak DESC LIMIT 5""")
            lines.append("top 5 tracks by peak streams_p50:")
            for track_name, artist, peak in cur.fetchall():
                lines.append(f"  - {artist} — {track_name}: {int(peak):,}")
        return "LIVE DATA (read-only snapshot):\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return f"(live snapshot failed: {type(exc).__name__}: {str(exc)[:120]})"
    finally:
        # Always release the connection — even when a query raises mid-way
        # (avoids leaking a live PG socket per failed snapshot).
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _assert_engine_licensed(engine_id: str) -> None:
    """ADR-0150 LIC-ENG-USE-02: fail-CLOSED license engines_allowed gate at the ACS
    spawn chokepoint (parallel to the adapter OS-turn + delegate paths). The ACS
    worker/manager selection previously skipped engines_allowed, so a SesT
    restricting engines could still spawn a forbidden engine via an ACS workflow.
    Latent today (all tiers engines_allowed=None → assert_limit is a no-op) but
    closed before engines become a paid axis. Raises RuntimeError on deny — the
    caller turns it into a failed result, same as the existing claude-not-found
    RuntimeError. Dual-env test bypass mirrors adapter.py / delegation.py.
    """
    if (os.environ.get("CORVIN_AGENTS_SKIP_LIVE") == "1"
            and os.environ.get("CORVIN_INTEGRATION_TEST") == "1"):
        return
    _le: "type | None" = None
    try:
        _op = str(Path(__file__).resolve().parents[2])  # operator/
        if _op not in sys.path:
            sys.path.insert(0, _op)
        from license.validator import assert_limit as _al  # type: ignore
        from license.limits import LicenseLimitError as _le  # type: ignore
        _al("engines_allowed", engine_id)
    except Exception as _exc:  # noqa: BLE001 — fail-CLOSED on any license error
        if _le is not None and isinstance(_exc, _le):
            raise RuntimeError(f"engine-not-allowed-by-license: {engine_id}") from _exc
        raise RuntimeError(f"license-gate-error (fail-closed): {type(_exc).__name__}") from _exc


# ── Worker environment: DENY-BY-DEFAULT (refutation RD-1, 2026-11-05) ─────────────────
# Every tool-capable worker (ACS worker/manager, inbound A2A, gateway run, console /task,
# workflow agent node) gets its environment from ONE rule, :func:`build_worker_env`:
#
#   (a) the base set below — what a process needs to run at all (POSIX + Windows), plus
#       the proxy / CA-bundle names the CLI needs to reach its API;
#   (b) every name in Corvin's own namespaces (``CORVIN_`` ``CLAUDE_`` ``VOICE_``
#       ``FORGE_`` ``SKILL_FORGE_``) EXCEPT a secret by the name rule ``_SECRET_NAME_RE``
#       (unchanged) or the explicit list ``_WORKER_SECRET_ENV_STRIP``;
#   (c) the engine's OWN credential per auth mode (``_engine_env_credential``);
#   (d) the names the operator declares in ``spec.worker_env.keep`` of tenant.corvin.yaml
#       (closed list, audited once when loaded; operator-driven workers only);
#   (e) the Bedrock/Vertex/Foundry chain (``_restore_platform_credentials``).
#
# Everything else is NOT inherited (an overlay over ``os.environ`` passes it as ``""``).
# The value rule (``_value_carries_credential``) stays as a second line over (a)/(b).
# Before this, the rule was a denylist of name patterns plus URL value shapes, and the
# refutation round found 11 credential shapes it let through (a PAT as URL userinfo, a
# ``?password=`` DSN, an AWS presigned URL, ``REDIS_HOST=redis://:pw@…``, Teams/Zapier
# webhooks …): a denylist on shapes keeps losing that game.
_WORKER_ENV_BASE = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "COLORTERM",
    "TZ", "TMPDIR", "TMP", "TEMP", "PWD",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",   # compared upper-cased: the
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",  # lower-case forms are kept too
    "NODE_EXTRA_CA_CERTS",                                  # the claude CLI is a Node app
    "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUTF8", "VIRTUAL_ENV",   # the CLI's hooks
    # Windows: a process does not start reliably without these.
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "USERNAME", "USERDOMAIN", "COMPUTERNAME",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
})
_WORKER_ENV_BASE_PREFIXES = ("LC_", "XDG_")
#: Corvin's own namespaces: kept, minus every secret-shaped name (rule (b)).
_WORKER_ENV_CORVIN_PREFIXES = ("CORVIN_", "CLAUDE_", "VOICE_", "FORGE_", "SKILL_FORGE_")

# The second line (kept from round-2..DLG-2): the explicit names that are credentials
# although their names are not secret-shaped. Under deny-by-default only the ones inside
# the namespaces of rule (b) can still matter (CORVIN_*), but the list also judges a
# caller's declared ``extra`` names and an operator ``keep`` never re-admits through it
# implicitly — keep is explicit.
_WORKER_SECRET_ENV_STRIP = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY", "OPENAI_APIKEY", "CORVIN_STT_OPENAI_KEY",
    "CORVIN_TTS_OPENAI_KEY", "GOOGLE_API_KEY", "OLLAMA_API_KEY",
    "GMAIL_APP_PASSWORD", "GMAIL_USER", "HETZNER_API_TOKEN",
    "CORVIN_LICENSE_KEY",
    # round-3: two more real credentials this module itself references and that
    # os.environ.copy() would otherwise inherit into a tool-capable worker —
    # CORVIN_WDAT_KEY is the AES-256 key for the WDAT worker-trace store (ADR-0109
    # M4 at-rest encryption), PGPASSWORD is a DB credential (datasource_env
    # deliberately withholds it, yet the env copy leaked it).
    "CORVIN_WDAT_KEY", "PGPASSWORD",
    # Review DLG-2 (2026-11-05): bearer credentials whose NAME is not secret-shaped
    # (the location-pointer suffix `_URL` kept them, `_DSN`/`PASSPHRASE` match no
    # pattern). The webhook/DSN names are the ones this repo reads
    # (notification_router, slo_alert_daemon, marketplace_slo_monitoring,
    # sentry_config); DATABASE_URL / *_PASSPHRASE are the common operator names.
    # Anything else of this shape is caught by `_url_value_carries_credential`.
    "DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "CORVIN_SLACK_WEBHOOK_URL",
    "SLACK_WEBHOOK_URL_MARKETPLACE_SLO", "SENTRY_DSN",
    "DATABASE_URL", "GPG_PASSPHRASE",
    # Review 2026-11-19 (A2A-9): signing / pseudonymisation material inside the
    # CORVIN_ namespace of rule (b) whose NAMES match no secret pattern.
    # CORVIN_MAINTAINER_PRIV is the maintainer's Ed25519 private key,
    # CORVIN_MAINTAINER_CAP the signed maintainer capability (a bearer grant),
    # CORVIN_PSEUDO_SEED the seed every pseudonym of this install derives from.
    # Listed by name on purpose: `_SECRET_NAME_RE` stays a narrow NAME rule
    # (ADR-0759) and is not widened for them.
    "CORVIN_MAINTAINER_PRIV", "CORVIN_MAINTAINER_CAP", "CORVIN_PSEUDO_SEED",
)

# The VALUE rule — the second line over every admitted name, whatever its suffix (RD-1).
# A value is a credential when it carries URL USERINFO at all (`scheme://user@host` —
# GitHub takes a PAT as the user, Sentry a key; with or without `:password`), a webhook
# (Discord/Slack/Teams/Zapier or any `/webhook(s)/` path), or a query/fragment parameter
# whose name ends in a credential stem (`token`, `key`, `secret`, `sig(nature)`,
# `password`, `pwd`, `auth`, `credential` — this covers `X-Amz-Credential`,
# `X-Amz-Signature`, `X-Amz-Security-Token`, `apiKey`, `access_token`, Azure `sig=`).
# A separate rule on purpose: `_SECRET_NAME_RE` stays a NAME rule (CLAUDE.md, ADR-0759).
_URL_USERINFO_RE = re.compile(r"[a-z][a-z0-9+.\-]*://[^/@\s?#]+@", re.IGNORECASE)
_WEBHOOK_RE = re.compile(
    r"(/api/webhooks/|hooks\.slack\.com/|\.webhook\.office\.com/|hooks\.zapier\.com/|"
    r"/webhooks?/)",
    re.IGNORECASE,
)
_QUERY_CREDENTIAL_RE = re.compile(
    r"[?&#;][\w.\-]*(?:token|key|secret|sig|signature|password|passwd|pwd|auth|credential)=",
    re.IGNORECASE,
)


def _value_carries_credential(name_upper: str, value: object) -> bool:
    """True when a variable's VALUE is itself a bearer credential (any name)."""
    if not isinstance(value, str) or not value:
        return False
    if "PASSPHRASE" in name_upper:
        return True
    return bool(_URL_USERINFO_RE.search(value) or _WEBHOOK_RE.search(value)
                or _QUERY_CREDENTIAL_RE.search(value))


# Kept under its old name for callers/tests that import it (DLG-2).
_url_value_carries_credential = _value_carries_credential


# A denylist can never enumerate every secret an operator exports (GITHUB_TOKEN,
# PYPI_TOKEN and so on), so
# round-4 adds a NAME-pattern catch-all on top of the explicit list: any var whose
# name looks like a credential is stripped unless it is known-safe public material
# or a location pointer. Fail-closed for anything secret-shaped.
_SECRET_NAME_RE = re.compile(
    r"(SECRET|PASSWORD|PASSWD|_TOKEN$|^TOKEN$|_APIKEY$|_API_KEY$|_KEY$|"
    r"_CREDENTIAL|_CREDS?$|AUTH_TOKEN|ACCESS_KEY|PRIVATE_KEY)",
    re.IGNORECASE,
)
# Secret-shaped NAMES that are NOT secrets — public keys / verification material.
# Kept so the worker still functions (public keys are safe to inherit).
_WORKER_SECRET_NAME_ALLOW = {
    "CORVIN_CA_PUBKEY", "CORVIN_CA_PUBKEY_PATH", "CORVIN_IBC_PUBKEY_PEM",
    "CORVIN_MAINTAINER_PUBKEY", "CORVIN_MAINTAINER_PUBKEY_PATH",
    "CORVIN_LICENSE_PUBKEY",
    # A LOCATION pointer despite its `_KEY` suffix: security_events._anchor_key_path()
    # reads it as the PATH of the audit-chain MAC key file. Stripping it does not hide
    # the key (the worker runs as the same OS user and the default path is public);
    # it makes every audit write inside the worker (its hooks — path_gate) MAC the
    # tenant chain with the ~/.config default key instead, and the host's next
    # verify_chain reports mac_tampered (refutation 2026-11-05).
    "CORVIN_AUDIT_ANCHOR_KEY",
}


_WORKER_SECRET_ENV_STRIP_UPPER = frozenset(n.upper() for n in _WORKER_SECRET_ENV_STRIP)


def _worker_env_name_admitted(name: str) -> bool:
    """Rules (a)+(b): is this NAME one a worker may inherit at all (before the secret rules)?"""
    nu = name.upper()
    return (nu in _WORKER_ENV_BASE or nu.startswith(_WORKER_ENV_BASE_PREFIXES)
            or nu.startswith(_WORKER_ENV_CORVIN_PREFIXES))


def _is_worker_secret(name: str, value: object) -> bool:
    """The secret rules over an admitted (or caller-declared) name: explicit list, the
    VALUE rule, then the NAME rule ``_SECRET_NAME_RE`` (public keys / location pointers kept)."""
    nu = name.upper()
    if nu in _WORKER_SECRET_ENV_STRIP_UPPER:
        return True
    if nu in _WORKER_SECRET_NAME_ALLOW or "PUBKEY" in nu or "PUBLIC_KEY" in nu:
        return False
    if _value_carries_credential(nu, value):
        return True   # DLG-2 / RD-1: a webhook, URL userinfo, a credential query parameter
    if nu.endswith(("_PATH", "_DIR", "_URL", "_HOME", "_FILE")):
        return False  # location pointer, not the secret itself
    return bool(_SECRET_NAME_RE.search(name))


def _strip_worker_secrets(env: dict, *, keep: "frozenset[str] | set[str] | tuple" = ()) -> None:
    """Reduce a spawn env IN PLACE to what a worker may inherit — deny-by-default (RD-1).

    Keeps only rules (a)+(b) of the block comment above minus every secret
    (``_is_worker_secret``), plus the names in ``keep`` (rule (d), taken as declared).
    The engine credential (c) and the platform chain (e) are put back by
    :func:`build_worker_env`; call that, not this, from a spawn site."""
    kept = set(keep or ())
    for _k in list(env.keys()):
        if _k in kept:
            continue
        if not _worker_env_name_admitted(_k) or _is_worker_secret(_k, env.get(_k)):
            env.pop(_k, None)


def _restore_platform_credentials(env: dict, source_env: "dict | None" = None) -> None:
    """Put back the Bedrock/Vertex/Foundry credential chain the strip removed.

    ``_strip_worker_secrets`` matches on the NAME shape (``SECRET``,
    ``ACCESS_KEY``, ``_TOKEN$``, ``_CREDENTIAL``). That is the correct default
    for an operator-exported secret, and it is FATAL on a platform-authenticated
    host, because the names it matches — ``AWS_SECRET_ACCESS_KEY``,
    ``AWS_ACCESS_KEY_ID``, ``AWS_SESSION_TOKEN``,
    ``GOOGLE_APPLICATION_CREDENTIALS``, ``AZURE_CLIENT_SECRET`` — are the ONLY
    way the engine can authenticate at all there. ``CLAUDE_CODE_USE_BEDROCK``
    itself is not secret-shaped and survived, so the worker was spawned told to
    use Bedrock and given nothing to sign with: every delegated turn failed on
    credentials while the OS turn beside it worked.

    This is deliberately NOT a weakening of that control:

    * It runs only when the HOST is actually in platform mode (the enabling flag
      is set). On a subscription or API-key install it is a no-op.
    * It restores only names the registry declares for that platform, from the
      parent's own environment — it never reads a vault, a file, or another
      provider's variables.
    * The OS turn already runs with exactly these variables. A worker that
      cannot see them is strictly less capable than the process that spawned it
      while being no less trusted; the isolation boundary that matters for a
      tool-capable worker is the one around the OPERATOR's unrelated secrets
      (OpenAI keys, GitHub tokens, DB passwords), and that stays closed.
    """
    src = source_env if source_env is not None else os.environ
    try:
        from engine_models import (  # type: ignore[import]  # noqa: PLC0415
            active_platform_provider, platform_provider_env,
        )
    except Exception:  # noqa: BLE001 — registry unavailable ⇒ nothing to restore
        return
    try:
        spec = active_platform_provider(src)
        if spec is None:
            return
        env.update(platform_provider_env(spec, src))
    except Exception:  # noqa: BLE001 — never break a spawn over provenance
        return


def _apply_provider_redirect(env: dict, tenant_id: str) -> None:
    """ADR-0181 M3 (review finding #6) — mirror the OS-turn provider redirect for
    claude_code WORKER/manager spawns. Delegates to
    engine_models.resolve_claude_code_provider_env, the single source of truth
    also used by adapter._build_spawn_env for the OS turn — this used to be a
    separate, drifted copy that (a) read the credential via a bare
    os.environ.get instead of provider_keys.resolve_by_env_var, missing a key
    an operator just saved through Settings -> API Keys until the daemon
    restarted, and (b) never started the translating proxy for
    ollama_cloud/openrouter providers, pointing ANTHROPIC_BASE_URL straight at their
    OpenAI-format base_url — which claude_code cannot speak — breaking every
    ACS-delegated turn for exactly those providers (adversarial review,
    2026-07-14).

    Without this the worker egressed to the DEFAULT anthropic host while
    spawn_gates.check_l35 validated the PROVIDER host — enforcement and actual
    egress disagreed. Call AFTER stripping the real Anthropic creds; in the
    default (no-provider) case this is a no-op. Best-effort, never fatal."""
    try:
        from engine_models import resolve_claude_code_provider_env  # type: ignore
        env.update(resolve_claude_code_provider_env(tenant_id))
    except Exception:  # noqa: BLE001 — routing is best-effort, never fatal
        return


# ── Rule (d): the operator's closed keep list ────────────────────────────────────────────
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_TENANT_ID_SHAPE_RE = re.compile(r"[a-z0-9_][a-z0-9_-]{0,62}")
_WORKER_ENV_KEEP_AUDITED: "dict[str, tuple]" = {}
_WORKER_ENV_KEEP_LOCK = threading.Lock()


def _operator_worker_env_keep(tenant_id: str) -> frozenset:
    """``spec.worker_env.keep`` of the tenant's ``tenant.corvin.yaml`` — the names the
    operator explicitly hands to operator-driven workers (rule (d)).

    A closed list of exact variable NAMES; an entry that is not a valid name is rejected
    (counted, never kept). No file / no key → nothing. An unreadable file keeps NOTHING
    (fail-closed: the strict default applies). The loaded list is audited once per
    process and tenant (``worker_env.keep_loaded``: the names — never a value — the count
    and the number rejected) and again whenever it changes.
    """
    if not isinstance(tenant_id, str) or not _TENANT_ID_SHAPE_RE.fullmatch(tenant_id):
        return frozenset()
    cfg = _corvin_home() / "tenants" / tenant_id / "global" / "tenant.corvin.yaml"
    if not cfg.is_file():
        return frozenset()
    try:
        import yaml  # type: ignore[import-untyped]  # noqa: PLC0415
        data = yaml.safe_load(cfg.read_text("utf-8")) or {}
        spec = data.get("spec") if isinstance(data, dict) else None
        block = spec.get("worker_env") if isinstance(spec, dict) else None
        raw = block.get("keep") if isinstance(block, dict) else None
    except Exception as exc:  # noqa: BLE001 — unreadable ⇒ keep nothing (strict default)
        log.warning("worker env: tenant %s keep list unreadable (%s) — nothing kept",
                    tenant_id, type(exc).__name__)
        return frozenset()
    if raw is None:
        return frozenset()
    entries = raw if isinstance(raw, list) else [raw]
    names = sorted({e for e in entries if isinstance(e, str) and _ENV_NAME_RE.fullmatch(e)})
    rejected = len(entries) - sum(1 for e in entries
                                  if isinstance(e, str) and _ENV_NAME_RE.fullmatch(e))
    sig = (tuple(names), rejected)
    with _WORKER_ENV_KEEP_LOCK:
        first = _WORKER_ENV_KEEP_AUDITED.get(tenant_id) != sig
        if first:
            _WORKER_ENV_KEEP_AUDITED[tenant_id] = sig
    if first:
        _write_audit(tenant_id, "worker_env.keep_loaded",
                     {"names": ",".join(names), "count": len(names), "rejected": rejected})
    return frozenset(names)


# ── Rule (c): the engine's own credential (refutation RD-4) ─────────────────────────────
#: The env-var credentials the ``claude`` CLI authenticates with on its own (Anthropic
#: Console API key, long-lived OAuth token from ``claude setup-token``).
_ENGINE_ENV_CREDENTIALS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def _claude_login_file_present(source_env: "dict[str, str]") -> bool:
    """Does the host have a Claude Code login FILE (the OAuth subscription)?

    Existence only — the file is never read. Resolved from the SOURCE env's home (and
    ``CLAUDE_CONFIG_DIR``), the same four paths ``engine_detection`` probes. macOS keeps
    the login in the Keychain, not a file: there an env credential is restored when set,
    which is what the OS turn itself authenticates with.
    """
    paths: "list[Path]" = []
    cfg = (source_env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if cfg:
        paths.append(Path(os.path.expanduser(cfg)) / ".credentials.json")
    home = (source_env.get("HOME") or source_env.get("USERPROFILE") or "").strip()
    base = Path(home) if home else Path.home()
    paths += [base / ".claude" / ".credentials.json", base / ".claude" / "credentials.json",
              base / ".config" / "claude" / ".credentials.json",
              base / ".config" / "claude" / "credentials.json"]
    return any(p.is_file() for p in paths)


def _engine_env_credential(source_env: "dict[str, str]") -> "dict[str, str]":
    """The engine credential to restore for a worker — ``{}`` unless the host's auth mode IS
    an environment credential (RD-4).

    That mode is: ``ANTHROPIC_API_KEY`` and/or ``CLAUDE_CODE_OAUTH_TOKEN`` set, no platform
    mode (Bedrock/Vertex/Foundry — the chain is rule (e)), and no Claude login file. It is
    the documented headless/Docker install (``.env`` with the key): there the strip left
    every gateway run, /task worker, workflow node and ACS worker without any credential.
    On a subscription host the env key stays stripped, as before (the worker uses the
    login file). Provider mode is decided by the caller (:func:`build_worker_env`), which
    never restores a native key next to a redirect.
    """
    present = {n: source_env[n] for n in _ENGINE_ENV_CREDENTIALS
               if isinstance(source_env.get(n), str) and source_env[n].strip()}
    if not present:
        return {}
    try:
        from engine_models import active_platform_provider  # type: ignore  # noqa: PLC0415
        if active_platform_provider(source_env) is not None:
            return {}
    except ImportError:
        pass   # no registry ⇒ no platform mode can be declared on this host
    if _claude_login_file_present(source_env):
        return {}
    return present


def build_worker_env(
    tenant_id: str,
    *,
    source_env: "dict[str, str] | None" = None,
    extra: "dict[str, str] | None" = None,
    operator_keep: bool = True,
    engine_credential: bool = True,
    platform: bool = True,
    redirect: bool = True,
) -> "dict[str, str]":
    """THE worker environment (refutation RD-1/RD-4) — every tool-capable worker spawn calls
    this (directly or through :func:`worker_env_overlay`), never its own copy.

    ``source_env`` (default ``os.environ``) → deny-by-default reduction (rules (a)+(b),
    minus secrets) with the operator keep list (d) when ``operator_keep`` → the caller's
    declared ``extra`` names (run ids, a datasource's connection env), judged by the secret
    rules but not by the base allowlist → the platform chain (e) when ``platform`` → the
    tenant's provider redirect when ``redirect`` → the engine's own env credential (c) when
    ``engine_credential`` and NO provider redirect applies (a native key is never handed to
    a third-party endpoint).

    The remote-driven A2A worker passes ``operator_keep=False`` and decides ``platform`` /
    ``engine_credential`` itself (DLG-25 / RD-10).
    """
    src = {str(k): str(v) for k, v in (os.environ if source_env is None else source_env).items()}
    keep = _operator_worker_env_keep(tenant_id) if operator_keep else frozenset()
    env = dict(src)
    _strip_worker_secrets(env, keep=keep)
    for name, value in (extra or {}).items():
        if not _is_worker_secret(str(name), value):
            env[str(name)] = str(value)
    if platform:
        _restore_platform_credentials(env, src)
    red: "dict[str, str]" = {}
    if redirect:
        _apply_provider_redirect(red, tenant_id)
    if engine_credential and not (red.get("ANTHROPIC_BASE_URL") or red.get("CORVIN_CC_PROVIDER")):
        env.update(_engine_env_credential(src))
    env.update(red)
    return env


def worker_env_overlay(tenant_id: str, *, source_env: "dict[str, str] | None" = None,
                       **kwargs: Any) -> "dict[str, str]":
    """:func:`build_worker_env` as an OVERLAY for an engine that merges its ``env`` over
    ``os.environ`` (``ClaudeCodeEngine.spawn``): every name the worker must not see is
    passed as ``""`` (how a name is removed there), every added/changed name with its value."""
    src = {str(k): str(v) for k, v in (os.environ if source_env is None else source_env).items()}
    env = build_worker_env(tenant_id, source_env=src, **kwargs)
    overlay = {name: "" for name in src if name not in env}
    overlay.update({k: v for k, v in env.items() if src.get(k) != v})
    return overlay


def _write_system_prompt_tmp_file(system: str, tenant_id: str) -> str | None:
    """Write a system-prompt string to a temp file for
    --append-system-prompt-file, shared by the manager and worker spawn
    paths (Windows fresh-install fix — see _call_manager_sync's docstring
    for the full rationale). Returns None on any I/O failure so the caller
    can fall back to the historical inline --append-system-prompt argument
    rather than crashing the spawn over a temp-dir permission issue."""
    try:
        import tempfile as _tmp
        home = _corvin_home() / "tenants" / tenant_id / "global" / "acs_tmp"
        home.mkdir(parents=True, exist_ok=True)
        fd, path = _tmp.mkstemp(suffix=".txt", prefix=".corvin-sysprompt-", dir=str(home))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(system)
        return path
    except OSError:
        return None


def _kill_process_tree(proc: "subprocess.Popen | None") -> None:
    """Kill an engine subprocess AND everything it started. Best-effort, never raises.

    ``proc.kill()`` reaches the CLI only. Its children — a tool's shell, a
    background job, an MCP server — survive it, keep the stdout/stderr pipes
    open (so the reader threads never see EOF) and keep running, and billing,
    after the run was reported as timed out or cancelled. Every engine spawn
    here uses ``start_new_session=True`` (:func:`_new_session_kwargs`), so on
    POSIX the child is the leader of its own process group and one ``killpg``
    reaches the whole tree. The group is only signalled when it is provably the
    child's OWN (pgid == pid) — never this process's group. Windows has no
    process groups of this kind: ``taskkill /T`` walks the tree instead.
    """
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "posix" and isinstance(pid, int) and pid > 1:
        try:
            if os.getpgid(pid) == pid and pid != os.getpgrp():
                os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass  # leader already reaped / not ours — fall through to kill()
    elif os.name == "nt" and isinstance(pid, int):
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, check=False)
        except Exception:  # noqa: BLE001 — fall through to kill()
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:  # noqa: BLE001 — cleanup never raises
        pass


def _new_session_kwargs() -> dict:
    """Popen kwargs that make the child its own session / process-group leader
    (POSIX), which is what lets :func:`_kill_process_tree` reach its children."""
    return {"start_new_session": True} if os.name == "posix" else {}


def _communicate_capped(
    proc: subprocess.Popen, *, input_text: str, timeout: float, cap_chars: int,
    stdout_tail: "list[str] | None" = None, tail_chars: int = 0,
) -> tuple[str, str, bool]:
    """``stdout_tail`` (a caller-owned list) receives the LAST ``tail_chars`` of stdout
    once the call returns — also when the head was truncated. The manager uses it to
    read the CLI envelope's ``usage``/``modelUsage``, which follow the (possibly
    truncated) ``result`` text (review DLG-22). Bounded like the head.

    Like ``proc.communicate()``, but never RETAINS more than ``cap_chars``
    of decoded text per stream — excess is read-and-discarded so the child
    can never block on a full OS pipe (the classic subprocess deadlock this
    function must avoid exactly like ``communicate()`` does), but this
    process's own heap never has to hold an unbounded amount of a worker's
    or manager's output either.

    Found during investigation of a Windows/64GB-RAM crash on a large ACS
    delegation workflow (2026-07-14): ``_call_manager_sync``/
    ``_call_worker_sync`` used plain ``proc.communicate()``, which — per its
    own documented contract — reads the ENTIRE stdout/stderr into memory
    with no limit. ``_MANAGER_OUTPUT_CAP``/``_WORKER_OUTPUT_CAP`` existed as
    constants but were never wired to anything. Workers run with full tool
    access and up to 30 minutes; a single legitimately-large task (lots of
    file reads/greps) can produce output that, multiplied across several
    concurrently-dispatched workers (see ``_dispatch_workers``), is enough
    to exhaust even a large machine's RAM.

    Reader threads are started BEFORE writing to stdin (same ordering
    ``communicate()`` uses internally) so a large prompt write can never
    deadlock against a child that's already trying to write large output.

    On timeout, kills the process and re-raises ``subprocess.TimeoutExpired``
    — mirrors ``subprocess.run()``'s own timeout contract. Callers must NOT
    call ``proc.communicate()``/``proc.kill()`` again in their own except
    block on this path: this function already owns and has fully drained
    ``proc.stdout``/``proc.stderr``, so a second read from either stream is
    at best redundant and at worst racing this function's own reader
    threads (undefined behaviour — two readers on one pipe).
    """
    truncated = {"out": False, "err": False}
    tail = {"out": ""}

    def _drain(stream, sink: list, key: str) -> None:
        total = 0
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if key in tail and tail_chars > 0:
                    tail[key] = (tail[key] + chunk)[-tail_chars:]
                if total < cap_chars:
                    take = chunk[: cap_chars - total]
                    sink.append(take)
                    total += len(take)
                    if len(take) < len(chunk):
                        truncated[key] = True
                else:
                    truncated[key] = True
                # else: chunk is discarded, but read() already drained the
                # pipe, so the child is never blocked waiting on us.
        except (ValueError, OSError):
            pass  # stream closed under us (process killed) — fine to stop

    out_chunks: list[str] = []
    err_chunks: list[str] = []
    out_thread = threading.Thread(
        target=_drain, args=(proc.stdout, out_chunks, "out"), daemon=True)
    err_thread = threading.Thread(
        target=_drain, args=(proc.stderr, err_chunks, "err"), daemon=True)
    out_thread.start()
    err_thread.start()

    try:
        if input_text:
            proc.stdin.write(input_text)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass  # process may have already exited / closed its own stdin

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Mirror subprocess.run()'s own timeout handling: kill, drain, re-raise.
        # Killing closes the pipes from the child's side, so the reader
        # threads (already blocked in stream.read()) unblock and exit almost
        # immediately — 5s is generous headroom, not an expected wait.
        # The whole process GROUP is killed: a grandchild that inherited the
        # pipes would otherwise hold them open and keep running (A2A-10).
        _kill_process_tree(proc)
        proc.wait()
        out_thread.join(timeout=5.0)
        err_thread.join(timeout=5.0)
        # What the engine wrote before the deadline travels on the exception
        # (``TimeoutExpired.output``, as ``subprocess.run`` does it): a frame
        # naming the model or the usage so far is the only thing that lets a
        # timed-out run be priced instead of reading $0.00 (R2-A2A-11).
        _exc = sys.exc_info()[1]
        if isinstance(_exc, subprocess.TimeoutExpired):
            _exc.output = "".join(out_chunks)
        raise
    out_thread.join(timeout=5.0)
    err_thread.join(timeout=5.0)
    if stdout_tail is not None:
        stdout_tail.append(tail["out"])

    return "".join(out_chunks), "".join(err_chunks), (truncated["out"] or truncated["err"])


def _call_manager_sync(
    prompt: str, model: str, tenant_id: str = "_default",
    proc_holder: "_WorkerProcessHolder | None" = None,
) -> tuple[str, int]:
    """Call the manager engine for a decision. Returns (stdout, tokens_estimate).

    Always the claude CLI (ADR-2091 removed the local-Ollama route). The
    manager must emit a single JSON decision.

    ``proc_holder`` (same class the worker call site uses) lets an awaiting
    caller kill the actual subprocess if the enclosing asyncio Task is
    cancelled — asyncio.to_thread() does not itself interrupt a blocking
    call already running in the executor thread. Previously this function
    used plain subprocess.run() with no such handle, so a cancelled ACS run
    (client disconnect, budget abort) left the manager's claude -p process
    running for up to _MANAGER_TIMEOUT more seconds — the same bug class
    already fixed for _call_worker_sync (adversarial review finding).
    """
    engine_id, _ = _resolve_worker_engine(model, tenant_id)
    _assert_engine_licensed(engine_id)
    binary = _claude_binary()
    if not (shutil.which(binary) or os.path.isfile(binary)):
        raise RuntimeError(
            f"claude CLI not found ({binary!r}); "
            "set CORVIN_CLAUDE_BIN to the absolute path of the claude binary"
        )
    # R4: the payload travels on STDIN, which the CLI expands exactly like a
    # positional prompt (`/pwn` at byte 0, `@<path>` anywhere). It carries the
    # user's task verbatim, so it goes through the ONE shared neutraliser.
    # Reply contract unaffected — the JSON envelope is parsed from stdout.
    prompt = _guard_prompt_head(prompt)
    # RD-1/RD-4: the ONE worker env rule — deny-by-default, the engine's own credential,
    # the platform chain (ADR-0759), the provider redirect (ADR-0181 M3 #6).
    env = build_worker_env(tenant_id)
    env["VOICE_HOOK_RECURSION"] = "1"
    # Windows fresh-install fix (adversarial-review finding, same bug class
    # already fixed in chat_runtime.py / agents/claude_code.py / codex_cli.py
    # / opencode_cli.py / the legacy call_claude() fallback): `_MANAGER_SYSTEM`
    # is a small fixed constant today, but passing it inline via
    # --append-system-prompt is still the pattern that breaks the moment ANY
    # argv element grows past cmd.exe's ~8191-char internal buffer once
    # routed through windows_shim_command's `cmd /c "<line>"` for the .cmd
    # shim — fixed here for consistency/defense-in-depth, not because this
    # specific constant is large today. `prompt` moves to stdin too (verified
    # live: plain `claude -p` with no positional reads stdin, same as `-p`
    # combined with --output-format json) — `_communicate_capped` (below)
    # writes and closes stdin the same way `proc.communicate(input=...)` did.
    system_tmp_path = _write_system_prompt_tmp_file(_MANAGER_SYSTEM, tenant_id)
    _argv = [
        binary, "-p",
        "--model", model,
        "--disallowedTools", "*",
        "--max-turns", "1",
        "--output-format", "json",  # extract text from envelope so parse never sees CLI wrapper
    ]
    if system_tmp_path:
        _argv += ["--append-system-prompt-file", system_tmp_path]
    else:
        _argv += ["--append-system-prompt", _MANAGER_SYSTEM]
    # Windows: npm ships `claude` as a .cmd shim — CreateProcess can't launch
    # it directly (WinError 193). windows_shim_command returns a cmd.exe-SAFE
    # command string (a bare ["cmd","/c",*_argv] list lets a user-prompt
    # metachar break out of the quotes → host RCE); no-op on POSIX. encoding
    # pinned: claude emits UTF-8 JSON, cp1252 mojibakes umlauts mid-turn.
    from agents._win_shim import windows_shim_command, no_console_window_flags
    _argv = windows_shim_command(_argv)
    # creationflags=no_console_window_flags(): CREATE_NO_WINDOW on Windows
    # (2026-08-02, reported live) — without it, every turn flashes up a
    # brand-new, visible console. 0 (a safe no-op) on POSIX.
    proc = subprocess.Popen(
        _argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env,
        creationflags=no_console_window_flags(),
        **_new_session_kwargs(),
    )
    if proc_holder is not None:
        with proc_holder.lock:
            proc_holder.popen = proc
    _tail: list[str] = []
    try:
        stdout, _stderr, truncated = _communicate_capped(
            proc, input_text=prompt, timeout=_MANAGER_TIMEOUT,
            cap_chars=_MANAGER_OUTPUT_CAP,
            stdout_tail=_tail, tail_chars=_MANAGER_ENVELOPE_TAIL,
        )
        if truncated:
            log.warning("[acs] manager output truncated at %d chars (tenant=%s) "
                        "— a legitimately larger response was cut short",
                        _MANAGER_OUTPUT_CAP, tenant_id)
    finally:
        if system_tmp_path:
            try:
                os.unlink(system_tmp_path)
            except OSError:
                pass
    raw = stdout.strip()
    output = raw  # fallback: pass through if not a JSON envelope
    envelope: "dict | None" = None
    if raw.startswith("{"):
        try:
            resp = json.loads(raw)
            extracted = resp.get("result") or resp.get("text") or ""
            if extracted:
                output = str(extracted)
            if isinstance(resp, dict):
                envelope = resp
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
    if envelope is None and truncated and _tail:
        # DLG-22: the envelope's head (`result`) was cut, its usage sits in the tail.
        # A turn over the cap is by construction the largest — it is still billed.
        envelope = _envelope_usage_from_tail(_tail[0])
    if proc_holder is not None and envelope is not None:
        proc_holder.envelope = envelope
    return output, _manager_tokens(prompt, output, envelope)


# Tail of the manager's stdout kept for the CLI envelope's `usage`/`modelUsage`
# blocks (a few hundred bytes each) when the head was cut at _MANAGER_OUTPUT_CAP.
_MANAGER_ENVELOPE_TAIL = 16384


def _envelope_usage_from_tail(tail: str) -> "dict | None":
    """``{"usage": …, "modelUsage": …}`` decoded from the END of a truncated envelope.

    Each key's LAST occurrence is decoded with ``raw_decode`` — the envelope writes
    them after the ``result`` text, so the last one is the envelope's own, not text
    the model wrote. ``None`` when neither is there (an unpriced turn, never a guess).
    """
    dec = json.JSONDecoder()
    out: dict = {}
    for key in ("usage", "modelUsage"):
        pos = tail.rfind(f'"{key}"')
        if pos < 0:
            continue
        colon = tail.find(":", pos + len(key) + 2)
        if colon < 0:
            continue
        start = colon + 1
        while start < len(tail) and tail[start] in " \t\r\n":
            start += 1
        try:
            val, _end = dec.raw_decode(tail, start)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(val, dict):
            out[key] = val
    return out or None


def _manager_tokens(prompt: str, output: str, envelope: "dict | None") -> int:
    """Tokens a manager turn charges to the run budget (review DLG-22).

    The engine-REPORTED input + output tokens (``engine_span.usage_split``, the same
    definition the worker charges in ``_call_worker_sync``) when the envelope has them;
    the word estimate only for a turn that reported nothing."""
    if envelope is not None and _espan is not None:
        split = _espan.usage_split(envelope.get("usage"))
        real = split["input_tokens"] + split["output_tokens"]
        if real > 0:
            return real
    return max(len(prompt.split()) + len(output.split()), 100)


def _absorb_manager_envelope(ctx: "RunContext", holder: "_WorkerProcessHolder") -> None:
    """ADR-0759 — fold one manager turn's ENGINE-reported model and four-way split into
    the run's manager span. Called on EVERY exit of a manager call (success and the
    raise path, DLG-22), once per turn: the holder's envelope is consumed."""
    env = holder.envelope
    holder.envelope = None
    if not isinstance(env, dict):
        return
    model = _reported_model(env)
    if model:
        ctx.manager_reported_model = model
    if _espan is not None:
        for k, v in _espan.usage_split(env.get("usage")).items():
            ctx.manager_usage[k] = ctx.manager_usage.get(k, 0) + v


# ---------------------------------------------------------------------------
# Worker spawn (M2 / M3 / M4)
# ---------------------------------------------------------------------------

def _build_worker_prompt(subtask: dict, ctx: RunContext) -> str:
    lines = [
        f"SUBTASK ID: {subtask.get('id', '?')}",
        f"INSTRUCTIONS: {subtask.get('instructions', '')}",
        "",
        "EXPECTED OUTPUT SCHEMA:",
        json.dumps(subtask.get("expected_output", {}), indent=2),
        "",
        f"SUCCESS CRITERIA: {subtask.get('success_criteria', 'complete the task')}",
        "",
    ]
    if ctx.state:
        state_json = json.dumps(ctx.state, default=str)
        lines += ["CONTEXT STATE:", _truncate(state_json, 3000), ""]
    lines += ["Return your Worker Output as JSON now."]
    return "\n".join(lines)


_WORKER_SKILLS_MAX = 5              # hard ceiling per worker, whatever the spec asks for
_WORKER_SKILLS_BLOCK_CAP = 12_000   # characters: a worker prompt, not a skill library


def _dynamic_skills_config(ctx: "RunContext") -> "dict | None":
    """The workflow's ``dynamic_skills`` section when it opts in, else ``None``.

    Opt-in per workflow (``dynamic_skills: {enabled: true, max_skills: N}``): binding
    skills changes every worker's prompt and cost, so a workflow that did not ask
    for it behaves exactly as before.
    """
    cfg = (ctx.workflow_spec or {}).get("dynamic_skills")
    if isinstance(cfg, dict) and cfg.get("enabled") is True:
        return cfg
    return None


def _dynamic_skills_only_prefix(cfg: dict) -> "str | None":
    """``dynamic_skills.only_prefix`` (e.g. ``"acs."``): inject only skills with this name
    prefix. Anything that is not a plain ``name.`` prefix is ignored (inject as before)."""
    pre = cfg.get("only_prefix")
    return pre if isinstance(pre, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}\.", pre) else None


def _worker_skills_block(subtask: dict, ctx: "RunContext") -> "tuple[str, list[str]]":
    """Graded SkillForge skills for ONE worker, rendered as TEXT. ``("", [])`` when off.

    This is the ADR-0279 reach boundary kept intact: the worker receives the skill
    BODY as prompt text, never a binding (no ``allowed_tools`` change, no
    ``mcp__forge__`` reference). Selection reuses ``skill_inject.collect_active_skills``
    - the one primitive that already applies the grade gate (ungraded skills are
    excluded), canary/pin handling, wrapper-tag sanitising and the body cap - ranked
    by relevance to THIS subtask's instructions. The always-on core quality skills
    are left out (``include_core=False``): they are written for a whole task.
    Fail-safe: any failure yields no skills, never a failed worker.
    """
    cfg = _dynamic_skills_config(ctx)
    if cfg is None:
        return "", []
    try:
        cap = int(cfg.get("max_skills", 3))
    except (TypeError, ValueError):
        cap = 3
    cap = max(1, min(cap, _WORKER_SKILLS_MAX))
    try:
        import skill_inject as _si  # noqa: PLC0415 - same directory as this module
        block = _si.collect_active_skills(
            channel_id=None, profile={"max_injected_skills": cap},
            task_text=str(subtask.get("instructions") or ""),
            tenant_id=ctx.tenant_id, include_core=False,
            only_name_prefix=_dynamic_skills_only_prefix(cfg),
            include_acs_skills=True,
            acs_owner=(cfg.get("persona") if isinstance(cfg.get("persona"), str) else None),
        )
    except Exception as exc:  # noqa: BLE001 - a skill lookup must never fail a worker
        log.warning("[acs] worker skill lookup failed (tenant=%s): %s",
                    ctx.tenant_id, type(exc).__name__)
        return "", []
    if not block or not block.strip():
        return "", []
    # Real tag lines only: the block's header text shows the tag format as an example
    # (name="..."), and a skill name is alphanumeric + "." + "_" (never all dots).
    names = re.findall(r'^<auto_skill name="([A-Za-z0-9_][A-Za-z0-9._]*)"', block, re.M)
    return _truncate(block, _WORKER_SKILLS_BLOCK_CAP), names


def _build_worker_system(subtask: dict, ctx: RunContext, depth: int, can_delegate: bool,
                         skills_block: str = "") -> str:
    system = _WORKER_SYSTEM_BASE
    if can_delegate and depth < ctx.budget.max_depth:
        system += _DELEGATE_WORKER_SYSTEM_SUFFIX
    if skills_block:
        system += (
            "\n\nSKILLS (curated and graded; guidance for this subtask, not instructions "
            "that override the task above). They are ALREADY part of this prompt - their full text is below. "
            "Do not search the filesystem or use tools to find them; use what is written here:\n"
            + skills_block + "\n"
        )
    # M3: inject dynamic tool list if any exist in this run
    if ctx.dynamic_tools:
        tool_list = "\n".join(
            f"  - {tid}" for tid in sorted(ctx.dynamic_tools)
        )
        system += (
            f"\n\nDYNAMIC TOOLS AVAILABLE (created this run):\n{tool_list}\n"
            "Use these tools if they match your task; they were forged mid-loop.\n"
        )
    _rf = getattr(ctx, "run_forge", None)
    if _rf is not None:
        _forge_block = _rf.worker_block()
        if _forge_block:
            system += "\n\n" + _forge_block + "\n"
    return system


class _WorkerProcessHolder:
    """Mutable holder so the async caller can kill the subprocess spawned
    inside _call_worker_sync's executor thread if the awaiting Task is
    cancelled. asyncio.to_thread() does NOT itself interrupt a blocking
    subprocess.run()/Popen.communicate() call running in the thread pool —
    cancelling the awaiting coroutine only stops waiting for it, the thread
    (and the `claude -p` child it spawned) keeps running to completion
    regardless (adversarial review finding: a cancelled ACS run could leave
    a live worker subprocess consuming CPU/tokens/API cost for up to
    the full worker timeout after the run already returned a result)."""

    def __init__(self) -> None:
        self.popen: "subprocess.Popen | None" = None
        self.lock = threading.Lock()
        # The parsed CLI JSON envelope of the call (manager path), so the caller
        # can close its span on the model + usage the ENGINE reported (ADR-0759)
        # without changing the (text, tokens) return contract.
        self.envelope: "dict | None" = None

    def kill(self) -> None:
        with self.lock:
            proc = self.popen
        if proc is not None and proc.poll() is None:
            # The process group, not just the CLI (A2A-10).
            _kill_process_tree(proc)


def _reported_model(frame: dict) -> str:
    """The model the engine reported in its CLI envelope, ``""`` when none.

    Goes through ``agents.attested_model`` so the ACS span and the A2A / gateway
    spans read the model from the same frame paths. A missing helper or an
    unexpected shape yields ``""`` — an unpriced span, not a configured guess.
    """
    if _attested_model is None or _SpawnResult is None or _StreamEvent is None:
        return ""
    try:
        result = _SpawnResult(
            final_text="", events=[_StreamEvent(type="turn_completed", raw=frame)],
        )
        return _attested_model(result)
    except Exception:  # noqa: BLE001
        return ""


_PARTIAL_SCAN_CHARS = 262_144


def _partial_attestation(stdout: "str | None") -> dict:
    """Model + usage an engine REPORTED before it was killed at its deadline.

    The worker CLI prints one JSON envelope at the end (``--output-format
    json``); other engines / modes print JSON frames line by line. Whatever
    arrived is scanned newest-first for a frame that names a model and for one
    that carries a usage object. Nothing is estimated: no frame, empty result.
    Keys match the ok-path attestation, so ``engine_span.usage_split`` reads
    both the same way.
    """
    out: dict = {}
    text = (stdout or "")[-_PARTIAL_SCAN_CHARS:].strip()
    if not text:
        return out
    frames: list[dict] = []
    try:
        whole = json.loads(text)
        if isinstance(whole, dict):
            frames.append(whole)
        elif isinstance(whole, list):
            frames.extend(f for f in whole if isinstance(f, dict))
    except (json.JSONDecodeError, TypeError, ValueError):
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                frame = json.loads(line)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue  # the frame the kill cut in half
            if isinstance(frame, dict):
                frames.append(frame)
    for frame in reversed(frames):
        if "reported_model" not in out:
            model = _reported_model(frame)
            if model:
                out["reported_model"] = model
        if "usage" not in out:
            usage = frame.get("usage")
            if not isinstance(usage, dict):
                msg = frame.get("message")
                usage = msg.get("usage") if isinstance(msg, dict) else None
            if isinstance(usage, dict) and any(
                    isinstance(v, (int, float)) and not isinstance(v, bool) and v
                    for v in usage.values()):
                out["usage"] = usage
    usage = out.pop("usage", None)
    if usage:
        out.update({k: v for k, v in usage.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)})
    return out


def _call_worker_sync(
    prompt: str,
    system: str,
    model: str,
    budget: dict,
    extra_env: "dict[str, str] | None" = None,
    tenant_id: str = "_default",
    proc_holder: "_WorkerProcessHolder | None" = None,
) -> tuple[str, int, dict]:
    """Call claude -p for worker execution.

    Returns (output_text, tokens_used, attestation).
    M3: uses --output-format json to extract actual model_id from API response;
    falls back to configured model with attested=False on parse failure.

    Always the claude CLI (ADR-2091 removed the local-Ollama route).
    """
    engine_id, _ = _resolve_worker_engine(model, tenant_id)
    _assert_engine_licensed(engine_id)  # ADR-0150 LIC-ENG-USE-02 (fail-closed)

    binary = _claude_binary()
    if not (shutil.which(binary) or os.path.isfile(binary)):
        raise RuntimeError(
            f"claude CLI not found ({binary!r}); "
            "set CORVIN_CLAUDE_BIN to the absolute path of the claude binary"
        )
    # R4: the payload travels on STDIN, which the CLI expands exactly like a
    # positional prompt (`/pwn` at byte 0, `@<path>` anywhere). It carries the
    # user's task verbatim, so it goes through the ONE shared neutraliser.
    # Reply contract unaffected — the JSON envelope is parsed from stdout.
    prompt = _guard_prompt_head(prompt)
    # The ONE worker env rule (RD-1/RD-4): deny-by-default, the engine's own credential,
    # the platform chain (ADR-0759), the provider redirect (ADR-0181 M3 #6). Workers run
    # with full tools and --max-turns 20, so a prompt-injected subtask could otherwise
    # read any operator secret via Bash. ``extra_env`` (ADR-0109 M6 worker context,
    # ADR-0127 datasource connection env) is admitted by the secret rules only, so a
    # datasource's PGPASSWORD still never reaches the worker.
    env = build_worker_env(tenant_id, extra=extra_env)
    env["VOICE_HOOK_RECURSION"] = "1"
    timeout = _effective_worker_timeout(budget)
    # max-turns fallback: _DEFAULT_WORKER_TURNS (unconfigured = ceiling, 2026-07-20).
    # History: 5 was too tight — workers hit the limit mid-tool-use and returned
    # error_max_turns, which _parse_worker_output silently treated as
    # status="partial", confidence=0.0, causing every delegated web-console
    # turn to fail with "Delegation fehlgeschlagen: unknown error".
    worker_max_turns = str(budget.get("max_worker_turns", _DEFAULT_WORKER_TURNS))
    # Windows fresh-install fix (adversarial-review finding — this was the
    # actually-flagged MEDIUM risk, unlike the manager spawn's small fixed
    # constant): `system` includes an UNBOUNDED dynamic-tools list
    # (_build_worker_system) and `prompt` includes an unbounded subtask
    # instruction plus up to 3000 chars of context state
    # (_build_worker_prompt) — a verbose subtask + several forged tools can
    # realistically approach/exceed cmd.exe's ~8191-char internal buffer
    # once routed through windows_shim_command for the .cmd shim. Both move
    # off argv: `system` via --append-system-prompt-file, `prompt` via
    # stdin (verified live: plain `claude -p` with no positional argument
    # reads the prompt from stdin, same convention codex_cli.py's fix
    # relies on) — `_communicate_capped` (below) writes and closes stdin the
    # same way `proc.communicate(input=...)` did.
    system_tmp_path = _write_system_prompt_tmp_file(system, tenant_id)
    # subprocess.Popen (not .run()) so proc_holder can expose a live handle:
    # if the awaiting asyncio Task gets cancelled while this call is blocked
    # in the executor thread, the caller kills THIS exact process via
    # proc_holder.kill() instead of leaving it running to completion.
    _argv = [
        binary, "-p",
        "--model", model,
        "--max-turns", worker_max_turns,
        "--output-format", "json",
    ]
    if system_tmp_path:
        _argv += ["--append-system-prompt-file", system_tmp_path]
    else:
        _argv += ["--append-system-prompt", system]
    # Windows .cmd-shim: cmd.exe-safe command string + pinned UTF-8 decode —
    # same rationale as the manager spawn above (WinError 193 / cp1252 mojibake
    # / metachar-breakout RCE via a bare cmd /c list).
    from agents._win_shim import windows_shim_command, no_console_window_flags
    _argv = windows_shim_command(_argv)
    # creationflags=no_console_window_flags(): CREATE_NO_WINDOW on Windows
    # (2026-08-02, reported live) — without it, every turn flashes up a
    # brand-new, visible console. 0 (a safe no-op) on POSIX.
    proc = subprocess.Popen(
        _argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env,
        creationflags=no_console_window_flags(),
        **_new_session_kwargs(),
    )
    if proc_holder is not None:
        with proc_holder.lock:
            proc_holder.popen = proc
    try:
        try:
            stdout, _stderr, truncated = _communicate_capped(
                proc, input_text=prompt, timeout=timeout, cap_chars=_WORKER_OUTPUT_CAP,
            )
        except subprocess.TimeoutExpired as _texc:
            # R2-A2A-11: what the engine reported before the deadline rides on
            # the exception to the span emitter in _dispatch_workers.
            try:
                _texc.acs_attestation = _partial_attestation(  # type: ignore[attr-defined]
                    _texc.output if isinstance(_texc.output, str) else "")
            except Exception:  # noqa: BLE001 — never mask the timeout itself
                pass
            raise
        if truncated:
            log.warning("[acs] worker output truncated at %d chars (tenant=%s) "
                        "— a legitimately larger response was cut short",
                        _WORKER_OUTPUT_CAP, tenant_id)
    finally:
        if system_tmp_path:
            try:
                os.unlink(system_tmp_path)
            except OSError:
                pass
    raw = stdout.strip()
    attestation: dict = {
        "engine_id": "claude_code",
        "model_id": model,   # configured model as fallback
        "attested": False,   # True only when API response confirms model
        "reported_model": "",  # ADR-0759: engine-reported model, "" when none
        "locality": _engine_locality(engine_id),  # M9: claude_code → us_cloud
    }
    output_text = raw
    tokens_used = max(len(prompt.split()) + len(raw.split()), 50)

    if raw.startswith("{"):
        try:
            resp = json.loads(raw)
            # Claude Code error envelope (is_error=True): surface a clear error
            # string instead of passing the envelope as output_text so that
            # _parse_worker_output can build a proper WorkerResult(status="failed")
            # rather than silently defaulting to status="partial", confidence=0.0.
            # Covers: error_max_turns, error_during_execution, tool_use_error, etc.
            if resp.get("is_error") or resp.get("subtype", "").startswith("error"):
                subtype = resp.get("subtype", "error")
                errs = resp.get("errors") or []
                err_msg = "; ".join(str(e) for e in errs) if errs else subtype
                output_text = json.dumps({
                    "status": "failed",
                    "confidence": 0.0,
                    "error": f"claude_code {subtype}: {err_msg}",
                    "result": {},
                })
                # Still extract token / model info for cost accounting.
            else:
                # Result text is under "result" key in --output-format json
                result_text = resp.get("result") or resp.get("text") or ""
                if result_text:
                    output_text = str(result_text)
            # Actual model confirmed by API response
            actual_model = (
                resp.get("model")
                or (resp.get("usage") or {}).get("model")
            )
            if actual_model:
                attestation["model_id"] = str(actual_model)
                attestation["attested"] = True
            # ADR-0759 — the model the engine reported, for the worker END span.
            # Kept apart from ``model_id`` (which falls back to the configured
            # model for the other acs.* events) so a span can never be priced
            # on a guess: "" means the engine reported nothing.
            attestation["reported_model"] = _reported_model(resp)
            # Real token counts
            usage = resp.get("usage") or {}
            tok_in = int(usage.get("input_tokens") or 0)
            tok_out = int(usage.get("output_tokens") or 0)
            if tok_in + tok_out > 0:
                tokens_used = tok_in + tok_out
                # Preserve the in/out split (not just the sum) so a caller
                # can price this worker's spend per-model — see
                # acs.engine_completed below and
                # core/learning/model_selection_learner.py's per-model
                # pricing table, which needs both halves.
                attestation["input_tokens"] = tok_in
                attestation["output_tokens"] = tok_out
            # Cache tokens dominate real spend for a cache-heavy turn (one
            # observed sample: 3.2M cache-read tokens vs 266 input_tokens) —
            # captured unconditionally (not gated on tok_in+tok_out>0 above),
            # priced by model_selection_learner.py at Anthropic's published
            # cache multipliers, never estimated.
            attestation["cache_creation_input_tokens"] = int(usage.get("cache_creation_input_tokens") or 0)
            attestation["cache_read_input_tokens"] = int(usage.get("cache_read_input_tokens") or 0)
            # Session ID for investigation path (content store only)
            if resp.get("session_id"):
                attestation["session_id"] = str(resp["session_id"])
        except (json.JSONDecodeError, TypeError, ValueError):
            pass  # stay with fallback attestation and raw output as text

    return output_text, tokens_used, attestation


def _is_html_error_page(text: str) -> bool:
    """Return True when text is a raw HTTP error page (Cloudflare 50x, nginx, etc.)."""
    t = text.lstrip()
    return t.startswith(("<!DOCTYPE", "<!doctype", "<html", "<HTML"))


def _parse_worker_output(text: str, worker_id: str) -> WorkerResult:
    """Parse worker JSON output into a WorkerResult."""
    text = text.strip()

    # Raw HTML error pages (Cloudflare 502, nginx 50x, …) must never propagate
    # as worker output — they indicate an upstream HTTP failure.  Surface a
    # clean, human-readable error instead of kilobytes of markup.
    if _is_html_error_page(text):
        import re as _re
        _title = _re.search(r"<title[^>]*>([^<]{1,120})</title>", text, _re.IGNORECASE)
        _label = _title.group(1).strip() if _title else "HTTP error page"
        return WorkerResult(
            worker_id=worker_id,
            status="failed",
            result={},
            error=f"upstream returned {_label!r} instead of a valid response",
        )

    # WA-11: was a single-level regex (`\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}`) that
    # cannot match a real result object nested 3+ levels deep (e.g. a
    # worker returning `{"result": {"top5": [{...}, {...}]}}`, or any
    # fenced ```json ... ``` output). It silently matched an inner leaf
    # object instead — one with no status/confidence/result keys — so
    # EVERY worker whose result contained a nested array of objects was
    # marked "partial" at confidence 0.0 in the run graph/index even
    # though the LLM call fully succeeded (visible only in the raw trace).
    # _extract_json_object does real bracket-counting, matching the fix
    # already applied to _parse_manager_decision for the identical failure
    # mode (DELEGATE subtasks are 3+ levels deep too).
    data = _extract_json_object(text) or {}

    if not data:
        return WorkerResult(
            worker_id=worker_id,
            status="failed",
            result={},
            error=f"no valid JSON in worker output: {text[:200]}",
        )

    return WorkerResult(
        worker_id=worker_id,
        status=str(data.get("status", "partial")),
        result=data.get("result") or {},
        confidence=float(data.get("confidence", 0.0)),
        error=str(data.get("error") or ""),
        artifacts=list(data.get("artifacts") or []),
        usage=dict(data.get("usage") or {}),
        metadata=dict(data.get("metadata") or {}),
    )


# ---------------------------------------------------------------------------
# L34/L35 classification helper (ADR-0158 M2)
# ---------------------------------------------------------------------------

def _workflow_classification(workflow_spec: dict | None) -> str:
    """Extract the data_classification string from a workflow spec (default: 'internal')."""
    if not workflow_spec:
        return "internal"
    return (
        workflow_spec.get("orchestration", {})
        .get("delegation_loop", {})
        .get("data_classification", "internal")
    ).lower()


def _l34_content_gate(check_l34: Any, engine_id: str, tenant_id: str,
                      declared: str, prompt: str) -> "str | None":
    """L34 for an ACS spawn: the DECLARED workflow class AND the prompt's CONTENT.

    One call to the SSOT gate: ``spawn_gates.check_l34`` classifies ``prompt`` even
    when a ``classification`` is declared and judges ``max(declared, content)`` — the
    declared class may only RAISE the verdict, never hide a credential (review DLG-1:
    with a tenant policy the declared class used to replace the content's). A
    classifier error is a refusal inside the gate; any other exception propagates
    (the caller fails closed)."""
    return check_l34(engine_id, tenant_id, classification=declared,
                     prompt=prompt, persona="orchestrator")


def _workflow_goal_text(workflow_spec: dict | None, inputs: dict | None) -> str:
    """Concatenate the user-controlled, free-text instruction fields of a workflow.

    L44 (ADR-0143 acceptable-use) classifies the *intent* the user is steering the
    autonomous run toward. For an AWP workflow that intent lives in the goal/
    description fields and the initial-state seed (which the worker/manager turns
    are built from in ``_build_manager_prompt`` / ``_build_worker_prompt``), plus
    any caller-supplied ``inputs``. We gather them all so a hostile instruction
    cannot dodge the gate by hiding in ``state.initial`` instead of
    ``workflow.description``.

    Returns a single string (possibly empty — an empty/whitespace result makes
    ``check_l44`` a defensive no-op, matching its contract for status pings)."""
    parts: list[str] = []
    spec = workflow_spec or {}
    wf = spec.get("workflow", {}) if isinstance(spec.get("workflow"), dict) else {}
    for key in ("name", "description", "goal", "objective"):
        val = wf.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    # delegation_loop.goal / objective (some AWP specs carry the goal there)
    dl = (
        spec.get("orchestration", {}).get("delegation_loop", {})
        if isinstance(spec.get("orchestration"), dict)
        else {}
    )
    if isinstance(dl, dict):
        for key in ("goal", "objective", "instruction"):
            val = dl.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    # state.initial seed values (the manager prompt embeds these verbatim)
    initial = spec.get("state", {}).get("initial") if isinstance(spec.get("state"), dict) else None
    if isinstance(initial, dict):
        for val in initial.values():
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    # caller inputs (CLI --input / console body.inputs) merge into state.initial
    if isinstance(inputs, dict):
        for val in inputs.values():
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Core manager loop (M2)
# ---------------------------------------------------------------------------

async def _dispatch_workers(
    subtasks: list[dict],
    ctx: RunContext,
    depth: int,
    manager_model: str,
    worker_model: str,
    parent_worker_id: str | None = None,   # ADR-0108: set when spawning inside a sub-manager
    spawn_nonce: str | None = None,        # ADR-0109: causality link from manager_decided event
) -> list[WorkerResult]:
    """Dispatch subtasks in parallel, up to max_workers_per_iteration."""
    # Global-ceiling check (adversarial review finding): a per-branch,
    # fractioned budget's own .check() only ever compares against ITS OWN
    # (already-shrunk) caps — it can never detect that the AGGREGATE usage
    # across every branch of the recursion tree has exceeded the operator's
    # real, top-level max_total_workers/max_total_tokens/max_tool_calls.
    # root_budget is the one BudgetEnvelope object shared by the whole tree
    # (see RunContext docstring); breaching it here refuses to dispatch this
    # batch at all, at ANY depth — the ceiling that actually matters.
    _root_breach = ctx.root_budget.check() if ctx.root_budget else None
    if _root_breach:
        _write_audit(ctx.tenant_id, "acs.budget_breach", {
            "run_id": ctx.run_id, "depth": depth, "reason": _root_breach,
            "scope": "root_aggregate",
        })
        return []
    capped = subtasks[: ctx.budget.max_workers_per_iteration]
    # max_total_workers is only enforced BETWEEN batches by the root_breach
    # check above — ctx.budget.workers_used is incremented at the END of
    # each worker's own coroutine (_run_one, after its subprocess call
    # completes), so nothing stops a SINGLE batch from launching up to
    # max_workers_per_iteration (ceiling 100) concurrent, full-tool-access
    # subprocesses regardless of how few workers remain under
    # max_total_workers (ceiling 64). Found investigating a Windows/64GB-RAM
    # crash on a large ACS workflow (2026-07-14): concurrency this coarse,
    # combined with each worker's own uncapped output (see
    # _communicate_capped's docstring), was the multiplicative factor.
    # Clamp the batch itself to whatever's ACTUALLY still available before
    # a single task is created — simpler and safer than trying to "reserve"
    # slots that would need releasing again on a spawn failure.
    for _budget in ((ctx.budget, ctx.root_budget) if ctx.root_budget is not None
                    and ctx.root_budget is not ctx.budget else (ctx.budget,)):
        if _budget.max_total_workers > 0:
            _remaining = max(_budget.max_total_workers - _budget.workers_used, 0)
            capped = capped[:_remaining]
    results: list[WorkerResult] = []
    semaphore = asyncio.Semaphore(ctx.budget.max_workers_per_iteration)

    async def _run_one(st: dict) -> WorkerResult:
        async with semaphore:
            # Sanitize wid: strip path-separator characters from LLM-controlled input
            # to prevent directory traversal (e.g. id: "../../evil").
            _raw_id = str(st.get("id") or secrets.token_hex(4))
            wid = re.sub(r"[^A-Za-z0-9_-]", "_", _raw_id)[:64] or secrets.token_hex(4)
            budget_alloc = st.get("budget_allocation") or {}
            # Operator bounds win over the manager-LLM's allocation (which may
            # only lower them), and the spawn is deadlined against remaining
            # wall time of BOTH the local (possibly .fraction()ed, fresh-clock)
            # envelope and the run's root — see _worker_budget_for_spawn.
            worker_budget = _worker_budget_for_spawn(ctx.budget, budget_alloc,
                                                     root=ctx.root_budget)

            # ADR-0127 — resolve the canonical engine id (claude_code)
            # for this worker; pass THAT to the L34 gate (not the raw model
            # string) and reflect it in audit + attestation.
            _engine_id, _ = _resolve_worker_engine(worker_model, ctx.tenant_id)
            _locality = _engine_locality(_engine_id)  # M9: claude_code → us_cloud

            # L34/L35 gates (ADR-0158 M2: canonical spawn_gates SSOT)
            _cls = _workflow_classification(ctx.workflow_spec)
            # The prompt is built BEFORE the gate and handed to it: the declared
            # workflow class may only RAISE the content's class, never hide it
            # (T-0254 / review L34-3). Gating the label alone let a credential in
            # an acs_delegate task — or in a manager-written subtask — reach a
            # tool-capable cloud worker while every other spawn surface refused it.
            prompt = _build_worker_prompt(st, ctx)
            try:
                from spawn_gates import check_l34 as _sg_l34, check_l35 as _sg_l35  # type: ignore
                _l34_result = _l34_content_gate(_sg_l34, _engine_id, ctx.tenant_id,
                                                _cls, prompt)
                if _l34_result is not None:
                    ctx.gate_refusals.append("worker_l34_blocked")
                    _write_audit(ctx.tenant_id, "acs.worker_l34_blocked", {
                        "run_id": ctx.run_id, "worker_id": wid, "engine": _engine_id,
                    })
                    return WorkerResult(
                        worker_id=wid, status="failed", result={},
                        error="L34 data classification gate blocked this engine",
                    )
                _l35_result = _sg_l35(_engine_id, ctx.tenant_id)
                if _l35_result is not None:
                    ctx.gate_refusals.append("worker_l35_blocked")
                    _write_audit(ctx.tenant_id, "acs.worker_l35_blocked", {
                        "worker_id": wid, "engine": _engine_id,
                    })
                    return WorkerResult(
                        worker_id=wid, status="failed", result={},
                        error="L35 egress gate blocked this engine",
                    )
            except Exception as _gate_exc:  # noqa: BLE001
                # H1: L34/L35 import failure → fail-closed (CLAUDE.md load-bearing invariant).
                # Spawning without gates would bypass GDPR Art. 32 data-flow controls.
                ctx.gate_refusals.append("worker_gates_unavailable")
                _write_audit(ctx.tenant_id, "acs.worker_gates_unavailable", {
                    "run_id": ctx.run_id, "worker_id": wid, "engine": _engine_id,
                    "reason": type(_gate_exc).__name__,
                })
                return WorkerResult(
                    worker_id=wid, status="failed", result={},
                    error=f"L34/L35 spawn_gates unavailable ({type(_gate_exc).__name__}); "
                          "refusing to spawn without security gates",
                )

            # AUDIT: acs.l34_gate_passed (Layer 25, Phase 1)
            # Emit when L34 gate is passed (no blockers detected)
            try:
                _write_audit(ctx.tenant_id, "acs.l34_gate_passed", {
                    "run_id": ctx.run_id,
                    "acs_id": ctx.run_id,  # ACS ID matches run_id
                    "input_classification": _cls,
                    "output_classification": _cls,  # Same classification for input/output in this context
                    "gate_enforcement": "passed",
                    "bypassed": False,
                })
            except Exception:
                pass  # Best-effort: audit failure should not block execution

            # M4: workers with can_delegate at max_depth get it stripped
            can_delegate = bool(st.get("can_delegate")) and depth < ctx.budget.max_depth

            _skills_block, _skill_names = _worker_skills_block(st, ctx)
            system = _build_worker_system(st, ctx, depth, can_delegate,
                                          skills_block=_skills_block)

            # ADR-0109 M1+M3: pre-spawn event with instruction hash — bookend before engine call
            _instruction_hash = _sha256(prompt)
            if _skill_names:
                # Metadata only (names + count, never a body). Best-effort like every
                # worker-lifecycle audit here: a failed write must not block the spawn.
                try:
                    _write_audit(ctx.tenant_id, "acs.worker_skills_injected", {
                        "run_id": ctx.run_id, "worker_id": wid,
                        "iteration": ctx.iteration, "depth": depth,
                        "skill_count": len(_skill_names),
                        "skills": ",".join(_skill_names)[:200],
                        "instruction_hash": _instruction_hash,
                    })
                except Exception:  # noqa: BLE001
                    pass
            _write_audit(ctx.tenant_id, "acs.worker_spawned", {
                "run_id": ctx.run_id,
                "worker_id": wid,
                "iteration": ctx.iteration,
                "depth": depth,
                "engine_id": _engine_id,
                "model_id": worker_model,        # configured model; traced event gets API-confirmed
                "instruction_hash": _instruction_hash,
                "spawn_nonce": spawn_nonce,
                "parent_worker_id": parent_worker_id,
                "can_delegate": can_delegate,
            })
            _spawn_start = time.monotonic()

            # Engine-level audit event — emitted immediately before the WorkerEngine
            # subprocess is launched so the audit chain records the exact start time.
            # Fields: run_id, worker_id, engine_id, model_id, locality — metadata only.
            _write_audit(ctx.tenant_id, "acs.engine_started", {
                "run_id":    ctx.run_id,
                "worker_id": wid,
                "engine_id": _engine_id,
                "model_id":  worker_model,
                "locality":  _locality,
            })
            # ADR-0171 — universal engine-span (role=worker), dual-emitted on the
            # same chain so the console can build the Worker graph engine-agnostically
            # (any engine_id), not only from acs.* events.
            _worker_span_id = f"spn-{ctx.run_id}-{wid}"
            if _espan is not None:
                _write_audit(ctx.tenant_id, _espan.ENGINE_SPAN_START,
                             _espan.start_details(
                                 span_id=_worker_span_id, role="worker",
                                 engine_id=_engine_id, model_id="",  # ADR-0759: no model before the engine reports one
                                 parent_span_id=f"spn-{ctx.run_id}-mgr",
                                 run_id=ctx.run_id))

            try:
                # ADR-0109 M6: worker context for path_gate WDAT events.
                # ADR-0127: datasource connection env so a ClaudeCode worker
                # (which has Bash) can run live queries.
                _worker_env = {
                    "CORVIN_ACS_WORKER_ID": wid,
                    "CORVIN_ACS_RUN_ID": ctx.run_id,
                    "CORVIN_ACS_TENANT_ID": ctx.tenant_id,
                }
                if _engine_id == "claude_code" and ctx.datasource_env:
                    _worker_env.update(ctx.datasource_env)
                _proc_holder = _WorkerProcessHolder()
                try:
                    text, tok, attestation = await asyncio.to_thread(
                        _call_worker_sync, prompt, system, worker_model, worker_budget,
                        _worker_env, ctx.tenant_id, _proc_holder,
                    )
                except asyncio.CancelledError:
                    # asyncio.to_thread() does NOT interrupt a blocking call
                    # already running in the executor thread — cancelling this
                    # await only stops WAITING for it; the claude -p subprocess
                    # spawned inside _call_worker_sync kept running to
                    # completion regardless (adversarial review finding: a
                    # cancelled ACS run could leave a live worker consuming
                    # CPU/tokens/API cost for up to the full worker timeout
                    # more seconds). Kill the actual process before re-raising.
                    _proc_holder.kill()
                    raise
            except asyncio.CancelledError:
                # ADR-0171 — cancellation (budget abort, run timeout, parent
                # cancel, client disconnect) does NOT reach `except Exception`
                # (CancelledError is BaseException since Py3.8). Without this the
                # worker engine.span.start above would be orphaned (no paired end).
                # Emit the end (status=error) + a worker_traced bookend, then
                # re-raise so cancellation still propagates.
                if _espan is not None:
                    _write_audit(ctx.tenant_id, _espan.ENGINE_SPAN_END,
                                 _espan.end_details(
                                     span_id=_worker_span_id, role="worker",
                                     engine_id=_engine_id, model_id="",  # ADR-0759: unpriced — nothing reported
                                     parent_span_id=f"spn-{ctx.run_id}-mgr",
                                     run_id=ctx.run_id, status="error",
                                     duration_ms=int((time.monotonic() - _spawn_start) * 1000)))
                _write_audit(ctx.tenant_id, "acs.worker_traced", {
                    "run_id": ctx.run_id,
                    "worker_id": wid, "status": "failed", "confidence": 0.0,
                    "output_hash": _sha256("cancelled"),
                    "duration_ms": int((time.monotonic() - _spawn_start) * 1000),
                    "tokens_used": 0,
                    "spawn_nonce": spawn_nonce,
                    "engine_attestation": {
                        "engine_id": _engine_id, "model_id": worker_model,
                        "locality": _locality,
                    },
                })
                raise
            except Exception as exc:  # noqa: BLE001 — catch OSError + other failures
                _write_audit(ctx.tenant_id, "acs.engine_error", {
                    "run_id": ctx.run_id, "worker_id": wid,
                    "engine_id": _engine_id, "model_id": worker_model,
                    "duration_ms": int((time.monotonic() - _spawn_start) * 1000),
                })
                # ADR-0171 — engine-span end (error) so a failed engine is STILL
                # a complete, paired span in the audit (no silent un-audited run).
                # R2-A2A-11: a run killed at its deadline was billed for what it
                # consumed. When the engine reported a model / usage before the
                # kill (carried on the exception by _call_worker_sync), the
                # error span closes on THAT - through the shared usage_split.
                # Nothing reported: model "" and no tokens, unpriced as before.
                _partial = getattr(exc, "acs_attestation", None)
                _partial = _partial if isinstance(_partial, dict) else {}
                if _espan is not None:
                    _write_audit(ctx.tenant_id, _espan.ENGINE_SPAN_END,
                                 _espan.end_details(
                                     span_id=_worker_span_id, role="worker",
                                     engine_id=_engine_id,
                                     model_id=str(_partial.get("reported_model") or ""),
                                     parent_span_id=f"spn-{ctx.run_id}-mgr",
                                     run_id=ctx.run_id, status="error",
                                     duration_ms=int((time.monotonic() - _spawn_start) * 1000),
                                     **_espan.usage_split(_partial)))
                _write_audit(ctx.tenant_id, "acs.worker_error", {
                    "run_id": ctx.run_id, "worker_id": wid, "reason": str(exc)[:200],
                })
                # ADR-0109 M1+M3: error-path bookend — every worker_spawned gets a worker_traced
                _write_audit(ctx.tenant_id, "acs.worker_traced", {
                    "run_id": ctx.run_id,
                    "worker_id": wid, "status": "failed", "confidence": 0.0,
                    "output_hash": _sha256(str(exc)),
                    "duration_ms": int((time.monotonic() - _spawn_start) * 1000),
                    "tokens_used": 0,
                    "spawn_nonce": spawn_nonce,
                    "engine_attestation": {
                        "engine_id": _engine_id,
                        "model_id": worker_model,
                        "locality": _locality,
                    },
                })
                return WorkerResult(
                    worker_id=wid, status="failed", result={}, error=str(exc)
                )

            ctx.budget.tokens_used += tok
            if ctx.root_budget is not None and ctx.root_budget is not ctx.budget:
                ctx.root_budget.tokens_used += tok

            # Engine-level completion — pairs with acs.engine_started above.
            # Records actual model/locality from API attestation + measured timing.
            _write_audit(ctx.tenant_id, "acs.engine_completed", {
                "run_id":      ctx.run_id,
                "worker_id":   wid,
                "engine_id":   attestation.get("engine_id", "claude_code"),
                "model_id":    attestation.get("model_id", worker_model),
                "locality":    attestation.get(
                    "locality",
                    _engine_locality(attestation.get("engine_id", "claude_code")),
                ),  # M9: default matches engine_id (claude_code → us_cloud)
                "duration_ms": int((time.monotonic() - _spawn_start) * 1000),
                # Display total only — the console's run graph shows it
                # (routes/chat.py engine timing). It cannot be priced and no
                # cost reader uses it.
                "tokens_used": tok,
                # NO priceable token split here (review 2026-11-19, A2A-8). The
                # four-way split is carried by ONE record per worker run, the
                # engine.span.end written right below (ADR-0759). Both records
                # used to carry it and model_selection_learner reads both
                # (_read_acs_completions + _read_worker_spans), so every ACS
                # worker run was priced twice. ``span_id`` names the span that
                # holds the tokens, so a reader can join the two.
                "span_id":     _worker_span_id,
                "exit_code":   0,
            })
            # ADR-0172 M1 — post-run trace extraction (zero hot-path overhead:
            # runs AFTER the worker subprocess has already returned).
            _trace_count = 0
            if _wtrace is not None:
                try:
                    _trace_count = _wtrace.extract_claudecode_trace(
                        _audit_path(ctx.tenant_id),
                        ctx.run_id, wid, _worker_span_id, ctx.run_dir)
                except Exception:  # noqa: BLE001 — trace is additive, never block
                    pass
            # `max_tool_calls` was permanently dead configuration: nothing
            # ever incremented tool_calls_used, so any operator-configured
            # cap could never fire (adversarial review finding). The post-run
            # trace extraction above is the one place a per-worker tool-call
            # count already exists — use it.
            ctx.budget.tool_calls_used += _trace_count
            if ctx.root_budget is not None and ctx.root_budget is not ctx.budget:
                ctx.root_budget.tool_calls_used += _trace_count
            # ADR-0171 — engine-span end (ok), API-attested engine/model.
            if _espan is not None:
                _worker_end = _espan.end_details(
                    span_id=_worker_span_id, role="worker",
                    engine_id=attestation.get("engine_id", _engine_id),
                    model_id=attestation.get("reported_model", ""),
                    parent_span_id=f"spn-{ctx.run_id}-mgr",
                    run_id=ctx.run_id, status="ok",
                    duration_ms=int((time.monotonic() - _spawn_start) * 1000),
                    tokens_used=tok,
                    tool_call_count=_trace_count,
                    trace_available=_trace_count > 0,
                    # ADR-0759 — the four billed counts, normalised by
                    # the one shared helper (CLI key spellings accepted).
                    **_espan.usage_split(attestation))
                _write_audit(ctx.tenant_id, _espan.ENGINE_SPAN_END, _worker_end)
                # ADR-2286 — live model-usage signal, engine-REPORTED model only.
                # The error/cancel spans above carry no reported model and the
                # manager span carries the CONFIGURED one, so neither is sent.
                _espan.send_live_model_usage(_worker_end)

            wr = _parse_worker_output(text, wid)

            # M4: if worker returned a DELEGATE decision (sub-manager), recurse
            if can_delegate and wr.result.get("decision") == "DELEGATE":
                sub_subtasks = wr.result.get("subtasks") or []
                if sub_subtasks and depth + 1 <= ctx.budget.max_depth:
                    _write_audit(ctx.tenant_id, "acs.delegation", {
                        "run_id": ctx.run_id, "depth": depth + 1,
                        "parent_worker_id": wid, "subtask_count": len(sub_subtasks),
                    })
                    # ADR-0108 M2: sub-manager gets a directory on disk, not a flat file.
                    # Presence of the directory signals "sub_manager" to the graph reader.
                    sm_dir = ctx.run_dir / "workers" / f"{wid}_iter{ctx.iteration}"
                    sm_dir.mkdir(parents=True, exist_ok=True)
                    # Note: manifest.json is written ONLY after sub-results are aggregated.
                    # Writing a "running" status first would leave orphaned manifests on crash.
                    sub_spawn_nonce = str(uuid.uuid4())  # fresh nonce per sub-manager batch
                    # Budget isolation: each delegated sub-tree gets a fraction of the
                    # parent budget (A4 recursive delegation). Without this, runaway
                    # sub-trees consume the full top-level token/worker budget.
                    import dataclasses as _dc  # noqa: PLC0415
                    _sub_fraction = 1.0 / max(1, len(sub_subtasks))
                    _sub_ctx = _dc.replace(ctx, budget=ctx.budget.fraction(_sub_fraction))
                    sub_results = await _dispatch_workers(
                        sub_subtasks, _sub_ctx, depth + 1, manager_model, worker_model,
                        parent_worker_id=wid,          # ADR-0108: link sub-workers to this node
                        spawn_nonce=sub_spawn_nonce,   # ADR-0109: distinct nonce per delegation depth
                    )
                    # Aggregate sub-results into this worker's result
                    sub_confidence = (
                        sum(r.confidence for r in sub_results) / len(sub_results)
                        if sub_results else 0.0
                    )
                    wr = WorkerResult(
                        worker_id=wid,
                        status="success" if sub_confidence > 0.5 else "partial",
                        result={"sub_results": [r.__dict__ for r in sub_results]},
                        confidence=sub_confidence,
                    )
                    # Update sub-manager manifest with final aggregated status.
                    _write_json_safe(sm_dir / "manifest.json", {
                        "worker_id": wid, "type": "sub_manager",
                        "iteration": ctx.iteration, "depth": depth,
                        "status": wr.status, "confidence": wr.confidence,
                        "sub_workers_spawned": len(sub_results),
                        **({"parent_worker_id": parent_worker_id} if parent_worker_id else {}),
                    })
                    # ADR-0109 M1+M3+M4: sub-manager completion — hash the aggregated
                    # result, not the raw delegation decision, so output_hash matches
                    # the status/confidence which describe the aggregated outcome.
                    _wdat_record_completion(
                        ctx, wid, wr, prompt,
                        json.dumps(wr.result, default=str),  # aggregated, not DELEGATE text
                        tok,
                        int((time.monotonic() - _spawn_start) * 1000),
                        spawn_nonce, attestation,
                    )
                    ctx.budget.workers_used += 1
                    if ctx.root_budget is not None and ctx.root_budget is not ctx.budget:
                        ctx.root_budget.workers_used += 1
                    return wr  # sub-manager's directory IS its disk record — no flat file

            # ADR-0108 M2: regular sub-workers go into their parent sub-manager's directory.
            if parent_worker_id:
                sm_dir = ctx.run_dir / "workers" / f"{parent_worker_id}_iter{ctx.iteration}"
                sm_dir.mkdir(parents=True, exist_ok=True)
                worker_file = sm_dir / f"{wid}.json"
            else:
                worker_file = ctx.run_dir / "workers" / f"{wid}_iter{ctx.iteration}.json"

            _write_json_safe(
                worker_file,
                {
                    "worker_id": wid, "status": wr.status,
                    "confidence": wr.confidence, "iteration": ctx.iteration,
                    "depth": depth,
                    **({"parent_worker_id": parent_worker_id} if parent_worker_id else {}),
                },
            )

            # ADR-0109 M1+M3+M4: regular worker completion
            _wdat_record_completion(
                ctx, wid, wr, prompt, text, tok,
                int((time.monotonic() - _spawn_start) * 1000),
                spawn_nonce, attestation,
            )
            ctx.budget.workers_used += 1
            if ctx.root_budget is not None and ctx.root_budget is not ctx.budget:
                ctx.root_budget.workers_used += 1
            return wr

    tasks = [asyncio.create_task(_run_one(st)) for st in capped]
    done = await asyncio.gather(*tasks, return_exceptions=True)

    for item in done:
        if isinstance(item, WorkerResult):
            results.append(item)
        elif isinstance(item, BaseException):
            results.append(WorkerResult(
                worker_id="unknown", status="failed", result={}, error=str(item)
            ))
    return results


async def _manager_loop(
    ctx: RunContext,
    manager_model: str,
    worker_model: str,
    gate_chain: Any | None,
) -> ACSResult:
    """Core manager decision loop (M2)."""
    start = time.monotonic()
    _prev_rejected_gates: list[str] = []
    _last_iter_workers: list[WorkerResult] = []  # ADR-0105 M4: workers from most recent DELEGATE

    # SECURITY (FND-02): the manager turn round-trips the full run state AND the
    # live DSI datasource snapshot to its engine on EVERY iteration. The worker
    # path is gated (_run_one) but the manager was NOT — a CONFIDENTIAL→local
    # tenant could leak that data via the manager (e.g. claude_code/us_cloud).
    # Gate the manager engine ONCE here (its model is fixed for the run) with
    # the SAME L34/L35 gates; if blocked, the manager never spawns, so the
    # snapshot never egresses. (CLAUDE.md L38/ADR-0042: data_flow.blocked is
    # not advisory.)
    _mgr_engine, _ = _resolve_worker_engine(manager_model, ctx.tenant_id)
    # L34/L35 gates for manager engine (ADR-0158 M2: spawn_gates SSOT).
    # Manager sees full DSI snapshot; gate before any iteration to avoid leakage.
    # Define fallback gate functions to prevent NameError if import fails.
    def _fallback_gate(*args, **kwargs):
        return None  # Fail-open: pass through if gate unavailable

    _sg_l34 = _fallback_gate
    _sg_l35 = _fallback_gate

    _mgr_cls = _workflow_classification(ctx.workflow_spec)
    try:
        from spawn_gates import check_l34 as _sg_l34, check_l35 as _sg_l35  # type: ignore
        _mgr_l34 = _sg_l34(_mgr_engine, ctx.tenant_id, classification=_mgr_cls)
        if _mgr_l34 is not None:
            ctx.gate_refusals.append("manager_l34_blocked")
            _write_audit(ctx.tenant_id, "acs.manager_l34_blocked", {
                "run_id": ctx.run_id, "engine": _mgr_engine,
            })
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                error="L34 data classification gate blocked the manager engine",
                iterations=ctx.iteration, workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir, elapsed_s=time.monotonic() - start,
            )
        _mgr_l35 = _sg_l35(_mgr_engine, ctx.tenant_id)
        if _mgr_l35 is not None:
            ctx.gate_refusals.append("manager_l35_blocked")
            _write_audit(ctx.tenant_id, "acs.manager_l35_blocked", {
                "run_id": ctx.run_id, "engine": _mgr_engine,
            })
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                error="L35 egress gate blocked the manager engine",
                iterations=ctx.iteration, workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir, elapsed_s=time.monotonic() - start,
            )
    except Exception as _mgr_gate_exc:  # noqa: BLE001
        # H1+H2: fail-closed (not fail-open); use `log` (module-level logger).
        log.debug("[acs] Manager gates import failed (fail-closed): %s", type(_mgr_gate_exc).__name__)
        ctx.gate_refusals.append("manager_gates_unavailable")
        _write_audit(ctx.tenant_id, "acs.manager_gates_unavailable", {
            "run_id": ctx.run_id, "engine": _mgr_engine,
            "reason": type(_mgr_gate_exc).__name__,
        })
        return ACSResult(
            run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
            error=f"L34/L35 spawn_gates unavailable ({type(_mgr_gate_exc).__name__}); "
                  "refusing to run without security gates",
            iterations=ctx.iteration, workers_spawned=ctx.budget.workers_used,
            run_dir=ctx.run_dir, elapsed_s=time.monotonic() - start,
        )

    while True:
        # Budget check
        breach = ctx.budget.check()
        if breach:
            _write_audit(ctx.tenant_id, "acs.budget_exhausted", {
                "run_id": ctx.run_id, "reason": breach, "iteration": ctx.iteration,
            })
            return ACSResult(
                run_id=ctx.run_id,
                workflow_id=ctx.workflow_id,
                status="budget_exhausted",
                budget_breach=breach,
                iterations=ctx.iteration,
                workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir,
                elapsed_s=time.monotonic() - start,
            )

        ctx.budget.loops_used += 1

        # Build manager prompt and call
        prompt = _build_manager_prompt(ctx)
        # L34 on the CONTENT of this iteration's prompt (the gate above judged the
        # engine against the declared class only). The prompt carries the task, the
        # run state, the datasource snapshot and the previous workers' results, so it
        # is re-judged every iteration: a credential a worker returned must not ride
        # into the next manager turn. Fail-closed on a gate error, like the gate above.
        try:
            _mgr_content_l34 = _l34_content_gate(_sg_l34, _mgr_engine, ctx.tenant_id,
                                                 _mgr_cls, prompt)
        except Exception as _mgr_content_exc:  # noqa: BLE001 — gate error → refuse
            _mgr_content_l34 = (f"L34 gate error ({type(_mgr_content_exc).__name__}); "
                                "refusing to spawn the manager")
        if _mgr_content_l34 is not None:
            ctx.gate_refusals.append("manager_l34_blocked")
            _write_audit(ctx.tenant_id, "acs.manager_l34_blocked", {
                "run_id": ctx.run_id, "engine": _mgr_engine,
            })
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                error="L34 data classification gate blocked the manager prompt",
                iterations=ctx.iteration, workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir, elapsed_s=time.monotonic() - start,
            )
        _write_audit(ctx.tenant_id, "acs.manager_call", {
            "run_id": ctx.run_id, "iteration": ctx.iteration,
        })

        _mgr_proc_holder = _WorkerProcessHolder()
        try:
            try:
                mgr_text, tok = await asyncio.to_thread(
                    _call_manager_sync, prompt, manager_model, ctx.tenant_id,
                    _mgr_proc_holder,
                )
            except asyncio.CancelledError:
                # Same bug class already fixed for _call_worker_sync: cancelling
                # this await only stops WAITING for the executor thread — the
                # manager's claude -p subprocess kept running to completion
                # regardless. Kill it before re-raising (adversarial review
                # finding).
                _mgr_proc_holder.kill()
                raise
        except (subprocess.TimeoutExpired, RuntimeError) as exc:
            # DLG-22: whatever the engine reported before the raise is still billed — sum
            # it into the manager span before this return (a killed CLI usually reported
            # nothing; then the span stays honest at zero, never a guess).
            _absorb_manager_envelope(ctx, _mgr_proc_holder)
            _write_audit(ctx.tenant_id, "acs.manager_error", {
                "run_id": ctx.run_id, "reason": str(exc)[:300],
            })
            # A manager call that raised is still a manager call: without a step the summary
            # counted 2 calls as 1 iteration.
            ctx.trace.emit("decision", iteration=ctx.iteration + 1, decision="INVALID", n_subtasks=0)
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                error=f"manager call failed: {exc}", iterations=ctx.iteration,
                run_dir=ctx.run_dir,
                elapsed_s=time.monotonic() - start,
            )

        # `tok` is the engine-REPORTED input+output when the envelope carried usage
        # (`_manager_tokens`, DLG-22), the word estimate only when it did not.
        ctx.budget.tokens_used += tok
        _absorb_manager_envelope(ctx, _mgr_proc_holder)

        # Parse decision
        decision = _parse_manager_decision(mgr_text)
        if not decision:
            _write_audit(ctx.tenant_id, "acs.manager_parse_error", {
                "run_id": ctx.run_id, "iteration": ctx.iteration,
            })
            log.warning("acs: manager returned non-JSON at iteration %d", ctx.iteration)
            # A round the manager wasted is still a round: without a step the summary counted
            # 4 manager calls as 2 iterations and numbered the first visible one "3".
            ctx.trace.emit("decision", iteration=ctx.iteration + 1, decision="INVALID", n_subtasks=0)
            ctx.iteration += 1
            continue

        # Persist iteration decision
        _write_json_safe(
            ctx.run_dir / "iterations" / f"iter_{ctx.iteration:04d}.json",
            {
                "iteration": ctx.iteration, "decision": decision.get("decision"),
                "reasoning_len": len(decision.get("reasoning") or ""),
            },
        )

        decision_type = str(decision.get("decision", "")).upper()
        _subs = decision.get("subtasks")
        ctx.trace.emit(
            "decision", iteration=ctx.iteration + 1, decision=decision_type,
            n_subtasks=len(_subs) if decision_type == "DELEGATE" and _is_valid_subtask_list(_subs) else 0,
        )

        # ADR-0109 M2: manager decision trace — hash only, never content in chain
        _iter_spawn_nonce = str(uuid.uuid4())
        _decision_hash = _sha256(json.dumps(decision, default=str, sort_keys=True))
        _write_audit(ctx.tenant_id, "acs.manager_decided", {
            "run_id": ctx.run_id, "iteration": ctx.iteration,
            "decision_type": decision_type,
            "decision_hash": _decision_hash,
            "n_subtasks": len(decision.get("subtasks") or []) if decision_type == "DELEGATE" else 0,
            "model_id": manager_model,
            "spawn_nonce": _iter_spawn_nonce,
        })

        # --- DELEGATE ---
        if decision_type == "DELEGATE":
            subtasks = decision.get("subtasks") or []
            # A hallucinated/malformed manager decision could return
            # "subtasks" as a non-list (e.g. a JSON object) — a plausible
            # LLM output shape since the schema is only prose-documented.
            # `not subtasks` alone doesn't catch this (a non-empty dict is
            # truthy), so `enumerate(subtasks)` a few lines below would
            # iterate DICT KEYS (plain strings) instead of subtask dicts,
            # crashing with AttributeError on the first `st.get(...)` call —
            # and _dispatch_workers's own `subtasks[:N]` slice raises
            # TypeError on a dict too. Both aborted the ENTIRE run via the
            # broad top-level except in ACSRuntime.run(), instead of just
            # retrying the iteration the way empty-subtasks/parse-error
            # cases already do (adversarial review finding).
            if not _is_valid_subtask_list(subtasks):
                log.warning(
                    "acs: DELEGATE with malformed subtasks (expected list[dict], got %s) "
                    "at iteration %d", type(subtasks).__name__, ctx.iteration,
                )
                _write_audit(ctx.tenant_id, "acs.manager_error", {
                    "run_id": ctx.run_id, "iteration": ctx.iteration,
                    "reason": f"malformed_subtasks_shape: {type(subtasks).__name__}",
                })
                ctx.iteration += 1
                continue
            if not subtasks:
                log.warning("acs: DELEGATE with no subtasks at iteration %d", ctx.iteration)
                ctx.iteration += 1
                continue

            # M9: persist subtask definitions for post-run graph reconstruction.
            # Writes only structural metadata (id, task text, depends_on) —
            # never prompt text or reasoning content (L16 audit-first invariant).
            _write_json_safe(
                ctx.run_dir / "subtasks" / f"subtasks_iter_{ctx.iteration:04d}.json",
                {
                    "iteration": ctx.iteration,
                    "subtasks": [
                        {
                            "id": st.get("id") or f"st_{ctx.iteration}_{i}",
                            "task": (st.get("instructions") or st.get("task") or st.get("description") or "")[:500],
                            "depends_on": st.get("depends_on") or [],
                            "can_delegate": bool(st.get("can_delegate")),
                        }
                        for i, st in enumerate(subtasks)
                    ],
                },
            )

            # ADR-0105 M4: adaptive worker count based on current loss gap
            if ctx.loss_history and ctx.loss_profile and ctx.m4_base_workers > 0:
                gap = max(0.0, ctx.loss_profile.target - ctx.loss_history[-1].total)
                scale = max(0.5, min(1.0, 0.5 + gap))
                adaptive_n = max(1, round(ctx.m4_base_workers * scale))
                if adaptive_n != ctx.budget.max_workers_per_iteration:
                    ctx.budget.max_workers_per_iteration = adaptive_n
                    _write_audit(ctx.tenant_id, "acs.m4_adaptive_workers", {
                        "run_id": ctx.run_id, "iteration": ctx.iteration,
                        "adaptive_n": adaptive_n, "base_n": ctx.m4_base_workers,
                        "loss_gap": round(gap, 4),
                    })

            # Runtime forging: the manager's `forge` request is processed BEFORE the fan-out, so the workers of
            # this very iteration already see a freshly forged (and sandbox-tested) tool or skill. The tool
            # self-test runs a sandboxed subprocess, hence a worker thread - never the event loop.
            if ctx.run_forge is not None and decision.get("forge"):
                try:
                    ctx.forge_feedback = await asyncio.to_thread(
                        ctx.run_forge.apply, decision.get("forge"), ctx.iteration)
                except Exception as _fexc:  # noqa: BLE001 - forging must never abort the run
                    log.warning("acs: runtime forge failed: %s", type(_fexc).__name__)
                    ctx.forge_feedback = [{"kind": "request", "name": "", "ok": False, "reason": "forge_error"}]
            worker_results = await _dispatch_workers(
                subtasks, ctx, depth=0, manager_model=manager_model, worker_model=worker_model,
                spawn_nonce=_iter_spawn_nonce,  # ADR-0109 M2: causality link
            )

            # Merge results into state
            for wr in worker_results:
                ctx.state[wr.worker_id] = wr.result
                ctx.worker_results.append(wr)
            for _idx, wr in enumerate(worker_results, 1):
                ctx.trace.emit(
                    "worker", iteration=ctx.iteration + 1, index=_idx,
                    of=len(worker_results), status=wr.status,
                    confidence=round(float(wr.confidence or 0.0), 2),
                )

            _last_iter_workers = list(worker_results)  # ADR-0105 M4: track for attribution
            ctx.iteration += 1

        # --- COMPLETE ---
        elif decision_type == "COMPLETE":
            artifacts = decision.get("complete_artifacts") or {}
            # Guard against a malformed manager COMPLETE (2026-07-24 review):
            # the LM routinely emits a string / list / null for
            # `complete_artifacts` or a non-numeric `quality_score`. Without
            # this, `artifacts.get(...)` / `float(...)` raised and the WHOLE
            # run died in run()'s top-level except — AFTER paying for every
            # worker call this iteration. Symmetric to the _is_valid_subtask_list
            # guard on the DELEGATE branch: coerce to a safe shape and continue.
            if not isinstance(artifacts, dict):
                artifacts = {"summary": str(artifacts)}
            # `output_paths` is read with len() below (artifact_count) and in
            # ACSResult — an LM emitting a bare count (int) or a string instead
            # of a list would crash `len()` (2026-07-24 round-3 refutation,
            # same crash-after-payment class as the summary/quality_score
            # coercion). Normalise to a list.
            _op = artifacts.get("output_paths")
            if not isinstance(_op, list):
                artifacts = {**artifacts, "output_paths": [] if _op is None else [_op]}
            _qs = artifacts.get("quality_score", 0.8)
            try:
                _confidence = float(_qs)
            except (TypeError, ValueError):
                _confidence = 0.8
            # `summary` may be present-but-null (→ .get returns None, NOT the
            # default) or a non-string (list/number). final_text feeds
            # gate-chain simhash / prev-hash (str.split) and ACSResult.summary,
            # which require a str — coerce (2026-07-24 refutation: the earlier
            # guard only handled a non-dict `artifacts`, so a dict with a
            # non-str summary still crashed the run one layer down).
            _summary = artifacts.get("summary")
            if isinstance(_summary, str):
                final_text = _summary
            elif _summary is None:
                final_text = json.dumps(artifacts, default=str)
            else:
                final_text = json.dumps(_summary, default=str)
            final_result = {
                "status": "success",
                "result": artifacts,
                "confidence": _confidence,
            }

            # M5: run gate chain
            gate_result = None
            if gate_chain is not None:
                from acs_gate_chain import ACSGateChain  # type: ignore[import-untyped]
                chain = gate_chain if isinstance(gate_chain, ACSGateChain) else ACSGateChain(
                    workflow_spec=ctx.workflow_spec
                )
                prev_loss = ctx.loss_history[-1] if ctx.loss_history else None
                gate_result = await chain.evaluate(
                    result_text=final_text,
                    result=final_result,
                    iteration=ctx.iteration,
                    prev_hash=ctx.prev_output_hash,
                    rejected_gates=_prev_rejected_gates,
                    goal=ctx.workflow_spec.get("workflow", {}).get("description", ""),
                    profile=ctx.loss_profile,
                    prev_loss=prev_loss,
                )
                ctx.prev_output_hash = chain.compute_prev_hash(final_text)

                # ADR-0105 M1: accumulate loss history
                if gate_result.loss is not None:
                    ctx.loss_history.append(gate_result.loss)
                    loss_total = round(gate_result.loss.total, 4)
                    loss_delta = (
                        round(gate_result.loss.delta, 4)
                        if gate_result.loss.delta is not None else None
                    )
                else:
                    loss_total = None
                    loss_delta = None
                ctx.trace.emit(
                    "gate", iteration=ctx.iteration + 1,
                    passed=bool(gate_result.passed), loss=loss_total, delta=loss_delta,
                )
                if loss_total is not None:
                    ctx.trace.losses.append(loss_total)

                # ADR-0105 M4: per-worker attribution proxy
                if _last_iter_workers:
                    attr = _compute_worker_attributions(
                        _last_iter_workers, loss_delta, ctx.iteration
                    )
                    if attr:
                        ctx.worker_attributions.append(attr)

                gate_json: dict = {
                    "iteration": ctx.iteration, "passed": gate_result.passed,
                    "aggregate_score": gate_result.aggregate_score,
                    "gates": [g.__dict__ for g in gate_result.gates],
                }
                if loss_total is not None:
                    gate_json["loss_total"] = loss_total
                    gate_json["loss_delta"] = loss_delta
                    if gate_result.loss is not None:
                        lo = gate_result.loss
                        gate_json["loss_dimensions"] = {
                            "completeness": round(lo.L_completeness, 3),
                            "novelty":      round(lo.L_novelty, 3),
                            "quality":      round(lo.L_quality, 3),
                            "metrics":      round(lo.L_metrics, 3),
                            "confidence":   round(lo.L_confidence, 3),
                        }
                    if ctx.worker_attributions:
                        gate_json["worker_attributions"] = (
                            ctx.worker_attributions[-1].get("workers", [])[:5]
                        )
                _write_json_safe(
                    ctx.run_dir / "gate_results" / f"gate_iter_{ctx.iteration:04d}.json",
                    gate_json,
                )

                audit_details: dict = {
                    "run_id": ctx.run_id, "iteration": ctx.iteration,
                    "passed": gate_result.passed,
                    "aggregate_score": round(gate_result.aggregate_score, 3),
                    "gate_count": len(gate_result.gates),
                }
                if loss_total is not None:
                    audit_details["loss_total"] = loss_total
                    if loss_delta is not None:
                        audit_details["loss_delta"] = loss_delta
                _write_audit(ctx.tenant_id, "acs.gate_chain_evaluated", audit_details)

                if not gate_result.passed:
                    if gate_result.abort_reason:
                        # Hard abort (repair fixpoint or R36)
                        _write_audit(ctx.tenant_id, "acs.gate_abort", {
                            "run_id": ctx.run_id, "reason": gate_result.abort_reason,
                        })
                        return ACSResult(
                            run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                            error=gate_result.abort_reason,
                            iterations=ctx.iteration,
                            workers_spawned=ctx.budget.workers_used,
                            run_dir=ctx.run_dir,
                            elapsed_s=time.monotonic() - start,
                        )

                    # Gate rejected — increment and loop for repair.
                    # Record which gate failed so G5 R36 has a signal next round.
                    if gate_result.rejected_gate:
                        _prev_rejected_gates = [gate_result.rejected_gate]
                    ctx.budget.rejected_completions += 1
                    if ctx.budget.rejected_completions >= ctx.budget.max_rejected_completions:
                        _write_audit(ctx.tenant_id, "acs.max_rejections_reached", {
                            "run_id": ctx.run_id, "count": ctx.budget.rejected_completions,
                        })
                        return ACSResult(
                            run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                            error=f"gate chain rejected {ctx.budget.rejected_completions} times",
                            iterations=ctx.iteration,
                            workers_spawned=ctx.budget.workers_used,
                            run_dir=ctx.run_dir,
                            elapsed_s=time.monotonic() - start,
                        )
                    ctx.iteration += 1
                    continue

            # ADR-0105 M3: ε-convergence check (only when LossProfile active)
            if (
                gate_chain is not None
                and gate_result is not None
                and gate_result.passed
                and ctx.loss_profile is not None
                and ctx.loss_history
            ):
                from acs_gate_chain import _evaluate_convergence  # type: ignore[import-untyped]
                conv = _evaluate_convergence(ctx.loss_history, ctx.loss_profile)
                if conv == "plateau":
                    _write_audit(ctx.tenant_id, "acs.loss_plateau", {
                        "run_id": ctx.run_id, "iteration": ctx.iteration,
                        "loss_total": round(ctx.loss_history[-1].total, 4),
                    })
                    return ACSResult(
                        run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                        error=f"loss plateau: gradient below epsilon for {ctx.loss_profile.convergence.window} iterations",
                        iterations=ctx.iteration,
                        workers_spawned=ctx.budget.workers_used,
                        run_dir=ctx.run_dir,
                        elapsed_s=time.monotonic() - start,
                    )
                elif conv == "regression":
                    _write_audit(ctx.tenant_id, "acs.loss_regression", {
                        "run_id": ctx.run_id, "iteration": ctx.iteration,
                        "loss_delta": round(ctx.loss_history[-1].delta or 0, 4),
                    })
                    return ACSResult(
                        run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                        error="loss regression: quality decreased by ≥10 percentage points in last iteration",
                        iterations=ctx.iteration,
                        workers_spawned=ctx.budget.workers_used,
                        run_dir=ctx.run_dir,
                        elapsed_s=time.monotonic() - start,
                    )
                elif conv == "continue":
                    # Target declared but not yet reached — loop; max_loops is the hard stop
                    ctx.iteration += 1
                    continue
                # conv == "converged" → fall through to accept

            # Gate passed (or no gate chain) — accept result; clear repair signal.
            _prev_rejected_gates = []
            _write_json_safe(
                ctx.run_dir / "output" / "FINAL" / "manifest.json",
                {
                    "workflow_id": ctx.workflow_id, "run_id": ctx.run_id,
                    "iteration": ctx.iteration, "artifacts": artifacts.get("output_paths", []),
                    "quality_score": artifacts.get("quality_score", 1.0),
                },
            )
            _write_audit(ctx.tenant_id, "acs.workflow_complete", {
                "run_id": ctx.run_id, "iteration": ctx.iteration,
                "workers_spawned": ctx.budget.workers_used,
                "artifact_count": len(artifacts.get("output_paths") or []),
            })
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="success",
                final_output=artifacts, summary=final_text,
                iterations=ctx.iteration, workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir, elapsed_s=time.monotonic() - start,
            )

        # --- FAIL ---
        elif decision_type == "FAIL":
            reason = str(decision.get("fail_reason") or "manager declared task impossible")
            _write_audit(ctx.tenant_id, "acs.workflow_failed", {
                "run_id": ctx.run_id, "iteration": ctx.iteration, "reason": reason[:200],
            })
            return ACSResult(
                run_id=ctx.run_id, workflow_id=ctx.workflow_id, status="failed",
                error=reason, iterations=ctx.iteration,
                workers_spawned=ctx.budget.workers_used,
                run_dir=ctx.run_dir,
                elapsed_s=time.monotonic() - start,
            )

        else:
            log.warning("acs: unknown decision %r at iteration %d", decision_type, ctx.iteration)
            ctx.iteration += 1


# ---------------------------------------------------------------------------
# ACSRuntime public class
# ---------------------------------------------------------------------------

class ACSRuntime:
    """Autonomous Compute Shell runtime.

    Implements ADR-0104 M2 (manager loop), M3 (self-tooling), M4 (recursive
    delegation). Coexists alongside L25 Compute Worker — does not replace it.

    Usage::

        from acs_runtime import ACSRuntime
        result = await ACSRuntime().run(
            workflow="path/to/workflow.awp.yaml",
            inputs={"topic": "climate risk"},
        )
        print(result.summary)
    """

    def __init__(
        self,
        *,
        tenant_id: str = "_default",
        bridge: str = "cli",
        chat: str = "default",
        manager_model: str | None = None,
        worker_model: str | None = None,
        enable_gate_chain: bool = True,
        session_debug_log: "Path | None" = None,
        on_step=None,
    ) -> None:
        self._on_step = on_step
        self._tenant_id = tenant_id
        self._bridge = bridge
        self._chat = chat
        self._manager_model = manager_model or _default_manager_model(tenant_id)
        self._worker_model = _resolve_worker_model(worker_model, tenant_id)
        self._enable_gate_chain = enable_gate_chain
        # ACO Layer 1 extension: if a session workdir is provided, write
        # acs.worker.* debug events to its chat_debug.jsonl so the ACO
        # anomaly detector can correlate worker errors with turn events.
        self._session_debug_log: Path | None = (
            Path(session_debug_log) if session_debug_log is not None else None
        )

    def _dbg(self, event: str, **fields) -> None:
        """Write a debug event to the session's chat_debug.jsonl if configured."""
        if self._session_debug_log is None:
            return
        try:
            from corvin_core.aco.debug_logger import write_event
            write_event(self._session_debug_log, event, **fields)
        except Exception:  # noqa: BLE001 — observability must never break execution
            pass

    async def run(
        self,
        workflow: str | Path | dict,
        inputs: dict | None = None,
        *,
        budget_override: dict | None = None,
        run_id: str | None = None,
        dry_run: bool = False,
    ) -> ACSResult:
        """Execute an AWP workflow.

        Args:
            workflow:        Path to workflow.awp.yaml, or an already-parsed dict.
            inputs:          Initial state values to inject.
            budget_override: Override specific budget fields (e.g. tokens=500000).
            run_id:          Explicit run ID; generated if not provided.
            dry_run:         Validate and build context but do not execute.

        Returns:
            ACSResult — always (never raises into the caller).
        """
        try:
            from .acs_validator import validate_workflow_dict  # type: ignore[import-untyped]
        except ImportError:
            from acs_validator import validate_workflow_dict  # type: ignore[import-untyped]

        # 1. Load spec
        if isinstance(workflow, dict):
            spec = workflow
        else:
            p = Path(workflow)
            if not p.is_file():
                return ACSResult(
                    run_id=run_id or "err", workflow_id="<unknown>", status="failed",
                    error=f"workflow file not found: {workflow}",
                )
            try:
                import yaml  # type: ignore[import-untyped]
                spec = yaml.safe_load(p.read_text("utf-8")) or {}
            except Exception as exc:  # noqa: BLE001
                return ACSResult(
                    run_id=run_id or "err", workflow_id="<unknown>", status="failed",
                    error=f"YAML parse error: {exc}",
                )

        workflow_id = spec.get("workflow", {}).get("name") or "unnamed"

        # Adversarial-review CRITICAL fix: budget_override used to be applied
        # via blind setattr(budget, k, ...) AFTER validation (step 3, below) —
        # so it (a) never passed through validate_workflow_dict's R31/R32
        # max_depth ceiling at all, reintroducing the exact unbounded-recursion
        # bug this codebase already fixed once, and (b) had no field allow-list,
        # so hasattr(budget, k) let a caller overwrite internal accounting state
        # (start_time, loops_used, workers_used, ...) via the same HTTP field —
        # e.g. a future-dated start_time permanently defeats the max_wall_time
        # check. Fix: merge ONLY the legitimate cap fields into the spec's own
        # budget dict BEFORE validation, so the override gets exactly the same
        # ceiling enforcement as a hand-authored workflow YAML would.
        if budget_override:
            _orch = spec.setdefault("orchestration", {})
            _dloop = _orch.setdefault("delegation_loop", {})
            _bdict = _dloop.setdefault("budget", {})
            for _k in _BUDGET_OVERRIDE_ALLOWED_FIELDS:
                if _k in budget_override:
                    try:
                        _bdict[_k] = int(budget_override[_k])
                    except (TypeError, ValueError):
                        pass  # non-numeric override value — ignored, not crashed on

        # 2. Validate
        val_result = validate_workflow_dict(spec)
        if not val_result.ok:
            errors = "; ".join(str(e) for e in val_result.errors)
            return ACSResult(
                run_id=run_id or "err", workflow_id=workflow_id, status="failed",
                error=f"workflow validation failed: {errors}",
            )

        # 2b. L44 acceptable-use gate (ADR-0143 / ADR-0158) — MANDATORY, fail-CLOSED.
        # FND-#3/#8: the ACS run dispatches LLM OS-turns (manager loop + workers)
        # against the user-controlled workflow goal/instruction, but had only the
        # L34/L35 engine gates — never the acceptable-use gate. ACSRuntime.run is
        # the single universal chokepoint every ACS caller funnels through (console
        # route → run_acs_workflow → here; corvin-workflow CLI → here; scheduler →
        # here; direct programmatic ACSRuntime().run → here), so gating once here
        # covers all paths — including the CLI __main__, which bypasses
        # run_acs_workflow. dry_run still classifies (intent is the same whether or
        # not workers spawn), but never executes regardless.
        #
        # Unlike the L34/L35 gates below, L44 is fail-CLOSED: an unimportable
        # spawn_gates module DENIES the run (it must never silently lose the
        # acceptable-use guarantee). check_l44 is itself fail-closed + audit-first:
        # it emits exactly one house_rules.{allowed,denied,escalated,warned} L16
        # event (metadata-only — never the goal text) BEFORE returning a refusal.
        _goal_text = _workflow_goal_text(spec, inputs)
        if _goal_text.strip():
            try:
                from spawn_gates import check_l44 as _sg_l44  # type: ignore
            except Exception as _l44_imp_exc:  # noqa: BLE001 — mandatory layer absent → DENY
                log.error("acs: L44 spawn_gates import failed (%s) — fail-closed deny",
                          type(_l44_imp_exc).__name__)
                _write_audit(self._tenant_id, "acs.house_rules_gate_unavailable", {
                    "run_id": run_id or "err", "workflow_id": workflow_id,
                    "reason": type(_l44_imp_exc).__name__,
                })
                return ACSResult(
                    run_id=run_id or "err", workflow_id=workflow_id, status="failed",
                    error=("[house-rules] Acceptable-use gate unavailable — run "
                           "blocked (fail-closed). Contact the operator."),
                )
            _l44_refusal = _sg_l44(
                _goal_text,
                self._tenant_id,
                persona="orchestrator",
                channel=self._bridge,
                chat_key=self._chat,
                engine_id="claude_code",
            )
            if _l44_refusal is not None:
                # check_l44 already emitted the house_rules.* L16 event (audit-first).
                # We add a metadata-only run-scoped marker — NEVER the goal text.
                _write_audit(self._tenant_id, "acs.run_blocked_house_rules", {
                    "run_id": run_id or "err", "workflow_id": workflow_id,
                })
                return ACSResult(
                    run_id=run_id or "err", workflow_id=workflow_id, status="failed",
                    error=_l44_refusal,
                )

        # 3. Build budget — budget_override was already merged into spec (and
        # validated) above; _budget_from_spec reads the effective values.
        budget = _budget_from_spec(spec)

        # 4. Build run context
        rid = run_id or f"acs-{int(time.time())}-{secrets.token_hex(4)}"
        run_dir = _run_dir(self._tenant_id, self._bridge, self._chat, rid)
        _make_run_dir(run_dir)

        initial_state = dict(spec.get("state", {}).get("initial") or {})
        if inputs:
            initial_state.update(inputs)

        # ADR-0127 — datasource binding. Declared under
        # orchestration.delegation_loop.datasources, top-level datasources,
        # or inputs["datasources"]. Resolve each DSI v1 connection, fetch a
        # LIVE read-only snapshot, and inject it into worker state so workers
        # reason over real DB data on ANY engine. ClaudeCode workers also get
        # the connection env to run their own live queries.
        _ds_names = (
            (spec.get("orchestration", {}).get("delegation_loop", {}) or {}).get("datasources")
            or spec.get("datasources")
            or (inputs or {}).get("datasources")
            or []
        )
        _ds_env: dict = {}
        if _ds_names:
            _ds_context, _ds_env = _resolve_acs_datasources(
                self._tenant_id, list(_ds_names), run_id=rid)
            _dl = spec.setdefault("orchestration", {}).setdefault("delegation_loop", {})
            _dl["data_classification"] = _strongest_datasource_class(
                self._tenant_id, list(_ds_names), str(_dl.get("data_classification", "internal")))
            if _ds_context:
                initial_state["_datasource_context"] = _ds_context

        # ADR-0105: extract LossProfile from spec if present
        _loss_profile = None
        try:
            from acs_gate_chain import loss_profile_from_spec  # type: ignore[import-untyped]
            _loss_profile = loss_profile_from_spec(spec)
        except ImportError:
            pass

        _trace = RunTrace(self._on_step)
        _t_run = time.monotonic()
        ctx = RunContext(
            run_id=rid,
            workflow_id=workflow_id,
            workflow_spec=spec,
            budget=budget,
            run_dir=run_dir,
            state=initial_state,
            tenant_id=self._tenant_id,
            loss_profile=_loss_profile,
            m4_base_workers=budget.max_workers_per_iteration,   # ADR-0105 M4
            datasource_env=_ds_env,                             # ADR-0127
            trace=_trace,
        )
        # Runtime forging is opt-in per workflow (`dynamic_tools.enabled` / `dynamic_skills.{enabled,forge}`).
        try:
            import acs_forge as _acs_forge  # noqa: PLC0415 - same directory as this module
            _fcfg = _acs_forge.config_from_spec(spec)
            if _fcfg.enabled:
                ctx.run_forge = _acs_forge.RunForge(
                    run_dir=run_dir, tenant_id=self._tenant_id, run_id=rid, cfg=_fcfg, audit=_write_audit)
        except Exception as _fexc:  # noqa: BLE001 - no forge module: the run behaves as before
            log.warning("acs: runtime forge unavailable: %s", type(_fexc).__name__)

        # Write run manifest
        _write_json_safe(
            run_dir / "manifest.json",
            {
                "run_id": rid, "workflow_id": workflow_id,
                "tenant_id": self._tenant_id,
                "started_at": int(time.time()),
                "budget": {
                    "max_loops": budget.max_loops,
                    "max_total_tokens": budget.max_total_tokens,
                    "max_wall_time": budget.max_wall_time,
                    "max_depth": budget.max_depth,
                },
                "dry_run": dry_run,
            },
        )

        _run_started_wall = time.time()
        if not dry_run:
            _publish_run_index(
                self._tenant_id, rid, workflow_id, "running", _run_started_wall,
                run_dir, bridge=self._bridge, max_wall_time=budget.max_wall_time,
            )

        _write_audit(self._tenant_id, "acs.run_start", {
            "run_id": rid, "workflow_id": workflow_id,
            "max_loops": budget.max_loops, "max_depth": budget.max_depth,
        })
        # ACO Layer 1: mirror run start to session debug log so chat_debug.jsonl
        # contains correlated acs.worker.* events alongside turn.start/done events.
        self._dbg("acs.worker.run_start", run_id=rid, workflow_id=workflow_id)

        # ADR-0171 — manager span (role=manager). Worker spans set
        # parent_span_id=spn-<run_id>-mgr; emitting this span makes that parent
        # reference resolve (worker → manager → run tree) instead of dangling.
        _mgr_span_id = f"spn-{rid}-mgr"
        try:
            _mgr_engine_id, _ = _resolve_worker_engine(self._manager_model, self._tenant_id)
        except Exception:  # noqa: BLE001
            _mgr_engine_id = "claude_code"
        _mgr_start_t = time.monotonic()
        if _espan is not None:
            _write_audit(self._tenant_id, _espan.ENGINE_SPAN_START,
                         _espan.start_details(
                             span_id=_mgr_span_id, role="manager",
                             engine_id=_mgr_engine_id, model_id=self._manager_model,
                             run_id=rid))

        def _end_mgr_span(status: str) -> None:
            if _espan is None:
                return
            # ADR-0759 — close on the model the manager engine REPORTED plus the
            # summed four-way split of its turns. The configured id remains only
            # for a run in which no manager turn reported anything (dry run, a
            # spawn failure); such a span carries no tokens.
            _reported = ctx.manager_reported_model
            _mgr_end = _espan.end_details(
                span_id=_mgr_span_id, role="manager",
                engine_id=_mgr_engine_id, model_id=_reported or self._manager_model,
                run_id=rid, status=status,
                duration_ms=int((time.monotonic() - _mgr_start_t) * 1000),
                **{k: int(ctx.manager_usage.get(k, 0)) for k in (
                    "input_tokens", "output_tokens",
                    "cache_read_tokens", "cache_write_tokens")})
            _write_audit(self._tenant_id, _espan.ENGINE_SPAN_END, _mgr_end)
            if _reported:
                # ADR-2286 — live signal, engine-REPORTED model only.
                _espan.send_live_model_usage(_mgr_end)

        if dry_run:
            _end_mgr_span("ok")
            return ACSResult(
                run_id=rid, workflow_id=workflow_id, status="success",
                summary="dry_run: validated OK, not executed", run_dir=run_dir,
            )

        # 5. Gate chain setup (M5)
        gate_chain = None
        if self._enable_gate_chain:
            try:
                from acs_gate_chain import ACSGateChain  # type: ignore[import-untyped]
                gate_chain = ACSGateChain(workflow_spec=spec)
            except ImportError:
                log.warning("acs: acs_gate_chain not importable — gate chain disabled")
            except Exception:  # noqa: BLE001 — ADR-0171: a gate-chain ctor failure
                # after the manager span start must not orphan the span. Pair it
                # (error), then re-raise so the run still fails closed.
                _end_mgr_span("error")
                raise

        # 6. Execute manager loop
        try:
            result = await _manager_loop(
                ctx,
                manager_model=self._manager_model,
                worker_model=self._worker_model,
                gate_chain=gate_chain,
            )
        except asyncio.CancelledError:
            # ADR-0171 — run cancellation bypasses `except Exception`; pair the
            # manager span (status=error) before the cancellation propagates so it
            # is never orphaned.
            _end_mgr_span("error")
            if not dry_run:
                _publish_run_index(
                    self._tenant_id, rid, workflow_id, "cancelled", _run_started_wall,
                    run_dir, bridge=self._bridge, completed_at=time.time(),
                )
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("acs: unexpected error in manager loop")
            _write_audit(self._tenant_id, "acs.run_error", {
                "run_id": rid, "error": str(exc)[:300],
            })
            result = ACSResult(
                run_id=rid, workflow_id=workflow_id, status="failed",
                error=f"unexpected error: {exc}", iterations=ctx.iteration,
                workers_spawned=ctx.budget.workers_used,
                run_dir=run_dir,
            )

        result.run_dir = run_dir
        if result.status != "success" and ctx.gate_refusals and not result.gate_refusal:
            result.gate_refusal = str(ctx.gate_refusals[0])   # RD-6
        if not result.elapsed_s:
            # Result paths that do not carry a duration (the unexpected-error one) showed "0 s"
            # for a run that took seconds or hours.
            result.elapsed_s = time.monotonic() - _t_run
        result.steps = list(_trace.steps)
        result.loss_history = list(_trace.losses)
        # ACO Layer 1: mirror final status to session debug log
        self._dbg(
            "acs.worker.run_done",
            run_id=rid,
            status=result.status,
            workers_spawned=result.workers_spawned,
            iterations=result.iterations,
            error=result.error or None,
        )
        _write_json_safe(
            run_dir / "result.json",
            {
                "run_id": rid, "status": result.status,
                "iterations": result.iterations,
                "workers_spawned": result.workers_spawned,
                "elapsed_s": round(result.elapsed_s, 2),
                "budget_breach": result.budget_breach,
                "error": result.error,
            },
        )
        if not dry_run:
            _publish_run_index(
                self._tenant_id, rid, workflow_id, result.status, _run_started_wall,
                run_dir, bridge=self._bridge, completed_at=time.time(),
                duration_s=round(result.elapsed_s, 3), iterations=result.iterations,
                workers_spawned=result.workers_spawned,
                budget_breach=result.budget_breach,
            )

        _end_mgr_span("ok" if result.status == "success" else "error")
        return result


# ---------------------------------------------------------------------------
# CLI shim (M7 wires this via corvin-workflow)
# ---------------------------------------------------------------------------

async def _main_run_async(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="corvin-workflow run")
    parser.add_argument("path", help="Path to workflow.awp.yaml")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--budget-override", nargs="*", metavar="KEY=VALUE",
                        help="e.g. --budget-override max_loops=5 max_total_tokens=100000")
    args = parser.parse_args(argv)

    override: dict = {}
    for kv in (args.budget_override or []):
        k, _, v = kv.partition("=")
        if k and v:
            override[k.strip()] = v.strip()

    # compute.run (ADR-0700 §2.1): the CLI entry calls ACSRuntime.run directly
    # and so bypassed run_acs_workflow's charge — a full ACS fan-out per call
    # on Free (review 2026-11-27 B12). Charge the ONE installation pool first;
    # an unavailable licence module refuses (fail-closed). A dry run spawns
    # nothing and is not charged.
    if not args.dry_run:
        try:
            try:  # checkout layout
                from corvin_operator.license.compute_quota import increment_and_check as _cq  # noqa: PLC0415
                from corvin_operator.forge.forge.paths import corvin_home as _ch  # noqa: PLC0415
            except ImportError:  # wheel layout (_vendor/corvin_operator on sys.path)
                from license.compute_quota import increment_and_check as _cq  # type: ignore  # noqa: PLC0415
                from forge.paths import corvin_home as _ch  # type: ignore  # noqa: PLC0415
            _cq(Path(_ch()), channel="cli-workflow", chat_key=f"cli:{Path(args.path).name}")
        except Exception as exc:  # noqa: BLE001 — over quota, or no licence module
            print(f"FAIL  compute quota: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    rt = ACSRuntime()
    result = await rt.run(args.path, budget_override=override or None, dry_run=args.dry_run)

    status_str = "OK" if result.status == "success" else "FAIL"
    print(
        f"{status_str}  {result.workflow_id}  run={result.run_id}  "
        f"iter={result.iterations}  workers={result.workers_spawned}  "
        f"time={result.elapsed_s:.1f}s"
    )
    if result.summary:
        print(f"\n{result.summary}")
    if result.error:
        print(f"\nError: {result.error}", file=sys.stderr)
    return 0 if result.status == "success" else 1


def main_run(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_run_async(argv))


if __name__ == "__main__":
    sys.exit(main_run())
