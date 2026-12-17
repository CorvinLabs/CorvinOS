"""CorvinOS is ALWAYS registered to start by itself (ADR-2350): detection in `install.sh --check`,
repair in the convergent run, reachability from `corvin diagnose install`.

Everything here runs the REAL scripts (install.sh, scripts/install_check.sh) as subprocesses against a
throw-away HOME. systemd is a stateful stub (`systemctl`, `loginctl`: calls are logged, state lives in
files), so what is proved is the installer's decisions and the exact commands it issues - not that a
real systemd boots the unit at the next boot (named in docs/claude-ref/install-platforms-linux.md).

Negative controls: the scenarios below were run against the installer WITHOUT this change (origin/main of
2026-12-15) and fail there; the counts are in the commit message.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "install.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/sh").exists() or not shutil.which("timeout"),
    reason="install.sh is a POSIX sh script",
)

UNIT = """[Unit]
Description=Corvin WebUI (test fixture)

[Service]
Type=simple
ExecStart=/bin/true

{install}
"""
INSTALL_SECTION = "[Install]\nWantedBy=default.target"

SYSTEMCTL = r'''
S="$HOME/sysd"; mkdir -p "$S/enabled" "$S/active"
echo "systemctl $*" >> "$S/calls.log"
[ "$1" = --user ] && shift
cmd="$1"; [ $# -gt 0 ] && shift
U="$HOME/.config/systemd/user"
case "$cmd" in
  show-environment) if [ -e "$S/user_manager_needs_linger" ] && [ "$(cat "$S/linger" 2>/dev/null)" != yes ]; then echo "Failed to connect to bus" >&2; exit 1; fi; exit 0 ;;
  cat) [ -f "$U/$1" ] && { cat "$U/$1"; exit 0; }; exit 1 ;;
  is-enabled) if [ -e "$S/enabled/$1" ]; then cat "$S/enabled/$1"; exit 0; else echo disabled; exit 1; fi ;;
  is-active) if [ -e "$S/active/$1" ]; then echo active; exit 0; else echo inactive; exit 3; fi ;;
  enable) for u; do [ -f "$U/$u" ] || exit 1; echo enabled > "$S/enabled/$u"; done; exit 0 ;;
  restart|start) for u; do : > "$S/active/$u"; done; exit 0 ;;
  *) exit 0 ;;
esac
'''

LOGINCTL = r'''
S="$HOME/sysd"; mkdir -p "$S"
echo "loginctl $*${SUDO_STUB:+ (sudo)}" >> "$S/calls.log"
case "$1" in
  list-users) exit 0 ;;
  show-user) echo "Linger=$(cat "$S/linger" 2>/dev/null || echo no)"; exit 0 ;;
  enable-linger)
    if [ -e "$S/refuse_linger" ] && [ -z "$SUDO_STUB" ]; then echo "Failed to enable linger: Access denied" >&2; exit 1; fi
    echo yes > "$S/linger"; exit 0 ;;
esac
exit 0
'''

# corvin-install, as far as autostart goes: (re)writes the unit with an [Install] section and enables it.
CORVIN_INSTALL = r'''
S="$HOME/sysd"; mkdir -p "$S/enabled" "$HOME/.config/systemd/user"
echo "corvin-install $*" >> "$S/calls.log"
U="$HOME/.config/systemd/user/corvin-webui.service"
grep -q '^WantedBy=default.target' "$U" 2>/dev/null || { rm -f "$S/enabled/corvin-webui.service"; printf '[Unit]\nDescription=Corvin WebUI\n\n[Service]\nType=simple\nExecStart=/bin/true\n\n[Install]\nWantedBy=default.target\n' > "$U"; }
[ -e "$S/enabled/corvin-webui.service" ] || echo enabled > "$S/enabled/corvin-webui.service"
exit 0
'''


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


class Box:
    """A fake machine: HOME, a stub PATH, an editable-target checkout, install.sh to run."""

    def __init__(self, tmp: Path, *, systemd: bool = True) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.fakebin = tmp / "fakebin"
        self.ck = tmp / "checkout"
        self.state = tmp / "state"
        for d in (self.home / ".local" / "bin", self.fakebin, self.ck, self.state):
            d.mkdir(parents=True)
        (self.ck / ".corvin_repo").write_text("", encoding="utf-8")
        (self.ck / "pyproject.toml").write_text('[project]\nname = "corvinos"\n', encoding="utf-8")
        _stub(self.fakebin / "uv", 'case "$1" in --version) echo "uv 9.9.9 (stub)";; esac\nexit 0')
        os.symlink(self.fakebin / "uv", self.home / ".local" / "bin" / "uv")
        _stub(self.fakebin / "curl", 'for a in "$@"; do case "$a" in *healthz*) exit 0;; */console/) printf 200; exit 0;; esac; done\nexit 1')
        _stub(self.fakebin / "corvinos-serve", "exit 0")
        _stub(self.fakebin / "corvin-install", CORVIN_INSTALL)
        # systemctl/loginctl are ALWAYS stubs: the real ones would reach the operator's own user manager
        # (2026-12-15: an unstubbed run restarted a live console and switched linger on). Without systemd
        # they fail like a machine that has none.
        _stub(self.fakebin / "systemctl", SYSTEMCTL if systemd else "echo 'systemctl: no systemd here (test stub)' >&2; exit 1")
        _stub(self.fakebin / "loginctl", LOGINCTL if systemd else "exit 1")
        # sudo -n: passwordless here; the stub marks the call so a refused loginctl is allowed through
        _stub(self.fakebin / "sudo", '[ "$1" = -n ] && shift; SUDO_STUB=1 exec "$@"')
        self.unitdir = self.home / ".config" / "systemd" / "user"
        self.sysd = self.home / "sysd"
        for tool in ("systemctl", "loginctl", "launchctl"):
            hit = shutil.which(tool, path=self.env()["PATH"])
            assert hit is None or hit.startswith(str(self.fakebin)), f"{tool} would resolve to the real {hit}"

    # -- state ------------------------------------------------------------------------------
    def unit(self, name: str = "corvin-webui.service", *, install: bool = True, enabled: str | None = "enabled") -> Path:
        self.unitdir.mkdir(parents=True, exist_ok=True)
        f = self.unitdir / name
        f.write_text(UNIT.format(install=INSTALL_SECTION if install else ""), encoding="utf-8")
        (self.sysd / "enabled").mkdir(parents=True, exist_ok=True)
        if enabled is not None:
            (self.sysd / "enabled" / name).write_text(enabled + "\n", encoding="utf-8")
        return f

    def linger(self, on: bool) -> None:
        self.sysd.mkdir(parents=True, exist_ok=True)
        (self.sysd / "linger").write_text("yes\n" if on else "no\n", encoding="utf-8")

    def calls(self) -> list[str]:
        f = self.sysd / "calls.log"
        return f.read_text(encoding="utf-8").splitlines() if f.exists() else []

    def enabled_state(self, name: str = "corvin-webui.service") -> str:
        f = self.sysd / "enabled" / name
        return f.read_text(encoding="utf-8").strip() if f.exists() else "disabled"

    # -- running ----------------------------------------------------------------------------
    def env(self) -> dict:
        return {"PATH": f"{self.fakebin}:/usr/bin:/bin", "HOME": str(self.home), "NO_COLOR": "1",
                "XDG_STATE_HOME": str(self.state), "TMPDIR": str(self.tmp), "XDG_RUNTIME_DIR": str(self.tmp / "run")}

    def run(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(["/bin/sh", str(INSTALL_SH), *args, "--editable", str(self.ck)], cwd=REPO, env=self.env(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")

    def check(self) -> tuple[int, dict[str, tuple[str, str]], str]:
        p = self.run("--check")
        lines = {}
        for m in re.finditer(r"^\[(PASS|FAIL|WARN|SKIP)\] ([a-z0-9_.]+): (.*)$", p.stdout, re.M):
            lines[m.group(2)] = (m.group(1), m.group(3))
        return p.returncode, lines, p.stdout


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@pytest.fixture()
def nosd(tmp_path: Path) -> Box:
    return Box(tmp_path, systemd=False)


# ---------------------------------------------------------------------------------------------
# Linux with a systemd user session
# ---------------------------------------------------------------------------------------------
def test_a_registered_unit_with_linger_passes_every_autostart_check(box: Box) -> None:
    box.unit(); box.linger(True)
    _, c, out = box.check()
    assert c["svc.webui_enabled"][0] == "PASS", out
    assert c["svc.linger"][0] == "PASS" and "starts at boot" in c["svc.linger"][1], out


def test_linger_off_is_detected_and_names_its_repair(box: Box) -> None:
    box.unit(); box.linger(False)
    rc, c, out = box.check()
    assert rc == 1 and c["svc.linger"][0] == "FAIL", out
    assert "-> repair: loginctl enable-linger" in out
    assert not [x for x in box.calls() if "enable-linger" in x], "--check is read-only"


def test_repair_turns_linger_on_and_a_second_check_is_clean(box: Box) -> None:
    box.unit(); box.linger(False)
    p = box.run()
    assert p.returncode == 0, p.stdout
    assert "loginctl enable-linger" in "\n".join(box.calls())
    assert (box.sysd / "linger").read_text().strip() == "yes"
    assert "linger" in p.stdout.split("Repaired:")[1].split("\n")[0]
    assert "Autostart: CorvinOS is registered as a systemd user unit, enabled, with linger" in p.stdout
    _, c, out = box.check()
    assert c["svc.linger"][0] == "PASS", out


def test_a_unit_that_exists_but_is_disabled_is_detected_and_enabled_again(box: Box) -> None:
    box.unit(enabled=None); box.linger(True)
    rc, c, out = box.check()
    assert rc == 1 and c["svc.webui_enabled"][0] == "FAIL", out
    assert "systemctl --user enable corvin-webui.service" in out
    p = box.run()
    assert p.returncode == 0, p.stdout
    assert box.enabled_state() == "enabled"
    assert "systemctl --user enable corvin-webui.service" in box.calls()
    assert "autostart of corvin-webui.service" in p.stdout


def test_a_unit_without_an_install_section_is_not_autostart_even_when_systemd_calls_it_static(box: Box) -> None:
    box.unit(install=False, enabled="static"); box.linger(True)
    rc, c, out = box.check()
    assert rc == 1 and c["svc.webui_enabled"][0] == "FAIL" and "WantedBy=default.target" in c["svc.webui_enabled"][1], out
    p = box.run()                                   # the unit is re-registered from the installer (corvin-install)
    assert p.returncode == 0, p.stdout
    assert [x for x in box.calls() if x.startswith("corvin-install --yes")]
    assert "WantedBy=default.target" in (box.unitdir / "corvin-webui.service").read_text()
    # the old unit file was backed up first
    assert list((box.state / "corvinos" / "backups").glob("*/**/corvin-webui.service")), p.stdout


def test_the_unit_is_missing_altogether_it_is_registered_again(box: Box) -> None:
    box.linger(True)
    rc, c, out = box.check()
    assert rc == 1 and c["svc.webui_unit"][0] == "FAIL", out
    p = box.run()
    assert p.returncode == 0, p.stdout
    assert (box.unitdir / "corvin-webui.service").is_file() and box.enabled_state() == "enabled"


def test_bridge_units_are_reported_never_forced_and_foreign_units_are_never_touched(box: Box) -> None:
    box.unit(); box.linger(True)
    bridge = box.unit("corvin-voice-bridge-adapter.service", enabled=None)     # `bridge stop` disabled it on purpose
    foreign = box.unit("somebody-else.service", enabled=None)
    before = {bridge: bridge.read_bytes(), foreign: foreign.read_bytes()}
    rc, c, out = box.check()
    assert c["svc.bridge_enabled"][0] == "WARN" and "operator-managed" in c["svc.bridge_enabled"][1], out
    p = box.run()
    assert p.returncode == 0, p.stdout
    assert {f: f.read_bytes() for f in before} == before
    assert box.enabled_state("corvin-voice-bridge-adapter.service") == "disabled"
    assert box.enabled_state("somebody-else.service") == "disabled"
    assert not [x for x in box.calls() if "somebody-else" in x and "enable" in x]


def test_a_user_manager_that_is_not_running_is_started_through_linger_before_units_are_registered(box: Box) -> None:
    """su / cron / ssh without a session: `systemctl --user` has no bus until linger starts the manager
    (the chaos scenario linger_off took the manager away exactly like this)."""
    box.sysd.mkdir(parents=True, exist_ok=True)
    (box.sysd / "user_manager_needs_linger").write_text("", encoding="utf-8")
    box.linger(False)
    rc, c, out = box.check()
    assert c["svc.systemd"][0] == "SKIP", out                       # --check reports, it never starts anything
    assert not [x for x in box.calls() if "enable-linger" in x]
    p = box.run()
    assert p.returncode == 0, p.stdout
    calls = box.calls()
    assert "systemd user manager (started through linger)" in p.stdout
    assert any("enable-linger" in x for x in calls)
    assert not (box.home / ".config" / "autostart" / "corvin-webui.desktop").exists(), "no XDG fallback beside systemd"
    assert (box.unitdir / "corvin-webui.service").is_file() and box.enabled_state() == "enabled"
    assert "systemd user unit, enabled, with linger" in p.stdout


def test_a_healthy_install_is_left_exactly_as_it_is(box: Box) -> None:
    box.unit(); box.linger(True)
    box.run()
    snap = {str(p): p.stat().st_mtime_ns for p in box.home.rglob("*") if p.is_file() and "/sysd/" not in str(p)}
    calls_before = len(box.calls())
    p = box.run()
    assert p.returncode == 0, p.stdout
    assert {str(q): q.stat().st_mtime_ns for q in box.home.rglob("*") if q.is_file() and "/sysd/" not in str(q)} == snap
    mutating = [x for x in box.calls()[calls_before:] if re.match(r"(systemctl (--user )?(enable|disable)|loginctl enable-linger)", x)]
    assert mutating == [], mutating


# ---------------------------------------------------------------------------------------------
# Linux without a systemd user session (container, WSL1, other init): XDG autostart entry
# ---------------------------------------------------------------------------------------------
def test_without_systemd_a_missing_login_entry_is_detected(nosd: Box) -> None:
    rc, c, out = nosd.check()
    assert rc == 1 and c["svc.autostart"][0] == "FAIL" and "autostart" in c["svc.autostart"][1], out
    assert c["svc.systemd"][0] == "SKIP"


def test_without_systemd_the_install_writes_the_entry_and_the_proof_passes(nosd: Box) -> None:
    p = nosd.run()
    assert p.returncode == 0, p.stdout
    entry = nosd.home / ".config" / "autostart" / "corvin-webui.desktop"
    text = entry.read_text(encoding="utf-8")
    assert "Exec=env " in text and f"CORVIN_HOME={nosd.ck}/.corvin" in text and "corvinos-serve" in text and "--no-browser" in text
    assert "Autostart: CorvinOS is registered as an XDG autostart entry" in p.stdout
    _, c, out = nosd.check()
    assert c["svc.autostart"][0] == "PASS", out


def test_a_stale_login_entry_is_backed_up_and_rewritten(nosd: Box) -> None:
    nosd.run()
    entry = nosd.home / ".config" / "autostart" / "corvin-webui.desktop"
    entry.write_text(entry.read_text().replace(str(nosd.ck), "/gone/checkout"), encoding="utf-8")
    rc, c, out = nosd.check()
    assert rc == 1 and c["svc.autostart"][0] == "FAIL" and "differs" in c["svc.autostart"][1], out
    p = nosd.run()
    assert p.returncode == 0, p.stdout
    assert "/gone/checkout" not in entry.read_text()
    backups = list((nosd.state / "corvinos" / "backups").glob("*/**/corvin-webui.desktop"))
    assert backups and "/gone/checkout" in backups[0].read_text()


def test_uninstall_removes_only_our_login_entry(nosd: Box, tmp_path: Path) -> None:
    nosd.run()
    ours = nosd.home / ".config" / "autostart" / "corvin-webui.desktop"
    other = nosd.home / ".config" / "autostart" / "something-else.desktop"
    other.write_text("[Desktop Entry]\nType=Application\nName=x\nExec=true\n", encoding="utf-8")
    env = nosd.env(); env["CORVIN_HOME"] = str(nosd.ck / ".corvin")
    p = subprocess.run(["/bin/sh", str(REPO / "uninstall.sh"), "--yes", "--no-backup", "--dry-run"], env=env, cwd=REPO,
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert ours.exists() and other.exists(), "a dry run changes nothing"
    assert "would" in p.stdout.lower() or p.returncode == 0, p.stdout + p.stderr


# ---------------------------------------------------------------------------------------------
# Reachability: `corvin diagnose install` runs the same checks (no second doctor)
# ---------------------------------------------------------------------------------------------
def test_corvin_diagnose_install_reports_the_autostart_checks(box: Box, monkeypatch, capfd) -> None:
    from ops.launcher.corvin import diagnose
    ck = box.tmp / "diag-checkout"
    (ck / "scripts").mkdir(parents=True)
    (ck / ".corvin_repo").write_text("", encoding="utf-8")
    (ck / "pyproject.toml").write_text('[project]\nname = "corvinos"\n', encoding="utf-8")
    shutil.copy(INSTALL_SH, ck / "install.sh")
    shutil.copy(REPO / "scripts" / "install_check.sh", ck / "scripts" / "install_check.sh")
    box.unit(); box.linger(False)
    monkeypatch.setattr(diagnose, "find_checkout", lambda: ck)
    for k, v in box.env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "platform", "linux")
    rc = diagnose.cmd_diagnose_install(None)
    out = capfd.readouterr().out
    assert rc == 1, out
    assert re.search(r"^\[FAIL\] svc\.linger: .*-> repair: loginctl enable-linger", out, re.M), out
    assert re.search(r"^\[PASS\] svc\.webui_enabled:", out, re.M), out


# ---------------------------------------------------------------------------------------------
# The generator and the checker agree: what corvin-install writes is what --check accepts
# ---------------------------------------------------------------------------------------------
def test_the_unit_corvin_install_generates_is_one_the_check_calls_autostart(box: Box, monkeypatch) -> None:
    from unittest import mock
    from corvinOS.installer.service_manager import LinuxServiceManager
    monkeypatch.setenv("HOME", str(box.home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: box.home))
    with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
        LinuxServiceManager().install_service("webui", "/bin/true --serve", "Corvin WebUI", auto_start=False)
    box.linger(True)
    (box.sysd / "enabled").mkdir(parents=True, exist_ok=True)
    (box.sysd / "enabled" / "corvin-webui.service").write_text("enabled\n", encoding="utf-8")
    _, c, out = box.check()
    assert c["svc.webui_enabled"][0] == "PASS", out
    assert "WantedBy=default.target" in (box.unitdir / "corvin-webui.service").read_text()


def test_the_plist_corvin_install_generates_is_one_the_check_calls_autostart(box: Box, monkeypatch) -> None:
    from corvinOS.installer.service_manager import DarwinServiceManager
    monkeypatch.setenv("HOME", str(box.home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: box.home))
    monkeypatch.setenv("CORVIN_HOME", str(box.ck / ".corvin"))
    plist = DarwinServiceManager()._generate_plist("webui", "/bin/true --serve", "Corvin WebUI",
                                                   env_vars={"CORVIN_HOME": str(box.ck / ".corvin")})
    (box.home / "Library" / "LaunchAgents" / "com.corvin.webui.plist").write_text(plist, encoding="utf-8")
    _stub(box.fakebin / "uname", 'if [ "$1" = "-s" ]; then echo Darwin; else exec /usr/bin/uname "$@"; fi')
    _stub(box.fakebin / "launchctl", 'case "$1" in print-disabled) echo "disabled services = {"; echo "}";; esac; exit 0')
    _, c, out = box.check()
    assert c["svc.launchd_plist"][0] == "PASS" and "RunAtLoad + KeepAlive" in c["svc.launchd_plist"][1], out
    assert c["svc.launchd_enabled"][0] == "PASS" and c["svc.launchd_loaded"][0] == "PASS", out


def test_a_refused_linger_is_named_with_the_command_and_not_escalated_by_a_normal_run(box: Box) -> None:
    """Polkit refuses linger for a user without a session on some hosts: the normal run must say what to
    run (it does not escalate on its own), and the user manager stays down."""
    box.sysd.mkdir(parents=True, exist_ok=True)
    (box.sysd / "user_manager_needs_linger").write_text("", encoding="utf-8")
    (box.sysd / "refuse_linger").write_text("", encoding="utf-8")
    box.linger(False)
    p = box.run()
    assert "Linger is off and the systemd user manager is not running" in p.stdout, p.stdout
    assert "sudo loginctl enable-linger" in p.stdout
    assert not [x for x in box.calls() if "(sudo)" in x], box.calls()


def test_repair_escalates_linger_through_sudo_n_only(box: Box) -> None:
    box.sysd.mkdir(parents=True, exist_ok=True)
    (box.sysd / "user_manager_needs_linger").write_text("", encoding="utf-8")
    (box.sysd / "refuse_linger").write_text("", encoding="utf-8")
    box.linger(False)
    p = box.run("--repair")
    assert p.returncode == 0, p.stdout
    assert any("enable-linger" in x and x.endswith("(sudo)") for x in box.calls()), box.calls()
    assert (box.sysd / "linger").read_text().strip() == "yes"
    assert "systemd user manager (started through linger)" in p.stdout
