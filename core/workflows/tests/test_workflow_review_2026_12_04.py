"""Regression tests for the DAG-engine review of 2026-12-04.

1. a node's engine state holds only its ancestors (the prompt no longer grows with the run)
2. a resumed run's result holds the nodes completed before the pause (partial_nodes survives)
3. Stop is honoured inside fan_out and delegation_loop, not only between nodes
4. a non-merge join of mutually exclusive route branches is rejected at validation
5. a `branch:` label must be a case of every route the node directly depends on
+  `trigger_chat_id` resolves `chat_id: auto` and survives a pause/resume

Every test runs through DAGRunner / validate / resume_workflow with a StubEngine, a sandboxed
CORVIN_HOME and a tmp ADAPTER_OUTBOX, so nothing touches the live install or a bridge outbox.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

_PKG_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PKG_ROOT))

from corvin_workflows import DAGRunner, StubEngine, WorkflowDoc, validate  # noqa: E402
from corvin_workflows.runner import resume_workflow  # noqa: E402
from corvin_workflows.storage import load_workflow  # noqa: E402
from corvin_workflows.validator import WorkflowInvalid  # noqa: E402


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ADAPTER_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.setenv("CORVIN_TENANT_ID", "_default")
    (tmp_path / "home").mkdir()
    (tmp_path / "outbox").mkdir()


def _raw(nodes: list[dict]) -> dict:
    return {"awp": "1.0.0", "workflow": {"name": "review_wf", "description": "x"},
            "orchestration": {"engine": "dag", "graph": nodes}}


def _doc(nodes: list[dict]) -> WorkflowDoc:
    return WorkflowDoc.from_dict(_raw(nodes))


def _file_doc(tmp_path: Path, nodes: list[dict]) -> WorkflowDoc:
    p = tmp_path / "wf.json"
    p.write_text(json.dumps(_raw(nodes)), encoding="utf-8")
    return load_workflow(str(p))


def A(i: str, deps=(), **kw) -> dict:
    return {"id": i, "type": "agent", "agent": i, "depends_on": list(deps), **kw}


def _cond(a: str, b: str) -> dict:
    return {"mode": "condition",
            "cases": [{"id": a, "when": {"selector": "x", "op": "==", "value": 1}},
                      {"id": b, "when": "default"}]}


# ── 1: engine state is scoped to the node's ancestors ───────────────────────────────────────

def test_a_nodes_engine_state_holds_only_its_ancestors_and_the_prompt_does_not_grow():
    from corvin_workflows.engines_claude import _build_prompt

    sizes: dict[str, int] = {}
    calls: dict[str, object] = {}

    def eng(c):
        sizes[c.metadata["node_id"]] = len(_build_prompt(c).encode())
        calls[c.metadata["node_id"]] = c
        return {"summary": "x" * 2500}

    # 60 independent nodes, then a chain final <- mid <- r00
    nodes = [A(f"r{i:02d}") for i in range(60)] + [A("mid", ["r00"]), A("final", ["mid"])]
    d = _doc(nodes)
    validate(d)
    r = DAGRunner(d, engine=StubEngine(default=eng), trigger_chat_id="c-1").run({})
    assert r.state == "complete"
    # the last independent node sees nobody's output; its prompt equals the first one's
    assert sizes["r59"] == sizes["r00"]
    final_state = calls["final"].state
    assert set(k for k in final_state if not k.startswith("__")) == {"r00", "mid"}  # transitive ancestors
    assert final_state["__run_id__"] == r.run_id and final_state["__trigger_chat_id__"] == "c-1"
    assert "__cancel__" not in final_state
    assert sizes["final"] < 8 * 1024, sizes["final"]


def test_the_runners_final_state_still_holds_every_node():
    nodes = [A("a"), A("b"), A("c", ["a"])]
    r = DAGRunner(_doc(nodes), engine=StubEngine(default=lambda c: {"v": c.agent})).run({})
    assert {"a", "b", "c"} <= set(r.final_state)


# ── 2: resume restores the nodes completed before the pause ─────────────────────────────────

def _loop_engine(c):
    if c.metadata.get("role") == "manager":
        return {"decision": "DELEGATE", "workers": [{"agent": "w", "instructions": "go"}]}
    return {"ok": 1}


def test_a_resumed_run_reports_the_nodes_completed_before_the_pause_without_reobserving_them(tmp_path):
    nodes = [A(f"n{i:02d}", [f"n{i - 1:02d}"] if i else []) for i in range(10)]
    nodes.append({"id": "loop", "type": "delegation_loop", "depends_on": ["n09"],
                  "config": {"manager": "m", "budget": {"max_loops": 1, "max_total_workers": 5}}})
    nodes.append({"id": "gate", "type": "approval", "depends_on": ["loop"]})
    nodes += [A(f"t{i}", [f"t{i - 1}"] if i else ["gate"]) for i in range(3)]
    d = _file_doc(tmp_path, nodes)
    validate(d)
    r1 = DAGRunner(d, engine=StubEngine(default=_loop_engine), console_run=True).run({})
    assert r1.state == "paused" and r1.partial_nodes == ["loop"]

    seen: list[str] = []
    audit: list[dict] = []
    eng2 = StubEngine(default=_loop_engine)
    r2 = resume_workflow(r1.run_id, "approve", engine=eng2,
                         observer=lambda n: seen.append(n.node_id), audit_sink=audit.append)
    assert r2.state == "complete"
    assert len(r2.nodes) == len(nodes), sorted(r2.nodes)
    assert r2.partial_nodes == ["loop"]
    assert r2.nodes["n00"].status == "success" and r2.nodes["n00"].output == {"ok": 1}
    # restored, not re-run and not re-reported
    assert {c.metadata["node_id"] for c in eng2.history} == {"t0", "t1", "t2"}
    assert seen == ["gate", "t0", "t1", "t2"]
    assert not [a for a in audit if a.get("event") == "node.completed" and a.get("node_id") == "n00"]
    assert r2.nodes["n00"].usage == {} and r2.nodes["n00"].wall_s == 0.0


def test_an_old_checkpoint_without_node_results_still_resumes(tmp_path):
    from corvin_workflows import checkpoint

    nodes = [A("a"), {"id": "gate", "type": "approval", "depends_on": ["a"]}, A("b", ["gate"])]
    d = _file_doc(tmp_path, nodes)
    r1 = DAGRunner(d, engine=StubEngine(default=lambda c: {"ok": 1}), console_run=True).run({})
    assert r1.state == "paused"
    ck = checkpoint.load(r1.run_id)
    assert "a" in ck["node_results"]
    ck.pop("node_results")
    p = Path(checkpoint._run_path(r1.run_id, None))
    p.write_text(json.dumps(ck), encoding="utf-8")
    r2 = resume_workflow(r1.run_id, "approve", engine=StubEngine(default=lambda c: {"ok": 1}))
    assert r2.state == "complete" and set(r2.nodes) == {"gate", "b"}


# ── 3: cancel inside fan_out / delegation_loop ──────────────────────────────────────────────

def test_stop_during_a_fan_out_ends_the_run_cancelled_without_spawning_the_other_items():
    ev = threading.Event()
    calls: list = []

    def eng(c):
        calls.append(c.metadata.get("item_index"))
        ev.set()  # Stop pressed while the first item runs
        return {"ok": 1}

    nodes = [{"id": "f", "type": "fan_out", "agent": "w", "items_from": "items"}, A("after", ["f"])]
    d = _doc(nodes)
    validate(d)
    audit: list[dict] = []
    r = DAGRunner(d, engine=StubEngine(default=eng), cancel_event=ev, audit_sink=audit.append).run(
        {"items": list(range(500))})
    assert r.state == "cancelled" and r.error == "cancelled"
    assert calls == [0]
    assert "after" not in r.nodes and "f" not in r.nodes
    assert any(a["event"] == "run.terminal" and a.get("state") == "cancelled" for a in audit)
    assert not any(a["event"] == "node.attempt_failed" for a in audit)


def test_stop_during_a_delegation_loop_ends_the_run_cancelled_between_spawns():
    ev = threading.Event()
    calls: list = []

    def eng(c):
        calls.append(c.metadata.get("role"))
        if c.metadata.get("role") == "manager":
            return {"decision": "DELEGATE", "workers": [{"agent": "w"}] * 5}
        ev.set()  # Stop pressed while the first worker runs
        return {"ok": 1}

    nodes = [{"id": "loop", "type": "delegation_loop",
              "config": {"manager": "m", "budget": {"max_loops": 50, "max_total_workers": 200}}}]
    r = DAGRunner(_doc(nodes), engine=StubEngine(default=eng), cancel_event=ev).run({})
    assert r.state == "cancelled"
    assert calls == ["manager", "worker"]


# ── 4 / 5: validator ────────────────────────────────────────────────────────────────────────

def test_a_non_merge_join_of_exclusive_route_branches_is_rejected():
    nodes = [{"id": "r", "type": "route", **_cond("a", "b")},
             A("pa", ["r"], branch="a"), A("pb", ["r"], branch="b"),
             A("join", ["pa", "pb"]), A("tail", ["join"])]
    with pytest.raises(WorkflowInvalid, match="use a merge node to join branches of route 'r'"):
        validate(_doc(nodes))


def test_an_indirect_join_of_exclusive_branches_is_rejected_and_a_merge_join_is_not():
    base = [{"id": "r", "type": "route", **_cond("a", "b")},
            A("pa", ["r"], branch="a"), A("pa2", ["pa"]), A("pb", ["r"], branch="b")]
    with pytest.raises(WorkflowInvalid, match="mutually exclusive"):
        validate(_doc(base + [A("join", ["pa2", "pb"])]))
    ok = base + [{"id": "m", "type": "merge", "depends_on": ["pa2", "pb"],
                  "inputs": ["pa2", "pb"], "strategy": "first_non_empty", "output": "v"},
                 A("tail", ["m"])]
    validate(_doc(ok))
    r = DAGRunner(_doc(ok), engine=StubEngine(default=lambda c: {"ok": 1})).run({"x": 1})
    assert r.nodes["tail"].status == "success"


def test_a_branch_label_must_be_a_case_of_every_direct_route():
    nodes = [{"id": "r1", "type": "route", **_cond("yes", "no")},
             {"id": "r2", "type": "route", **_cond("hi", "lo")},
             A("work", ["r1", "r2"], branch="yes")]
    with pytest.raises(WorkflowInvalid, match="not a case of route 'r2'"):
        validate(_doc(nodes))
    # same labels on both routes: valid, and runs when both pick it
    nodes2 = [{"id": "r1", "type": "route", **_cond("yes", "no")},
              {"id": "r2", "type": "route", **_cond("yes", "no")},
              A("work", ["r1", "r2"], branch="yes")]
    validate(_doc(nodes2))
    r = DAGRunner(_doc(nodes2), engine=StubEngine(default=lambda c: {"ok": 1})).run({"x": 1})
    assert r.nodes["work"].status == "success"


def test_the_bundled_examples_still_validate():
    for f in sorted((_PKG_ROOT / "corvin_workflows" / "examples").glob("*.awp.yaml")):
        validate(load_workflow(str(f)))


# ── trigger_chat_id ─────────────────────────────────────────────────────────────────────────

def test_trigger_chat_id_resolves_auto_and_survives_a_pause_and_resume(tmp_path):
    from corvin_workflows import checkpoint

    nodes = [{"id": "ask", "type": "ask_human", "channel": "discord", "chat_id": "auto",
              "prompt": "go on?"},
             {"id": "ans", "type": "answer", "channel": "discord", "chat_id": "auto",
              "text": "done", "depends_on": ["ask"]}]
    d = _file_doc(tmp_path, nodes)
    validate(d)
    r1 = DAGRunner(d, engine=StubEngine(), trigger_chat_id="chat-42").run({})
    assert r1.state == "paused", r1.error
    assert checkpoint.load(r1.run_id)["state"]["__trigger_chat_id__"] == "chat-42"
    # the resume caller passes nothing: the checkpointed chat is used
    r2 = resume_workflow(r1.run_id, "yes", engine=StubEngine())
    assert r2.state == "complete"
    assert r2.nodes["ans"].output["sent"] is True and r2.nodes["ans"].output["chat_id"] == "chat-42"
    outbox = [json.loads(p.read_text()) for p in (tmp_path / "outbox").glob("*.json")]
    assert {e["chat_id"] for e in outbox} == {"chat-42"}


def test_without_trigger_chat_id_auto_still_resolves_nothing():
    nodes = [{"id": "ans", "type": "answer", "channel": "discord", "chat_id": "auto", "text": "x"}]
    r = DAGRunner(_doc(nodes), engine=StubEngine()).run({})
    assert r.nodes["ans"].output["sent"] is False


# ── refutation round (2026-12-04): the checkpoint's node results ──────────────

def _approval_after(dep: str) -> dict:
    return {"id": "gate", "type": "approval", "depends_on": [dep], "message": "go?"}


def _checkpoint_text(tmp_path: Path) -> str:
    files = list((tmp_path / "home").rglob("workflow_runs/*.json"))
    assert files, "the pause wrote no checkpoint"
    return "\n".join(f.read_text(encoding="utf-8") for f in files)


def test_the_checkpoint_keeps_only_the_shared_projection_of_a_completed_node(tmp_path):
    """A field `share_output` keeps out of the run state must not land on disk for the pause."""
    eng = StubEngine(default=lambda c: {"summary": "ok", "raw_secret": "SSN-123-45-6789"})
    doc = _file_doc(tmp_path, [A("a", share_output=["summary"]), _approval_after("a")])
    res = DAGRunner(doc, engine=eng).run(inputs={})
    assert res.state == "paused"
    text = _checkpoint_text(tmp_path)
    assert "SSN-123" not in text and '"summary"' in text


def test_a_non_json_value_in_a_dropped_field_does_not_break_the_pause(tmp_path):
    import datetime as _dt
    eng = StubEngine(default=lambda c: {"summary": "ok", "when": _dt.datetime(2026, 1, 1)})
    doc = _file_doc(tmp_path, [A("a", share_output=["summary"]), _approval_after("a")])
    assert DAGRunner(doc, engine=eng).run(inputs={}).state == "paused"
