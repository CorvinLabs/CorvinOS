"""What the person hears and what their dictation becomes: three defects measured on 2026-12-19.

A short answer sent bare to the summarizer was answered instead of read; recognised sentences were glued together; the
recognizer used four threads on every machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "corvin_operator" / "voice" / "scripts"
sys.path.insert(0, str(_SCRIPTS))
import summarize  # noqa: E402
from stt import local_whisper as lw  # noqa: E402


@pytest.mark.parametrize("lang, mark", [("de", "[ANTWORT]"), ("en", "[ANSWER]")])
def test_the_model_is_told_that_the_text_is_not_addressed_to_it(monkeypatch, lang, mark):
    sent = []
    monkeypatch.setattr(summarize.shutil, "which", lambda name: name)
    monkeypatch.setattr(summarize, "_claude_authenticated", lambda: True)
    monkeypatch.setattr(summarize, "_run_claude_print", lambda payload, *a: sent.append(payload) or "ok")
    text = "Das Video ist fertig {max_chars}."
    summarize._summarize_via_cli(text, "", lang, 200, "m")
    assert f"{mark}\n{text}\n" in sent[0]
    assert not sent[0].startswith(text)


def test_sentences_keep_their_space_and_scripts_without_spaces_do_not_get_one():
    assert lw._join_segments(["Schau an.", "Er verliert", ", was"]) == "Schau an. Er verliert, was"
    assert lw._join_segments([" One.", " Two."]) == " One. Two."
    assert lw._join_segments(["\u4f60\u597d\u3002", "\u4e16\u754c"]) == "\u4f60\u597d\u3002\u4e16\u754c"
    assert lw._join_segments(["", "a", ""]) == "a"


@pytest.mark.parametrize("cores, quota, want", [(2, None, 4), (8, None, 4), (20, None, 10), (64, None, 10), (20, 2, 4)])
def test_threads_follow_the_machine(monkeypatch, cores, quota, want):
    monkeypatch.setattr(lw.os, "cpu_count", lambda: cores)
    monkeypatch.setattr(lw, "_cgroup_cpu_quota", lambda: quota)
    assert lw._default_threads() == want
