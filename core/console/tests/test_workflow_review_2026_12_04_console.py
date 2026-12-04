"""Regression tests for the 2026-12-04 review of the console's Workflows HTTP surface.

Every test drives the real HTTP API of one shared sandboxed console (uvicorn over a socket,
``dag_adv_console``). The worker spawn and the pre-spawn gates are replaced in-process where a
test is about run control, not about what a node computes - no ``claude`` is started and no
compute unit is charged.

  1  cancel stops a run of the legacy executor before its next node; 409 when nothing listens
  2  workflows_concurrent holds under concurrent starts; a refused start frees its reservation
  3  a non-mapping root / orchestration is refused; a pre-loop crash ends the run as failed
  4  an import collision on a 64-character name still yields an addressable id
  5  a YAML without a meta is listed, opened, and adopted
  6  a YAML save no longer reverts an acceptance case saved meanwhile
  7  the legacy executor sends keep-alives and a heartbeat; the stale check honours it
  8  POST /resume answers before the rest of the DAG has run
"""
from __future__ import annotations

import json
import threading
import time

import httpx
import yaml

from dag_adv_console import live_sandbox, module_console  # noqa: F401  (module-scoped console)

BASE = "/v1/console/workflows"


def _wf():
    from corvin_console.routes import workflows as w
    return w


def _chain(n: int, name: str, typ: str = "agent") -> str:
    graph = []
    for i in range(n):
        node = {"id": f"n{i}", "type": typ, "agent": "worker", "instructions": f"step {i}"}
        if i:
            node["depends_on"] = [f"n{i - 1}"]
        graph.append(node)
    return yaml.safe_dump({"awp": "1.0.0", "workflow": {"name": name, "description": "review fixture"},
                           "orchestration": {"engine": "dag", "graph": graph}}, sort_keys=False)


def _quiet_run_control(monkeypatch, *, spawn_s: float = 0.0, spawned: list | None = None) -> None:
    """No CLI, no gate classifier, no compute charge: the tests below are about run control."""
    w = _wf()
    import corvin_console.routes.compute as comp

    def fake_spawn(node, prompt, mcp, tid, wid, rid):
        if spawned is not None:
            spawned.append(node["id"])
        time.sleep(spawn_s)
        return "ok " + node["id"], {}

    monkeypatch.setattr(w, "_spawn_node", fake_spawn)
    monkeypatch.setattr(w._spawn_gates, "check_console_spawn_or_refusal", lambda *a, **k: None)
    monkeypatch.setattr(comp, "require_compute_run", lambda *a, **k: None)


def _stream(client, wid: str, *, on_event=None, raw: list | None = None) -> tuple[str, list[dict]]:
    events: list[dict] = []
    with client.stream("POST", f"{BASE}/{wid}/runs", json={"inputs": {}}, timeout=60) as r:
        assert r.status_code == 200, r.read()
        rid = r.headers["x-run-id"]
        for line in r.iter_lines():
            if raw is not None:
                raw.append(line)
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                events.append(ev)
                if on_event:
                    on_event(rid, ev)
                if ev.get("type") in ("run_completed", "error"):
                    break
    return rid, events


def _runs_dir(tid: str, wid: str):
    from forge import paths as fp
    return fp.tenant_home(tid) / "workflows" / wid / "runs"


def _wf_dir(tid: str):
    from forge import paths as fp
    d = fp.tenant_home(tid) / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _wait(pred, what: str, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


# ── 1 ─────────────────────────────────────────────────────────────────────────

def test_cancel_stops_a_legacy_run_before_its_next_node(monkeypatch):
    spawned: list = []
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch, spawn_s=0.3, spawned=spawned)
        assert client.post(BASE, json={"id": "big", "yaml": _chain(6, "big")}).status_code == 200
        answers: dict = {}

        def on_event(rid, ev):
            if ev.get("type") == "node_completed" and not answers:
                r = client.post(f"{BASE}/big/runs/{rid}/cancel")
                answers["cancel"] = (r.status_code, r.json())

        rid, events = _stream(client, "big", on_event=on_event)
        assert answers["cancel"] == (200, {"ok": True, "status": "stopping"})
        # before the fix every remaining paid node ran and the run ended ok
        assert events[-1] == {**events[-1], "type": "run_completed", "ok": False, "error": "cancelled"}
        assert len(spawned) <= 2 and "n5" not in spawned, spawned
        run = client.get(f"{BASE}/big/runs/{rid}").json()["run"]
        assert run["status"] == "failed" and run["error"] == "cancelled"
        # the slot is free again: the cancel registration did not outlive the run
        assert not _wf()._dag_run.is_active(tid, "big", rid)


