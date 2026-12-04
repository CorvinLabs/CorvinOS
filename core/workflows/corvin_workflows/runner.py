"""DAG runner — topological execution with node-type dispatch.

The runner is single-process and synchronous. Same-level nodes execute
sequentially in this MVP; parallelism is a Phase-2 concern (ThreadPoolExecutor
analog to L25-compute's ParallelDriver).
"""
from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path
import time as _time_mod
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Callable

from .node_types import NODE_TYPES, WorkflowCancelled, WorkflowPaused
from .storage import WorkflowDoc

_log = logging.getLogger("corvin_workflows.runner")


@dataclass
class NodeResult:
    node_id: str
    node_type: str
    started_at: float
    finished_at: float
    output: dict[str, Any]
    error: str | None = None
    status: str = "success"  # "success" | "failed" | "skipped"
    attempts: int = 1
    # ADR-2308: what the CLI reported for this node, summed over its spawns (all fan_out items,
    # all attempts): {"model_id": str, "tokens": int}. Empty when the engine reports nothing.
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def wall_s(self) -> float:
        return self.finished_at - self.started_at


@dataclass
class RunResult:
    workflow: str
    state: str  # "complete" | "failed" | "paused" | "cancelled"
    inputs: dict[str, Any]
    nodes: dict[str, NodeResult] = field(default_factory=dict)
    final_state: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    audit: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None
    paused_at_node: str | None = None
    paused_prompt: str | None = None

    @property
    def total_wall_s(self) -> float:
        if not self.nodes:
            return 0.0
        return sum(n.wall_s for n in self.nodes.values())

    @property
    def partial_nodes(self) -> list[str]:
        """Ids of the nodes that succeeded WITHOUT finishing their work: a delegation_loop that
        ran out of budget (``max_loops`` / ``max_total_workers``) before its manager said
        COMPLETE. The run's ``state`` stays ``complete`` - the graph ran to its end - so a caller
        that reports the outcome must read this too, or a budget-exhausted loop reads as a
        finished one (review PLS-1)."""
        out: list[str] = []
        for nid, n in self.nodes.items():
            if n.status != "success" or not isinstance(n.output, dict):
                continue
            term = n.output.get("_terminal")
            if isinstance(term, dict) and term.get("state") == "partial":
                out.append(nid)
        return out


@dataclass
class ResumeContext:
    """Carries a loaded checkpoint into `DAGRunner.run(resume=...)` (ADR-0188 M5)."""

    run_id: str
    state: dict[str, Any]
    completed_ids: set[str]
    skipped_ids: set[str]
    paused_at_node: str
    reply: str
    failed_ids: set[str] = field(default_factory=set)
    # The checkpoint being resumed (prompt / channel / approver), so a failed resume can write
    # a fresh one that keeps the progress of that pass (A-05).
    checkpoint: dict[str, Any] | None = None


def _topo_levels(graph: list[dict[str, Any]]) -> list[list[str]]:
    """Kahn's algorithm — returns a list of execution levels."""
    incoming: dict[str, set[str]] = {n["id"]: set(n.get("depends_on") or []) for n in graph}
    levels: list[list[str]] = []
    remaining = dict(incoming)
    while remaining:
        ready = sorted([nid for nid, deps in remaining.items() if not deps])
        if not ready:
            raise RuntimeError("topo_levels: cycle detected (validator should have caught this)")
        levels.append(ready)
        for r in ready:
            del remaining[r]
        for deps in remaining.values():
            deps.difference_update(ready)
    return levels


def _ancestor_closure(graph: list[dict[str, Any]], levels: list[list[str]]) -> dict[str, frozenset[str]]:
    """node_id -> every node it transitively depends on. Computed once per run in level order,
    so each node unions its direct dependencies' (already complete) closures."""
    deps = {n["id"]: list(n.get("depends_on") or []) for n in graph}
    out: dict[str, frozenset[str]] = {}
    for level in levels:
        for nid in level:
            acc: set[str] = set(deps[nid])
            for d in deps[nid]:
                acc |= out[d]
            out[nid] = frozenset(acc)
    return out


def _scoped_state(state: dict[str, Any], ancestors: frozenset[str]) -> dict[str, Any]:
    """The state a node's executor sees: the outputs of its own ancestors plus the runner's
    `__*__` context keys (__replies__, __tenant_id__, __run_id__, __trigger_chat_id__, ...).

    A node used to get the whole state, so every engine prompt carried the output of every node
    that had run before it - also of independent ones - and grew with the number of nodes run
    (~50 nodes of normal output passed the 128 KiB argv limit). The validator (A-01) already
    restricts every selector to the ancestor chain, so nothing a node may read is dropped."""
    return {k: v for k, v in state.items()
            if k in ancestors or (isinstance(k, str) and k.startswith("__"))}


