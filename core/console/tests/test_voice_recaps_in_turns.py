"""GET /chat/sessions/{sid}/turns?voice_recaps=true: an answer nobody spoke still brings its task's voice summary."""
from __future__ import annotations

import json

import pytest

from corvin_console import chat_runtime as cr


def _turn(role: str, ts: float, *parts: dict) -> dict:
    return {"role": role, "ts": ts, "parts": [{"kind": "text", "text": "x"}, *parts]}


@pytest.fixture()
def tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "_workdir", lambda tenant_id, sid: tmp_path / sid)
    d = cr.session_summary_dir("_default", "s1") / "tasks"
    d.mkdir(parents=True)

    def add(task_id: str, completed_at: float, *, audio: bool = True) -> None:
        if audio:
            (d / f"{task_id}.ogg").write_bytes(b"OggS-audio")
        (d / f"{task_id}.json").write_text(json.dumps(
            {"task_id": task_id, "completed_at": completed_at, "audio_file": f"{task_id}.ogg" if audio else None}))
    return add


def _voices(turn: dict) -> list[str]:
    return [p["path"] for p in turn["parts"] if str(p.get("label", "")).startswith("voice")]


def test_each_unspoken_answer_gets_its_own_tasks_summary(tasks):
    tasks("one", 101.0)
    tasks("two", 205.0)
    turns = [_turn("user", 90), _turn("assistant", 100), _turn("user", 190), _turn("assistant", 204)]
    cr.attach_task_recaps("_default", "s1", turns)
    assert _voices(turns[1]) == ["voice-summary/tasks/one.ogg"]
    assert _voices(turns[3]) == ["voice-summary/tasks/two.ogg"]
    assert _voices(turns[0]) == _voices(turns[2]) == []


def test_a_spoken_answer_keeps_its_recording_and_missing_audio_adds_nothing(tasks):
    tasks("one", 101.0)
    tasks("silent", 205.0, audio=False)
    own = {"kind": "artifact", "label": "voice", "path": "voice/a.mp3"}
    turns = [_turn("assistant", 100, own), _turn("assistant", 204)]
    cr.attach_task_recaps("_default", "s1", turns)
    assert _voices(turns[0]) == ["voice/a.mp3"]
    assert _voices(turns[1]) == []


def test_a_broken_record_never_breaks_the_history(tasks, tmp_path):
    tasks("one", 101.0)
    d = cr.session_summary_dir("_default", "s1") / "tasks"
    (d / "bad.json").write_text("{")
    (d / "odd.json").write_text(json.dumps({"audio_file": "../../../secret.mp3", "completed_at": "soon"}))
    turns = [_turn("assistant", 100)]
    cr.attach_task_recaps("_default", "s1", turns)
    assert _voices(turns[0]) == ["voice-summary/tasks/one.ogg"]
    assert cr.attach_task_recaps("_default", "nosuch", turns) is turns


def test_a_finished_summary_is_announced_to_the_open_sockets(tasks):
    tasks("one", 101.0)
    queue, stop = cr.subscribe_voice_live("s1")
    try:
        cr._publish_task_recap("_default", "s1", "one")
        cr._publish_task_recap("_default", "s1", "unknown")
        event = queue.get_nowait()
        assert (event["type"], event["path"], event["completed_at"]) == ("voice_recap", "voice-summary/tasks/one.ogg", 101.0)
        assert queue.empty()
    finally:
        stop()
    cr._publish_task_recap("_default", "s1", "one")  # nobody listens: no error


def test_the_voice_event_names_the_turn_it_was_made_for(tasks, tmp_path):
    clip = tmp_path / "a.mp3"
    clip.write_bytes(b"ID3-audio")
    queue, stop = cr.subscribe_voice_live("s1")
    try:
        cr.publish_voice_event("s1", clip, "voice", turn_id="t-1")
        cr.publish_voice_event("s1", clip, "voice")
        assert queue.get_nowait()["turn_id"] == "t-1"
        assert "turn_id" not in queue.get_nowait()
    finally:
        stop()


def test_ordinary_words_are_not_taken_for_keys():
    from corvin_console.voice_summary_smart import _strip_secrets_from_text
    text = "The task-summary-generation-pipeline and disk-space-monitoring-service are done."
    assert _strip_secrets_from_text(text) == text
    assert "sk-ant" not in _strip_secrets_from_text("it is sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv now")
