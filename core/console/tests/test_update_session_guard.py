"""Automatic updates wait until every session has ended and never touch local work.

Incident 2026-12-29: an isolated test console (CORVIN_HOME under %TEMP%, HOME redirected,
so the operator's "auto_update: false" was invisible) auto-updated the shared checkout in
the middle of a working session - 13 console processes stopped and the session's edits were
left in a stash. Real git repositories, the real ``auto_update_on_start`` and the real
lifespan hook; only the updater start itself is replaced by a recorder.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from corvin_console import update_manager as um
from corvin_console.update_manager import UpdateManager


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                          check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """origin (bare) + checkout one commit behind it; activity roots point into tmp_path."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    src = tmp_path / "src"
    subprocess.run(["git", "clone", "-q", str(origin), str(src)], check=True, capture_output=True)
    (src / "pyproject.toml").write_text('[project]\nname = "corvinos"\nversion = "1.0.0"\n', encoding="utf-8")
    (src / "update.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (src / "update.ps1").write_text("exit 0\n", encoding="utf-8")
    _git(src, "checkout", "-q", "-B", "main")
    _git(src, "add", "-A"); _git(src, "commit", "-q", "-m", "init"); _git(src, "push", "-q", "origin", "main")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
    (other / "feature.txt").write_text("x", encoding="utf-8")
    _git(other, "add", "-A"); _git(other, "commit", "-q", "-m", "feat"); _git(other, "push", "-q", "origin", "main")

    sessions = tmp_path / "home" / "tenants" / "_default" / "global" / "web_chat" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CORVIN_SRC_DIR", str(src))
    monkeypatch.setattr(UpdateManager, "state_path", lambda self: tmp_path / "state.json")
    monkeypatch.setattr(um, "_use_systemd_run", lambda: False)
    monkeypatch.setattr(um, "_home_is_isolated", lambda home=None: False)
    monkeypatch.setattr(um, "_activity_roots",
                        lambda s: [(tmp_path / "home" / "tenants", "*/global/web_chat/sessions/*", 0)])
    started: list[str] = []
    monkeypatch.setattr(UpdateManager, "start_update",
                        lambda self, sid, trigger="manual": started.append(trigger))
    return src, sessions, started


def _touch(p: Path, age_s: float) -> None:
    p.write_text("{}", encoding="utf-8")
    t = time.time() - age_s
    os.utime(p, (t, t))


@pytest.mark.asyncio
async def test_an_idle_machine_updates(repo):
    src, sessions, started = repo
    _touch(sessions / "old.turns.jsonl", age_s=3 * 3600)
    assert await um.auto_update_on_start("_default", enabled=True, delay_s=0, poll_s=0) == "started"
    assert started == ["auto"]


@pytest.mark.asyncio
async def test_an_active_session_defers_until_it_has_ended(repo):
    src, sessions, started = repo
    chat = sessions / "live.turns.jsonl"
    _touch(chat, age_s=10)                       # a chat wrote 10 s ago
    polls = 0

    async def fake_sleep(_s: float) -> None:
        nonlocal polls
        polls += 1
        assert not started, "updated while a session was still working"
        if polls == 3:                           # the session ends: its last write ages out
            _touch(chat, age_s=um.AUTO_UPDATE_IDLE_S + 60)

    with patch.object(um.asyncio, "sleep", fake_sleep), patch.object(um, "_audit_deferred") as audit:
        assert await um.auto_update_on_start("_default", enabled=True, delay_s=0, poll_s=1) == "started"
    assert started == ["auto"]
    audit.assert_called_once_with("_default", "session-active")   # announced once, not per poll


@pytest.mark.asyncio
async def test_local_changes_are_never_stashed_by_an_automatic_update(repo):
    src, sessions, started = repo
    (src / "pyproject.toml").write_text('[project]\nname = "corvinos"\nversion = "1.0.1"\n', encoding="utf-8")
    assert um.auto_update_blocker(src) == "local-changes"
    turned_off = iter([False])

    with patch.object(um, "_audit_deferred"):
        res = await um.auto_update_on_start("_default", enabled=True, delay_s=0, poll_s=0,
                                            is_enabled=lambda: next(turned_off))
    assert res == "disabled" and started == []       # switched off while waiting: never ran
    assert "1.0.1" in (src / "pyproject.toml").read_text(encoding="utf-8")
    assert _git(src, "stash", "list").strip() == ""


@pytest.mark.asyncio
async def test_a_sandbox_console_never_updates_the_shared_checkout(repo, monkeypatch, tmp_path):
    src, sessions, started = repo
    monkeypatch.undo()   # real _home_is_isolated, with CORVIN_HOME under the temp dir
    monkeypatch.setenv("CORVIN_SRC_DIR", str(src))
    monkeypatch.setenv("CORVIN_HOME", str(Path(um.tempfile.gettempdir()) / "cs-fresh" / "home"))
    assert um._home_is_isolated() is True
    with patch.object(UpdateManager, "check_update") as check:
        assert await um.auto_update_on_start("_default", enabled=True, delay_s=0) == "isolated-home"
    check.assert_not_called()                        # not even a fetch on the shared checkout


def test_the_operator_home_is_not_a_sandbox(tmp_path, monkeypatch):
    assert um._home_is_isolated(Path.home() / ".corvin") is False
    assert um._home_is_isolated(Path(um.tempfile.gettempdir()) / "x" / "home") is True


def test_activity_scan_is_bounded(tmp_path, monkeypatch):
    d = tmp_path / "tenants" / "_default" / "global" / "web_chat" / "sessions"
    d.mkdir(parents=True)
    for i in range(30):
        _touch(d / f"c{i}.json", age_s=i)
    monkeypatch.setattr(um, "_ACTIVITY_MAX_FILES", 10)
    monkeypatch.setattr(um, "_activity_roots", lambda s: [(tmp_path / "tenants", "*/global/web_chat/sessions/*", 0)])
    assert um.last_session_activity(None) is not None   # returns after 10 files, never walks all


def test_both_hosts_pass_the_live_setting_to_the_guard():
    """The lifespans call schedule_auto_update, which re-reads the setting while deferred."""
    import inspect
    src = inspect.getsource(um.schedule_auto_update)
    assert "is_enabled=_read_auto_update" in src
