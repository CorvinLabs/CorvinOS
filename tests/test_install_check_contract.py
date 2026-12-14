"""Offline tests of the install self-healing contract: `install.sh --check` exit codes and
output format, read-only behaviour, and the pure helpers of the chaos harness.

No docker, no network: a throw-away HOME and a stub checkout stand in for the machine.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests" / "e2e" / "fresh_system" / "chaos"))
import chaos_lib as cl  # noqa: E402

SHELLS = [s for s in ("sh", "dash", "bash") if shutil.which(s)]


def _env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CORVIN_", "XDG_", "UV_"))}
    env.update(HOME=str(home), PATH="/usr/bin:/bin", NO_COLOR="1")
    return env


def _fake_checkout(tmp: Path) -> Path:
    ck = tmp / "CorvinOS"
    (ck / "scripts").mkdir(parents=True)
    (ck / ".corvin_repo").write_text("")
    (ck / "pyproject.toml").write_text("[project]\nname='corvinos'\n")
    shutil.copy(REPO / "install.sh", ck / "install.sh")
    shutil.copy(REPO / "scripts" / "install_check.sh", ck / "scripts" / "install_check.sh")
    return ck


def _tree(p: Path) -> set:
    return {str(x.relative_to(p)) for x in p.rglob("*")}


@pytest.mark.parametrize("shell", SHELLS)
def test_check_on_an_empty_machine_fails_with_repair_actions_and_changes_nothing(tmp_path, shell):
    home = tmp_path / "home"; home.mkdir()
    ck = _fake_checkout(tmp_path)
    before = _tree(home) | {"CK:" + x for x in _tree(ck)}
    p = subprocess.run([shell, str(ck / "install.sh"), "--check"], cwd=ck, env=_env(home),
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 1, p.stdout + p.stderr
    parsed = cl.parse_check_output(p.stdout)
    assert "tool.env" in parsed["failed"] and "uv.binary" in parsed["failed"] or "tool.env" in parsed["failed"]
    assert cl.every_fail_names_a_repair(parsed) == []
    assert parsed["summary"] is not None and parsed["summary"][1] == len(parsed["failed"])
    assert before == (_tree(home) | {"CK:" + x for x in _tree(ck)}), "--check must not write anything"


def test_check_exit_2_when_not_a_checkout(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    lone = tmp_path / "lone"; lone.mkdir()
    shutil.copy(REPO / "install.sh", lone / "install.sh")
    p = subprocess.run(["sh", str(lone / "install.sh"), "--check"], cwd=lone, env=_env(home), capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "cannot decide" in p.stdout


def test_check_exit_2_when_home_is_missing(tmp_path):
    ck = _fake_checkout(tmp_path)
    env = _env(tmp_path); env["HOME"] = str(tmp_path / "does-not-exist")
    p = subprocess.run(["sh", str(ck / "install.sh"), "--check"], cwd=ck, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "cannot decide" in p.stdout


def test_stale_lock_is_a_warning_not_a_failure_and_stays_untouched(tmp_path):
    home = tmp_path / "home"; (home / ".local/state/corvinos/corvinos-setup.lock").mkdir(parents=True)
    (home / ".local/state/corvinos/corvinos-setup.lock/pid").write_text("999999\n")
    ck = _fake_checkout(tmp_path)
    p = subprocess.run(["sh", str(ck / "install.sh"), "--check"], cwd=ck, env=_env(home), capture_output=True, text=True, timeout=120)
    parsed = cl.parse_check_output(p.stdout)
    assert parsed["checks"]["env.lock"][0] == "WARN"
    assert (home / ".local/state/corvinos/corvinos-setup.lock/pid").exists(), "--check must not remove the lock"


def test_unknown_flag_is_refused():
    p = subprocess.run(["sh", str(REPO / "install.sh"), "--bogus"], capture_output=True, text=True, timeout=30)
    assert p.returncode != 0 and "--check" in (p.stdout + p.stderr)


# ── pure helpers of the harness ──────────────────────────────────────────────────────────────
def test_fingerprint_diff_reports_added_removed_changed():
    a = cl.parse_fingerprint("RC\t/h/.bashrc\t644\tregular_file aaa\nBIN\t/h/uv\t755\tregular_file -\n")
    b = cl.parse_fingerprint("RC\t/h/.bashrc\t644\tregular_file bbb\nUNIT\t/h/u.service\t644\tregular_file c\n")
    d = cl.diff_fingerprints(a, b)
    assert any(x.startswith("CHANGED") for x in d) and any(x.startswith("REMOVED") for x in d) and any(x.startswith("ADDED") for x in d)
    assert cl.diff_fingerprints(a, a) == []
    assert cl.diff_fingerprints(a, b, ignore=("/h/",)) == []


def test_duplicate_lines_finds_repeated_path_lines_only():
    rc = 'export PATH="$HOME/.local/bin:$PATH"\nalias x=y\nexport PATH="$HOME/.local/bin:$PATH"\n'
    assert cl.duplicate_lines(rc, needles=(".local/bin",)) == ['export PATH="$HOME/.local/bin:$PATH"']
    assert cl.duplicate_lines("a\na\n", needles=("zzz",)) == []


def test_parse_check_output_contract():
    out = "[PASS] a.b: fine\n[FAIL] tool.env: gone -> repair: ./install.sh\n[FAIL] x.y: gone\ncheck: 1 passed, 2 failed, 0 warnings -> exit 1\n"
    p = cl.parse_check_output(out)
    assert p["failed"] == ["tool.env", "x.y"] and p["summary"] == (1, 2, 0)
    assert cl.every_fail_names_a_repair(p) == ["x.y"]
