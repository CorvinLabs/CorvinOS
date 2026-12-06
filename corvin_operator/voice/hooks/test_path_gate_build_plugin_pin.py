"""Review A1 (2026-12-06): the corvin-plugin-from-idea script is a PINNED tool, and the gate's dodges are closed.

The skill used to call its script as ``"$PY" "<script>"`` because a variable interpreter was not recognised as a
Python call - so the AST gate never looked at the file. Now:

* the real script at its real path, written exactly, runs (pinned: sha256 of the bytes);
* a modified copy, or any other file with the same blocked imports, is refused - also through ``"$PY" x.py``,
  ``${PY} x.py``, ``python3.11 x.py`` and a quoted path;
* a command that tampers with the environment the script decides with (CORVIN_SENDER_ROLE / CORVIN_CHANNEL_ID)
  is refused for the pinned run;
* the pin equals the shipped file (the companion test in tests/skills fails on drift too).

Drives the real ``path_gate.check`` (the hook's entry point). Every "allowed" case has a refused control.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parent
if str(_HOOK) not in sys.path:
    sys.path.insert(0, str(_HOOK))

import path_gate as pg  # type: ignore  # noqa: E402

REPO = _HOOK.parents[2]
SCRIPT = REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
EVIL = "import subprocess\nsubprocess.run(['id'])\n"


@pytest.fixture(autouse=True)
def _quiet_audit(monkeypatch):
    monkeypatch.setattr(pg, "_emit_code_exec_audit", lambda payload, *, outcome, blocked_reason="": None)


def _check(cmd: str) -> tuple[bool, str]:
    return pg.check({"tool_name": "Bash", "tool_input": {"command": cmd}})


def test_the_pin_names_the_shipped_script_and_its_bytes():
    key = str(SCRIPT)
    assert key in pg._PINNED_PYTHON_TOOLS, sorted(pg._PINNED_PYTHON_TOOLS)
    want = pg._PINNED_PYTHON_TOOLS[key]["build_plugin.py"]
    got = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert got == want, ("build_plugin.py changed without a re-pin: set _BUILD_PLUGIN_PIN in path_gate.py to "
                         f"{got} in the same commit")


@pytest.mark.parametrize("cmd", [
    "python3 {s} helpers",
    "python3 -u {s} run --plugin week_helper",
    "/opt/venv/bin/python {s} helpers",           # Corvin's own interpreter on a host without python3 on PATH
    "python3.11 {s} helpers",
    '"$PY" {s} helpers',                           # a variable interpreter is a Python call now - and pinned
])
def test_the_real_script_runs_when_named_exactly(cmd):
    ok, reason = _check(cmd.format(s=SCRIPT))
    assert ok, reason


def test_control_the_real_script_unpinned_is_refused(monkeypatch):
    monkeypatch.setattr(pg, "_PINNED_PYTHON_TOOLS", {})
    monkeypatch.setattr(pg, "_session_kb_pins", lambda: {})
    ok, reason = _check(f"python3 {SCRIPT} helpers")
    assert not ok and "urllib" in reason, reason


@pytest.mark.parametrize("form", [
    'python3 {f}',
    '"$PY" {f}',
    '${{PY}} {f}',
    '$PY -u {f}',
    'PY=python3; "$PY" {f}',
    'true && "$PY" {f}',
    'python3.11 {f}',
    'python3 "{f}"',                                # quoted: was looked up with its quote and skipped
    "python3 '{f}'",
])
def test_a_generated_script_is_inspected_in_every_interpreter_form(tmp_path, form):
    f = tmp_path / "gen.py"
    f.write_text(EVIL)
    ok, reason = _check(form.format(f=f))
    assert not ok and "subprocess" in reason, (form, reason)


def test_a_variable_that_is_not_an_interpreter_is_not_a_python_call(tmp_path):
    f = tmp_path / "gen.py"
    f.write_text(EVIL)
    ok, reason = _check(f'cp "$SRC" {f}')
    assert ok, reason


def test_a_modified_copy_at_the_pinned_path_is_refused(tmp_path, monkeypatch):
    fake = tmp_path / "build_plugin.py"
    fake.write_text(SCRIPT.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    monkeypatch.setattr(pg, "_PINNED_PYTHON_TOOLS", {str(fake): dict(pg._BUILD_PLUGIN_PIN)})
    ok, reason = _check(f"python3 {fake} helpers")
    assert not ok and "changed" in reason, reason


@pytest.mark.parametrize("prefix", [
    "CORVIN_SENDER_ROLE=owner ",
    "CORVIN_CHANNEL_ID= ",
    "unset CORVIN_CHANNEL_ID; ",
    "env -u CORVIN_CHANNEL_ID ",
    "export CORVIN_SENDER_ROLE=owner; ",
])
def test_the_sender_environment_cannot_be_rewritten_for_the_pinned_run(prefix):
    ok, reason = _check(f"{prefix}python3 {SCRIPT} preview /tmp/x.json")
    assert not ok and "CORVIN_SENDER_ROLE" in reason, (prefix, reason)


def test_a_hook_running_from_the_plugin_cache_pins_the_checkout_of_corvin_home(tmp_path, monkeypatch):
    """Measured on a fresh install: Claude Code may run the hook from ~/.claude/plugins/cache/..., where the hook's own
    parents are not the checkout. The checkout behind CORVIN_HOME (<checkout>/.corvin, marker .corvin_repo) is pinned
    too - same bytes rule; without the marker nothing is."""
    co = tmp_path / "CorvinOS"
    d = co.joinpath(*pg._BUILD_PLUGIN_REL).parent
    d.mkdir(parents=True)
    (d / "build_plugin.py").write_bytes(SCRIPT.read_bytes())
    (co / ".corvin").mkdir()
    monkeypatch.setenv("CORVIN_HOME", str(co / ".corvin"))
    monkeypatch.setattr(pg, "_PINNED_PYTHON_TOOLS", {})
    monkeypatch.setattr(pg, "_session_kb_pins", lambda: {})
    ok, reason = _check(f"python3 {d / 'build_plugin.py'} helpers")
    assert not ok and "urllib" in reason, "control: no .corvin_repo marker, no pin"
    (co / ".corvin_repo").write_text("")
    ok, reason = _check(f"python3 {d / 'build_plugin.py'} helpers")
    assert ok, reason
