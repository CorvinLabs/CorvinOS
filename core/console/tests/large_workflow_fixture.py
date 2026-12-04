"""A large, realistic DAG workflow (28 nodes) and a wide engine-free stress graph (120+ nodes).

Shared by ``test_workflow_large_graph_e2e.py`` so the console, the CLI and the MCP server run the
SAME document and are held to the SAME per-node oracle.

The large workflow exercises every structural feature a big graph depends on at once:

* a fan-out over an upstream list and six parallel agents (wide fan-in),
* a deterministic ``code`` reduction and a ``merge`` over the six,
* a ``route`` in ``condition`` mode with a live and a dead branch, where the dead branch is two
  nodes deep (skip propagation past the first skipped node),
* a ``route`` in ``classify`` mode (the engine picks the class),
* a ``merge`` that depends on live AND skipped nodes and names a skipped node among its inputs,
* a three-node ``code`` chain (depth),
* a ``fail_branch`` failure that is contained (its dependent is skipped, the run still succeeds),
* an ``ask_human`` pause followed by ``answer`` and ``deliver`` after the resume.

The LLM's answers come from a rules file read by the recording ``claude`` shim (``dag_adv_shim``):
every node instruction carries a ``MARK-<ID>`` marker the rule matches on.
"""
from __future__ import annotations

import json
from typing import Any

import yaml

WID = "large_pipeline"

#: number of parallel analyst agents (a1..aN)
N_ANALYSTS = 6
INTAKE_ITEMS = ["alpha", "beta", "gamma", "delta"]


def _agent(nid: str, deps: list[str], **extra: Any) -> dict[str, Any]:
    node = {"id": nid, "type": "agent", "agent": "worker", "model": "haiku",
            "depends_on": deps, "instructions": f"MARK-{nid.upper()} do the {nid} step."}
    node.update(extra)
    return node


def _code(nid: str, deps: list[str], inputs: dict[str, str], body: str, outputs: list[str]) -> dict[str, Any]:
    params = ", ".join(inputs)
    return {"id": nid, "type": "code", "language": "python3", "depends_on": deps, "inputs": inputs,
            "source": f"def main({params}):\n    {body}\n", "outputs": outputs}


def _dump(doc: dict[str, Any]) -> str:
    # a JSON round trip breaks shared references, so PyYAML emits no &anchor/*alias (the console
    # refuses aliases: B-10, alias bombs)
    return yaml.safe_dump(json.loads(json.dumps(doc)), sort_keys=False)


def large_graph() -> list[dict[str, Any]]:
    analysts = [f"a{i}" for i in range(1, N_ANALYSTS + 1)]
    g: list[dict[str, Any]] = [
        _agent("intake", [], share_output=["items", "tone"]),
        {"id": "fan", "type": "fan_out", "agent": "writer", "model": "haiku", "depends_on": ["intake"],
         "items_from": "intake.items", "instructions": "MARK-FAN write one line for `item`."},
    ]
    g += [_agent(a, ["intake"]) for a in analysts]
    g += [
        _code("total", analysts, {f"v{i}": f"a{i}.v" for i in range(1, N_ANALYSTS + 1)},
              "return {'total': " + " + ".join(f"v{i}" for i in range(1, N_ANALYSTS + 1)) + "}", ["total"]),
        {"id": "m1", "type": "merge", "depends_on": analysts, "strategy": "concat_list",
         "inputs": [f"{a}.v" for a in analysts], "output": "vals"},
        {"id": "gate", "type": "route", "mode": "condition", "depends_on": ["total"],
         "cases": [{"id": "high", "when": {"selector": "total.total", "op": ">=", "value": 10}},
                   {"id": "low", "when": "default"}]},
        _agent("hi1", ["gate"], branch="high"),
        _agent("hi2", ["hi1"]),
        _agent("hi3", ["hi2"]),
        _agent("lo1", ["gate"], branch="low"),
        _agent("lo2", ["lo1"]),
        {"id": "triage", "type": "route", "mode": "classify", "agent": "triager", "model": "haiku",
         "depends_on": ["intake"], "input": "intake.tone", "classes": ["urgent", "routine"],
         "instructions": "MARK-TRIAGE"},
        _agent("urgent_path", ["triage"], branch="urgent"),
        _agent("routine_path", ["triage"], branch="routine"),
        {"id": "join", "type": "merge",
         "depends_on": ["hi3", "lo2", "urgent_path", "routine_path", "m1", "fan"],
         "strategy": "concat_list",
         "inputs": ["hi3.note", "lo2.note", "urgent_path.note", "routine_path.note"], "output": "report"},
        _code("c1", ["join", "total"], {"n": "total.total"}, "return {'n': n + 1}", ["n"]),
        _code("c2", ["c1"], {"n": "c1.n"}, "return {'n': n + 1}", ["n"]),
        _code("c3", ["c2"], {"n": "c2.n"}, "return {'n': n + 1}", ["n"]),
        _agent("flaky", ["intake"], retry={"max_retries": 0, "retry_interval_s": 0, "error_strategy": "fail_branch"}),
        _agent("after_flaky", ["flaky"]),
        {"id": "ask", "type": "ask_human", "depends_on": ["c3"], "channel": "discord", "chat_id": "auto",
         "prompt": "Publish the report? Answer yes or no.", "expect": {"field": "publish", "type": "boolean"}},
        {"id": "reply", "type": "answer", "depends_on": ["ask"], "channel": "discord", "chat_id": "auto",
         "text": "The large pipeline finished."},
        {"id": "notify", "type": "deliver", "depends_on": ["ask"],
         "config": {"channel": "discord", "chat_id": "auto", "format": "markdown"}},
    ]
    return g


