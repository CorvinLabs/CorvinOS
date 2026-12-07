"""Review R4-8 (2026-12-07): reality_check's ``if already:`` branch had no test of its own in the learning suite - the
mutation ``if False:`` survived it, because the feedback gate's ledger refuses a second rating of a run first while
the accepted decision is still in the subject's tail. These tests reach the branch where only the store knows:

* ``validate`` directly, with a fake store holding the run and one earlier rating of it;
* ``feedback_gate.admit`` after more than ``SUBJECT_TAIL`` later decisions pushed the accepted one out of the
  ledger's tail (the ledger cannot see it any more) - the second rating must still be ``run_already_rated``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.learning import feedback_gate, reality_check
from core.learning.learning_events import EventType, LearningEvent

TENANT = "_default"
SKILL = "assistant.agent_demo"
RUN = "run-0001"


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class _Store:
    tenant_home: Path
    events: list

    def query_events(self, tenant_id, *, event_type=None, skill_id=None, since=None, until=None, limit=1000):
        return [e for e in self.events if e.tenant_id == tenant_id
                and (event_type is None or e.event_type is event_type)
                and (skill_id is None or e.skill_id == skill_id)][:limit]


def _execution(now: datetime) -> LearningEvent:
    return LearningEvent(event_id="exec-1", event_type=EventType.SKILL_EXECUTED, skill_id=SKILL, tenant_id=TENANT,
                         timestamp=_ts(now - timedelta(minutes=5)),
                         signal={"source": reality_check.RUN_SOURCE, "run_id": RUN, "output": {"ok": 1}})


def _rating(event_id: str, now: datetime, run: str = RUN) -> LearningEvent:
    return LearningEvent(event_id=event_id, event_type=EventType.FEEDBACK, skill_id="skill:" + SKILL,
                         tenant_id=TENANT, timestamp=_ts(now), signal={"task_id": run, "rating": 3})


def test_validate_refuses_a_run_the_store_already_holds_a_rating_for(tmp_path):
    now = datetime.now(timezone.utc)
    first = _rating("fb-1", now - timedelta(minutes=1))
    store = _Store(tmp_path, [_execution(now)])
    assert reality_check.validate(_rating("fb-2", now), store).reason == "valid"   # positive control
    store.events.append(first)
    res = reality_check.validate(_rating("fb-2", now), store)
    assert (res.is_valid, res.reason, res.run_id) == (False, "run_already_rated", RUN)
    # the rating itself (same event id) is not "another" rating of the run
    assert reality_check.validate(first, store).reason == "valid"


def test_gate_refuses_the_second_rating_after_the_ledger_tail_forgot_the_first(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_gate, "_audit", lambda event, tenant_id, details: "ref")
    now = datetime.now(timezone.utc)
    store = _Store(tmp_path, [_execution(now), _rating("fb-1", now - timedelta(minutes=1))])
    ledger = feedback_gate.DecisionLedger(tmp_path / "learning")
    old = (now - timedelta(days=10)).timestamp()
    ledger.append(ts=old, subject=SKILL, decision="accepted", reason="valid", run_id=RUN)
    for i in range(feedback_gate.SUBJECT_TAIL + 10):   # later decisions push it out of the tail (old: no throttle)
        ledger.append(ts=old + 1 + i, subject=SKILL, decision="rejected", reason="run_not_named")
    assert not any(d.get("run") == RUN for d in ledger.subject_history(SKILL)), "the ledger still sees the run"
    with pytest.raises(feedback_gate.FeedbackRejected) as exc:
        feedback_gate.admit(_rating("fb-2", now), store, now=now.timestamp())
    assert exc.value.reason == "run_already_rated"
