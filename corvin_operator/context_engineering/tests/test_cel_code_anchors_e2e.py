"""T-0617 / Corvin-Knowledge ADR-2355: a turn that names a code location gets the knowledge bound to it, through the real CEL pipeline.

`build_context` runs the configured stages (no tenant pipeline in the sandbox -> DEFAULT_PIPELINE, which lists `code_anchors`), and
`render_brief_to_text` renders the brief the worker reads. The knowledge base is a fixture with a line index in the format
code_anchors.py writes. Pinned: the bound entries for the named line (strongest binding first, a superseded one flagged, the core of
each Decision); a file-level row still counts for a line; a `touched` row and an entry of another line do not; a turn that names no
code location adds nothing; another tenant never reads the operator's knowledge base.
"""
from __future__ import annotations

import json

import pytest

from ..pipeline import build_context, render_brief_to_text


def _entity(kb, folder, ident, status, title, decision):
    (kb / folder).mkdir(parents=True, exist_ok=True)
    (kb / folder / f"{ident}-x.md").write_text(
        f"---\nid: {ident}\nstatus: {status}\ntitle: '{title}'\n---\n\n# {ident}\n\n## Context\nwhy\n\n## Decision\n{decision}\n\n## Consequences\nlater\n",
        encoding="utf-8")


@pytest.fixture
def kb(tmp_path, monkeypatch):
    k = tmp_path / "Corvin-Knowledge"
    (k / "scripts").mkdir(parents=True)
    (k / "scripts" / "kb.py").write_text("# marker only - never run\n", encoding="utf-8")
    (k / "kb" / "_meta").mkdir(parents=True)
    (k / "kb" / "_meta" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    _entity(k, "decisions", "ADR-0001", "accepted", "Mention decision", "We keep the cache per tenant.")
    _entity(k, "decisions", "ADR-0002", "superseded", "Old binding", "We used one global cache.")
    _entity(k, "decisions", "ADR-0003", "accepted", "File-level decision", "The module stays free of I/O.")
    _entity(k, "decisions", "ADR-0004", "accepted", "Touched only", "Never shown.")
    _entity(k, "decisions", "ADR-0005", "accepted", "Other line", "Never shown either.")
    rows = [
        {"e": "ADR-0002", "u": "", "t": "decision", "r": "CorvinOS", "p": "core/x/cache.py", "s": 110, "n": 21, "k": "blame", "c": "a" * 40},
        {"e": "ADR-0001", "u": "", "t": "decision", "r": "CorvinOS", "p": "core/x/cache.py", "s": 120, "n": 1, "k": "mention"},
        {"e": "ADR-0003", "u": "", "t": "decision", "r": "CorvinOS", "p": "core/x/cache.py", "s": 0, "n": 0, "k": "path"},
        {"e": "ADR-0004", "u": "", "t": "decision", "r": "CorvinOS", "p": "core/x/cache.py", "s": 0, "n": 0, "k": "touched", "c": "b" * 40},
        {"e": "ADR-0005", "u": "", "t": "decision", "r": "CorvinOS", "p": "core/x/cache.py", "s": 300, "n": 2, "k": "blame", "c": "c" * 40},
    ]
    (k / "kb" / "anchors").mkdir(parents=True)
    (k / "kb" / "anchors" / "anchors.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setenv("CORVIN_KB_REPO", str(k))
    monkeypatch.delenv("CORVIN_KB_TENANT", raising=False)
    monkeypatch.delenv("CORVIN_TENANT_ID", raising=False)
    return k


def _brief(task, tenant="_default"):
    bundle, trace = build_context(task, tenant, None, meter=False)
    assert bundle is not None, trace
    stages = {s.get("stage"): s for s in trace.get("stages", [])}
    return bundle, render_brief_to_text(bundle.brief, count_injection=False), stages


def test_the_knowledge_bound_to_a_named_line_reaches_the_brief(kb):
    bundle, text, stages = _brief("Please change the eviction in core/x/cache.py:120 so it keeps hot keys.")
    assert "code_anchors" in stages, stages
    assert "Knowledge bound to core/x/cache.py:120" in text, text
    a1, a2, a3 = text.index("ADR-0001"), text.index("ADR-0002"), text.index("ADR-0003")
    assert a1 < a2 < a3, "strongest binding first: the id on the line, the commit-bound range, the file-level entry"
    assert "Decides: We keep the cache per tenant." in text
    assert "SUPERSEDED: follow its successor" in text.split("ADR-0002", 1)[1].split("\n")[0]
    assert "ADR-0004" not in text, "a file a bound commit merely touched is not knowledge about the line"
    assert "ADR-0005" not in text, "an entry bound to another line is not shown"
    assert bundle.scratch["code_anchors"][0]["location"] == "core/x/cache.py:120"


def test_a_turn_without_a_code_location_adds_nothing(kb):
    _, text, stages = _brief("How are you today? What did we decide about caching in general?")
    assert "Knowledge bound to" not in text
    assert stages["code_anchors"]["status"] == "empty"


def test_another_tenant_never_reads_the_operators_knowledge_base(kb):
    bundle, text, _ = _brief("Please change core/x/cache.py:120", tenant="someone-else")
    assert "Knowledge bound to" not in text
    assert bundle.scratch.get("code_anchors") == []
