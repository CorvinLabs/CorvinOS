"""Corvin universal installer package.

Pip-based, self-contained, cross-platform (Linux/macOS/Windows).
Entry point: python -m corvin_operator.installer [install|uninstall|status]
"""

import sys
from pathlib import Path

try:
    from importlib.metadata import version as _dist_version

    __version__ = _dist_version("corvinos")
except Exception:  # noqa: BLE001 — not installed as a distribution (source checkout)
    __version__ = "0.0.0+unknown"


def main_install():
    """Entry point for 'corvin-install' command."""
    sys.argv = [sys.argv[0], "install"] + sys.argv[1:]
    from corvinOS.installer.__main__ import main
    main()


def main_uninstall():
    """Entry point for 'corvin-uninstall' command.

    On Linux/macOS a source install hands over to ``uninstall.sh`` next to the
    package: it is self-contained, backs up first, and can delete the very
    tool venv this interpreter runs from (exec replaces this process).
    Wheel installs and Windows use the Python implementation below.
    """
    import os
    import shutil
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "uninstall.sh"
    if sys.platform != "win32" and script.is_file() and shutil.which("bash"):
        args = ["--yes" if a in ("--purge", "--force", "-y") else a for a in sys.argv[1:]]
        os.execvp("bash", ["bash", str(script), *args])
    ps_script = Path(__file__).resolve().parents[2] / "uninstall.ps1"
    powershell = shutil.which("powershell.exe") if sys.platform == "win32" else None
    if powershell and ps_script.is_file():
        sys.exit(_hand_over_to_uninstall_ps1(powershell, ps_script, sys.argv[1:]))
    sys.argv = [sys.argv[0], "uninstall"] + sys.argv[1:]
    from corvinOS.installer.__main__ import main
    main()


_PS_FLAGS = {"--purge": "-Yes", "--force": "-Yes", "-y": "-Yes", "--yes": "-Yes",
             "--dry-run": "-DryRun", "--verify-only": "-VerifyOnly",
             "--keep-data": "-KeepData", "--no-backup": "-NoBackup"}


def uninstall_ps1_command(powershell: str, script: str, argv: list[str]) -> tuple[list[str], bool]:
    """The uninstall.ps1 command line for corvin-uninstall's arguments, and whether it may run in this window.

    A dry run or a leftover scan changes nothing and runs here. A real uninstall runs in a NEW
    window while this process ends: corvin-uninstall runs from the uv tool venv that
    uninstall.ps1 removes, and Windows keeps a running python.exe's files locked. As a child
    of this process the uninstall stopped every CorvinOS process except its own launcher and
    then reported that very tool venv as a leftover.
    """
    args = [_PS_FLAGS.get(a, a) for a in argv]
    inline = "-DryRun" in args or "-VerifyOnly" in args
    cmd = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass"]
    if not inline:
        cmd.append("-NoExit")  # the window stays open, so its result can be read
    return [*cmd, "-File", script, *args], inline


def _hand_over_to_uninstall_ps1(powershell: str, script: Path, argv: list[str]) -> int:
    import shutil
    import subprocess
    import tempfile

    # A copy: the script may remove the folder it lives in (an installer-managed source tree).
    copy = Path(tempfile.gettempdir()) / "corvinos-uninstall.ps1"
    shutil.copyfile(script, copy)
    cmd, inline = uninstall_ps1_command(powershell, str(copy), argv)
    if inline:
        return subprocess.run(cmd, check=False).returncode
    subprocess.Popen(cmd, creationflags=subprocess.CREATE_NEW_CONSOLE)
    print("CorvinOS is being removed in a new window (this command runs from the very")
    print("installation it removes, so it has to end first). Follow the steps there.")
    return 0


def main_restore():
    """Entry point for 'corvin-restore' command."""
    sys.argv = [sys.argv[0], "restore"] + sys.argv[1:]
    from corvinOS.installer.__main__ import main
    main()
