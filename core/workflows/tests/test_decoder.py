"""The decoder loop with scripted model calls; the last tests use the real CLI (CORVIN_E2E_REAL_CLAUDE=1)."""
from __future__ import annotations

import json
import os
import shutil
import threading

import pytest

from corvin_workflows import decoder as d
from corvin_workflows import node_resources
from corvin_workflows.engines import StubEngine

HEAD = """awp: "1.0.0"
workflow:
  name: demo
  description: demo
orchestration:
  engine: dag
  graph:
"""
GOOD = HEAD + """    - id: collect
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


def _engine():
    return StubEngine(default=lambda call: {"rows": ["a", "b"], "report": "two rows: a and b"})


class Reviewer:
    """Finds the planted defects like a careful reviewer; ``extra`` adds findings on the real draft."""

    def __init__(self, extra=None, blind=False):
        self.extra, self.blind, self.calls = list(extra or []), blind, 0

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        found = []
        if not self.blind:
            if '"extra_step"' in prompt:
                found.append({"step": "extra_step", "problem": "planted", "quote": '"id": "extra_step"'})
            if "48,213.7 million" in prompt:
                found.append({"step": "report", "problem": "made up", "quote": "48,213.7 million"})
        if self.extra:
            found.append(self.extra.pop())
        return json.dumps({"findings": found})


def _decode(text, *, repair=lambda y, f: None, ask=None, engine=None, request="a report about the topic", **kw):
    return d.decode(text, request, repair=repair, ask=ask or Reviewer(), engine=engine or _engine(), tenant_id="_default",
                    cancel=threading.Event(), catalogue=node_resources.catalogue(), **kw)


def test_clean_draft_is_verified_with_real_outputs():
    r = _decode(GOOD)
    assert r.verified and not r.findings and r.yaml_text == GOOD
    assert r.outputs["report"]["report"] == "two rows: a and b"


def test_a_step_that_breaks_its_promise_is_found_and_repaired():
    seen = []
    r = _decode(BAD, repair=lambda y, f: seen.append(f) or GOOD)
    assert r.verified and r.yaml_text == GOOD
    assert seen[0][0].step == "collect" and "did not deliver prices" in seen[0][0].problem
    assert [x["stage"] for x in r.rounds] == ["trial", "review"]


def test_an_impossible_request_ends_as_a_gap_not_as_a_workflow():
    r = _decode(BAD, repair=lambda y, f: "GAP: no step can fly to the moon")
    assert not r.verified and r.reason == "no step can fly to the moon"


def test_a_reviewer_that_misses_the_planted_defect_does_not_count():
    r = _decode(GOOD, ask=Reviewer(blind=True))
    assert not r.verified and "missed a planted defect" in r.findings[0].problem
    assert len(r.rounds) == 1  # the draft is not "repaired" because of a bad reviewer


def test_a_silent_reviewer_is_a_finding():
    r = _decode(GOOD, ask=lambda p: "looks great!")
    assert not r.verified and "no usable answer" in r.findings[0].problem


def test_a_finding_without_a_real_quote_or_step_is_dropped():
    made_up = {"step": "report", "problem": "x", "quote": "this text is nowhere"}
    ghost = {"step": "ghost", "problem": "x", "quote": "Write a report"}
    assert _decode(GOOD, ask=Reviewer([made_up, ghost])).verified


def test_a_remark_is_shown_but_does_not_block():
    remark = {"severity": "remark", "step": "report", "problem": "a better source exists", "quote": "Write a report from rows."}
    r = _decode(GOOD, ask=Reviewer([remark]))
    assert r.verified and [f.blocking for f in r.findings] == [False]


def test_a_branch_that_was_not_taken_is_not_called_proven():
    text = HEAD + """    - id: n
      type: code
      language: python3
      depends_on: []
      outputs: [v]
      source: "def main():\\n    return {'v': 1}"
    - id: r
      type: route
      depends_on: [n]
      mode: condition
      cases:
        - {id: low, when: {selector: n.v, op: "<", value: 5}}
        - {id: high, when: default}
    - {id: a, type: agent, agent: assistant, depends_on: [r], branch: low, returns: [report], instructions: low}
    - {id: b, type: agent, agent: assistant, depends_on: [r], branch: high, returns: [report], instructions: high}
