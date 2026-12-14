"""scripts/install_preflight.sh - the pre-download "can this machine install CorvinOS" check.

Pure logic, driven with fake ``uname`` / ``ldd`` output through CORVIN_PREFLIGHT_* variables,
under every POSIX shell present (dash, busybox ash, bash) - the script must not need bash.
The real-distro proof is tests/e2e/fresh_system/distros/ (opt-in, Docker).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install_preflight.sh"
SHELLS = [s for s in ("dash", "bash") if shutil.which(s)] + (["busybox"] if shutil.which("busybox") else [])


def _cmd(shell: str, body: str) -> list[str]:
    argv = ["busybox", "ash"] if shell == "busybox" else [shell]
    return argv + ["-c", f'CORVIN_PREFLIGHT_SOURCE_ONLY=1; . "{SCRIPT}"; {body}']


def _run(shell: str, body: str, **env: str) -> subprocess.CompletedProcess:
    e = {**os.environ, **env}
    return subprocess.run(_cmd(shell, body), capture_output=True, text=True, env=e, timeout=30)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("ldd, want", [
    ("musl libc (x86_64)\nVersion 1.2.5", "musl"),
    ("ldd (Ubuntu GLIBC 2.39-0ubuntu8) 2.39", "glibc 2.39"),
    ("ldd (GNU libc) 2.17", "glibc 2.17"),
    ("ldd (Debian GLIBC 2.36-9+deb12u7) 2.36", "glibc 2.36"),
    ("glibc 2.34", "glibc 2.34"),
    ("garbage", "unknown"),
])
def test_libc_detection(shell, ldd, want):
    r = _run(shell, "corvin_libc", CORVIN_PREFLIGHT_LDD_OUTPUT=ldd, CORVIN_PREFLIGHT_FAKE="1")
    assert r.stdout == want, r.stderr


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("ldd, arch, needle", [
    ("musl libc (x86_64)", "x86_64", "musl"),
    ("ldd (GNU libc) 2.17", "x86_64", "too old"),
    ("ldd (GNU libc) 2.27", "x86_64", "too old"),
    ("ldd (Ubuntu GLIBC 2.39) 2.39", "riscv64", "architecture"),
    ("ldd (Ubuntu GLIBC 2.39) 2.39", "i686", "architecture"),
])
def test_blockers_are_named(shell, ldd, arch, needle):
    r = _run(shell, "corvin_preflight_problems", CORVIN_PREFLIGHT_LDD_OUTPUT=ldd,
             CORVIN_PREFLIGHT_UNAME_S="Linux", CORVIN_PREFLIGHT_UNAME_M=arch, CORVIN_PREFLIGHT_FAKE="1")
    assert needle in r.stdout, r.stdout


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("ldd, arch", [
    ("ldd (Ubuntu GLIBC 2.39) 2.39", "x86_64"),
    ("ldd (GNU libc) 2.28", "aarch64"),
    ("ldd (GNU libc) 2.34", "arm64"),   # Rocky/Alma 9
])
def test_supported_systems_pass(shell, ldd, arch):
    r = _run(shell, "corvin_preflight_problems", CORVIN_PREFLIGHT_LDD_OUTPUT=ldd,
             CORVIN_PREFLIGHT_UNAME_S="Linux", CORVIN_PREFLIGHT_UNAME_M=arch, CORVIN_PREFLIGHT_FAKE="1")
    assert r.stdout.strip() == "", r.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_missing_tar_names_the_distro_command(shell, tmp_path):
    if shell == "busybox":
        pytest.skip("busybox ash resolves tar as a built-in applet whatever PATH says")
    """No tar on PATH -> the message carries the install command of the package manager found."""
    fake = tmp_path / "bin"
    fake.mkdir()
    for tool in ("uname", "sed", "head", "sh", "printf", "dash", "bash", "busybox", "gzip", "env"):
        p = shutil.which(tool)
        if p:
            (fake / tool).symlink_to(p)
    (fake / "apk").write_text("#!/bin/sh\n"); (fake / "apk").chmod(0o755)
    r = _run(shell, "corvin_preflight_problems", PATH=str(fake), CORVIN_PREFLIGHT_UNAME_S="Linux",
             CORVIN_PREFLIGHT_UNAME_M="x86_64", CORVIN_PREFLIGHT_LDD_OUTPUT="glibc 2.39", CORVIN_PREFLIGHT_FAKE="1",
             HOME=str(tmp_path))
    assert "tar" in r.stdout and "apk add tar" in r.stdout, r.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_unwritable_or_missing_home(shell, tmp_path):
    r = _run(shell, "corvin_preflight_problems", HOME=str(tmp_path / "nope"), CORVIN_PREFLIGHT_UNAME_S="Linux",
             CORVIN_PREFLIGHT_UNAME_M="x86_64", CORVIN_PREFLIGHT_LDD_OUTPUT="glibc 2.39", CORVIN_PREFLIGHT_FAKE="1")
    assert "HOME does not exist" in r.stdout


def test_install_sh_calls_the_preflight():
    """Reachability: install.sh runs it, after the checkout is resolved, before any download."""
    src = (SCRIPT.parent.parent / "install.sh").read_text()
    call = src.index("install_preflight.sh")
    assert call < src.index("Bootstrapping the uv")


# ── scripts/install_netenv.sh: one CA bundle / proxy spelling for curl, git, uv and Node ──
NETENV = SCRIPT.parent / "install_netenv.sh"


def _netenv(shell: str, env: dict[str, str], probe: str) -> str:
    argv = ["busybox", "ash"] if shell == "busybox" else [shell]
    base = {k: v for k, v in os.environ.items()
            if not k.upper().startswith(("SSL_", "CURL_", "NODE_EXTRA", "GIT_SSL", "REQUESTS_", "HTTP", "NO_PROXY"))
            and k not in ("https_proxy", "http_proxy", "no_proxy")}
    r = subprocess.run(argv + ["-c", f'. "{NETENV}"; {probe}'], capture_output=True, text=True,
                       env={**base, **env}, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("var", ["SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"])
def test_one_ca_variable_reaches_every_tool(shell, var, tmp_path):
    ca = tmp_path / "corp-ca.pem"
    ca.write_text("x")
    out = _netenv(shell, {var: str(ca)},
                  'echo "$CURL_CA_BUNDLE|$NODE_EXTRA_CA_CERTS|$GIT_SSL_CAINFO|$SSL_CERT_FILE"')
    assert out.strip() == "|".join([str(ca)] * 4)


@pytest.mark.parametrize("shell", SHELLS)
def test_explicit_choice_is_never_overridden(shell, tmp_path):
    a, b = tmp_path / "a.pem", tmp_path / "b.pem"
    a.write_text("x"); b.write_text("x")
    out = _netenv(shell, {"SSL_CERT_FILE": str(a), "CURL_CA_BUNDLE": str(b)}, 'echo "$CURL_CA_BUNDLE"')
    assert out.strip() == str(b)


@pytest.mark.parametrize("shell", SHELLS)
def test_proxy_spellings_are_mirrored_and_localhost_bypasses_it(shell):
    out = _netenv(shell, {"HTTPS_PROXY": "http://p:3128"}, 'echo "$https_proxy $NO_PROXY"')
    assert out.split()[0] == "http://p:3128"
    assert "127.0.0.1" in out and "localhost" in out
    assert _netenv(shell, {}, 'echo "[$NO_PROXY]"').strip() == "[]"


def test_repair_check_does_not_treat_a_missing_git_checkout_as_a_platform_problem(tmp_path):
    """ZIP download / no git installed: install_repair.sh --diagnose must not report "Not a git repository"."""
    repo = tmp_path / "zip"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT.parent / "install_repair.sh", repo / "scripts" / "install_repair.sh")
    (repo / "corvin_operator" / "bridges" / "shared").mkdir(parents=True)
    r = subprocess.run(["bash", str(repo / "scripts" / "install_repair.sh"), "--diagnose"],
                       capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert "Not a git repository" not in r.stdout + r.stderr
    assert "git state not checked" in r.stdout + r.stderr
