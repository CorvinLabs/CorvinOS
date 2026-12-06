"""An agent card's learning loop, end to end through the console's real HTTP routes.

An agent card is what ``corvin-plugin-from-idea`` builds from a spec with an ``agent`` block: a data-only
plugin in the operator's private plugin source (ADR-2331) whose manifest declares ONE learning loop
(ADR-0906) owned by the helper's SkillForge skill ``assistant.agent_<plugin id>``. The chain:

    plugin.yaml (``build_plugin.manifest``)  -> POST .../marketplace/plugins/{id}/install + enable
    helper skill (``build_plugin.agent_body``) -> POST /v1/console/skills/manual (linted)
    GET /v1/console/learning-loops/list      -> the loop row, not measured yet
    POST /v1/console/skills/{skill}/rating   -> 422 no_corresponding_execution (ADR-0534 reality check)
    POST /v1/console/plugins/{id}/agent-runs -> a ``skill_executed`` learning event, chain first
    POST /v1/console/skills/{skill}/rating   -> 200, the rating is in the learning store
    GET  /v1/console/learning-loops/list     -> the row counts the run and the rating

Positive controls: the loop is absent before the install; the rating is refused before a run is
recorded. Mutation record (2026-12-05): removing the ``owner_skill`` check in ``record_agent_run`` turns
``test_run_needs_the_declared_owner_skill`` red; dropping the ``skill:<owner>`` merge in
``learning_analytics._plugin_loop_summary`` turns ``test_recorded_run_lets_a_rating_count`` red (row 1, not 2).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tests.learning.console_client import console_client

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
PID = "weekly_summary_helper"
SKILL = "assistant.agent_" + PID
INDEX_ID = f"plugin:contributor-productivity-{PID}"
LOOP = f"{PID}:feedback"
SPEC = {"idea": "a helper that drafts my weekly team summary and gets better as I rate it",
        "title": "Weekly Summary Helper", "language": "en",
        "fields": [{"name": "Team", "example": "design team"}, {"name": "Tone", "example": "short"}],
        "agent": {"job": "Draft the weekly team summary from what the user tells me.",
                  "steps": ["Ask what happened this week.", "Draft at most five bullet points."]}}


def _bp():
    spec = importlib.util.spec_from_file_location("build_plugin_agent_e2e", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def sb(tmp_path, monkeypatch):
    source = tmp_path / "apps" / "plugins"
    monkeypatch.setenv("CORVIN_PRIVATE_PLUGIN_ROOTS", str(source))
    monkeypatch.setenv("CORVIN_PLUGIN_SOURCE", str(source))
    monkeypatch.setenv("CORVIN_SENDER_ROLE", "owner")  # the operator's turn (R2-3: decided positively)
    with console_client(tmp_path / "c") as sandbox:
        sandbox.source = source
        yield sandbox


def _write_card(sb, spec: dict, manifest_text: str | None = None):
    bp = _bp()
    s = bp.load_spec((lambda p: (p.write_text(json.dumps(spec)), str(p))[1])(sb.home.parent / "spec.json"))
    d = sb.source / "contributor" / s["category"] / s["plugin_id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(manifest_text if manifest_text is not None else bp.manifest(s), encoding="utf-8")
    return bp, s


def _install(sb, index_id: str = INDEX_ID, pid: str = PID):
    r = sb.client.post(f"/v1/console/api/v1/marketplace/plugins/{index_id}/install", json={"wait": True},
                       headers=sb.csrf_headers)
    assert r.status_code == 200 and r.json().get("status") == "completed", r.text
    r = sb.client.post(f"/v1/console/plugins/{pid}/enable", json={"consent_granted": True}, headers=sb.csrf_headers)
    assert r.status_code == 200, r.text


def _rows(sb, limit: int):
    r = sb.client.get("/v1/console/learning-loops/list", params={"limit": limit})
    assert r.status_code == 200, r.text
    return {x["loop_id"]: x for x in r.json()["loops"] if x["origin"] == "plugin"}


def _build(sb):
    bp, s = _write_card(sb, SPEC)
    assert LOOP not in _rows(sb, 41), "positive control: no loop before the install"
    _install(sb)
    r = sb.client.post("/v1/console/skills/manual", json={"name": SKILL, "body": bp.agent_body(s)},
                       headers=sb.csrf_headers)
    assert r.status_code == 200 and r.json()["ok"], r.text
    return bp, s


def _rate(sb, n: int = 4, run_id: str | None = None):
    body = {"rating": n} if run_id is None else {"rating": n, "task_id": run_id}
    return sb.client.post(f"/v1/console/skills/{SKILL}/rating", json=body, headers=sb.csrf_headers)


def _run(sb, skill: str = SKILL, pid: str = PID):
    return sb.client.post(f"/v1/console/plugins/{pid}/agent-runs", json={"skill": skill}, headers=sb.csrf_headers)


def test_generated_manifest_passes_the_real_loop_validator():
    from core.plugins.validators.learning_loop_validator import extract_learning_loops_from_manifest
    import yaml

    bp = _bp()
    s = bp.load_spec((lambda p: (p.write_text(json.dumps(SPEC)), str(p))[1])(Path(__import__("tempfile").mkdtemp()) / "s.json"))
    valid, warnings = extract_learning_loops_from_manifest(yaml.safe_load(bp.manifest(s)))
    assert warnings == [] and [v.id for v in valid] == ["feedback"]
    assert valid[0].owner_skill == SKILL
    plain = bp.load_spec((lambda p: (p.write_text(json.dumps({k: v for k, v in SPEC.items() if k != "agent"})), str(p))[1])(
        Path(__import__("tempfile").mkdtemp()) / "p.json"))
    assert "learning_loops" not in bp.manifest(plain), "a card without an agent block declares no loop"


def test_declared_loop_is_listed_not_measured(sb):
    _build(sb)
    row = _rows(sb, 42)[LOOP]
    assert row["skill_id"] == SKILL and row["status"] == "unknown" and row["event_count_total"] == 0, row


def test_rating_without_a_recorded_run_is_refused(sb):
    _build(sb)
    r = _rate(sb)
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "no_corresponding_execution", r.text


def test_recorded_run_lets_a_rating_count(sb):
    _build(sb)
    _rows(sb, 43)  # first listing syncs the index
    r = _run(sb)
    assert r.status_code == 201 and r.json()["recorded"] is True, r.text
    unnamed = _rate(sb, 5)  # review A4: a rating must name the run it rates
    assert unnamed.status_code == 422 and unnamed.json()["detail"]["reason"] == "run_not_named", unnamed.text
    rated = _rate(sb, 5, run_id=r.json()["run_id"])
    assert rated.status_code == 200, rated.text
    again = _rate(sb, 4, run_id=r.json()["run_id"])  # ... and each run counts once
    assert again.status_code == 422 and again.json()["detail"]["reason"] == "run_already_rated", again.text
    assert rated.json()["feedback_stats"]["sample_count"] == 1
    kinds = sorted((e["event_type"], e["skill_id"]) for e in sb.events_on_disk() if SKILL in e["skill_id"])
    assert kinds == [("feedback", "skill:" + SKILL), ("skill_executed", SKILL)], kinds
    run_event = next(e for e in sb.events_on_disk() if e["event_type"] == "skill_executed")
    assert set(run_event["signal"]["output"]) == {"plugin_id", "run_id"}, "a run record carries ids only"
    assert run_event.get("audit_ref"), "the run was written chain first"
    row = _rows(sb, 44)[LOOP]
    assert row["status"] == "active" and row["event_count_total"] == 2, row


def test_a_plain_execution_beside_a_run_does_not_open_unnamed_ratings(sb):
    """Review R3-6: with a card run in the window, a rating must name a run even when another ``skill_executed`` of
    the helper exists (written here through the real audit-first EventStore, as a registry execution would be)."""
    from core.learning.event_store import EventStore
    from core.learning.learning_events import EventType, LearningEvent

    _build(sb)
    _rows(sb, 45)
    r = _run(sb)
    assert r.status_code == 201, r.text
    EventStore(sb.tenant_home, tenant_id=sb.tenant_id).write_event(LearningEvent.create(
        event_type=EventType.SKILL_EXECUTED, skill_id=SKILL, tenant_id=sb.tenant_id,
        signal={"status": "success", "output": {"ok": True}}, lom="core/skills/skill_registry_phase1.py:execute"))
    for body in ({"rating": 5}, {"rating": 5, "task_id": "not-a-run"}):
        resp = sb.client.post(f"/v1/console/skills/{SKILL}/rating", json=body, headers=sb.csrf_headers)
        assert resp.status_code == 422 and resp.json()["detail"]["reason"] == "run_not_named", (body, resp.text)
    rated = _rate(sb, 5, run_id=r.json()["run_id"])  # positive control: the named run still counts
    assert rated.status_code == 200, rated.text


def test_run_needs_the_declared_owner_skill(sb):
    bp, s = _build(sb)
    # an EXISTING skill the card does not name: only the owner_skill check can refuse it
    r = sb.client.post("/v1/console/skills/manual", json={"name": "assistant.agent_other", "body": bp.agent_body(s)},
                       headers=sb.csrf_headers)
    assert r.status_code == 200, r.text
    r = _run(sb, skill="assistant.agent_other")
    assert r.status_code == 422 and "owner_skill" in r.text, r.text
    assert _run(sb, pid="not_installed").status_code == 404
    from corvin_console.routes.plugins import _load
    reg = _load(sb.tenant_id)
    reg.records[PID] = reg.records[PID].with_enabled(False)
    reg.save()
    assert _run(sb).status_code == 409


def test_run_needs_the_skill_to_exist(sb):
    _write_card(sb, SPEC)
    _install(sb)  # no skill created
    r = _run(sb)
    assert r.status_code == 422 and "skill registry" in r.text, r.text


def test_runs_are_paced(sb):
    _build(sb)
    assert _run(sb).status_code == 201
    assert _run(sb).status_code == 429


def test_invalid_loop_is_dropped_but_the_card_installs(sb):
    """The validator never fails an install: a malformed loop costs the card its loop only."""
    bp, s = _write_card(sb, SPEC)
    text = bp.manifest(s).replace('aggregation: "count_events_30d"', 'aggregation: "forever"')
    _write_card(sb, SPEC, manifest_text=text)
    _install(sb)
    assert LOOP not in _rows(sb, 45)
    assert _run(sb).status_code == 422, "no declared loop -> no run record"