# Fields of a completed NodeResult carried in a checkpoint, so a resumed run reports the nodes
# that finished before the pause too (status, outcome, partial_nodes). Usage and wall time are
# not carried: they were spent and reported by the first pass.
_NODE_SUMMARY_OUTPUT_CAP = 64 * 1024


def _node_summary(n: "NodeResult", shared: Any) -> dict[str, Any]:
    """A completed node's result for the checkpoint. Holds only what the run state already holds
    (the `share_output` projection) plus the run-outcome keys (`_terminal`/`terminal`): fields the
    author kept out of the state must not land on disk for the length of a pause. JSON-safe by
    construction (`default=str`), so a non-JSON value can never break the pause."""
    import json as _json  # noqa: PLC0415

    full = n.output if isinstance(n.output, dict) else {}
    output = dict(shared) if isinstance(shared, dict) else {}
    for k in ("_terminal", "terminal"):
        if k in full:
            output[k] = full[k]
    try:
        text = _json.dumps(output, default=str)
    except (TypeError, ValueError):
        text = "{}"
    if len(text) > _NODE_SUMMARY_OUTPUT_CAP:
        # Keep what the run's outcome is read from; the full output stays in the first pass.
        output = {k: output[k] for k in ("_terminal", "terminal") if k in output}
        output["_output_omitted"] = True
        text = _json.dumps(output, default=str)
    return {"node_type": n.node_type, "status": n.status, "output": _json.loads(text),
            "error": n.error, "attempts": n.attempts}


def _direct_dependents(graph: list[dict[str, Any]]) -> dict[str, list[str]]:
    """node_id -> [ids of nodes whose depends_on includes node_id]."""
    out: dict[str, list[str]] = {n["id"]: [] for n in graph}
    for n in graph:
        for dep in n.get("depends_on") or []:
            out.setdefault(dep, []).append(n["id"])
    return out


def _propagate_skip(
    node_specs: dict[str, dict[str, Any]],
    dependents: dict[str, list[str]],
    origins: set[str],
    dead: set[str],
) -> set[str]:
    """Nodes that must be skipped because `origins` died (skipped by a route branch or
    failed under `fail_branch`). `dead` is every node already skipped or failed and is
    extended in place; the return value is the newly skipped set, origins excluded.

    ADR-0188 M3/M4 + WF-05: a node whose dependency died is skipped, EXCEPT a `merge`
    node, which is the join point of a branch: it is skipped only when ALL of its
    dependencies are dead. Propagating through a join (the previous behaviour) skipped
    everything downstream of every route -> merge diamond, and still reported the run
    as complete."""
    newly: set[str] = set()
    dead |= origins
    stack = list(origins)
    while stack:
        cur = stack.pop()
        for nid in dependents.get(cur, []):
            if nid in dead:
                continue
            spec = node_specs[nid]
            if spec.get("type") == "merge":
                deps = spec.get("depends_on") or []
                if not all(d in dead for d in deps):
                    continue
            newly.add(nid)
            dead.add(nid)
            stack.append(nid)
    return newly


_DEFAULT_ERROR_STRATEGY = "abort"
_ERROR_STRATEGIES = {"abort", "fail_branch"}

# WF-A4: hard upper bounds against resource-exhaustion DoS from a crafted
# workflow. A workflow author can request retries/intervals, but never more than
# these ceilings — a `max_retries: 100000` or `retry_interval_s: 1e9` must not
# turn one node into an unbounded busy/sleep loop.
_MAX_RETRIES_CAP = 10
_MAX_RETRY_INTERVAL_S = 60.0

# WF-A4: node types whose executor performs an externally-visible side effect
# (writes to the bridge outbox). Retrying them on a post-side-effect exception
# would double-deliver, so they are NEVER retried regardless of the workflow's
# declared retry block. `ask_human` is already excluded structurally (it raises
# WorkflowPaused, caught before the retry path).
# WF-20: ask_human writes to the shared outbox, so a retry would send the message twice.
# ADR-2276: peer_agent hands a task to another organisation; a repeat is a second task there.
_NON_RETRYABLE_TYPES = {"deliver", "answer", "ask_human", "approval", "peer_agent"}