def test_cancel_of_a_running_record_without_an_executor_is_409_not_stopping():
    with live_sandbox() as (client, home, tid):
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(2, "w1")}).status_code == 200
        d = _runs_dir(tid, "w1")
        d.mkdir(parents=True, exist_ok=True)
        rid = "ab" * 8
        (d / f"{rid}.meta.json").write_text(json.dumps(
            {"rid": rid, "wid": "w1", "status": "running", "started_at": time.time()}), encoding="utf-8")
        r = client.post(f"{BASE}/w1/runs/{rid}/cancel")
        assert r.status_code == 409, r.text


# ── 2 ─────────────────────────────────────────────────────────────────────────

def test_concurrent_starts_cannot_overrun_the_workflows_concurrent_cap(monkeypatch):
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch, spawn_s=1.0)
        assert _wf()._lic_get_limit("workflows_concurrent") == 1
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(2, "w1")}).status_code == 200
        statuses: list[int] = []
        lock = threading.Lock()

        def go():
            with httpx.Client(base_url=str(client.base_url), cookies=client.cookies,
                              headers=client.headers, timeout=60) as c:
                with c.stream("POST", f"{BASE}/w1/runs", json={"inputs": {}}) as s:
                    with lock:
                        statuses.append(s.status_code)
                    s.read()

        threads = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        # before the fix: [200, 200, 200, 200] at a limit of 1
        assert sorted(statuses) == [200, 402, 402, 402], statuses
        # the slot is released when the run ends
        _, events = _stream(client, "w1")
        assert events[-1]["type"] == "run_completed" and events[-1]["ok"] is True


def test_a_start_refused_after_its_reservation_leaves_no_running_record(monkeypatch):
    from fastapi import HTTPException

    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch)
        import corvin_console.routes.compute as comp

        def refuse(*a, **k):
            raise HTTPException(402, "daily compute used up")

        monkeypatch.setattr(comp, "require_compute_run", refuse)
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(2, "w1")}).status_code == 200
        assert client.post(f"{BASE}/w1/runs", json={"inputs": {}}).status_code == 402
        assert client.get(f"{BASE}/w1/runs").json()["runs"] == []
        monkeypatch.setattr(comp, "require_compute_run", lambda *a, **k: None)
        _, events = _stream(client, "w1")
        assert events[-1]["ok"] is True


# ── 3 ─────────────────────────────────────────────────────────────────────────

def test_a_non_mapping_document_is_refused_and_never_locks_the_tenant_out(monkeypatch):
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch)
        assert client.post(BASE, json={"id": "w1"}).status_code == 200
        for bad in ('awp: "1.0.0"\norchestration: null\n', "- just\n- a list\n", 'orchestration: "dag"\n'):
            r = client.put(f"{BASE}/w1/yaml", json={"yaml": bad})
            assert r.status_code == 400, (bad, r.status_code, r.text)
        # the same document written past the editor (git, a copy) is refused by the run route
        (_wf_dir(tid) / "w1.awp.yaml").write_text("- just\n- a list\n", encoding="utf-8")
        assert client.post(f"{BASE}/w1/runs", json={"inputs": {}}).status_code == 400
        (_wf_dir(tid) / "w1.awp.yaml").write_text('awp: "1.0.0"\norchestration: null\n', encoding="utf-8")
        assert client.post(f"{BASE}/w1/runs", json={"inputs": {}}).status_code == 400
        # before the fix: a run record stuck at `running`, and every later start 402 for 2 h
        assert client.get(f"{BASE}/w1/runs").json()["runs"] == []
        assert client.put(f"{BASE}/w1/yaml", json={"yaml": _chain(2, "w1")}).status_code == 200
        _, events = _stream(client, "w1")
        assert events[-1]["ok"] is True


def test_a_crash_before_the_node_loop_ends_the_run_failed(monkeypatch):
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch)
        w = _wf()
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(2, "w1")}).status_code == 200

        def boom(*a, **k):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(w._composer, "snapshot_for_run", boom)
        rid, events = _stream(client, "w1")
        assert events[-1]["type"] == "error"
        run = client.get(f"{BASE}/w1/runs/{rid}").json()["run"]
        assert run["status"] == "failed", run
        monkeypatch.undo()
        _quiet_run_control(monkeypatch)
        _, events = _stream(client, "w1")      # not 402: the crashed run holds no slot
        assert events[-1]["ok"] is True


