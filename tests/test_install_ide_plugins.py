"""scripts/install_ide_plugins.sh with fake IDE launchers, and its wiring in both installers."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO / "scripts" / "install_ide_plugins.sh"

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("sh"), reason="POSIX sh script")


def _run(tmp_path: Path, launchers: dict[str, str], **extra: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("id", "grep", "sort", "tail", "cut", "readlink", "sleep", "timeout"):
        if not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(shutil.which(tool))
    for name, body in launchers.items():
        path = bin_dir / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "$HOME/calls"\n{body}\n')
        path.chmod(0o755)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "CORVIN_IDE_SYSTEM_ROOT": str(tmp_path / "root"), **extra}
    result = subprocess.run([shutil.which("sh"), str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    calls = tmp_path / "calls"
    return result, calls.read_text() if calls.exists() else ""


def test_installs_into_both_ides(tmp_path):
    result, calls = _run(tmp_path, {"code": "", "pycharm-professional": ""})
    assert result.returncode == 0, result.stderr
    assert "code --install-extension corvinos.corvinos-chat" in calls
    assert "pycharm-professional installPlugins com.corvinlabs.corvinos-chat" in calls


def test_present_plugins_are_left_alone(tmp_path):
    (tmp_path / ".local/share/JetBrains/PyCharm2026.2/corvinos-chat").mkdir(parents=True)
    result, calls = _run(tmp_path, {"code": "echo corvinos.corvinos-chat", "pycharm": ""})
    assert result.returncode == 0
    assert "--install-extension" not in calls and "installPlugins" not in calls


def test_newer_profile_without_plugin_gets_it(tmp_path):
    (tmp_path / ".local/share/JetBrains/PyCharm2025.3/corvinos-chat").mkdir(parents=True)
    (tmp_path / ".local/share/JetBrains/PyCharm2026.2").mkdir(parents=True)
    _, calls = _run(tmp_path, {"pycharm": ""})
    assert "installPlugins" in calls


def test_failing_launcher_never_fails_the_install(tmp_path):
    result, _ = _run(tmp_path, {"code": "exit 1", "pycharm": "exit 1"})
    assert result.returncode == 0
    assert "could not install" in result.stdout


def test_opt_out_and_no_ide(tmp_path):
    result, calls = _run(tmp_path, {"code": ""}, CORVIN_NO_IDE_PLUGINS="1")
    assert result.returncode == 0 and calls == ""
    (tmp_path / "bin" / "code").unlink()
    result, _ = _run(tmp_path, {})
    assert "no VS Code or PyCharm found" in result.stdout


def test_both_installers_call_the_script_and_offer_the_opt_out():
    sh = (_REPO / "install.sh").read_text(encoding="utf-8")
    ps = (_REPO / "install.ps1").read_text(encoding="utf-8")
    assert 'sh "$REPO_DIR/scripts/install_ide_plugins.sh"' in sh and "--no-ide-plugins)" in sh
    assert "& $idePluginScript" in ps and "[switch]$NoIdePlugins" in ps
    assert "$script:TotalSteps         = 28 " in ps and ps.count('Write-Step "') == 28
