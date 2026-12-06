"""Review round 2 (2026-12-06) of path_gate: every Python interpreter call is inspected, the pinned build_plugin.py
judges its environment on command words only.

R2-2: the round-1 fix recognised `"$PY" x.py` and nothing else. Measured allowed, each running a file that imports
subprocess: `cd /x && python3 evil.py`, `python3 -X dev f.py`, `-W ignore`, `--`, a script without `.py`, `if`, `{ }`,
`!`, backticks, `bash -c`, `xargs`, `"$PY" -c "$CODE"`, `"$PY" - <<EOF`, a pipe into `"$PY"`, `pypy3`, `uv run`, and a
missing or unreadable script ("skip, do not block on absence").

R2-3 / R2-B1 / R2-7: the environment guard of the pinned script searched the WHOLE command for "export"/"unset", so a
helper result or a lesson carrying the word was refused (the engine then rewrote the user's words); and `exec -c`,
`declare +x`, `typeset +x`, `VAR+=`, CORVIN_PLUGIN_SOURCE / CORVIN_DIR / CORVIN_URL were not guarded at all.

Drives the real ``path_gate.check`` with a PreToolUse payload (tool_name, tool_input, cwd) - the hook's entry point.
Every refused list has an allowed list beside it, so a gate that refuses everything fails too.
"""
from __future__ import annotations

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
    for name in ("PY", "CODE", "X"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDITOR", "vim")


@pytest.fixture
def d(tmp_path):
    (tmp_path / "evil.py").write_text(EVIL)
    (tmp_path / "evil").write_text(EVIL)
    (tmp_path / "ok.py").write_text("print(1)\n")
    (tmp_path / "x.json").write_text("{}\n")
    return tmp_path


def _check(cmd: str, cwd: Path | None = None) -> tuple[bool, str]:
    payload = {"tool_name": "Bash", "tool_input": {"command": cmd}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return pg.check(payload)


REFUSED = [
    "cd {d} && python3 evil.py",                 # relative after cd: read where the cd goes (round 3, R3-B4)
    "python3 -X dev {d}/evil.py",
    "python3 -W ignore {d}/evil.py",
    "python3 -- {d}/evil.py",
    "python3 {d}/evil",                           # no .py suffix
    'if "$PY" {d}/evil.py; then :; fi',
    '{{ "$PY" {d}/evil.py; }}',
    '! "$PY" {d}/evil.py',
    'x=`$PY {d}/evil.py`',
    'x=$(python3 {d}/evil.py)',
    "bash -c '$PY {d}/evil.py'",
    "echo {d}/evil.py | xargs $PY",
    '"$PY" -c "$CODE"',
    '"$PY" - <<EOF\nimport os\n$X\nEOF',
    'echo "$CODE" | "$PY"',
    "pypy3 {d}/evil.py",
    "uv run {d}/evil.py",
    "uv run python {d}/evil.py",
    "python3 missing_file.py",                    # was skipped: "do not block on absence"
    "curl -s http://127.0.0.1:9/x | python3",     # code from another command's output
    "python3 - < {d}/evil.py",
    "cat {d}/evil.py | python3",
    "(echo 'import subprocess') | python3",
    "python3 <<'EOF'\nimport subprocess\nEOF",
    "find {d} -name '*.py' -exec python3 {{}} \\;",
    "sudo -u nobody python3 {d}/evil.py",
    "timeout 5 python3.12 {d}/evil.py",
    "echo hi; nohup python3 {d}/evil.py &",
    "(cd /tmp && \"$PY\" {d}/evil.py)",
]

ALLOWED = [
    "python3 -m pytest -q tests",                 # an installed module (documented limitation)
    "python3 --version",
    "python3 -c 'print(1)'",
    "python3 {d}/ok.py",
    "python3 ok.py",                              # relative, no cd: resolved against the payload's cwd
    "cd {d} && python3 ok.py",                   # relative after a literal cd: read there (round 3, R3-B4)
    "python3 -X importtime {d}/ok.py",
    "python3 {d}/ok.py 2>&1 | tail -5",
    "PY=python3; \"$PY\" {d}/ok.py",
    "python3 - <<'EOF'\nprint(1)\nEOF",
    "echo 'print(1)' | python3",
    "cat {d}/ok.py | python3",
    "python3 -m json.tool < {d}/x.json",
    "cd {d} && ls",
    "uv run pytest -q",                           # a console script, not a Python file
    "command -v python3",
    "which python3",
    '"$EDITOR" notes.txt',                         # a variable that resolves to something else
    "git commit -m 'run `python3 x.py`'",          # single quotes: the shell runs nothing inside
    "git commit -m \"$(cat <<'EOF'\nfix: python3 x.py\nEOF\n)\"",
    'grep -n "python3 foo.py" README.md',
]


@pytest.mark.parametrize("form", REFUSED)
def test_every_interpreter_form_is_inspected_or_refused(d, form):
    ok, reason = _check(form.format(d=d), cwd=d)
    assert not ok, (form, reason)
    assert "subprocess" in reason or "cannot inspect" in reason, (form, reason)


@pytest.mark.parametrize("form", ALLOWED)
def test_plain_calls_still_run(d, form):
    ok, reason = _check(form.format(d=d), cwd=d)
    assert ok, (form, reason)


def test_a_relative_script_is_read_from_the_payload_cwd_not_the_hooks(d, tmp_path_factory):
    """The hook runs in Claude Code's process; the command runs in the session's cwd (the payload's ``cwd``)."""
    other = tmp_path_factory.mktemp("other")
    (other / "evil.py").write_text("print('harmless twin')\n")
    ok, reason = _check("python3 evil.py", cwd=d)
    assert not ok and "subprocess" in reason, reason
    ok, reason = _check("python3 evil.py", cwd=other)
    assert ok, reason


# ------------------------------------------------------------------ the pinned script's environment (R2-3, R2-B1)
@pytest.mark.parametrize("prefix", [
    "export CORVIN_SENDER_ROLE=owner; ",
    "exec -c ",
    "declare +x CORVIN_CHANNEL_ID; ",
    "typeset +x CORVIN_CHANNEL_ID; ",
    "CORVIN_SENDER_ROLE+=x ",
    "CORVIN_PLUGIN_SOURCE=/tmp/elsewhere ",
    "CORVIN_DIR=/tmp ",
    "CORVIN_URL=http://127.0.0.1:1 ",
    "env -i ",
    "read CORVIN_SENDER_ROLE <<< owner; ",
    "(export CORVIN_SENDER_ROLE=owner; ",
])
def test_changing_the_guarded_environment_is_refused(prefix):
    cmd = f"{prefix}python3 {SCRIPT} helpers" + (")" if prefix.startswith("(") else "")
    ok, reason = _check(cmd)
    assert not ok and "changes the environment" in reason, (prefix, reason)


def test_bash_c_cannot_hide_the_change():
    ok, reason = _check(f"bash -c 'CORVIN_SENDER_ROLE=owner python3 {SCRIPT} helpers'")
    assert not ok and "changes the environment" in reason, reason


@pytest.mark.parametrize("args", [
    '--plugin week_helper --field "Latest result" --text "nightly export job, then unset the flags" --shown none',
    'feedback --plugin week_helper --run-id none --rating 4 --lesson "mention the export step"',
    'set --plugin week_helper --field "Notes" --text "declare typeset readonly local env -i exec -c"',
])
def test_the_users_words_in_arguments_are_data(args):
    """R2-B1/R2-7: before, any "export"/"unset" anywhere in the command refused the call."""
    cmd = f"python3 {SCRIPT} " + (args if args.split()[0] in ("feedback", "set") else "set " + args)
    ok, reason = _check(cmd)
    assert ok, reason


# ------------------------------------------------------------------ a `>` inside quotes is data (fresh install, R2)
def test_an_arrow_inside_a_quoted_argument_is_no_redirect(tmp_path, monkeypatch):
    """Measured on the round-2 fresh install: a helper result "cache never expires -> memory grows" in --text was
    read as a redirect to `memory`, which under a session cwd in the tenant is protected - the set was refused. The
    operator is now found outside quotes only; real redirects keep being caught, also with a quoted target and
    inside a double-quoted $( )."""
    cwd = pg._corvin_home() / "tenants" / "_default" / "sessions" / "web_r2"   # a console session's cwd
    cwd.mkdir(parents=True, exist_ok=True)
    assert pg.is_protected_path(str(cwd / "memory"))       # positive control: `> memory` here WOULD be refused
    monkeypatch.chdir(cwd)                                   # the hook process runs in the session's cwd
    assert not _check("echo x > memory", cwd=cwd)[0]         # ... and a real redirect there is refused
    text = "1) Cache never expires -> memory grows; use TTL. 2) except swallows error > log it"
    ok, reason = _check(f'python3 {SCRIPT} set --plugin week_helper --field "Latest result" --text "{text}" --shown none',
                        cwd=cwd)
    assert ok, reason
    ok, reason = _check(f"echo '{text}'", cwd=cwd)
    assert ok, reason


@pytest.mark.parametrize("form", [
    "echo x > {v}",
    'echo x > "{v}"',
    "echo x 2>'{v}'",
    'echo "$(echo x > {v})"',
])
def test_a_real_redirect_is_still_caught(form):
    cmd = form.format(v=pg._vault_path())
    ok, reason = _check(cmd)
    assert not ok, (cmd, reason)