# ── 4 ─────────────────────────────────────────────────────────────────────────

def test_an_import_collision_on_a_64_char_name_yields_an_addressable_id(monkeypatch):
    with live_sandbox() as (client, home, tid):
        monkeypatch.setattr(_wf(), "_enforce_workflows_max", lambda *a, **k: None)
        body = _chain(2, "a" * 64).encode()
        ids = []
        for _ in range(3):
            r = client.post(f"{BASE}/import", files={"file": ("x.awp.yaml", body)})
            assert r.status_code == 200, r.text
            ids.append(r.json()["id"])
        assert len(set(ids)) == 3 and all(len(i) <= 64 for i in ids), ids
        for i in ids:      # before the fix the second id was 66 chars: 400 on every route
            assert client.get(f"{BASE}/{i}").status_code == 200, i


# ── 5 ─────────────────────────────────────────────────────────────────────────

def test_a_yaml_without_a_meta_is_listed_opened_and_adopted():
    with live_sandbox() as (client, home, tid):
        d = _wf_dir(tid)
        (d / "handmade.awp.yaml").write_text(_chain(3, "Hand Made"), encoding="utf-8")
        listed = client.get(BASE).json()["workflows"]
        assert [(x["id"], x["title"], x["phase"], x.get("meta_missing")) for x in listed] == [
            ("handmade", "Hand Made", "ready", True)]
        assert client.get(f"{BASE}/handmade").status_code == 200      # was 404
        assert (d / "handmade.meta.json").exists()
        listed = client.get(BASE).json()["workflows"]
        assert len(listed) == 1 and "meta_missing" not in listed[0]
        assert client.get(f"{BASE}/handmade/runs").status_code == 200
        # an id that is taken by a YAML alone is taken
        assert client.post(BASE, json={"id": "other"}).status_code == 402   # workflows_max counts it
        (d / "solo.awp.yaml").write_text(_chain(1, "solo"), encoding="utf-8")
        assert client.post(BASE, json={"id": "solo"}).status_code == 409


# ── 6 ─────────────────────────────────────────────────────────────────────────

def test_a_yaml_save_does_not_revert_an_acceptance_case_saved_meanwhile(monkeypatch):
    with live_sandbox() as (client, home, tid):
        w = _wf()
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(2, "w1")}).status_code == 200
        orig = w._write_awpkg_sidecar

        def slow_sidecar(*a):
            time.sleep(1.5)
            orig(*a)

        monkeypatch.setattr(w, "_write_awpkg_sidecar", slow_sidecar)
        done: dict = {}

        def put():
            with httpx.Client(base_url=str(client.base_url), cookies=client.cookies,
                              headers=client.headers, timeout=30) as c:
                done["put"] = c.put(f"{BASE}/w1/yaml", json={"yaml": _chain(3, "w1")}).status_code

        t = threading.Thread(target=put)
        t.start()
        time.sleep(0.5)
        case = {"inputs": {}, "expect": {"state": "complete"}}
        r = client.request("PUT", f"{BASE}/w1/acceptance", content=json.dumps(case).encode())
        assert r.status_code == 200, r.text
        t.join(30)
        assert done["put"] == 200
        # before the fix: None - the YAML save wrote back the meta it had read before the case
        assert client.get(f"{BASE}/w1").json()["workflow"].get("acceptance") == case
        assert client.patch(f"{BASE}/w1", json={"title": "T"}).json()["workflow"]["acceptance"] == case


# ── 7 ─────────────────────────────────────────────────────────────────────────

def test_the_legacy_executor_sends_keepalives_and_a_heartbeat_while_a_node_runs(monkeypatch):
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch, spawn_s=1.0)
        monkeypatch.setattr(_wf()._dag_run, "_KEEPALIVE_S", 0.2)
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(1, "w1")}).status_code == 200
        raw: list = []
        rid, events = _stream(client, "w1", raw=raw)
        assert events[-1]["ok"] is True
        assert any(line.startswith(": keep-alive") for line in raw), raw   # was silent for the node
        run = json.loads((_runs_dir(tid, "w1") / f"{rid}.meta.json").read_text(encoding="utf-8"))
        assert run["heartbeat_at"] - run["started_at"] >= 0.15, run


