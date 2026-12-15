"""Regression: on Windows `corvin-uninstall` stops the running console BEFORE it removes anything.

Measured 2026-12-16: install.ps1 starts the console detached, `schtasks /end` does not reach it,
and uninstall then deleted web-next/dist under the running process. The console kept answering
its API with /console/ at 404, and the VS Code extension reported "the console answers but its
web interface is not available" on a machine the user had just uninstalled.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import mock

from corvinOS.installer.core import CorvinInstaller, select_corvin_processes

TOOL = Path(r"C:\Users\u\AppData\Roaming\uv\tools\corvinos")
HOME = Path(r"C:\Users\u\.corvin")


def _p(pid, parent, name, exe="", cmd="", session=1):
    return {"ProcessId": pid, "ParentProcessId": parent, "Name": name,
            "ExecutablePath": exe, "CommandLine": cmd, "SessionId": session}


def test_selects_the_console_bridges_and_launchers_but_never_its_own_ancestry() -> None:
    procs = [
        _p(1, 0, "explorer.exe"),
        _p(10, 1, "powershell.exe"),
        _p(11, 10, "corvin-uninstall.exe", str(TOOL / "Scripts" / "corvin-uninstall.exe")),
        _p(12, 11, "python.exe", str(TOOL / "Scripts" / "python.exe")),  # this process
        _p(20, 1, "corvinos-serve.exe", str(TOOL / "Scripts" / "corvinos-serve.exe")),
        _p(21, 20, "python.exe", str(TOOL / "Scripts" / "python.exe"),
           "python.exe -m uvicorn corvin_console.standalone:create_app --factory --port 8765"),
        _p(22, 1, "node.exe", str(HOME / "node" / "node.exe"), "node daemon.js"),
        _p(23, 1, "python.exe", r"C:\dev\CorvinOS\.venv\Scripts\python.exe",
           "python -m uvicorn corvin_gateway.app:app --port 8765"),
        _p(30, 1, "python.exe", r"C:\Python\python.exe", "python my_script.py"),
        _p(31, 1, "Code.exe", r"C:\VSCode\Code.exe", "Code.exe corvin_console/standalone.py"),
        _p(40, 1, "corvinos-serve.exe", str(TOOL / "Scripts" / "corvinos-serve.exe"), session=2),
    ]
    chosen = {p["ProcessId"] for p in select_corvin_processes(procs, 12, [TOOL, HOME])}
    assert chosen == {20, 21, 22, 23}


def test_uninstall_stops_processes_before_removing_the_web_build() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        installer = CorvinInstaller(interactive=False, repo_root=tmpdir / "repo")
        installer.corvin_home = tmpdir / "corvin_home"
        installer.voice_config = tmpdir / "voice_config"
        installer.systemd_user_dir = tmpdir / "systemd_user"
        installer.claude_plugins_dir = tmpdir / "claude_plugins"
        installer.win_startup_dir = tmpdir / "win_startup"
        installer.win_desktop_dir = tmpdir / "win_desktop"
        installer.win_tool_dir = tmpdir / "tool"
        installer.service_manager = mock.MagicMock()
        installer.bridge_manager = mock.MagicMock()
        dist = installer.repo_root / "core" / "console" / "corvin_console" / "web-next" / "dist"
        dist.mkdir(parents=True)
        seen: list[tuple[list[Path], bool]] = []

        def stopper(roots):  # noqa: ANN001
            seen.append((list(roots), dist.exists()))
            return 1, ["corvinos-serve.exe (PID 20)"]

        installer.win_stop_processes = stopper
        run = mock.MagicMock(return_value=mock.MagicMock(returncode=1, stdout="", stderr=""))
        with mock.patch("corvinOS.installer.core.sys.platform", "win32"), \
             mock.patch("corvinOS.installer.core._IS_WHEEL_INSTALL", False), \
             mock.patch("corvinOS.installer.core.shutil.which", return_value=None), \
             mock.patch("corvinOS.installer.core.subprocess.run", run), \
             mock.patch("builtins.input", return_value="n"):
            installer.uninstall(purge=True)

        assert seen == [([tmpdir / "tool", tmpdir / "corvin_home"], True)]
        assert not dist.exists()


def test_the_real_stopper_is_never_armed_under_pytest() -> None:
    installer = CorvinInstaller(interactive=False, repo_root=Path(tempfile.gettempdir()) / "none")
    assert installer.win_stop_processes([]) == (0, [])


def test_corvin_uninstall_hands_windows_over_to_uninstall_ps1() -> None:
    from corvinOS.installer import uninstall_ps1_command

    cmd, inline = uninstall_ps1_command("powershell.exe", "u.ps1", ["--purge", "--keep-data"])
    assert not inline  # a real uninstall runs in its own window, after this process ended
    assert cmd == ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit",
                   "-File", "u.ps1", "-Yes", "-KeepData"]
    cmd, inline = uninstall_ps1_command("powershell.exe", "u.ps1", ["--dry-run"])
    assert inline and "-NoExit" not in cmd and cmd[-1] == "-DryRun"
