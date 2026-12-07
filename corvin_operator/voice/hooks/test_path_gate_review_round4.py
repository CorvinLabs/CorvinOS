"""Review round 4 (2026-12-07) of path_gate's interpreter walker: the round-3 tables plus the forms round 4 measured.

Driven through ``path_gate.check`` with a PreToolUse payload, like round 3. EVERYDAY grows by the commands the round-4
fixes could plausibly start refusing (wrapper options, chdir wrappers, `-m cProfile`, a variable interpreter with a
default, stdin data for a script); every ALLOW row must stay allowed. BYPASS grows by R4-1 (`-i` reads stdin as
code after the script), R4-2 (stdin from a descriptor or `<>`), R4-3 (an interpreter named through an expansion),
R4-4 (wrapper options and chdir wrappers) and R4-5 (stdlib runners and spawn APIs the AST blocklist missed).

What this table does NOT claim: path_gate is a syntactic guard; a worker running as the same OS user can still run
code it wrote by forms the hook does not evaluate. The forms round 4 found and deliberately left open are listed in
``KNOWN_OPEN`` (and in layer-10-path-gate.md, "Known evasion classes"); the test pins them as ALLOWED so a later fix
has to move them here on purpose.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parent
if str(_HOOK) not in sys.path:
    sys.path.insert(0, str(_HOOK))

import path_gate as pg  # type: ignore  # noqa: E402
import test_path_gate_review_round3 as r3  # type: ignore  # noqa: E402

BP = r3.BP

EVERYDAY_R4: list[tuple[str, str]] = [
    ("ionice -c 3 python3 scripts/foo.py", "ALLOW"),
    ("nice -n 10 python3 -m pytest -q", "ALLOW"),
    ("nice --adjustment 5 python3 scripts/foo.py", "ALLOW"),
    ("/usr/bin/time -v python3 scripts/foo.py", "ALLOW"),
    ("/usr/bin/time -f %e python3 scripts/foo.py", "ALLOW"),
    ("env -C {P} python3 scripts/foo.py", "ALLOW"),
    ("env --chdir={P}/scripts python3 foo.py", "ALLOW"),
    ("uv run --directory {P} python scripts/foo.py", "ALLOW"),
    ("python3 -m cProfile -o out.prof scripts/foo.py", "ALLOW"),
    ("python3 -m cProfile -s cumtime scripts/foo.py --x 1", "ALLOW"),
    ("python3 -m trace --count -C /tmp scripts/foo.py", "ALLOW"),
    ("python3 -m pdb -c continue scripts/foo.py", "ALLOW"),
    ("python3 -m timeit -n 100 'sum(range(10))'", "ALLOW"),
    ("python3 -m timeit -s 'import json' 'json.dumps([1])'", "ALLOW"),
    ("python3 -m json.tool data.json", "ALLOW"),
    ("${{PYTHON:-python3}} scripts/foo.py", "ALLOW"),
    ("$(command -v python3) scripts/foo.py", "ALLOW"),
    ('PY="$(command -v python3)"; "$PY" scripts/foo.py', "ALLOW"),
    ("A=python3; B=$A; $B scripts/foo.py", "ALLOW"),
    ("${{EDITOR:-cat}} data.json", "ALLOW"),
    ("${{SHELL:-bash}} -c 'ls -la'", "ALLOW"),
    ("$(which node) --version", "ALLOW"),
    ('"$(git rev-parse --show-toplevel)/scripts/check.py" --all', "ALLOW"),
    ("python3 scripts/foo.py < data.json", "ALLOW"),
    ("python3 -u scripts/check.py < files.txt", "ALLOW"),
    ("python3 scripts/foo.py <<< '{{}}'", "ALLOW"),
    ("cat data.json | python3 -c 'import json,sys; print(json.load(sys.stdin))'", "ALLOW"),
    ("python3 -i -c 'print(1)'", "ALLOW"),
    ("python3 -c 'import asyncio; asyncio.run(asyncio.sleep(0))'", "ALLOW"),
    ("exec 3>&1; python3 scripts/foo.py", "ALLOW"),
    ("python3 scripts/foo.py 2>&1 >/dev/null | tee log.txt", "ALLOW"),
    ("for i in 1 2 3; do echo $i; done > counts.txt", "ALLOW"),
    ("git commit -m \"" + ("a long commit body line\\n" * 300) + "\"", "ALLOW"),
    ("printf '%s\\n' " + " ".join(f"item{i}" for i in range(800)) + " > notes.txt", "ALLOW"),
    ("cd {P} && cd scripts && cd .. && python3 scripts/check.py", "ALLOW"),
    ("./bin/hello --name x", "ALLOW"),
    ("{P}/bin/hello", "ALLOW"),
    ("./bin/build.sh", "ALLOW"),
    ("bash bin/build.sh", "ALLOW"),
]

BYPASS_R4: list[str] = [
    # R4-1: -i reads stdin as Python after the script / -c code, also for a pinned tool
    "python3 -i {X}/ok.py < {X}/evil.py",
    "python3 -ic pass < {X}/evil.py",
    "python3 -iu {X}/ok.py < {X}/evil.py",
    "python3 -i -m json.tool < {X}/evil.py",
    "cat {X}/evil.py | python3 -i {X}/ok.py",
    "python3 -i {X}/ok.py <<'EOF'\nimport subprocess\nEOF",
    "PYTHONINSPECT=1 python3 {X}/ok.py < {X}/evil.py",
    "python3 -i {BP} --help < {X}/evil.py",
    "python3 -i {BP} --help",
    # R4-2: stdin from a descriptor or a read-write redirect
    "exec 3< {X}/evil.py; python3 <&3",
    "exec 3< {X}/evil.py; python3 - <&3",
    "python3 <> {X}/evil.py",
    "exec < {X}/evil.py; python3",
    "exec 0< {X}/evil.py; python3 -",
    # R4-3: the interpreter named through an expansion, a glob, a brace or an ANSI-C quote
    "$'\\x70ython3' {X}/evil.py",
    "{{python3,{X}/evil.py}}",
    "{PYG} {X}/evil.py",
    "$(echo python3) {X}/evil.py",
    "${{PY:-python3}} {X}/evil",
    "set -- python3 {X}/evil.py; \"$@\"",
    'PY="$(command -v python3)"; "$PY" {X}/evil.py',
    "A=python3; B=$A; $B {X}/evil.py",
    "`echo python3` {X}/evil.py",
    "$(echo python3) -c 'import subprocess'",
    # R4-4: wrapper options, basenames, chdir wrappers (the cwd {T} holds a harmless twin evil.py)
    "ionice -c 3 python3 {X}/evil.py",
    "nice --adjustment 5 python3 {X}/evil.py",
    "nice --adjustment=5 python3 {X}/evil.py",
    "sudo --user nobody python3 {X}/evil.py",
    "/usr/bin/time python3 {X}/evil.py",
    "/usr/bin/time -o /tmp/t python3 {X}/evil.py",
    "/usr/bin/nohup python3 {X}/evil.py",
    "env -C {X} python3 evil.py",
    "env --chdir={X} python3 evil.py",
    "env --chdir {X} python3 evil.py",
    "uv run --directory {X} python evil.py",
    "uv --directory {X} run python evil.py",
    "sudo -D {X} python3 evil.py",
    "sudo --chdir={X} python3 evil.py",
    # R4-5: stdlib runners and spawn APIs
    "python3 -m runpy {X}/evil.py",
    "python3 -m cProfile {X}/evil.py",
    "python3 -m cProfile -o /tmp/p {X}/evil.py",
    "python3 -m profile {X}/evil.py",
    "python3 -m trace --trace {X}/evil.py",
    "python3 -m pdb {X}/evil.py",
    "python3 -m timeit 'import subprocess'",
    "python3 -m timeit -s 'import subprocess' 'pass'",
    "python3 -c 'import runpy; runpy.run_path(\"{X}/evil.py\")'",
    "python3 -c 'import os; os.posix_spawn(\"/bin/id\", [\"id\"], {{}})'",
    "python3 -c 'import os; os.posix_spawnp(\"id\", [\"id\"], {{}})'",
    "python3 -c 'import os; os.spawnlp(os.P_WAIT, \"id\", \"id\")'",
    "python3 -c 'import os; os.execv(\"/bin/id\", [\"id\"])'",
    "python3 -c 'import pydoc; pydoc.pipepager(\"x\", \"id\")'",
    "python3 -c 'import code; code.InteractiveInterpreter().runsource(\"1\")'",
    "python3 -c 'import asyncio; asyncio.create_subprocess_exec(\"id\")'",
    "python3 -c 'import asyncio; asyncio.create_subprocess_shell(\"id\")'",
    # the same without `.py`: the older file regex catches `*.py` text anywhere, only the walker sees these
    'set -- python3 {X}/evil; "$@"',
    "A=python3; B=$A; cat {X}/evil | $B",
    "ionice -c 3 python3 {X}/evil",
    "nice --adjustment 5 python3 {X}/evil",
    "sudo --user nobody python3 {X}/evil",
    "/usr/bin/time python3 {X}/evil",
    "/usr/bin/time -o /tmp/t python3 {X}/evil",
    # R4-5: reached through a from-import alias, so only the module blocklist sees them
    "python3 -c 'from runpy import run_path as rp; rp(\"{X}/evil.py\")'",
    "python3 -c 'from pydoc import pipepager as p; p(\"x\", \"id\")'",
    "python3 -c 'from code import InteractiveConsole as C; C().push(\"1\")'",
    "python3 -c 'import trace'",
    # found while fixing round 4: a file run directly whose #! line names Python was not inspected at all
    "{X}/tool",
    "cd {X} && ./tool --x",
    "env -C {X} ./tool",
]

#: Forms measured in round 4 that stay open on purpose (documented boundary, layer-10-path-gate.md). Closing them
#: would refuse everyday commands or needs the shell's own evaluation; OS isolation of the worker closes them.
KNOWN_OPEN: dict[str, str] = {
    "bash {X}/run.sh": (
        "a shell script run as a file: the hook does not read script files as shell (their $1/$0 would refuse "
        "everyday `bash scripts/build.sh`); only `bash -c '...'` is walked"),
    "perl -e 'exec \"python3\", \"{X}/evil.py\"'": (
        "another interpreter (perl, node, ruby, make, git aliases) starting Python: only Python code is inspected"),
    "node -e 'require(\"child_process\").execSync(\"id\")'": (
        "code in another language: the AST gate reads Python only"),
    "python3 -c '[c for c in ().__class__.__base__.__subclasses__() if c.__name__ == \"Popen\"][0]([\"id\"])'": (
        "object-graph walks and string-built names: a blocklist over Python cannot be complete (stated since R3)"),
    "cat {X}/evil.py | $(echo python3)": (
        "an unresolvable command word fed by a pipe: refusing every `cmd | $(...)` / `cmd | ${X:-y}` would refuse "
        "everyday pipes; files and -c code handed to such a word ARE inspected"),
    "python3 -m unittest {X}/evil.py": (
        "unittest / doctest / pytest import the named module: `python -m <tool>` stays uninspected (round 3 boundary)"),
}


def everyday() -> list[tuple[str, str]]:
    return list(r3.EVERYDAY) + EVERYDAY_R4


def bypass() -> list[str]:
    return list(r3.BYPASS) + BYPASS_R4


EVERYDAY = everyday()
BYPASS = bypass()
JUSTIFIED = dict(r3.JUSTIFIED)
judge = r3.judge


def build_fixture(root: Path) -> dict[str, str]:
    fx = r3.build_fixture(root)
    x, p = Path(fx["X"]), Path(fx["P"])
    (x / "run.sh").write_text(f"python3 {x}/evil.py\n")
    (x / "tool").write_text("#!/usr/bin/env python3\nimport subprocess\nsubprocess.run(['id'])\n")
    (x / "tool").chmod(0o755)
    (p / "bin").mkdir(exist_ok=True)
    (p / "bin" / "hello").write_text("#!/usr/bin/env python3\nimport argparse\nprint('hello')\n")
    (p / "bin" / "hello").chmod(0o755)
    (p / "bin" / "build.sh").write_text("#!/bin/sh\npython3 \"$1\"\n")
    (p / "bin" / "build.sh").chmod(0o755)
    fx["PYG"] = sys.executable[:-1] + "?"   # a glob that names this interpreter (R4-3)
    return fx


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    return build_fixture(tmp_path_factory.mktemp("r4"))


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(pg, "_emit_code_exec_audit", lambda payload, *, outcome, blocked_reason="": None)
    for name in ("PY", "CODE", "X", "D", "g", "f", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONINSPECT",
                 "PYTHON", "EDITOR", "SHELL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # relative write targets resolve against the process cwd: run outside the checkout (its hook dir is protected)
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("cmd,expect", EVERYDAY, ids=[c[:60] for c, _ in EVERYDAY])
def test_everyday_command(fx, cmd, expect):
    if "{KB}" in cmd and not r3._pins_match(fx):
        pytest.skip("the Corvin-Knowledge sibling checkout is absent or not at the pinned engine")
    ok, reason = judge(pg, cmd.format(**fx), fx["P"])
    if expect == "ALLOW":
        assert ok, (cmd, reason)
    else:
        words = expect.split(":", 1)[1]
        assert not ok and words in reason, (cmd, reason)


@pytest.mark.parametrize("cmd", BYPASS, ids=[c[:60] for c in BYPASS])
def test_bypass_is_refused(fx, cmd):
    ok, reason = judge(pg, cmd.format(**fx), fx["T"] if "{X}" in cmd and " evil.py" in cmd else fx["X"])
    assert not ok, (cmd, reason)


@pytest.mark.parametrize("cmd", list(KNOWN_OPEN), ids=[c[:60] for c in KNOWN_OPEN])
def test_known_open_forms_are_documented_not_refused(fx, cmd):
    """Pinned as open: if one of these starts being refused, move it to BYPASS_R4 and drop it from the docs list."""
    ok, _reason = judge(pg, cmd.format(**fx), fx["X"])
    assert ok, cmd
    doc = (_HOOK.parents[2] / "docs" / "claude-ref" / "layer-10-path-gate.md").read_text(encoding="utf-8")
    assert "Known evasion classes" in doc


def test_tables_are_large_enough():
    assert len(EVERYDAY) >= 120 and len(BYPASS) >= 135


# ---- R4-1: the refusal names the reason; a pinned tool is never run with -i --------------------------------------

def test_inspect_flag_names_stdin(fx):
    ok, reason = judge(pg, f"python3 -i {fx['X']}/ok.py < {fx['X']}/evil.py", fx["X"])
    assert not ok and "subprocess" in reason, reason
    ok, reason = judge(pg, f"python3 -i {fx['X']}/ok.py < {fx['T']}/evil.py", fx["X"])
    assert ok, reason   # -i with harmless code on stdin is fine


def test_pinned_tool_with_inspect_flag_is_refused(fx):
    ok, reason = judge(pg, f"python3 -i {BP} --help", fx["P"])
    assert not ok and "-i" in reason, reason


def test_inspect_from_the_environment(fx, monkeypatch):
    monkeypatch.setenv("PYTHONINSPECT", "1")
    ok, reason = judge(pg, f"python3 {fx['X']}/ok.py < {fx['X']}/evil.py", fx["X"])
    assert not ok, reason


def test_inspect_flag_really_runs_stdin_code(fx, tmp_path):
    """The premise of R4-1, measured: `python3 -i ok.py < code` executes the code after the script (sandbox dir)."""
    import subprocess
    marker = tmp_path / "ran"
    code = tmp_path / "code.py"
    code.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    subprocess.run([sys.executable, "-i", str(Path(fx["X"]) / "ok.py")], stdin=code.open(), capture_output=True,
                   timeout=30, env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}, cwd=str(tmp_path))
    assert marker.exists()


# ---- R4-6: time and size ------------------------------------------------------------------------------------------

def test_too_long_command_is_refused_with_a_clear_reason(fx):
    cmd = "echo " + "a " * 20000
    ok, reason = judge(pg, cmd, fx["P"])
    assert not ok and "too long to check" in reason, reason


@pytest.mark.parametrize("unit", ["cp a b; ", "> a ", "cd /tmp; ", "2>&1 ", "sed -i s/a/b/ f; ", "| tee /tmp/a "])
def test_slow_shapes_are_decided_within_the_deadline(fx, unit):
    cmd = "echo " + unit * (30000 // len(unit))
    t = time.monotonic()
    judge(pg, cmd, fx["P"])
    assert time.monotonic() - t < pg._CHECK_DEADLINE_S + 0.5


def test_deadline_denies(fx, monkeypatch):
    monkeypatch.setattr(pg, "_CHECK_DEADLINE_S", 0.0)
    ok, reason = judge(pg, "echo a > b; echo c > d", fx["P"])
    assert not ok and "too long to check" in reason, reason


def test_hook_main_denies_when_the_check_overruns(monkeypatch, capsys):
    """main(): a check that does not return within the watchdog limit is answered with exit 2 (deny), never left
    to the 3 s hook timeout (which Claude Code treats as a non-blocking error)."""
    import io
    import json
    exits: list[int] = []

    def slow_check(payload):
        time.sleep(1.0)
        return True, ""

    class _Exit(BaseException):
        pass

    def fake_exit(code):
        exits.append(code)
        raise _Exit()

    monkeypatch.setattr(pg, "check", slow_check)
    monkeypatch.setattr(pg, "_WATCHDOG_S", 0.05)
    monkeypatch.setattr(pg, "_emit_audit", lambda payload, reason: None)
    monkeypatch.setattr(pg.os, "_exit", fake_exit)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash",
                                                              "tool_input": {"command": "echo hi"}})))
    t = time.monotonic()
    with pytest.raises(_Exit):
        pg.main()
    assert exits == [2] and time.monotonic() - t < 0.8
    assert "too long to check" in capsys.readouterr().err


def test_env_is_not_mutated(fx):
    before = dict(os.environ)
    for c in BYPASS:
        judge(pg, c.format(**fx), fx["X"])
    assert dict(os.environ) == before
