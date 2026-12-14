"""OS and platform detection."""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum


class OS(str, Enum):
    LINUX = "linux"
    MACOS = "macos"
    WSL = "wsl"
    WINDOWS = "windows"
    UNKNOWN = "unknown"


class PkgMgr(str, Enum):
    APT = "apt"
    DNF = "dnf"
    PACMAN = "pacman"
    ZYPPER = "zypper"
    BREW = "brew"
    WINGET = "winget"
    NONE = "none"


def no_console_window_flags() -> int:
    """Windows-only ``creationflags`` addend: ``CREATE_NO_WINDOW``.

    Mirrors ``corvin_operator/bridges/shared/agents/_win_shim.py``'s
    identically-named helper (kept local rather than imported — the
    installer has no dependency on the bridges/agents package). A
    console-subsystem child (here: ``python -m uvicorn`` / ``claude auth
    login``) spawned from a console-LESS parent gets a brand-new, visible
    console window unless told otherwise; today every caller in this
    installer already runs from an attached console (install.ps1 itself),
    so no window currently flashes — this closes the gap defensively
    before an unattended/headless installer invocation is ever added.

    Always safe to OR into any existing ``creationflags``: returns 0 on
    POSIX, and 0 if ``subprocess.CREATE_NO_WINDOW`` is unavailable (any
    non-Windows interpreter, including CI running these call sites under
    mocks on Linux/macOS).
    """
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class PlatformInfo:
    os_kind: OS = OS.UNKNOWN
    pkg_mgr: PkgMgr = PkgMgr.NONE
    has_systemd: bool = False
    brew_prefix: str = ""
    arch: str = ""
    warnings: list[str] = field(default_factory=list)


def detect() -> PlatformInfo:
    """Detect OS, package manager, and capabilities."""
    info = PlatformInfo()
    info.arch = _arch()

    if sys.platform == "win32":
        info.os_kind = OS.WINDOWS
        if _cmd_exists("winget"):
            info.pkg_mgr = PkgMgr.WINGET
        return info

    if sys.platform == "darwin":
        info.os_kind = OS.MACOS
        info.pkg_mgr = _detect_brew(info)
        return info

    # Linux / WSL
    if _is_wsl():
        info.os_kind = OS.WSL
        info.warnings.append(
            "WSL has no audio device by default — TTS read-aloud will be silent. "
            "Voice notes sent to your phone via Discord/Telegram still work."
        )
    else:
        info.os_kind = OS.LINUX

    if _cmd_exists("apt"):
        info.pkg_mgr = PkgMgr.APT
    elif _cmd_exists("dnf"):
        info.pkg_mgr = PkgMgr.DNF
    elif _cmd_exists("pacman"):
        info.pkg_mgr = PkgMgr.PACMAN
    elif _cmd_exists("zypper"):
        info.pkg_mgr = PkgMgr.ZYPPER
    else:
        info.warnings.append(
            "No known package manager (apt/dnf/pacman/zypper) — "
            "you may need to install tools manually."
        )

    info.has_systemd = _has_systemd()
    return info


def pkg_install(info: PlatformInfo, *packages: str) -> bool:
    """Install system packages via the detected package manager.

    Returns True on success, False on failure.
    """
    if not packages:
        return True
    if info.pkg_mgr == PkgMgr.NONE:
        print(f"⚠ No package manager — install manually: {' '.join(packages)}")
        return False

    # Unattended by design: the installer runs in one go and never prompts —
    # not even for a sudo password. Every system tool it installs is optional
    # (bundled or graceful fallbacks exist), so without root or passwordless
    # sudo the step is skipped and the exact command is printed for later.
    sudo: list[str] = []
    if info.pkg_mgr != PkgMgr.BREW and info.pkg_mgr != PkgMgr.WINGET:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            sudo = []
        elif _cmd_exists("sudo") and subprocess.run(
                ["sudo", "-n", "true"], capture_output=True, check=False).returncode == 0:
            sudo = ["sudo", "-n"]
        else:
            print(f"  ℹ Optional system tools skipped (no passwordless sudo): {' '.join(packages)}")
            print(f"    Install later with: {' '.join(_manual_cmd(info.pkg_mgr, packages))}")
            return False

    cmds: dict[PkgMgr, list[str]] = {
        PkgMgr.APT:    [*sudo, "apt-get", "install", "-y", "-q"],
        PkgMgr.DNF:    [*sudo, "dnf", "install", "-y"],
        PkgMgr.PACMAN: [*sudo, "pacman", "-S", "--noconfirm", "--needed"],
        PkgMgr.ZYPPER: [*sudo, "zypper", "--non-interactive", "install"],
        PkgMgr.BREW:   ["brew", "install"],
        PkgMgr.WINGET: ["winget", "install", "--silent"],
    }
    base = cmds[info.pkg_mgr]
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}

    if info.pkg_mgr == PkgMgr.APT:
        subprocess.run([*sudo, "apt-get", "update", "-qq"], check=False, env=env)

    result = subprocess.run(base + list(packages), check=False, env=env)
    return result.returncode == 0


# ── internals ──────────────────────────────────────────────────────────────

def _manual_cmd(pkg_mgr: PkgMgr, packages: tuple[str, ...]) -> list[str]:
    base = {
        PkgMgr.APT:    ["sudo", "apt-get", "install", "-y"],
        PkgMgr.DNF:    ["sudo", "dnf", "install", "-y"],
        PkgMgr.PACMAN: ["sudo", "pacman", "-S", "--needed"],
        PkgMgr.ZYPPER: ["sudo", "zypper", "install"],
    }.get(pkg_mgr, [])
    return base + list(packages)


def _cmd_exists(name: str) -> bool:
    try:
        result = subprocess.run(
            ["which", name] if sys.platform != "win32" else ["where", name],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except FileNotFoundError:
        # Fedora/RHEL/Arch/openSUSE container and minimal images ship no `which` binary: every
        # package manager then read as "not installed". Ask PATH directly.
        import shutil
        return shutil.which(name) is not None
    except Exception:
        return False


def _is_wsl() -> bool:
    try:
        proc_version = open("/proc/version", encoding="utf-8").read().lower()
        return "microsoft" in proc_version or "wsl" in proc_version
    except OSError:
        return False


def _has_systemd() -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-units"],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def _detect_brew(info: PlatformInfo) -> PkgMgr:
    """Detect and source Homebrew, return PkgMgr.BREW or PkgMgr.NONE."""
    for prefix in ("/opt/homebrew", "/usr/local"):
        brew_bin = f"{prefix}/bin/brew"
        if os.path.isfile(brew_bin):
            # Source brew into PATH for this process
            try:
                result = subprocess.run(
                    [brew_bin, "--prefix"],
                    capture_output=True,
                    text=True,
                    check=True, encoding="utf-8", errors="replace",
                )
                info.brew_prefix = result.stdout.strip()
                brew_path = f"{info.brew_prefix}/bin"
                if brew_path not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = brew_path + ":" + os.environ.get("PATH", "")
            except Exception:
                pass
            return PkgMgr.BREW
    return PkgMgr.NONE


def _arch() -> str:
    if sys.platform == "win32":
        import platform as _platform
        return _platform.machine().lower()  # e.g. "amd64" or "arm64"
    try:
        result = subprocess.run(["uname", "-m"], capture_output=True, text=True, check=False, encoding="utf-8", errors="replace")
        return result.stdout.strip()
    except Exception:
        return ""