def test_the_concurrency_stale_check_honours_the_heartbeat(monkeypatch):
    with live_sandbox() as (client, home, tid):
        _quiet_run_control(monkeypatch)
        assert client.post(BASE, json={"id": "w1", "yaml": _chain(1, "w1")}).status_code == 200
        d = _runs_dir(tid, "w1")
        d.mkdir(parents=True, exist_ok=True)
        old = time.time() - 3 * 3600
        meta_p = d / f"{'cd' * 8}.meta.json"
        meta_p.write_text(json.dumps({"rid": "cd" * 8, "status": "running", "started_at": old,
                                      "heartbeat_at": time.time()}), encoding="utf-8")
        assert client.post(f"{BASE}/w1/runs", json={"inputs": {}}).status_code == 402   # alive: holds a slot
        meta_p.write_text(json.dumps({"rid": "cd" * 8, "status": "running", "started_at": old,
                                      "heartbeat_at": old}), encoding="utf-8")
        _, events = _stream(client, "w1")                                              # stale: does not
        assert events[-1]["ok"] is True
        # a reservation whose stream never began stops counting after _RESERVATION_TTL_S
        meta_p.write_text(json.dumps({"rid": "cd" * 8, "status": "running", "reserved": True,
                                      "started_at": time.time() - 300}), encoding="utf-8")
        _, events = _stream(client, "w1")
        assert events[-1]["ok"] is True


# ── 8 ─────────────────────────────────────────────────────────────────────────

_PAUSE_THEN_SLOW = yaml.safe_dump({
    "awp": "1.1.0", "workflow": {"name": "pz", "description": "pause, then a slow node"},
    "orchestration": {"engine": "dag", "graph": [
        {"id": "confirm", "type": "ask_human", "depends_on": [], "channel": "discord", "chat_id": "555",
         "prompt": "Confirm?", "expect": {"field": "confirmed", "type": "boolean"}},
        {"id": "slow", "type": "agent", "agent": "worker", "depends_on": ["confirm"], "instructions": "x"},
    ]}}, sort_keys=False)


def test_resume_answers_before_the_rest_of_the_dag_has_run(monkeypatch):
    with live_sandbox() as (client, home, tid):
        w = _wf()
        from corvin_workflows import StubEngine

        def slow(call):
            time.sleep(4.0)
            return {"done": True}

        monkeypatch.setattr(w._dag_run, "ENGINE_FACTORY", lambda tenant, graph: StubEngine(default=slow))
        monkeypatch.setattr(w._spawn_gates, "check_console_spawn_or_refusal", lambda *a, **k: None)
        monkeypatch.setattr(w, "_RESUME_SYNC_WAIT_S", 0.3)
        import corvin_console.routes.compute as comp
        monkeypatch.setattr(comp, "require_compute_run", lambda *a, **k: None)
        assert client.post(BASE, json={"id": "pz", "yaml": _PAUSE_THEN_SLOW}).status_code == 200
        holder: dict = {}
        t = threading.Thread(target=lambda: holder.update(zip(("rid", "events"), _stream(client, "pz"))))
        t.start()
        rid = _wait(lambda: next(iter(p.name[:-10] for p in _runs_dir(tid, "pz").glob("*.meta.json")), None)
                    if _runs_dir(tid, "pz").exists() else None, "run record")
        _wait(lambda: client.get(f"{BASE}/pz/runs/{rid}").json()["run"].get("status") == "paused", "pause")
        t0 = time.time()
        r = client.post(f"{BASE}/pz/runs/{rid}/resume", json={"reply": "yes"})
        elapsed = time.time() - t0
        assert r.status_code == 200, r.text
        # before the fix the request held its thread for the whole remaining DAG (4 s here)
        assert r.json() == {"ok": True, "status": "running", "confirmed": None} and elapsed < 2.0, (r.json(), elapsed)
        # the resumed run holds the tenant's one slot while it runs
        assert client.post(f"{BASE}/pz/runs", json={"inputs": {}}).status_code == 402
        t.join(30)
        assert holder["events"][-1]["type"] == "run_completed" and holder["events"][-1]["ok"] is True
        assert client.get(f"{BASE}/pz/runs/{rid}").json()["run"]["status"] == "complete"
