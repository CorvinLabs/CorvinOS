"""macOS LaunchAgent / LaunchDaemon provisioning, proved through the real
`launchctl` boundary: a recording fake `launchctl` (tests/install_compat/macos_shim)
is first on PATH and answers like launchd - including its refusals - and every
generated plist is parsed with plistlib.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import stat
from pathlib import Path
from unittest import mock

import pytest

from corvinOS.installer import service_manager as sm

SHIM = Path(__file__).resolve().parent / "install_compat" / "macos_shim"


@pytest.fixture
def mac(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "John Doe"          # a space on purpose
    home.mkdir(parents=True)
    fakes = tmp_path / "fakebin"
    fakes.mkdir()
    for tool in ("launchctl",):
        (fakes / tool).symlink_to(SHIM / "fakes" / tool)
    state = tmp_path / "state"
    log = tmp_path / "calls.log"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CORVIN_HOME", str(home / ".corvin"))
    monkeypatch.setenv("PATH", f"{fakes}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MAC_SHIM_STATE", str(state))
    monkeypatch.setenv("MAC_SHIM_LOG", str(log))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    prog = home / "bin dir" / "python3"
    prog.parent.mkdir()
    prog.write_text("#!/bin/sh\n")
    prog.chmod(0o755)
    return type("Mac", (), {"home": home, "state": state, "log": log, "prog": prog})


def _calls(mac):
    return mac.log.read_text().splitlines() if mac.log.exists() else []


def _install(mac, name="webui", **kw):
    mgr = sm.DarwinServiceManager()
    mgr.install_service(name, f'"{mac.prog}" -m uvicorn app:app', "d", env_vars={"CORVIN_HOME": "/x"}, **kw)
    return mgr


def test_plist_is_valid_and_complete(mac):
    mgr = _install(mac, pre_exec='"/a b/python" "/c d/auto.py"')
    plist = plistlib.loads(mgr._plist_path("webui").read_bytes())
    assert plist["Label"] == "com.corvin.webui"
    assert plist["ProgramArguments"][0] == "/bin/bash" and plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    for k in ("StandardOutPath", "StandardErrorPath"):
        assert Path(plist[k]).parent.is_dir(), k            # launchd does not create it
    path = plist["EnvironmentVariables"]["PATH"].split(":")
    for need in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", str(mac.home / ".local" / "bin"),
                 str(mac.home / ".corvin" / "node" / "bin")):
        assert need in path, need
    assert plist["EnvironmentVariables"]["CORVIN_HOME"] == "/x"
    assert "exec" in plist["ProgramArguments"][2] and str(mac.prog) in plist["ProgramArguments"][2]


def test_program_arguments_are_absolute_and_a_spaced_path_stays_one_token(mac):
    mgr = _install(mac)
    pa = plistlib.loads(mgr._plist_path("webui").read_bytes())["ProgramArguments"]
    assert pa == [str(mac.prog), "-m", "uvicorn", "app:app"] and os.path.isabs(pa[0])


def test_relative_program_is_resolved_or_refused(mac):
    mgr = sm.DarwinServiceManager()
    with pytest.raises(ValueError):
        mgr.install_service("x", "definitely-not-installed --a", "d")
    mgr.install_service("x", "launchctl --a", "d")               # found on PATH -> absolute
    pa = plistlib.loads(mgr._plist_path("x").read_bytes())["ProgramArguments"]
    assert os.path.isabs(pa[0])


def test_install_uses_bootstrap_not_the_deprecated_load(mac):
    _install(mac)
    calls = _calls(mac)
    assert any(c.startswith("launchctl bootstrap gui/") for c in calls), calls
    assert not any(c.startswith("launchctl load") for c in calls), calls


def test_reinstall_is_idempotent_when_already_loaded(mac):
    mgr = _install(mac)
    mgr.install_service("webui", f'"{mac.prog}" --changed', "d")  # loaded -> must be replaced, not refused
    mgr.restart_service("webui")
    assert mgr.is_active("webui") and mgr.status("webui") == "loaded"
    calls = _calls(mac)
    assert sum(c.startswith("launchctl bootstrap") for c in calls) == 3
    assert any(c.startswith("launchctl bootout") for c in calls)


def test_stop_of_a_not_loaded_service_and_uninstall_are_quiet(mac):
    mgr = sm.DarwinServiceManager()
    mgr.disable_autostart("never-loaded")                        # bootout answers 3: not an error
    mgr = _install(mac)
    mgr.uninstall_service("webui")
    assert not mgr._plist_path("webui").exists() and not mgr.is_active("webui")


def test_status_matches_the_exact_label_not_a_prefix(mac):
    mgr = _install(mac, name="webui")
    assert mgr.is_active("webui")
    assert not mgr.is_active("web")                              # was a substring match: com.corvin.web in com.corvin.webui


def test_ssh_only_session_without_gui_domain_falls_back_to_user_domain(mac, monkeypatch):
    monkeypatch.setenv("MAC_FAKE_NO_GUI", "1")
    _install(mac)
    calls = _calls(mac)
    assert any(c.startswith("launchctl bootstrap user/") for c in calls), calls


def test_start_service_bootstraps_an_unloaded_agent_and_kickstarts_a_loaded_one(mac):
    mgr = _install(mac)
    mgr.disable_autostart("webui")
    mgr.start_service("webui")
    assert mgr.is_active("webui")
    mgr.start_service("webui")
    assert any(c.startswith("launchctl kickstart") for c in _calls(mac))


def test_xml_special_characters_survive(mac):
    mgr = sm.DarwinServiceManager()
    odd = mac.home / "q&a <x>" / "py"
    odd.parent.mkdir()
    odd.write_text("#!/bin/sh\n")
    odd.chmod(0o755)
    mgr.install_service("odd", f'"{odd}" --arg "a&b"', "d")
    pa = plistlib.loads(mgr._plist_path("odd").read_bytes())["ProgramArguments"]
    assert pa == [str(odd), "--arg", "a&b"]


def test_launchdaemon_plist_is_valid_and_loaded_in_the_system_domain(mac, monkeypatch, tmp_path):
    from corvinOS.installer import system_service_manager as ssm
    daemon_dir = tmp_path / "LaunchDaemons"
    daemon_dir.mkdir()
    monkeypatch.setattr(ssm.DarwinSystemServiceManager, "DAEMON_DIR", daemon_dir)
    monkeypatch.setattr(ssm, "is_elevated", lambda: True)
    monkeypatch.setattr(ssm, "current_user", lambda: "john")
    mgr = ssm.DarwinSystemServiceManager()
    mgr.install_service("webui", f'"{mac.prog}" -m x', "d", env_vars={"A": "b&c"})
    plist = plistlib.loads(mgr._plist_path("webui").read_bytes())
    assert plist["UserName"] == "john" and plist["EnvironmentVariables"]["A"] == "b&c"
    assert "/opt/homebrew/bin" in plist["EnvironmentVariables"]["PATH"]
    assert any(c.startswith("launchctl bootstrap system ") for c in _calls(mac))
    assert mgr.status("webui") == "loaded"