def _retry_config(node_spec: dict[str, Any]) -> tuple[int, float, str]:
    """Parse the optional `retry:` block (ADR-0188 M4). Absent -> unchanged
    legacy behavior: 1 attempt, abort the whole run on failure. Requested
    retries/intervals are clamped to hard caps (WF-A4)."""
    cfg = node_spec.get("retry") or {}
    requested_retries = int(cfg.get("max_retries", 0))
    max_retries = max(0, min(requested_retries, _MAX_RETRIES_CAP))
    if requested_retries > _MAX_RETRIES_CAP:
        _log.warning(
            "workflow node %r requested max_retries=%d — clamped to cap %d (WF-A4)",
            node_spec.get("id"), requested_retries, _MAX_RETRIES_CAP,
        )
    requested_interval = float(cfg.get("retry_interval_s", 0))
    interval_s = max(0.0, min(requested_interval, _MAX_RETRY_INTERVAL_S))
    if requested_interval > _MAX_RETRY_INTERVAL_S:
        _log.warning(
            "workflow node %r requested retry_interval_s=%s — clamped to cap %s (WF-A4)",
            node_spec.get("id"), requested_interval, _MAX_RETRY_INTERVAL_S,
        )
    strategy = cfg.get("error_strategy", _DEFAULT_ERROR_STRATEGY)
    if strategy not in _ERROR_STRATEGIES:
        raise ValueError(
            f"retry.error_strategy must be one of {sorted(_ERROR_STRATEGIES)}, got {strategy!r}"
        )
    # Side-effecting nodes are never retried (double-delivery guard).
    if node_spec.get("type", "agent") in _NON_RETRYABLE_TYPES:
        max_retries = 0
    return max_retries, interval_s, strategy


def _is_spawn_refusal(exc: BaseException) -> bool:
    """True for a gate-refused worker spawn (WF-20). Imported lazily: the Claude
    engine module is optional for stub-only use."""
    try:
        from .engines_claude import SpawnRefusedError
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, SpawnRefusedError)


def _is_final_failure(exc: BaseException) -> bool:
    """A failure a retry cannot change: a gate refusal (WF-20) or a node model the registry does not
    know (ADR-2308) - retrying only repeats the failure and its audit records. ``model_unresolved``
    (the resolver could not run) is NOT final: a reader fault can be transient, so it follows the
    node's retry policy."""
    if _is_spawn_refusal(exc):
        return True
    # A delegation loop whose manager said FAIL (or answered outside the protocol) is final too:
    # a retry re-runs the whole loop and its workers for a verdict already given (PLS-1).
    if getattr(exc, "final_failure", False) is True:
        return True
    return getattr(exc, "reason_code", None) == "model_unknown"


