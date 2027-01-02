"""Node resources: deny by default, enforced by the MCP filter in front of the real OS servers.

The last test spawns the real `claude` CLI and is opt-in (CORVIN_E2E_REAL_CLAUDE=1, it costs tokens).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

from corvin_workflows import node_resources as nr
from corvin_workflows.storage import WorkflowDoc
from corvin_workflows.validator import WorkflowInvalid, validate


def _doc(*nodes):
    return WorkflowDoc.from_dict({"awp": "1.0.0", "workflow": {"name": "res", "description": "d"},
                                  "orchestration": {"engine": "dag", "graph": list(nodes)}})


def _agent(nid, deps=(), **extra):
    return {"id": nid, "type": "agent", "agent": "assistant", "depends_on": list(deps), **extra}


def test_valid_grants_pass():
    validate(_doc(_agent("a", resources=["web"]), _agent("b", ["a"], resources=["data", "forge"])))


@pytest.mark.parametrize("nodes, words", [
    ([_agent("a", resources=["shell"])], "unknown resource"),
    ([_agent("a", resources="data")], "must be a list"),
    ([{"id": "a", "type": "approval", "depends_on": [], "resources": ["data"]}], "only agent and fan_out"),
    ([_agent("a", resources=["web", "data"])], "private data"),
    ([_agent("a", resources=["knowledge"]), _agent("b", ["a"]), _agent("c", ["b"], resources=["web"])], "private data"),
    ([_agent("a", tools=["gmail"]), _agent("b", ["a"], resources=["web"])], "private data"),
    ([_agent("a", resources=["web"], skills=["s"])], "private data"),
    ([_agent("a", skills=["s"]), _agent("b", ["a"], resources=["web"])], "private data"),
    ([{"id": "a", "type": "peer_agent", "depends_on": [], "endpoint_id": "e", "agent_id": "r", "instruction": "x"},
      _agent("b", ["a"], resources=["web"])], "private data"),
])
def test_invalid_grants_are_refused(nodes, words):
    with pytest.raises(WorkflowInvalid, match=words):
        validate(_doc(*nodes))


def test_nothing_declared_grants_nothing():
    assert nr.spec_of(_agent("a")) == {}
    assert nr.grant({}, "_default") == ({}, [])


def test_grant_lists_exactly_the_declared_tools():
    servers, allowed = nr.grant({"resources": ["data", "storage"]}, "_default")
    assert set(servers) == {"forge"}
    assert allowed == ["mcp__forge__assistant_files", "mcp__forge__assistant_sheet", "mcp__forge__datasource_query"]


def test_filter_in_front_of_the_real_forge_server(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    servers, _ = nr.grant({"resources": ["forge"]}, "_default")
    cfg = servers["forge"]
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "datasource_query", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "forge_exec", "arguments": {"name": "assistant.someone_elses", "input": {}}}},
    ]
    proc = subprocess.run([cfg["command"], *cfg["args"]], input="".join(json.dumps(r) + "\n" for r in requests),
                          capture_output=True, text=True, timeout=60, env={**os.environ, **cfg["env"]})
    replies = {m["id"]: m for m in map(json.loads, proc.stdout.splitlines()) if "id" in m}
    assert {t["name"] for t in replies[2]["result"]["tools"]} == {"forge_tool", "forge_exec"}, proc.stderr
    assert "not granted" in replies[3]["error"]["message"]
    assert "created itself" in replies[4]["error"]["message"]


def test_a_step_never_replaces_a_tool_or_reaches_another_registry():
    from corvin_workflows.mcp_filter import check_call

    allowed = {"forge_tool", "forge_exec"}
    assert "overwrite" in check_call({"name": "forge_tool", "arguments": {"name": "x", "overwrite": True}}, allowed, set())
    call = {"name": "forge_tool", "arguments": {"name": "x", "scope": "user"}}
    assert check_call(call, allowed, set()) is None and "scope" not in call["arguments"]
    assert check_call({"name": "forge_exec", "arguments": {"name": "x"}}, allowed, {"x"}) is None


def test_only_declared_builtin_tools_reach_the_cli(monkeypatch):
    """Found by review: an operator's bypassPermissions default gave every step RemoteTrigger, CronCreate and more."""
    import corvin_workflows.engines_claude as ec
    from corvin_workflows.engines import EngineCall

    seen = []
    monkeypatch.setattr(ec, "_pre_spawn_refusal", lambda p, t: seen.append(p) or None)
    monkeypatch.setattr(ec, "_worker_spawn_env", lambda t: {})
    monkeypatch.setattr(ec.shutil, "which", lambda n: "/bin/claude")
    monkeypatch.setattr(nr, "skill_text", lambda names, t: "SKILL BODY" if names else "")

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"a": 1}', "")
    monkeypatch.setattr(ec.subprocess, "run", run)
    for resources, skills, tools in (([], [], ""), (["web"], [], "WebSearch,WebFetch"), ([], ["s"], "")):
        seen.clear()
        spec = {k: v for k, v in (("resources", resources), ("skills", skills)) if v}
        ec.ClaudeCliEngine(tenant_id="_default").spawn(
            EngineCall(agent="a", instructions="x", metadata={"node_id": "n", "node_type": "agent", "resources": spec}))
        prompt, cmd = seen
        assert cmd[cmd.index("--tools") + 1] == tools
        assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
        assert ("SKILL BODY" in prompt) == bool(skills)  # the gates judge skill text too


