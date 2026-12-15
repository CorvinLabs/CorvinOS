"""Execution tests for install.sh — the real one-liner installer entry point.

Confirmed test blind spot (repo-wide grep across every test that mentions
`install.sh` / `install.ps1`): every existing hit is a *text-level* assertion —
`_INSTALL_SH.read_text()` fed through a regex (URL pinning in
test_installer_health_probe.py) or a heredoc-body diff (supervisor parity in
test_windows_supervisor_parity.py). None of them ever invoke `sh install.sh`
as a real subprocess, so the script's actual control flow — CLI arg parsing
with die-on-unknown-arg, the editable-path validation, the curl/wget
bootstrap-or-die branch, the "corvinos-serve must land on PATH" die, and the
happy-path readiness/cheat-sheet render — has never been exercised by any
test in this repo.

This file closes that gap by running the real script (POSIX `sh`, matching
its own shebang) as a subprocess:

  * fast, no-mocking tests that hit `die()` paths before any network call is
    attempted (arg parsing, editable-path validation, missing curl+wget) —
    these need nothing but an empty PATH, since everything before them is a
    shell builtin;
  * a stubbed-PATH "happy path" test that fakes `uv` and `curl` (and,
    separately, omits a `corvinos-serve` stub) to drive the script all the
    way through its real install → readiness-poll → cheat-sheet flow, or into
    its real "corvinos-serve not on PATH" die(), without touching the
    network or spawning a real server.

install.ps1 needs a Windows/pwsh runner (this sandbox is Linux-only) and is
intentionally left to a follow-up; see the review notes that produced this
file for that scoping call.
"""
from __future__ import annotations

import os
import stat
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_INSTALL_SH = _REPO / "install.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/sh").exists(),
    reason="install.sh is a POSIX sh script; needs a real /bin/sh interpreter",
)


