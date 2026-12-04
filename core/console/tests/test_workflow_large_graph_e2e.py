"""E2E: large workflows (28 and 122 nodes) are discovered and run smoothly on every surface.

Real entry points only:

* console — a real uvicorn server, a real session, HTTP create / list / run (SSE) / resume / history,
* CLI — ``python -m corvin_workflows`` as a subprocess against the same sandboxed tenant,
* MCP — ``python -m corvin_orchestration.mcp_server`` spoken to over stdio JSON-RPC.

Each agent node spawns a real ``claude`` subprocess through the unchanged production engine; the
binary first on ``PATH`` is the recording shim (``dag_adv_shim``), which answers from a rules file.
Only the LLM's answer is given — the runner, the validators, the gates, the checkpoint store, the
audit chain and the transports are the production ones. Everything runs in a sandboxed
``CORVIN_HOME``; nothing touches the live install.

Run: .venv/bin/python -m pytest -q -o addopts="" -p no:cacheprovider core/console/tests/test_workflow_large_graph_e2e.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
_SHARED = _REPO / "corvin_operator" / "bridges" / "shared"
for _p in (str(_HERE), str(_SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dag_adv_shim as ds  # noqa: E402
import large_workflow_fixture as fx  # noqa: E402
from dag_adv_console import live_sandbox, module_console  # noqa: E402,F401

BASE = "/v1/console/workflows"


# ── helpers ──────────────────────────────────────────────────────────────────

@pytest.fixture
def shim(tmp_path, monkeypatch):
    s = ds.install(tmp_path, monkeypatch, mode="canned")
    s.set_rules(fx.shim_rules())
    return s


@pytest.fixture(autouse=True)
def _outbox(tmp_path, monkeypatch):
    # answer / deliver / ask_human write a bridge outbox: never the live one
    monkeypatch.setenv("ADAPTER_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.delenv("CORVIN_CHANNEL_ID", raising=False)


def _wait(pred, timeout=60.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def _stream_in_thread(client, wid, events):
    def go():
        with client.stream("POST", f"{BASE}/{wid}/runs", json={"inputs": {}, "dry_run": False}) as r:
            events.append(("status", r.status_code, r.headers.get("X-Run-Id")))
            for line in r.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
                    if events[-1].get("type") in ("run_completed", "error"):
                        return
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


_TERMINAL = {"node_completed": "completed", "node_failed": "failed", "node_skipped": "skipped"}


def _terminal_by_node(events) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for e in events:
        if isinstance(e, dict) and e.get("type") in _TERMINAL and e.get("node_id"):
            out.setdefault(e["node_id"], []).append(_TERMINAL[e["type"]])
    return out


def _assert_oracle(by_node: dict[str, list[str]], expected: dict[str, str]) -> None:
    dup = {n: s for n, s in by_node.items() if len(s) != 1}
    assert not dup, f"a node reached more than one terminal state: {dup}"
    got = {n: s[0] for n, s in by_node.items()}
    missing = sorted(set(expected) - set(got))
    assert not missing, f"nodes that never reached a terminal state: {missing}"
    wrong = {n: (got[n], expected[n]) for n in expected if got[n] != expected[n]}
    assert not wrong, f"node status (got, expected): {wrong}"
    extra = sorted(set(got) - set(expected))
    assert not extra, f"unknown nodes in the event stream: {extra}"


_RESULT_STATUS = {"success": "completed", "failed": "failed", "skipped": "skipped"}


def _assert_result_nodes(nodes: dict) -> None:
    got = {nid: _RESULT_STATUS.get(v["status"], v["status"]) for nid, v in nodes.items()}
    wrong = {k: (got.get(k), v) for k, v in fx.EXPECTED.items() if got.get(k) != v}
    assert not wrong and set(got) == set(fx.EXPECTED), wrong or sorted(set(got) ^ set(fx.EXPECTED))


def _subprocess_env(home: Path, tid: str, shim: ds.Shim, outbox: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "CORVIN_HOME": str(home.parents[1]) if home.name == tid and home.parent.name == "tenants" else str(home),
        "CORVIN_TENANT_ID": tid,
        "ADAPTER_OUTBOX": str(outbox),
        "PATH": f"{shim.bindir}{os.pathsep}{env.get('PATH', '')}",
        "PYTHONPATH": os.pathsep.join(str(_REPO / p) for p in (
            "core/orchestration", "core/workflows", "core/console",
            "corvin_operator/bridges/shared", "corvin_operator/forge", ".")),
    })
    env.pop("CORVIN_CHANNEL_ID", None)
    return env


# ── 1. console: discovery + a 28-node run with a pause and a resume ───────────

def test_console_discovers_and_runs_a_28_node_workflow_end_to_end(tmp_path, shim):
    text = fx.large_yaml()
    assert len(fx.large_graph()) >= 20
    with live_sandbox(tmp_path) as (client, home, tid):
        # create through the API, exactly as the editor does
        r = client.post(BASE, json={"id": fx.WID, "title": "Large pipeline", "yaml": text})
        assert r.status_code == 200, r.text

        # discovery: the list, the detail and the YAML all see it
        listing = client.get(BASE).json()
        assert fx.WID in [w["id"] for w in listing["workflows"]], listing
        assert client.get(f"{BASE}/{fx.WID}").status_code == 200
        stored = client.get(f"{BASE}/{fx.WID}/yaml").json()["yaml"]
        assert "MARK-INTAKE" in stored

        events: list = []
        t0 = time.time()
        th = _stream_in_thread(client, fx.WID, events)
        _wait(lambda: events, what="stream start")
        assert events[0][1] == 200, events[0]
        rid = events[0][2]
        assert rid

        def paused():
            run = client.get(f"{BASE}/{fx.WID}/runs/{rid}").json()["run"]
            return run.get("status") == "paused" and (run.get("awaiting") or {}).get("node_id") == "ask"
        _wait(paused, what="pause at ask")
        # the SSE stream tails the run log: wait until it has delivered the pause too
        _wait(lambda: any(isinstance(e, dict) and e.get("type") == "run_paused" for e in events),
              what="run_paused on the stream")
        before = _terminal_by_node(events[1:])
        _assert_oracle(before, fx.EXPECTED_BEFORE_PAUSE)

        r = client.post(f"{BASE}/{fx.WID}/runs/{rid}/resume", json={"reply": "yes"})
        assert r.status_code == 200, r.text
        th.join(60)
        assert not th.is_alive(), "the stream never ended after the resume"
        elapsed = time.time() - t0

        assert events[-1]["type"] == "run_completed", events[-3:]
        assert events[-1]["ok"] is True, events[-1]
        _assert_oracle(_terminal_by_node(events[1:]), fx.EXPECTED)

        c3 = [e for e in events[1:] if e.get("node_id") == "c3" and e["type"] == "node_completed"][0]
        assert json.loads(c3["output"])["n"] == fx.EXPECTED_C3
        join = [e for e in events[1:] if e.get("node_id") == "join" and e["type"] == "node_completed"][0]
        report = json.loads(join["output"])["report"]
        assert "note-hi3" in report and "note-urgent_path" in report, report
        assert "note-lo2" not in json.dumps(report) and "note-routine_path" not in json.dumps(report)

        # one real CLI spawn per engine call, none for a skipped branch
        prompts = [row["prompt"] for row in shim.nodes()]
        assert len(prompts) == fx.EXPECTED_ENGINE_CALLS, len(prompts)
        for dead in ("MARK-LO1", "MARK-LO2", "MARK-ROUTINE_PATH", "MARK-AFTER_FLAKY"):
            assert not any(dead in p for p in prompts), dead

        # run history: the run is listed, complete, with the whole log
        runs = client.get(f"{BASE}/{fx.WID}/runs").json()
        assert rid in [x.get("rid") for x in runs["runs"]], runs
        run = client.get(f"{BASE}/{fx.WID}/runs/{rid}").json()
        assert run["run"]["status"] == "complete" and run["run"]["ok"] is True
        assert len(run["events"]) == len(events) - 1
        # smooth: 28 nodes with 17 spawns finish well inside a minute on the shim
        assert elapsed < 60, f"the large run took {elapsed:.1f}s"


# ── 2. console: a 122-node engine-free graph completes, every node once ──────

def test_console_runs_a_122_node_wide_graph_without_an_engine(tmp_path):
    text, n_nodes = fx.wide_yaml()
    assert n_nodes >= 100
    with live_sandbox(tmp_path) as (client, home, tid):
        assert client.post(BASE, json={"id": "wide", "yaml": text}).status_code == 200
        assert "wide" in [w["id"] for w in client.get(BASE).json()["workflows"]]
        events: list = []
        t0 = time.time()
        th = _stream_in_thread(client, "wide", events)
        th.join(120)
        assert not th.is_alive(), "the wide run did not finish in 120 s"
        elapsed = time.time() - t0
        assert events[-1]["type"] == "run_completed" and events[-1]["ok"] is True, events[-3:]
        by_node = _terminal_by_node(events[1:])
        assert len(by_node) == n_nodes
        assert all(v == ["completed"] for v in by_node.values()), {k: v for k, v in by_node.items() if v != ["completed"]}
        sink = [e for e in events[1:] if e.get("node_id") == "sink" and e["type"] == "node_completed"][0]
        assert json.loads(sink["output"])["all"] == [1] * 12
        assert elapsed < 60, f"122 engine-free nodes took {elapsed:.1f}s"


# ── 3. CLI: the console's workflow is listed, validated and run from the shell ─

def test_cli_discovers_validates_runs_and_resumes_the_console_workflow(tmp_path, shim):
    with live_sandbox(tmp_path) as (client, home, tid):
        assert client.post(BASE, json={"id": fx.WID, "yaml": fx.large_yaml()}).status_code == 200
        from forge import paths as fp
        corvin_home = Path(fp.corvin_home()) if hasattr(fp, "corvin_home") else Path(os.environ["CORVIN_HOME"])
        env = _subprocess_env(corvin_home, tid, shim, tmp_path / "outbox")
        env["CORVIN_HOME"] = os.environ["CORVIN_HOME"]
        env["XDG_CONFIG_HOME"] = os.environ.get("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        # as the scheduler spawns it: the run belongs to a chat, so `chat_id: auto` resolves
        env["CORVIN_CHANNEL_ID"] = "discord:e2e-cli-chat"

        def cli(*args, timeout=180):
            return subprocess.run([sys.executable, "-m", "corvin_workflows", *args], env=env,
                                  capture_output=True, text=True, timeout=timeout, cwd=str(tmp_path))

        ls = cli("list")
        assert ls.returncode == 0, ls.stderr
        assert fx.WID in ls.stdout, f"`list` does not show the tenant's workflow:\n{ls.stdout}"

        v = cli("validate", fx.WID)
        assert v.returncode == 0, v.stdout + v.stderr

        run = cli("run", fx.WID, "--format", "json")
        assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
        out = json.loads(run.stdout)
        assert out["state"] == "paused", out.get("state")
        rid = out["run_id"]

        res = cli("resume", rid, "yes", "--format", "json")
        assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-2000:]
        final = json.loads(res.stdout)
        assert final["state"] == "complete", final.get("state")
        # the resumed result covers the WHOLE run, including the nodes that finished before the pause
        _assert_result_nodes(final["nodes"])
        assert final["state"] == "complete" and final.get("status", "complete") == "complete"


# ── 4. MCP: workflow_run → workflow_list_paused → workflow_resume over stdio ───

def _mcp(env, cwd, calls: list[tuple[str, dict]], timeout=300) -> list[dict]:
    msgs = [{"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    msgs += [{"jsonrpc": "2.0", "id": i + 1, "method": "tools/call", "params": {"name": n, "arguments": a}}
             for i, (n, a) in enumerate(calls)]
    p = subprocess.run([sys.executable, "-m", "corvin_orchestration.mcp_server"],
                       input="".join(json.dumps(m) + "\n" for m in msgs),
                       capture_output=True, text=True, env=env, timeout=timeout, cwd=str(cwd))
    out = {}
    for line in p.stdout.splitlines():
        if line.startswith("{"):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "id" in m:
                out[m["id"]] = m
    assert len(out) == len(calls) + 1, (p.returncode, p.stdout[-1500:], p.stderr[-1500:])
    return [out[i + 1] for i in range(len(calls))]


def _payload(resp: dict) -> dict:
    assert "result" in resp, resp
    return json.loads(resp["result"]["content"][0]["text"])


def test_mcp_discovers_runs_and_resumes_the_console_workflow(tmp_path, shim):
    with live_sandbox(tmp_path) as (client, home, tid):
        assert client.post(BASE, json={"id": fx.WID, "yaml": fx.large_yaml()}).status_code == 200
        env = _subprocess_env(Path(os.environ["CORVIN_HOME"]), tid, shim, tmp_path / "outbox")
        env["CORVIN_HOME"] = os.environ["CORVIN_HOME"]
        env["XDG_CONFIG_HOME"] = os.environ.get("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

        # the chat the bridge spawned this tool server for: `chat_id: auto` resolves to it, and only
        # this chat may answer the question
        env["CORVIN_CHANNEL_ID"] = "discord:e2e-large-chat"

        [run] = _mcp(env, tmp_path, [("workflow_run", {"workflow_id": fx.WID, "budget_s": 300})])
        p = _payload(run)
        assert p.get("status") == "paused" and p.get("paused_at_node") == "ask", p
        rid = p.get("run_id")
        assert rid, p
        asked = [json.loads(f.read_text()) for f in (tmp_path / "outbox").glob("*.json")]
        assert any(m.get("chat_id") == "e2e-large-chat" for m in asked), asked

        listed, resumed = _mcp(env, tmp_path, [
            ("workflow_list_paused", {}),
            ("workflow_resume", {"run_id": rid, "reply": "yes", "budget_s": 300}),
        ])
        lp = _payload(listed)
        assert rid in json.dumps(lp), lp
        final = _payload(resumed)
        assert final.get("status") == "complete", final
        _assert_result_nodes(final["nodes"])

        # a run that is not paused is refused before anything is charged or started
        [bogus] = _mcp(env, tmp_path, [("workflow_resume", {"run_id": "deadbeef00000000", "reply": "yes"})])
        assert "error" in bogus and "no paused run" in bogus["error"]["message"], bogus


# ── 5. scheduler: a scheduled run resolves the SCHEDULING tenant's workflow ───

def test_scheduler_runs_the_scheduling_tenants_large_workflow(tmp_path, shim, monkeypatch):
    """The scheduler spawns ``corvin_workflows run`` for the tenant that owns the schedule: a
    122-node workflow that exists only for tenant ``acme`` runs to completion and its report
    reaches the outbox (it used to resolve ``_default`` and fail "not found")."""
    text, n_nodes = fx.wide_yaml()
    with live_sandbox(tmp_path) as (client, home, tid):
        from forge import paths as fp
        d = fp.tenant_home("acme") / "workflows"
        d.mkdir(parents=True, exist_ok=True)
        (d / "acme_wide.awp.yaml").write_text(text, encoding="utf-8")
        assert not (fp.tenant_home(tid) / "workflows" / "acme_wide.awp.yaml").exists()

        import scheduler
        outbox = tmp_path / "outbox"
        monkeypatch.setenv("ADAPTER_OUTBOX", str(outbox))
        monkeypatch.setenv("PATH", f"{shim.bindir}{os.pathsep}{os.environ['PATH']}")
        item = {"id": "sched-large", "tenant_id": "acme", "workflow_name": "acme_wide",
                "workflow_inputs": {}, "channel": "discord", "chat_id": "e2e-sched"}
        assert scheduler._run_workflow_to_outbox(item, now=time.time()) is True
        reports = [json.loads(f.read_text()) for f in outbox.glob("sched_wf_sched-large_*.json")]
        assert len(reports) == 1, [f.name for f in outbox.iterdir()]
        assert reports[0]["exit_code"] == 0, reports[0]["text"][-800:]
        assert "not found" not in reports[0]["text"]
        # the CLI run is on the tenant's audit chain now
        from forge.paths import tenant_audit_chain
        chain = Path(tenant_audit_chain("acme")).read_text(encoding="utf-8")
        assert '"workflow.run.terminal"' in chain or "workflow.run.terminal" in chain