@pytest.mark.skipif(os.environ.get("CORVIN_E2E_REAL_CLAUDE") != "1" or not shutil.which("claude"),
                    reason="spawns the real claude CLI; set CORVIN_E2E_REAL_CLAUDE=1")
def test_real_steps_forge_a_tool_and_a_skill(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    from corvin_workflows.engines_claude import ClaudeCliEngine
    from corvin_workflows.runner import DAGRunner

    doc = _doc(
        _agent("calc", resources=["forge"], instructions=(
            "Use forge_exec to run Python that computes sum(i*i for i in range(1, 1001)). "
            "Then forge a tool named assistant.square_sum that takes n and returns that sum. "
            "Return JSON with fields total (integer) and forged (tool name).")),
        _agent("learn", ["calc"], resources=["skills"], instructions=(
            "Create a skill named assistant.square_sum_howto (scope session) that says in two sentences how to "
            "compute a sum of squares. Return JSON with field skill (its name).")),
    )
    run = DAGRunner(doc, engine=ClaudeCliEngine(tenant_id="_default"), tenant_id="_default").run({})
    assert run.state == "complete", {k: v.error for k, v in run.nodes.items()}
    assert run.final_state["calc"]["total"] == 333833500
    names = [p.name for p in tmp_path.rglob("*") if "square_sum" in p.name]
    assert any("howto" in n for n in names) and any("howto" not in n for n in names), names


@pytest.mark.skipif(os.environ.get("CORVIN_E2E_REAL_CLAUDE") != "1" or not shutil.which("claude"),
                    reason="spawns the real claude CLI; set CORVIN_E2E_REAL_CLAUDE=1")
def test_real_steps_reach_knowledge_data_and_web(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    from corvin_workflows.engines_claude import ClaudeCliEngine
    from corvin_workflows.runner import DAGRunner

    doc = _doc(
        _agent("os_data", resources=["knowledge", "data"], instructions=(
            "Call rag_query with query 'test', then datasource_query with name 'nope' and sql 'select 1'. "
            "Both may answer with nothing or an error - that is the result to report, it does not block you. "
            "Return JSON with fields rag_called (boolean) and datasource_error (the error code returned).")),
        _agent("index", resources=["web"], instructions=(
            "Find the most recent closing level of the S&P 500 on the public web. Return JSON with fields "
            "close (number), date (YYYY-MM-DD) and source (URL).")),
    )
    run = DAGRunner(doc, engine=ClaudeCliEngine(tenant_id="_default"), tenant_id="_default").run({})
    print("FINAL", json.dumps({k: run.final_state.get(k) for k in ("os_data", "index")}, default=str)[:800])
    assert run.state == "complete", {k: v.error for k, v in run.nodes.items()}
    assert run.final_state["os_data"]["datasource_error"] == "unknown_connection"
    assert 1000 < float(run.final_state["index"]["close"]) < 20000
