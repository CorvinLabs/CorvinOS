"""Installer behaviour on distributions that ship less than Ubuntu (Fedora/RHEL/Arch/openSUSE images)."""
from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX package managers")

from corvinOS.installer.steps import browser as browser_mod
from corvinOS.installer.steps import platform as plat


def test_cmd_exists_needs_no_which_binary(monkeypatch):
    """A `which` subprocess made every package manager "missing" on images without /usr/bin/which."""
    def boom(*a, **k):
        raise FileNotFoundError("which")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/zypper" if n == "zypper" else None)
    assert plat._cmd_exists("zypper") is True
    assert plat._cmd_exists("pacman") is False


def test_zypper_is_a_known_package_manager(monkeypatch):
    def no_which(*a, **k):
        raise FileNotFoundError("which")
    monkeypatch.setattr(subprocess, "run", no_which)
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/zypper" if n == "zypper" else None)
    monkeypatch.setattr(plat, "_is_wsl", lambda: False)
    monkeypatch.setattr(plat, "_has_systemd", lambda: False)
    assert plat.detect().pkg_mgr == plat.PkgMgr.ZYPPER
    assert plat._manual_cmd(plat.PkgMgr.ZYPPER, ("git",))[:3] == ["sudo", "zypper", "install"]


@pytest.mark.parametrize("tool, want", [
    ("apt-get", "sudo apt-get install libatomic1"),
    ("dnf", "sudo dnf install libatomic"),
    ("pacman", "sudo pacman -S gcc-libs"),
])
def test_playwright_driver_missing_libatomic_names_the_package(monkeypatch, tool, want):
    """Measured on ubuntu:24.04: the driver's bundled node needs libatomic.so.1; install-deps cannot help."""
    monkeypatch.setattr(shutil, "which", lambda n: "/x/" + n if n == tool else None)
    out = "playwright/driver/node: error while loading shared libraries: libatomic.so.1: cannot open shared object file"
    assert browser_mod._driver_lib_remedy(out) == want
    assert browser_mod._driver_lib_remedy("all good") == ""
