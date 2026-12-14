"""`corvin diagnose` is a thin caller of the installer's own read-only doctor: install.sh --check on Linux/macOS,
install.ps1 -Check on Windows. It carries no checks of its own and passes the exit code (0/1/2) through."""
import subprocess
import sys

import pytest

from ops.launcher.corvin import diagnose


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    (tmp_path / ".corvin_repo").write_text("")
    (tmp_path / "install.sh").write_text("#!/bin/sh\n")
    (tmp_path / "install.ps1").write_text("")
    monkeypatch.setattr(diagnose, "find_checkout", lambda: tmp_path)
    return tmp_path


def _record(monkeypatch, rc):
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda cmd, *a, **k: calls.append(cmd) or rc)
    return calls


def test_linux_and_macos_run_install_sh_check_and_pass_the_exit_code_on(checkout, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}" if name in ("bash", "sh") else None)
    calls = _record(monkeypatch, 1)
    assert diagnose.cmd_diagnose_install(None) == 1
    assert calls == [["/bin/bash", str(checkout / "install.sh"), "--check", "--editable", str(checkout)]]


def test_windows_runs_install_ps1_check(checkout, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("shutil.which", lambda name: "C:/Windows/System32/powershell.exe" if name == "powershell" else None)
    calls = _record(monkeypatch, 0)
    assert diagnose.cmd_diagnose_install(None) == 0
    assert calls == [["C:/Windows/System32/powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(checkout / "install.ps1"), "-Check"]]


def test_no_powershell_or_no_checkout_means_cannot_decide(checkout, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert diagnose.cmd_diagnose_install(None) == 2
    monkeypatch.setattr(diagnose, "find_checkout", lambda: None)
    assert diagnose.cmd_diagnose_install(None) == 2