def _share_output(node_spec: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:
    """Apply the YAML `share_output: [field1, field2]` projection.

    If `share_output` is unset, the whole output is published; otherwise only
    the listed fields. Mirrors AWP's DAG semantics.
    """
    share = node_spec.get("share_output")
    if share is None:
        return dict(output)
    if not isinstance(share, list):
        raise ValueError("share_output must be a list of field names")
    return {k: output.get(k) for k in share}


class DAGRunner:
    """Synchronous DAG runner.

    Construction:
        runner = DAGRunner(doc, engine=stub_engine)

    Each run:
        result = runner.run(inputs={...})
    """

    def __init__(
        self,
        doc: WorkflowDoc,
        *,
        engine: Any,
        audit_sink: Callable[[dict[str, Any]], None] | None = None,
        tenant_id: str | None = None,
        observer: "Callable[[NodeResult], None] | None" = None,
        console_run: bool = False,
        cancel_event: Any = None,
        executor_overrides: "dict[str, Callable[..., Any]] | None" = None,
        workflow_id: str | None = None,
        trigger_chat_id: str | None = None,
    ) -> None:
        self.doc = doc
        # The chat that started the run (MCP / CLI / scheduler caller): what `chat_id: auto` on
        # ask_human / answer / deliver resolves to. Nothing else in production sets it.
        self._trigger_chat_id = trigger_chat_id
        # The id audit records use for this workflow (the console passes its own id); the document
        # name when absent.
        self._workflow_id = workflow_id
        self.engine = engine
        self._audit_sink = audit_sink
        # WF-03: called with every finished NodeResult (success, failed, skipped) so a
        # streaming caller (the console) can show each node's output as it lands. The
        # audit stream deliberately carries no node output.
        self._observer = observer
        # WF-02: the run was started from the console — `ask_human` with no resolvable
        # chat pauses for the console operator instead of failing.
        self._console_run = console_run
        # WF-07: a threading.Event-like (`is_set()`); checked before each node so a
        # stopped run does not keep spawning engines in the background.
        self._cancel_event = cancel_event
        # Per-runner executor replacements keyed by node type. The readiness check
        # (readiness.py) swaps the side-effecting node types for recording stubs this
        # way; the global NODE_TYPES registry is never mutated, so a concurrent real
        # run is unaffected.
        self._executor_overrides = dict(executor_overrides or {})
        # WF-A2: the tenant a run belongs to. Threaded into checkpoint.save so a
        # paused run's checkpoint is stored under ITS tenant, not always _default
        # (which made non-default tenants unable to resume — console resume loads
        # with rec.tenant_id — and colocated paused state cross-tenant in
        # _default). None keeps the legacy _default location for back-compat.
        self._tenant_id = tenant_id
        self._audit_buffer: list[dict[str, Any]] = []

    def _audit(self, event: str, **details: Any) -> None:
        rec = {"event": event, **details}
        self._audit_buffer.append(rec)
        if self._audit_sink is not None:
            self._audit_sink(rec)

    def _take_usage(self, nid: str) -> dict[str, Any]:
        """The engine's reported usage for *nid* (``ClaudeCliEngine.take_node_usage``), read once.
        An engine without it (stub, synthetic, null) reports nothing."""
        take = getattr(self.engine, "take_node_usage", None)
        if not callable(take):
            return {}
        try:
            usage = take(nid)
        except Exception:  # noqa: BLE001 - measurement never decides a node's outcome
            _log.warning("node usage not read for %r", nid, exc_info=True)
            return {}
        return dict(usage) if isinstance(usage, dict) else {}

    def _observe(self, result: "NodeResult") -> None:
        if self._observer is None:
            return
        try:
            self._observer(result)
        except Exception:  # noqa: BLE001 — a display hook never decides a run's outcome
            _log.warning("workflow observer raised for node %r", result.node_id, exc_info=True)

    def run(
        self,
        inputs: dict[str, Any] | None = None,
        *,
        resume: "ResumeContext | None" = None,
        run_id: str | None = None,
    ) -> RunResult:
        import time as _time

        inputs = dict(inputs or {})
        graph = self.doc.graph
        node_specs = {n["id"]: n for n in graph}
        levels = _topo_levels(graph)
        dependents = _direct_dependents(graph)
        ancestors = _ancestor_closure(graph, levels)

        # `run_id` lets a caller (e.g. the orchestration MCP server's
        # wall-clock-budget wrapper) pre-assign the run's id BEFORE calling
        # run() — so a timeout response returned before this method returns
        # can still hand back a real, later-pollable run_id under the SAME
        # value a background completion-notification gets registered under.
        # Falls back to the original random id when the caller doesn't care.
        run = RunResult(
            workflow=self.doc.name,
            state="complete",
            inputs=inputs,
            audit=self._audit_buffer,
            run_id=resume.run_id if resume else (run_id or secrets.token_hex(8)),
        )
        if resume:
            state: dict[str, Any] = dict(resume.state)
            state["__replies__"] = {resume.paused_at_node: resume.reply}
            done: set[str] = set(resume.completed_ids)
            skipped: set[str] = set(resume.skipped_ids)
            # Skipped before the pause: already reported (event + audit) by the first pass.
            # They still enter this run's result, but are not reported a second time.
            reported_skipped: set[str] = set(skipped)
            failed: set[str] = set(resume.failed_ids)
            # Completed before the pause: restored into this run's result (so its outcome and
            # partial_nodes cover the whole graph) without being reported a second time. An
            # older checkpoint without `node_results` restores nothing, as before.
            restored: dict[str, dict[str, Any]] = {
                k: v for k, v in ((resume.checkpoint or {}).get("node_results") or {}).items()
                if isinstance(v, dict) and k in node_specs and k in done
            }
            # D-01: nodes that failed under `fail_branch` before the pause are part of THIS
            # run's result too (and of its failed-branch count), not only of the first pass.
            _errs = (resume.checkpoint or {}).get("failed_errors") or {}
            for _fid in sorted(failed):
                if _fid in node_specs:
                    _t = perf_counter()
                    run.nodes[_fid] = NodeResult(
                        node_id=_fid, node_type=node_specs[_fid].get("type", "agent"),
                        started_at=_t, finished_at=_t, output={},
                        error=str(_errs.get(_fid) or "failed before the pause"), status="failed",
                    )
        else:
            state = {"__console_run__": True} if self._console_run else {}
            done = set()
            skipped = set()
            reported_skipped = set()
            failed = set()
            restored = {}
        # Run context for executors that must not take it from node config (peer_agent, ADR-2276).
        # Overwritten on resume: a checkpoint never decides which tenant or run a node acts for.
        state["__tenant_id__"] = self._tenant_id or os.environ.get("CORVIN_TENANT_ID") or "_default"
        state["__run_id__"] = run.run_id
        state["__workflow__"] = self._workflow_id or self.doc.name
        # A resumed run keeps the chat its first pass was started from; the parameter only fills a
        # checkpoint that has none.
        if self._trigger_chat_id and not (resume and state.get("__trigger_chat_id__")):
            state["__trigger_chat_id__"] = str(self._trigger_chat_id)

        self._audit(
            "run.started" if not resume else "run.resumed",
            workflow=self.doc.name,
            run_id=run.run_id,
            # WF-01: a run record names the engine, so a synthetic (stub) run is
            # recognisable afterwards.
            engine=getattr(self.engine, "name", "unknown"),
            input_keys=sorted(inputs.keys()),
            levels=len(levels),
            nodes=len(graph),
        )

        for level_index, level in enumerate(levels):
            self._audit("run.level", level=level_index, nodes=list(level))
            for nid in level:
                if nid in done:
                    summary = restored.get(nid)
                    if summary is not None and nid not in run.nodes:
                        t_now = perf_counter()
                        run.nodes[nid] = NodeResult(
                            node_id=nid, node_type=str(summary.get("node_type") or node_specs[nid].get("type", "agent")),
                            started_at=t_now, finished_at=t_now,
                            output=summary.get("output") if isinstance(summary.get("output"), dict) else {},
                            error=summary.get("error"), status=str(summary.get("status") or "success"),
                            attempts=int(summary.get("attempts") or 1),
                        )
                    continue  # already executed in a prior (pre-pause) pass

                node = node_specs[nid]
                ntype = node.get("type", "agent")

                if self._cancel_event is not None and self._cancel_event.is_set():
                    return self._cancel_run(run=run, resume=resume, state=state, inputs=inputs,
                                            nid=nid, done=done, skipped=skipped, failed=failed,
                                            restored=restored)

                if nid in skipped:
                    t_now = perf_counter()
                    run.nodes[nid] = NodeResult(
                        node_id=nid, node_type=ntype,
                        started_at=t_now, finished_at=t_now,
                        output={}, status="skipped",
                    )
                    if nid not in reported_skipped:
                        self._audit("node.skipped", node_id=nid, node_type=ntype)
                        self._observe(run.nodes[nid])
                    continue

                executor = self._executor_overrides.get(ntype) or NODE_TYPES[ntype]["execute"]
                try:
                    max_retries, interval_s, error_strategy = _retry_config(node)
                except Exception as e:  # noqa: BLE001 - a bad retry block fails this node
                    max_retries, interval_s, error_strategy = 0, 0.0, _DEFAULT_ERROR_STRATEGY
                    node = {**node, "__config_error__": str(e)}

                t0 = perf_counter()
                self._audit("node.started", node_id=nid, node_type=ntype)
                output: dict[str, Any] | None = None
                last_error: Exception | None = None
                attempts = 0
                for attempts in range(1, max_retries + 2):  # first try + N retries
                    try:
                        if "__config_error__" in node:
                            raise ValueError(node["__config_error__"])
                        # Only the node's ancestors (+ context keys), and the cancel event so a
                        # multi-spawn executor (fan_out, delegation_loop) stops between spawns.
                        node_state = _scoped_state(state, ancestors[nid])
                        if self._cancel_event is not None:
                            node_state["__cancel__"] = self._cancel_event
                        output = executor(
                            node=node, engine=self.engine, state=node_state,
                            inputs=inputs, audit=self._audit,
                        )
                        # A-03: whatever the engine handed back must be a mapping; a list /
                        # null / scalar is a node failure, not an AssertionError after the
                        # fact. The projection is computed here too so its errors count.
                        if not isinstance(output, dict):
                            raise TypeError(
                                f"node returned {type(output).__name__}, expected a JSON object"
                            )
                        shared = _share_output(node, output)
                        last_error = None
                        break
                    except WorkflowPaused as p:
                        # Not a failure — never retried. Checkpoint and stop.
                        # Exclude `skipped` from completed_ids: a node that was
                        # skipped (not executed) before the pause must resume
                        # via the `skipped` branch below, not the `done`
                        # short-circuit — overlapping the two sets means a
                        # previously-skipped node silently vanishes from the
                        # resumed run's `nodes` (verified: `if nid in done`
                        # is checked before `if nid in skipped`).
                        done_now = (set(run.nodes.keys()) | done) - skipped
                        self._checkpoint_and_pause(
                            run=run, pause=p, node_specs=node_specs,
                            state=state, inputs=inputs,
                            done_now=done_now,
                            skipped_now=skipped,
                            failed_now=failed,
                            restored=restored,
                        )
                        return run
                    except WorkflowCancelled:
                        # Stop pressed while the node was between two of its spawns: the same
                        # terminal state as the check before each node, never a node failure.
                        self._take_usage(nid)
                        self._audit("node.cancelled", node_id=nid, node_type=ntype)
                        return self._cancel_run(run=run, resume=resume, state=state, inputs=inputs,
                                                nid=nid, done=done, skipped=skipped, failed=failed,
                                                restored=restored)
                    except Exception as e:  # noqa: BLE001 — every node failure is reported
                        last_error = e
                        self._audit(
                            "node.attempt_failed", node_id=nid, node_type=ntype,
                            attempt=attempts, error=f"{type(e).__name__}: {e}",
                        )
                        # WF-20: a spawn the pre-spawn gates refused is final; asking
                        # again only repeats the refusal (and its audit record).
                        if _is_final_failure(e):
                            break
                        if attempts <= max_retries:
                            if interval_s > 0:
                                _time.sleep(interval_s)
                            continue

                t1 = perf_counter()

                if last_error is not None:
                    err_text = f"{type(last_error).__name__}: {last_error}"
                    self._audit(
                        "node.failed", node_id=nid, node_type=ntype,
                        error=err_text, attempts=attempts, error_strategy=error_strategy,
                    )
                    run.nodes[nid] = NodeResult(
                        node_id=nid, node_type=ntype,
                        started_at=t0, finished_at=t1,
                        output={}, error=err_text, status="failed", attempts=attempts,
                        usage=self._take_usage(nid),
                    )
                    self._observe(run.nodes[nid])
                    if error_strategy == "fail_branch":
                        # Contain the failure to this branch: skip everything
                        # downstream of it, keep running the rest of the graph.
                        failed.add(nid)
                        newly_skipped = _propagate_skip(
                            node_specs, dependents, {nid}, skipped | failed)
                        skipped |= newly_skipped
                        self._audit(
                            "node.branch_failed", node_id=nid,
                            skipped=sorted(newly_skipped),
                        )
                        continue
                    # Default "abort" strategy — unchanged legacy behavior.
                    run.state = "failed"
                    run.error = f"node {nid!r}: {err_text}"
                    run.final_state = state
                    self._audit("run.terminal", state="failed", node_id=nid)
                    if resume is not None and resume.checkpoint:
                        if _is_spawn_refusal(last_error):
                            # ADR-2271: a run whose resumed node a gate refused is not left
                            # resumable — retrying would repeat the refusal (and its deny
                            # record) with the same reply. The checkpoint goes.
                            from . import checkpoint as _checkpoint  # noqa: PLC0415

                            _checkpoint.delete(run.run_id, tenant_id=self._tenant_id)
                            self._audit("run.resume_refused", node_id=nid)
                        else:
                            # A-05: the nodes this pass completed (answer / deliver sent their
                            # message) must not run again when the operator retries the resume.
                            self._save_failed_resume_progress(
                                run=run, resume=resume, state=state, inputs=inputs,
                                done=(set(run.nodes) | done) - skipped - {nid},
                                skipped=skipped, failed=failed, restored=restored,
                            )
                    return run

                # Success — publish projection into state.
                state[nid] = shared
                run.nodes[nid] = NodeResult(
                    node_id=nid, node_type=ntype,
                    started_at=t0, finished_at=t1,
                    output=output, attempts=attempts, usage=self._take_usage(nid),
                )
                self._audit(
                    "node.completed", node_id=nid, node_type=ntype,
                    wall_ms=int((t1 - t0) * 1000), attempts=attempts,
                )
                self._observe(run.nodes[nid])

                # route (ADR-0188 M3): skip every directly-dependent node
                # tagged `branch: <case>` that does not match the chosen case.
                if ntype == "route":
                    chosen = output.get("case")
                    for dep_id in dependents.get(nid, []):
                        dep_branch = node_specs[dep_id].get("branch")
                        if dep_branch is not None and dep_branch != chosen:
                            newly_skipped = {dep_id} | _propagate_skip(
                                node_specs, dependents, {dep_id}, skipped | failed)
                            skipped |= newly_skipped
                            self._audit(
                                "node.branch_skipped", node_id=nid, chosen=chosen,
                                skipped=sorted(newly_skipped),
                            )

        run.final_state = state
        failed_ct = sum(1 for n in run.nodes.values() if n.status == "failed")
        skipped_ct = sum(1 for n in run.nodes.values() if n.status == "skipped")
        self._audit(
            "run.terminal", state="complete", nodes=len(run.nodes),
            failed_branches=failed_ct, skipped=skipped_ct,
        )
        return run

    def _cancel_run(
        self, *, run: "RunResult", resume: "ResumeContext | None", state: dict[str, Any],
        inputs: dict[str, Any], nid: str, done: set[str], skipped: set[str], failed: set[str],
        restored: dict[str, dict[str, Any]],
    ) -> "RunResult":
        run.state = "cancelled"
        run.error = "cancelled"
        run.final_state = state
        self._audit("run.terminal", state="cancelled", node_id=nid)
        if resume is not None and resume.checkpoint:
            # D-02: what this pass already did (a delivered message, a peer task)
            # must not be done again by the next resume.
            self._save_failed_resume_progress(
                run=run, resume=resume, state=state, inputs=inputs,
                done=(set(run.nodes) | done) - skipped - {nid},
                skipped=skipped, failed=failed, restored=restored,
            )
        return run

    @staticmethod
    def _node_results(run: "RunResult", done: set[str],
                      restored: "dict[str, dict[str, Any]] | None",
                      state: "dict[str, Any] | None" = None) -> dict[str, dict[str, Any]]:
        """Summaries of the successful nodes among `done`, for the checkpoint: those of this pass
        and those an earlier pass already carried (a second pause keeps the first one's)."""
        out = {k: v for k, v in (restored or {}).items() if k in done}
        for k in done:
            n = run.nodes.get(k)
            if n is not None and n.status == "success":
                out[k] = _node_summary(n, (state or {}).get(k))
        return out

    def _save_failed_resume_progress(
        self, *, run: "RunResult", resume: "ResumeContext", state: dict[str, Any],
        inputs: dict[str, Any], done: set[str], skipped: set[str], failed: set[str],
        restored: "dict[str, dict[str, Any]] | None" = None,
    ) -> None:
        from . import checkpoint as _checkpoint

        old = resume.checkpoint or {}
        # The pause deadline survives a failed resume: the re-saved checkpoint keeps the
        # remaining time, it does not become open-ended (review 2026-10-21).
        remaining_s: float | None = None
        old_exp = old.get("expires_at_ms")
        if old_exp is not None:
            import time as _t  # noqa: PLC0415

            remaining_s = max(1.0, (int(old_exp) - _t.time() * 1000) / 1000.0)
        _checkpoint.save(
            run.run_id,
            timeout_s=remaining_s,
            workflow_path=self.doc.source_path or old.get("workflow_path", ""),
            workflow_name=self.doc.name,
            inputs=inputs,
            state={k: v for k, v in state.items() if k != "__replies__"},
            completed_ids=sorted(done),
            skipped_ids=sorted(skipped),
            failed_ids=sorted(failed),
            failed_errors={n: run.nodes[n].error for n in failed if n in run.nodes and run.nodes[n].error},
            node_results=self._node_results(run, done, restored, state),
            paused_at_node=resume.paused_at_node,
            prompt=old.get("prompt", ""),
            channel=old.get("channel"),
            chat_id=old.get("chat_id"),
            expect=old.get("expect"),
            approver=old.get("approver"),
            tenant_id=self._tenant_id,
        )

    def _checkpoint_and_pause(
        self,
        *,
        run: RunResult,
        pause: WorkflowPaused,
        node_specs: dict[str, dict[str, Any]],
        state: dict[str, Any],
        inputs: dict[str, Any],
        done_now: set[str],
        skipped_now: set[str],
        failed_now: set[str] | None = None,
        restored: "dict[str, dict[str, Any]] | None" = None,
    ) -> None:
        """Persist the checkpoint and mutate `run` in place to state='paused'.
        Split out of run() so the (long) main loop stays readable."""
        from . import checkpoint as _checkpoint

        # `state` may carry a stale __replies__ from an earlier resume pass
        # (already consumed) — never persist it back into the checkpoint.
        persisted_state = {k: v for k, v in state.items() if k != "__replies__"}

        _checkpoint.save(
            run.run_id,
            workflow_path=self.doc.source_path or "",
            workflow_name=self.doc.name,
            inputs=inputs,
            state=persisted_state,
            completed_ids=sorted(done_now),
            skipped_ids=sorted(skipped_now),
            failed_ids=sorted(failed_now or ()),
            failed_errors={n: run.nodes[n].error for n in (failed_now or ())
                           if n in run.nodes and run.nodes[n].error},
            node_results=self._node_results(run, done_now, restored, state),
            paused_at_node=pause.node_id,
            prompt=pause.prompt,
            channel=pause.channel,
            chat_id=pause.chat_id,
            expect=pause.expect,
            # WF-A3: bind the intended approver. The approval prompt was sent to
            # (channel, chat_id) — only that recipient (or a privileged/owner
            # caller passing replier=None) may answer on resume. Deny-by-default
            # is enforced in resume_workflow().
            approver=pause.chat_id,
            tenant_id=self._tenant_id,
            timeout_s=pause.timeout_s,
        )

        run.state = "paused"
        run.paused_at_node = pause.node_id
        run.paused_prompt = pause.prompt
        run.final_state = state
        self._audit(
            "run.paused", run_id=run.run_id, node_id=pause.node_id,
            channel=pause.channel, chat_id=pause.chat_id,
        )


class PauseExpired(RuntimeError):
    """WF-04: the pause's deadline (`timeout_minutes` / `timeout_s`) has passed. The
    checkpoint is kept for inspection but can no longer be resumed."""


class WorkflowChanged(RuntimeError):
    """WF-06: the workflow file was edited after the run paused. Resuming would replay the
    saved node results against a different graph (missing nodes, other branches)."""


class WorkflowFileMissing(RuntimeError):
    """D-07: the workflow file a paused run was started from no longer exists."""


class UnauthorizedReplier(PermissionError):
    """WF-A3: raised when a resume reply comes from an identity other than the
    approver the pause was directed to. Deny-by-default."""


def resume_workflow(
    run_id: str,
    reply: str,
    *,
    engine: Any,
    tenant_id: str | None = None,
    replier: str | None = None,
    audit_sink: Callable[[dict[str, Any]], None] | None = None,
    observer: "Callable[[NodeResult], None] | None" = None,
    cancel_event: Any = None,
    workflow_id: str | None = None,
    trigger_chat_id: str | None = None,
) -> RunResult:
    """Load a paused run's checkpoint, reload its workflow, and continue
    execution with `reply` injected at the paused `ask_human` node
    (ADR-0188 M5). Deletes the checkpoint once the resumed run reaches a
    terminal state (complete/failed); leaves it in place if it pauses again
    at a second ask_human node.

    `replier` (WF-A3) is the identity answering the approval. When the caller is
    a specific chat participant (bridge path), it must equal the checkpoint's
    recorded `approver` — otherwise `UnauthorizedReplier` is raised. A privileged
    owner caller (console) passes `replier=None`, which is always authorized.

    CON-F2: the checkpoint is atomically CLAIMED for the duration of the resume,
    so a second concurrent resume of the same run fails fast instead of
    double-executing side-effecting nodes.
    """
    from . import checkpoint as _checkpoint
    from .storage import load_workflow

    ckpt = _checkpoint.load(run_id, tenant_id=tenant_id)
    if ckpt is None:
        raise KeyError(f"no paused run found for run_id={run_id!r}")
    if not ckpt.get("workflow_path"):
        raise RuntimeError(f"checkpoint {run_id!r} has no workflow_path — cannot resume")

    # WF-A3: enforce the approver binding BEFORE claiming/executing anything.
    approver = ckpt.get("approver")
    if replier is not None and approver is not None and str(replier) != str(approver):
        raise UnauthorizedReplier(
            f"reply from {replier!r} rejected: approval for run {run_id!r} was "
            f"directed to a different recipient"
        )

    if not Path(ckpt["workflow_path"]).exists():
        raise WorkflowFileMissing(
            f"run {run_id!r} was paused from a workflow file that is missing; restore it or start the run again"
        )
    saved_sha = ckpt.get("workflow_sha256")
    if saved_sha and _checkpoint.file_sha256(ckpt["workflow_path"]) != saved_sha:
        raise WorkflowChanged(
            f"run {run_id!r} paused from a workflow file that has since changed; "
            "restart the run instead of resuming it"
        )

    expires_at_ms = ckpt.get("expires_at_ms")
    if expires_at_ms is not None and int(expires_at_ms) < int(_time_mod.time() * 1000):
        raise PauseExpired(f"run {run_id!r} was waiting for a reply until its deadline, which has passed")

    # CON-F2: atomically claim so concurrent resumes can't double-execute.
    _checkpoint.claim(run_id, tenant_id=tenant_id)

    result: RunResult
    try:
        doc = load_workflow(ckpt["workflow_path"])
        runner = DAGRunner(doc, engine=engine, audit_sink=audit_sink, tenant_id=tenant_id,
                           observer=observer, cancel_event=cancel_event,
                           workflow_id=workflow_id, trigger_chat_id=trigger_chat_id)
        result = runner.run(
            inputs=ckpt["inputs"],
            resume=ResumeContext(
                run_id=run_id,
                state=ckpt["state"],
                completed_ids=set(ckpt["completed_ids"]),
                skipped_ids=set(ckpt.get("skipped_ids") or []),
                failed_ids=set(ckpt.get("failed_ids") or []),
                checkpoint=ckpt,
                paused_at_node=ckpt["paused_at_node"],
                reply=reply,
            ),
        )
    except BaseException:
        # A resume that never reached a terminal state must release its claim so
        # the run stays re-resumable (transient engine/I-O errors, cancellation).
        _checkpoint.release(run_id, tenant_id=tenant_id)
        raise

    # Delete the checkpoint ONLY on clean completion. A "failed"/paused resume
    # (a transient engine timeout, a second ask_human) after the human already
    # replied must NOT erase all pre-pause work and the reply — that would make
    # the run unrecoverable. Release the claim so it can be re-resumed; a
    # genuinely-abandoned run is reaped by TTL/GC, not here.
    if result.state == "complete":
        _checkpoint.delete(run_id, tenant_id=tenant_id)
    else:
        # runner may have re-saved a fresh checkpoint (paused again) at the
        # canonical path; only release the claim sidecar if no fresh one exists.
        _checkpoint.release(run_id, tenant_id=tenant_id)
    return result
