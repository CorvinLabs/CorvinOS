"""Without systemd (macOS) a running updater is recognised by the setup lock, so it is not reported as failed."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from corvin_console import update_manager as um

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX lock; Windows has its own check")


def _lock(tmp_path: Path, pid: int) -> None:
    lock = tmp_path / "corvinos" / "corvinos-setup.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{pid}\n")


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(um.sys, "platform", "darwin")
    monkeypatch.setattr(um, "lock_state_home", lambda: str(tmp_path))
    return tmp_path


def test_a_live_lock_holder_means_the_update_runs(mac: Path) -> None:
    _lock(mac, os.getpid())
    assert um._isolated_run_active() is True


def test_no_lock_or_a_dead_holder_means_it_does_not(mac: Path) -> None:
    assert um._isolated_run_active() is False
    _lock(mac, 2**22 + 12345)
    assert um._isolated_run_active() is False