def _run(args: list[str], *, env: dict[str, str] | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    """Execute the real install.sh as a subprocess, never touching the real
    network/PATH unless the caller explicitly builds that into `env`."""
    env = dict(env) if env is not None else {}
    # A private TMPDIR: install.sh takes a machine-wide setup lock there, and
    # a test must never contend with (or leave a lock behind for) a real
    # install/update on the same host.
    env.setdefault("TMPDIR", tempfile.mkdtemp(prefix="install-sh-test-"))
    # Since 2026-11-19 the lock and the log live in a per-user state directory
    # (${XDG_STATE_HOME:-$HOME/.local/state}/corvinos), not in TMPDIR. Keep it
    # private too, or a test run would use the operator's real state dir.
    env.setdefault("XDG_STATE_HOME", tempfile.mkdtemp(prefix="install-sh-state-"))
    return subprocess.run(
        ["/bin/sh", str(_INSTALL_SH), *args],
        cwd=_REPO,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout, encoding="utf-8", errors="replace",
    )


def _write_stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


# ── syntax ────────────────────────────────────────────────────────────────


def test_install_sh_passes_posix_shell_syntax_check() -> None:
    """`sh -n` parses the script without executing it — the cheapest possible
    real-interpreter check, and one that catches quoting/heredoc breakage
    that no text-regex test can (e.g. an unbalanced quote in a printf that a
    grep for a URL literal would never notice)."""
    result = subprocess.run(
        ["/bin/sh", "-n", str(_INSTALL_SH)],
        capture_output=True,
        text=True,
        timeout=10, encoding="utf-8", errors="replace",
    )
    assert result.returncode == 0, result.stderr


# ── argument parsing (die() before any network call) ───────────────────────


def test_unknown_argument_dies_with_usage_message() -> None:
    result = _run(["--this-flag-does-not-exist"])
    assert result.returncode == 1
    assert "Unknown argument: --this-flag-does-not-exist" in result.stderr
    assert "Usage:" in result.stderr


def test_editable_flag_without_value_dies() -> None:
    # `--editable` is the last token with no path following it — must hit
    # the `[ $# -lt 2 ] && die ...` guard, not a shell arity crash.
    result = _run(["--editable"])
    assert result.returncode == 1
    assert "--editable requires a path argument" in result.stderr


def test_editable_short_flag_without_value_dies() -> None:
    result = _run(["-e"])
    assert result.returncode == 1
    assert "--editable requires a path argument" in result.stderr


def test_editable_path_that_does_not_exist_dies() -> None:
    result = _run(["--editable", "/definitely/not/a/real/path/corvin-xyz"])
    assert result.returncode == 1
    assert "Editable path does not exist" in result.stderr


# ── local-checkout-only: no download mode, no PyPI mode ────────────────────


def test_editable_path_that_is_not_a_checkout_dies(tmp_path) -> None:
    result = _run(["--editable", str(tmp_path)])
    assert result.returncode == 1
    assert "Not a CorvinOS checkout" in result.stderr
    assert "git clone https://github.com/CorvinLabs/CorvinOS.git" in result.stderr


def test_run_outside_a_checkout_dies_before_any_download(tmp_path) -> None:
    """The former `curl … | sh` mode fetched main into a managed tree. It is
    gone: a copy of install.sh that does not sit in a checkout must refuse
    immediately — with PATH empty, so reaching any download step would fail
    with a different message."""
    stray = tmp_path / "install.sh"
    shutil.copy(_INSTALL_SH, stray)
    result = subprocess.run(
        ["/bin/sh", str(stray)], capture_output=True, text=True, timeout=20,
        env={"PATH": "", "TMPDIR": str(tmp_path)}, encoding="utf-8", errors="replace",
    )
    assert result.returncode == 1
    assert "must be run from inside a CorvinOS checkout" in result.stderr
    assert "git clone https://github.com/CorvinLabs/CorvinOS.git" in result.stderr
    assert "curl or wget" not in result.stderr


def test_piped_stdin_mode_is_refused(tmp_path) -> None:
    """`curl … | sh` runs the script from stdin: $0 is `sh`, not a path."""
    result = subprocess.run(
        ["/bin/sh"], input=_INSTALL_SH.read_text(encoding="utf-8"),
        capture_output=True, text=True, timeout=20,
        env={"PATH": "", "TMPDIR": str(tmp_path)}, cwd=str(tmp_path), encoding="utf-8", errors="replace",
    )
    assert result.returncode == 1
    assert "must be run from inside a CorvinOS checkout" in result.stderr


def test_pypi_flag_is_gone() -> None:
    result = _run(["--pypi"])
    assert result.returncode == 1
    assert "Unknown argument: --pypi" in result.stderr


# ── network bootstrap: die() when neither curl nor wget is available ───────


def _tools(tmp_path: Path, names) -> Path:
    """A PATH directory holding only the named tools (symlinks) - so a test controls exactly what the script can run."""
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    for t in names:
        src = shutil.which(t)
        if src and not (tools / t).exists():
            os.symlink(src, tools / t)
    return tools


# What install.sh itself runs before it reaches the curl/wget check: the preflight (`sh`, `uname`, `tar`, `gzip`) and the lock.
_BEFORE_CURL = ("sh", "uname", "tar", "gzip", "id", "mkdir", "rm", "cat", "sleep", "find", "date", "chmod")


def test_missing_curl_and_wget_dies_with_clear_message(tmp_path) -> None:
    # No curl, no wget, no uv: only what the script needs BEFORE that check is on PATH (the preflight refuses a
    # machine without tar/gzip with its own message, which is the right answer there), so this genuinely
    # exercises the "no uv, no curl, no wget" failure path.
    result = _run([], env={"PATH": str(_tools(tmp_path, _BEFORE_CURL)), "HOME": str(tmp_path), "TMPDIR": str(tmp_path)})
    assert result.returncode == 1
    # install.sh first tries to auto-install curl via a package manager (line ~143) and
    # only falls through to the uv-bootstrap message when one exists; both paths die
    # with a "curl or wget" message and exit 1.
    assert "curl or wget" in result.stderr


# ── stubbed-PATH integration: drive the real happy path end-to-end ─────────


@pytest.fixture()
def _stubbed_env(tmp_path: Path):
    """Build a fake PATH + HOME that make install.sh's real control flow run
    to completion without any real network access or process spawn.

    Key realism point this test caught: install.sh does
        export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    unconditionally right after the initial `command -v uv` check, which
    means a stub `uv` placed only earlier in PATH gets silently shadowed by
    a REAL uv already installed at the real $HOME/.local/bin on the box
    running the test. The fixture must therefore also point HOME at an
    isolated directory with the stub uv linked into .local/bin, or the test
    exercises the real `uv tool install` against a fake --editable target
    and fails for an unrelated reason.
    """
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fakehome = tmp_path / "home"
    (fakehome / ".local" / "bin").mkdir(parents=True)
    (fakehome / ".cargo" / "bin").mkdir(parents=True)

    _write_stub(
        fakebin / "uv",
        """
echo "$@" >> "$HOME/uv-args.log"
case "$1" in
  --version) echo "uv 9.9.9 (stub)"; exit 0 ;;
  tool) exit 0 ;;
  *) exit 0 ;;
esac
""",
    )
    # Fake curl: report the console healthz probe as instantly ready, fail
    # every other URL (PyPI version lookup, etc.) so the script is
    # forced down its real fail-soft / already-satisfied branches instead of
    # touching the network.
    _write_stub(
        fakebin / "curl",
        """
for a in "$@"; do
  case "$a" in
    *healthz*) exit 0 ;;
    # the readiness probe: `curl -s -o /dev/null -w '%{http_code}' .../console/`
    */console/) printf 200; exit 0 ;;
  esac
done
exit 1
""",
    )
    os.symlink(fakebin / "uv", fakehome / ".local" / "bin" / "uv")
    # install.sh asks systemd/logind about the user manager and linger: these runs must never reach the
    # real ones (a test once restarted a live console and switched linger on). A machine without systemd:
    _write_stub(fakebin / "systemctl", "exit 1")
    _write_stub(fakebin / "loginctl", "exit 1")

    editable_dir = tmp_path / "editable-target"
    editable_dir.mkdir()
    # install.sh only accepts a real CorvinOS checkout as --editable target.
    (editable_dir / ".corvin_repo").write_text("", encoding="utf-8")
    (editable_dir / "pyproject.toml").write_text("[project]\nname = \"corvinos\"\n", encoding="utf-8")

    env = {
        "PATH": f"{fakebin}:/usr/bin:/bin",
        "HOME": str(fakehome),
    }
    return fakebin, editable_dir, env


def test_happy_path_reaches_ready_banner_with_no_hermes(_stubbed_env) -> None:
    fakebin, editable_dir, env = _stubbed_env
    _write_stub(fakebin / "corvinos-serve", "exit 0")

    result = _run(["--editable", str(editable_dir)], env=env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "CorvinOS is ready!" in result.stdout
    # "Up" means /console/ answered 200 with the SPA shell, not only healthz.
    assert "waiting for the console" in result.stdout or "Console already running" in result.stdout
    assert f"Installing CorvinOS from {editable_dir}" in result.stdout


def test_editable_install_carries_the_browser_extra(_stubbed_env) -> None:
    """I5 (2026-07-20): the dev/editable branch must write [browser] into the
    uv receipt too — without it, the next `uv tool upgrade` rebuilds the venv
    from an extra-less receipt and silently wipes playwright (the same
    upgrade-wipe the non-editable branch already guards against)."""
    fakebin, editable_dir, env = _stubbed_env
    _write_stub(fakebin / "corvinos-serve", "exit 0")

    result = _run(["--editable", str(editable_dir)], env=env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    uv_log = Path(env["HOME"]) / "uv-args.log"
    logged = uv_log.read_text(encoding="utf-8") if uv_log.exists() else ""
    assert f"{editable_dir}[browser]" in logged, logged


def test_missing_corvinos_serve_on_path_dies_with_clear_message(_stubbed_env) -> None:
    # Deliberately do NOT stub corvinos-serve: the real
    # `command -v corvinos-serve || die ...` guard (line ~113 of install.sh)
    # must fire instead of the script silently limping on to the readiness
    # loop with nothing actually installed.
    fakebin, editable_dir, env = _stubbed_env

    result = _run(["--editable", str(editable_dir)], env=env)

    assert result.returncode == 1
    assert "corvinos-serve" in result.stderr
    assert "is not on PATH" in result.stderr


# ── setup lock (shared with update.sh; the watchdog honours it) ────────────


def test_stale_lock_of_a_dead_process_is_taken_over(tmp_path) -> None:
    """A run killed mid-way leaves the lock behind. Taking it over when its
    owner is dead is what keeps later installs — and the watchdog, which
    stands down while the lock is held — from being blocked forever."""
    state = tmp_path / "state"
    lock = state / "corvinos" / "corvinos-setup.lock"
    lock.mkdir(parents=True)
    (state / "corvinos").chmod(0o700)
    (lock / "pid").write_text("999999", encoding="utf-8")  # no such process
    result = _run(["--this-flag-does-not-exist"],
                  env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path), "HOME": str(tmp_path),
                       "XDG_STATE_HOME": str(state)})
    # argument parsing happens first; a valid run must get past the lock:
    assert "Unknown argument" in result.stderr
    # Only the lock's own tools on PATH: past the lock the script must stop at
    # the very next check (no curl/wget), proving the lock was taken over.
    tools = _tools(tmp_path, _BEFORE_CURL)
    result = _run([], env={"PATH": str(tools), "TMPDIR": str(tmp_path), "HOME": str(tmp_path),
                           "XDG_STATE_HOME": str(state)})
    assert "another CorvinOS install/update is running" not in result.stderr
    assert "curl or wget" in result.stderr


def test_live_lock_blocks_a_second_run(tmp_path) -> None:
    state = tmp_path / "state"
    lock = state / "corvinos" / "corvinos-setup.lock"
    lock.mkdir(parents=True)
    (state / "corvinos").chmod(0o700)
    (lock / "pid").write_text(str(os.getpid()), encoding="utf-8")  # alive: this test process
    result = _run([], env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path), "HOME": str(tmp_path),
                           "XDG_STATE_HOME": str(state)})
    assert result.returncode == 1
    assert "another CorvinOS install/update is running" in result.stderr
    assert lock.is_dir(), "a live owner's lock must never be removed"