"""
    r = _decode(text)
    assert r.unproven == ["b"] and "a" in r.outputs, (r.reason, r.findings)


def test_repairs_that_do_not_help_stop_the_loop_and_the_best_draft_is_kept():
    worse = BAD.replace("returns: [report]", "returns: []")
    r = _decode(BAD, repair=lambda y, f: worse, max_rounds=5)
    assert not r.verified and len(r.rounds) == 3 and r.yaml_text == BAD  # stopped before round 5
    assert "did not reduce" in r.reason


def test_a_channel_nobody_asked_for_is_refused_before_anything_runs():
    text = GOOD + """    - id: send
      type: deliver
      depends_on: [report]
      config: {channel: telegram, chat_id: auto, format: markdown}
"""
    engine = _engine()
    r = _decode(text, engine=engine, max_rounds=1)
    assert r.findings[0].stage == "static" and "never asked for" in r.findings[0].problem and not engine.history
    ok = _decode(text, request="report about the topic, send it to telegram")
    assert ok.verified and ok.outputs["send"] == {"delivered": False, "trial": True, "would_send": "two rows: a and b"}


def test_steps_with_side_effects_never_run_and_are_named():
    text = GOOD.replace("resources: [web]", "resources: [storage]")
    engine = _engine()
    r = _decode(text, engine=engine)
    assert not engine.history and r.unproven == ["collect", "report"]
    assert not r.verified and "without side effects" in r.reason


def test_fan_out_is_sampled():
    text = GOOD + """    - id: each
      type: fan_out
      agent: assistant
      depends_on: [collect]
      items_from: collect.rows
      returns: [report]
      resources: []
      instructions: Work on the item.
"""
    engine = StubEngine(default=lambda call: {"rows": list(range(40)), "report": "ok"})
    r = _decode(text, engine=engine)
    assert r.outputs["each"]["count"] == d.SAMPLE_ITEMS


def test_stop_ends_the_loop():
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(d.DecodeCancelled):
        d.decode(GOOD, "x", repair=lambda y, f: None, ask=Reviewer(), engine=_engine(), tenant_id="_default",
                 cancel=cancel, catalogue="")


_real = pytest.mark.skipif(os.environ.get("CORVIN_E2E_REAL_CLAUDE") != "1" or not shutil.which("claude"),
                           reason="spawns the real claude CLI; set CORVIN_E2E_REAL_CLAUDE=1")
ALL_NODES = HEAD + """    - id: numbers
      type: agent
      agent: assistant
      depends_on: []
      resources: [forge]
      returns: [rows]
      instructions: "With forge_exec compute the squares of 1, 2 and 3. rows is the list of the three squares."
    - id: total
      type: code
      language: python3
      depends_on: [numbers]
      inputs: {rows: numbers.rows}
      outputs: [total]
      source: |
        def main(rows):
            return {"total": sum(rows)}
    - id: each
      type: fan_out
      agent: assistant
      depends_on: [numbers]
      items_from: numbers.rows
      resources: []
      returns: [word]
      instructions: "Return the number in the input item as an English word."
    - id: both
      type: merge
      depends_on: [total, each]
      strategy: dict_union
      inputs: [total, each]
      output: merged
    - id: size
      type: route
      depends_on: [total]
      mode: classify
      input: total.total
      classes: [small, large]
      instructions: "Numbers below 100 are small."
    - id: small_path
      type: agent
      agent: assistant
      depends_on: [size]
      branch: small
      resources: []
      returns: [note]
      instructions: "Return note: one short sentence saying the number is small."
    - id: loop
      type: delegation_loop
      depends_on: [both]
      instructions: "Let one worker write a two-line poem about the merged numbers, then complete with it."
      config:
        manager: assistant
        budget: {max_loops: 3, max_total_workers: 2}
    - id: ok
      type: approval
      depends_on: [loop, small_path]
      message: "Publish?"
    - id: ask
      type: ask_human
      depends_on: [ok]
      channel: telegram
      prompt: "Any last words?"
    - id: send
      type: deliver
      depends_on: [loop, ask]
      config: {channel: telegram, chat_id: "1", format: markdown}
    - id: say
      type: answer
      depends_on: [send]
      channel: telegram
      chat_id: "1"
      text: "Done."
"""


@_real
@pytest.mark.timeout(900)
def test_real_every_local_node_type_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    from corvin_workflows.engines_claude import ClaudeCliEngine

    findings, outputs, unproven = d.trial_run(ALL_NODES, ClaudeCliEngine(tenant_id="_default", timeout_s=180), "_default",
                                              threading.Event())
    print("FINAL", findings, json.dumps(outputs, default=str)[:3000])
    assert not findings and not unproven
    assert outputs["total"]["total"] == 14 and outputs["each"]["count"] == 3
    assert set(outputs) == {"numbers", "total", "each", "both", "size", "small_path", "loop", "ok", "ask", "send", "say"}