def large_yaml() -> str:
    return _dump({
        "awp": "1.1.0",
        "workflow": {"name": WID, "description": "Large 28-node pipeline (E2E fixture)."},
        "orchestration": {"engine": "dag", "graph": large_graph()},
    })


#: the terminal status every node must reach in a full run (paused at ``ask``, then resumed)
EXPECTED_BEFORE_PAUSE = {
    "intake": "completed", "fan": "completed",
    **{f"a{i}": "completed" for i in range(1, N_ANALYSTS + 1)},
    "total": "completed", "m1": "completed", "gate": "completed",
    "hi1": "completed", "hi2": "completed", "hi3": "completed",
    "lo1": "skipped", "lo2": "skipped",
    "triage": "completed", "urgent_path": "completed", "routine_path": "skipped",
    "join": "completed", "c1": "completed", "c2": "completed", "c3": "completed",
    "flaky": "failed", "after_flaky": "skipped",
}
EXPECTED_AFTER_RESUME = {"ask": "completed", "reply": "completed", "notify": "completed"}
EXPECTED = {**EXPECTED_BEFORE_PAUSE, **EXPECTED_AFTER_RESUME}
#: sum of a1..a6 = 21, then +1 three times
EXPECTED_C3 = sum(range(1, N_ANALYSTS + 1)) + 3

#: one ``claude`` call per agent node, plus one per fan-out item and one for the classifier
EXPECTED_ENGINE_CALLS = (
    1 + len(INTAKE_ITEMS) + N_ANALYSTS + 3 + 1 + 1 + 1  # intake, fan, a*, hi1-3, triage, urgent_path, flaky
)


def shim_rules() -> list[dict[str, Any]]:
    """The LLM's answers, by node marker. Everything else about each call is real."""
    rules: list[dict[str, Any]] = [
        {"match": {"kind": "dag_node", "prompt_regex": "MARK-INTAKE"},
         "action": {"reply": {"items": INTAKE_ITEMS, "tone": "urgent"}}},
        {"match": {"kind": "dag_node", "prompt_regex": "MARK-FAN"}, "action": {"reply": {"text": "line"}}},
        {"match": {"kind": "dag_node", "prompt_regex": "MARK-TRIAGE"}, "action": {"reply": {"class": "urgent"}}},
        {"match": {"kind": "dag_node", "prompt_regex": "MARK-FLAKY"},
         "action": {"exit_code": 1, "stderr": "simulated upstream outage", "raw_stdout": ""}},
    ]
    rules += [{"match": {"kind": "dag_node", "prompt_regex": f"MARK-A{i}\\b"}, "action": {"reply": {"v": i}}}
              for i in range(1, N_ANALYSTS + 1)]
    rules += [{"match": {"kind": "dag_node", "prompt_regex": f"MARK-{n.upper()}\\b"},
               "action": {"reply": {"note": f"note-{n}"}}}
              for n in ("hi1", "hi2", "hi3", "lo1", "lo2", "urgent_path", "routine_path", "after_flaky")]
    return rules


# ── the wide stress graph: engine-free, so it measures the runner and the transport ─────────

def wide_yaml(layers: int = 10, width: int = 12) -> tuple[str, int]:
    """``layers`` x ``width`` merge nodes; every node of layer k depends on two nodes of layer k-1,
    plus one seed and one sink. Returns the YAML and the node count."""
    g: list[dict[str, Any]] = [
        {"id": "seed", "type": "code", "language": "python3", "depends_on": [],
         "source": "def main():\n    return {'v': 1}\n", "outputs": ["v"]},
    ]
    prev = ["seed"]
    for k in range(layers):
        cur = []
        for j in range(width):
            nid = f"n{k:02d}_{j:02d}"
            deps = sorted({prev[j % len(prev)], prev[(j + 1) % len(prev)]})
            sel = [f"{d}.v" if d == "seed" else f"{d}.out" for d in deps]
            g.append({"id": nid, "type": "merge", "depends_on": deps, "strategy": "first_non_empty",
                      "inputs": sel, "output": "out"})
            cur.append(nid)
        prev = cur
    g.append({"id": "sink", "type": "merge", "depends_on": prev, "strategy": "concat_list",
              "inputs": [f"{p}.out" for p in prev], "output": "all"})
    text = _dump({"awp": "1.1.0", "workflow": {"name": "wide_stress", "description": "wide stress"},
                  "orchestration": {"engine": "dag", "graph": g}})
    return text, len(g)
