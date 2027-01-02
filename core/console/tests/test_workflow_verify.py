"""The Verify job over HTTP: start, follow, apply a repair, refuse a second one, stop. Model calls are scripted."""
from __future__ import annotations

import json
import threading
import time

from test_workflow_composer import audit_records, make_workflow, sandbox  # noqa: E402

BASE = "/v1/console/workflows/wf1"
GOOD = """awp: "1.0.0"
workflow:
  name: demo
  description: a report about the topic
orchestration:
  engine: dag
  graph:
    - id: collect
      type: agent
      agent: assistant
      depends_on: []
      resources: [web]
      returns: [rows]
      instructions: Collect rows about the topic.
    - id: report
      type: agent
      agent: assistant
      depends_on: [collect]
      resources: []
      returns: [report]
      instructions: Write a report from rows.
"""
BAD = GOOD.replace("returns: [rows]", "returns: [prices]")


def _script(monkeypatch):
    """Inside ``sandbox()``: it re-imports the console modules, so an earlier patch would miss them (and spend tokens)."""
    import corvin_console.routes.workflow_dag_run as dag
    import corvin_console.routes.workflow_verify as verify
    import corvin_console.routes.workflows as wf
    from corvin_workflows.engines import StubEngine

    hold = threading.Event()
    hold.set()

    def model(prompt, timeout_s=180):
        hold.wait(20)
        if "Based on this conversation" in prompt:
            assert "FINDINGS of a real check" in prompt and "did not deliver prices" in prompt
            return GOOD
        found = []
        if '"extra_step"' in prompt:
            found.append({"step": "extra_step", "problem": "planted", "quote": '"id": "extra_step"'})
        if "48,213.7 million" in prompt:
            found.append({"step": "report", "problem": "made up", "quote": "48,213.7 million"})
        return json.dumps({"findings": found})

    monkeypatch.setattr(wf, "_run_claude_for_design", model)
    monkeypatch.setattr(wf._spawn_gates, "check_console_spawn_or_refusal", lambda *a, **k: None)
    monkeypatch.setattr(dag, "ENGINE_FACTORY",
                        lambda tid, graph: StubEngine(default=lambda c: {"rows": ["a"], "report": "one row: a"}))
    verify._JOBS.clear()
    return hold


def _wait(client):
    for _ in range(1200):
        state = client.get(f"{BASE}/verify").json()
        if not state["running"]:
            return state
        time.sleep(0.05)
    raise AssertionError(f"the job never ended: {state}")


def test_verify_repairs_applies_and_makes_the_synthetic_check_pass(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        scripted = _script(monkeypatch)
        wf_dir = make_workflow(tid, "wf1", BAD, phase="detailing")
        c = new_client()
        assert c.post(f"{BASE}/verify").status_code == 202
        state = _wait(c)
        assert state["error"] is None and state["current"] is True
        result = state["result"]
        assert result["verified"] and result["changed"] and len(result["rounds"]) == 2
        assert result["previous_yaml"] == BAD and "collect: web" in result["access"]
        assert "      returns:\n        - rows" in (wf_dir / "wf1.awp.yaml").read_text(encoding="utf-8")
        ready = c.get(f"{BASE}/readiness").json()
        assert ready["ready"] is True, ready["signals"]  # replays the trial's real outputs
        done = [r["details"] for r in audit_records(tid) if r["details"].get("action") == "workflow.verified"]
        assert done[-1]["trigger"] == "verified"
        # an edit afterwards makes the result stale
        assert c.put(f"{BASE}/yaml", json={"yaml": GOOD}).status_code == 200
        assert c.get(f"{BASE}/verify").json()["current"] is False


def test_an_edit_during_the_check_is_never_overwritten(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        scripted = _script(monkeypatch)
        wf_dir = make_workflow(tid, "wf1", BAD, phase="detailing")
        c = new_client()
        scripted.clear()
        assert c.post(f"{BASE}/verify").status_code == 202
        mine = GOOD.replace("Write a report", "Write MY report")
        assert c.put(f"{BASE}/yaml", json={"yaml": mine}).status_code == 200
        scripted.set()
        state = _wait(c)
        assert (wf_dir / "wf1.awp.yaml").read_text(encoding="utf-8").strip() == mine.strip()
        assert state["result"]["verified"] is False and "edited during the check" in state["result"]["reason"]


def test_one_check_at_a_time_and_stop_leaves_the_workflow_alone(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        scripted = _script(monkeypatch)
        wf_dir = make_workflow(tid, "wf1", BAD, phase="detailing")
        c = new_client()
        scripted.clear()
        assert c.post(f"{BASE}/verify").status_code == 202
        assert c.post(f"{BASE}/verify").status_code == 409
        assert c.post(f"{BASE}/verify/cancel").status_code == 200
        scripted.set()
        state = _wait(c)
        assert "Stopped" in state["error"] and state["result"] is None
        assert (wf_dir / "wf1.awp.yaml").read_text(encoding="utf-8") == BAD
        assert c.post(f"{BASE}/verify/cancel").status_code == 409


def test_an_unproven_repair_is_only_proposed(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        _script(monkeypatch)
        import corvin_console.routes.workflows as wf
        scripted_model = wf._run_claude_for_design
        monkeypatch.setattr(wf, "_run_claude_for_design",
                            lambda p, t=180: scripted_model(p, t) if "Based on" in p else "no idea")
        wf_dir = make_workflow(tid, "wf1", BAD, phase="detailing")
        c = new_client()
        assert c.post(f"{BASE}/verify").status_code == 202
        result = _wait(c)["result"]
        assert not result["verified"] and not result["changed"] and "- rows" in result["proposed_yaml"]
        assert (wf_dir / "wf1.awp.yaml").read_text(encoding="utf-8") == BAD


def test_deleting_the_workflow_ends_its_check_and_leaves_no_ghost(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        scripted = _script(monkeypatch)
        import corvin_console.routes.workflow_verify as verify
        wf_dir = make_workflow(tid, "wf1", GOOD, phase="detailing")
        c = new_client()
        scripted.clear()
        assert c.post(f"{BASE}/verify").status_code == 202
        assert c.delete(BASE).status_code == 200
        scripted.set()
        for _ in range(400):
            if not verify._JOBS[tid]["running"]:
                break
            time.sleep(0.05)
        assert not verify._JOBS[tid]["running"] and not (wf_dir / "wf1.meta.json").exists()


def test_an_empty_workflow_and_a_missing_session_are_refused(tmp_path, monkeypatch):
    with sandbox(tmp_path) as (app, home, tid, new_client):
        scripted = _script(monkeypatch)
        from fastapi.testclient import TestClient

        make_workflow(tid, "wf1")
        assert new_client().post(f"{BASE}/verify").status_code == 409
        assert TestClient(app, raise_server_exceptions=False).get(f"{BASE}/verify").status_code == 401
