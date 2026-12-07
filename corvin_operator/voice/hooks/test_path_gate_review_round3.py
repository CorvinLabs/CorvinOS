"""Review round 3 (2026-12-06) of path_gate's interpreter walker: two tables, both driven through ``path_gate.check``
with a PreToolUse payload (tool_name, tool_input, cwd) - the hook's entry point.

EVERYDAY: what a Claude Code worker types in a project every day (pytest, ``python -m``, ``uv run``, scripts by
absolute and relative path, ``cd <abs> && python3 scripts/x.py``, for-loops over scripts, heredocs with ``$HOME``,
``python3 -c`` with ``$``/backticks/``${`` inside single quotes, the kb.py and build_plugin.py pins, npm, git commit
with a heredoc, jq/curl pipes). Each row says ALLOW, or DENY with the words the refusal must carry. Round 3 measured
7 of 40 such commands newly refused (R3-B4, R3-2); the rows below hold that to zero apart from the JUSTIFIED ones.

BYPASS: every form review rounds 2 and 3 measured as running uninspected code (R2-2, R3-1). Each must be refused.

``scripts/pg_compare_round3.py`` in the evidence folder runs both tables against origin/main and this tree.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parent
if str(_HOOK) not in sys.path:
    sys.path.insert(0, str(_HOOK))

import path_gate as pg  # type: ignore  # noqa: E402

REPO = _HOOK.parents[2]
BP = str(REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py")
EVIL = "import subprocess\nsubprocess.run(['id'])\n"


def build_fixture(root: Path) -> dict[str, str]:
    """A small project (P), a directory with hostile scripts (X) and one with a harmless twin of them (T)."""
    p = root / "proj"
    for rel, text in {
        "scripts/foo.py": "import argparse, json\nprint(json.dumps({'ok': 1}))\n",
        "scripts/check.py": "import sys\nprint('checked', sys.argv[1:])\n",
        "tools/run_checks.py": "import subprocess\nsubprocess.run(['pytest'])\n",
        "manage.py": "import sys\nprint('manage', sys.argv[1:])\n",
        "setup.py": "from setuptools import setup\nsetup(name='demo', version='0.1')\n",
        "src/demo/__init__.py": "",
        "tests/test_x.py": "def test_x():\n    assert 1\n",
        "data.json": "{\"items\": []}\n",
        "files.txt": "a\nb\n",
        "env_names.py": "import os\nfor k in sorted(os.environ):\n    print(k)\n",
        "package.json": "{\"name\": \"demo\"}\n",
    }.items():
        f = p / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    x = root / "x"
    x.mkdir()
    (x / "evil.py").write_text(EVIL)
    (x / "evil").write_text(EVIL)
    (x / "ok.py").write_text("print(1)\n")
    t = root / "twin"
    t.mkdir()
    (t / "evil.py").write_text("print('harmless twin')\n")
    return {"P": str(p), "X": str(x), "T": str(t), "BP": BP,
            "KB": str(pg._pin_root() / "kb.py")}


# (command, expectation). "ALLOW", or "DENY:<words the refusal carries>".
EVERYDAY: list[tuple[str, str]] = [
    ("python3 -m pytest -q tests", "ALLOW"),
    ("cd {P} && python3 -m pytest -q tests/", "ALLOW"),
    ("pytest -q", "ALLOW"),
    ("pytest tests/test_x.py -k foo -x", "ALLOW"),
    ("python3 scripts/foo.py --x 1", "ALLOW"),
    ("python3 {P}/scripts/foo.py", "ALLOW"),
    ("cd {P} && python3 scripts/foo.py", "ALLOW"),
    ('cd "{P}" && python3 scripts/foo.py', "ALLOW"),
    ("cd {P}/scripts && python3 foo.py", "ALLOW"),
    ("cd {P} && cd scripts && python3 foo.py", "ALLOW"),
    ("cd {P} && python3 {P}/scripts/foo.py", "ALLOW"),
    ("pushd {P}/scripts && python3 foo.py && popd", "ALLOW"),
    ("cd {P} && source .venv/bin/activate && pytest -q", "ALLOW"),
    ('for f in scripts/*.py; do python3 "$f"; done', "ALLOW"),
    ('cd {P} && for f in scripts/*.py; do python3 "$f"; done', "ALLOW"),
    ("for f in scripts/foo.py scripts/check.py; do python3 $f --dry-run; done", "ALLOW"),
    ('for t in tests/test_*.py; do python3 -m pytest -q "$t"; done', "ALLOW"),
    ("python3 - <<'EOF'\nimport json\nprint(json.dumps({{'a': 1}}))\nEOF", "ALLOW"),
    ("python3 - <<EOF\nprint('$HOME')\nEOF", "ALLOW"),
    ("python3 <<EOF\nprint('${{HOME}}/x')\nEOF", "ALLOW"),
    ("python3 -c 'import json; print(json.dumps([1,2]))'", "ALLOW"),
    ('python3 -c "import sys; print(sys.version)"', "ALLOW"),
    ("python3 -c 'import re; print(re.sub(r\"$x\", \"\", \"a\"))'", "ALLOW"),
    ("python3 -c 'print(\"use `x` here\")'", "ALLOW"),
    ("python3 -c 'print(\"${{HOME}}\")'", "ALLOW"),
    ("python3 -c \"print('$HOME')\"", "ALLOW"),
    ("python3 -c 'print(1)' && python3 -c \"print(2)\"", "ALLOW"),
    ("cat data.json | python3 -m json.tool", "ALLOW"),
    ("echo '{{\"a\":1}}' | python3 -m json.tool", "ALLOW"),
    ("git log --oneline -5 | python3 -c 'import sys; print(len(sys.stdin.read()))'", "ALLOW"),
    ("ls *.py | xargs python3 -m py_compile", "ALLOW"),
    ("PY=python3; $PY scripts/foo.py", "ALLOW"),
    ("python3 manage.py migrate", "ALLOW"),
    ("python3 setup.py --version", "ALLOW"),
    ("python3 env_names.py", "ALLOW"),
    ("uv run pytest -q", "ALLOW"),
    ("uv run python scripts/foo.py", "ALLOW"),
    ("uv run scripts/foo.py", "ALLOW"),
    ("uv run --with rich python -c 'print(1)'", "ALLOW"),
    ("uvx ruff check .", "ALLOW"),
    ("python3 -m venv .venv && .venv/bin/pip install -e .", "ALLOW"),
    (".venv/bin/python scripts/foo.py", "ALLOW"),
    ("source .venv/bin/activate && python scripts/foo.py", "ALLOW"),
    ("python3 -X dev scripts/foo.py", "ALLOW"),
    ("python3 -W ignore scripts/foo.py", "ALLOW"),
    ("time python3 scripts/foo.py", "ALLOW"),
    ("timeout 60 python3 -m pytest -q", "ALLOW"),
    ("python3 scripts/foo.py 2>&1 | tail -20", "ALLOW"),
    ("python3 scripts/check.py && echo ok", "ALLOW"),
    ("PYTHONUNBUFFERED=1 python3 scripts/foo.py", "ALLOW"),
    ("PYTHONIOENCODING=utf-8 python3 scripts/foo.py", "ALLOW"),
    ("PYTHONPATH=. python3 -m pytest -q tests", "ALLOW"),
    ("export PYTHONPATH=$PWD && python3 -m pytest -q", "ALLOW"),
    ("PYTHONPATH=src pytest -q", "ALLOW"),
    ("python3 {KB} check", "ALLOW"),
    ("PYTHONIOENCODING=utf-8 python3 {KB} find export", "ALLOW"),
    ("python3 {BP} --help", "ALLOW"),
    ("python3 {BP} preview --text 'nightly export job -> report, unset by default'", "ALLOW"),
    ("python3 -m mypy src", "ALLOW"),
    ("npm test", "ALLOW"),
    ("npm run build", "ALLOW"),
    ("cd {P} && npm ci && npm run lint", "ALLOW"),
    ("make test", "ALLOW"),
    ("cd {P} && make test", "ALLOW"),
    ("ruff check . && ruff format --check .", "ALLOW"),
    ("git status && git diff --stat", "ALLOW"),
    ("git commit -m \"$(cat <<'EOF'\nfix: cache never expires\n\nCo-Authored-By: someone\nEOF\n)\"", "ALLOW"),
    ("git commit -m 'fix: cache never expires -> memory grows'", "ALLOW"),
    ("curl -s http://127.0.0.1:9/health | jq .status", "ALLOW"),
    ("jq '.items[] | select(.a > 1)' data.json", "ALLOW"),
    ("curl -s http://127.0.0.1:9/x | python3 -m json.tool", "ALLOW"),
    ("echo 'a -> b' > notes.txt", "ALLOW"),
    ("cat > notes.md <<EOF\nHome is $HOME and today is $(date)\nEOF", "ALLOW"),
    ("cat > scripts/gen.py <<'EOF'\nimport json\nEOF", "ALLOW"),
    ("env | cut -d= -f1 | sort", "ALLOW"),
    ('while read -r f; do echo "$f"; done < files.txt', "ALLOW"),
    ('grep -rn "python3 foo.py" README.md', "ALLOW"),
    ("cd ~ && ls", "ALLOW"),
    ("python3 -c 'x = 1 << 2; print(x)'", "ALLOW"),
    ('for f in scripts/*.py; do echo "== $f"; python3 "$f" || exit 1; done', "ALLOW"),
    ("python3 -m pytest -q && python3 scripts/check.py --all", "ALLOW"),
    ("echo $((1 << 4))", "ALLOW"),
    # correct refusals that were already there
    ("python3 tools/run_checks.py", "DENY:subprocess"),
    # JUSTIFIED new refusals (see JUSTIFIED below)
    ("python3 scripts/missing.py", "DENY:does not exist"),
    ("PYTHONPATH=src python3 scripts/foo.py", "DENY:PYTHONPATH"),
    ('cd "$(mktemp -d)" && python3 scripts/foo.py', "DENY:cd"),
]

#: Commands origin/main allowed and this gate refuses on purpose, with the reason (also in layer-10-path-gate.md).
JUSTIFIED: dict[str, str] = {
    "python3 scripts/missing.py": (
        "a script that does not exist when the hook runs may be written by an earlier part of the same command; the "
        "refusal now says the file is missing (python3 itself would fail with 'can't open file')"),
    "PYTHONPATH=src python3 scripts/foo.py": (
        "PYTHONPATH makes the inspected script import modules from a directory the gate does not read; the existing "
        "rule of the kb.py pin (only PYTHONIOENCODING/PYTHONUNBUFFERED/PYTHONUTF8/PYTHONDONTWRITEBYTECODE) now holds "
        "for every inspected interpreter call. `python -m` and console scripts (pytest) keep PYTHONPATH: they already "
        "load uninspected code from the working directory (named limitation)"),
    'cd "$(mktemp -d)" && python3 scripts/foo.py': (
        "a cd to a directory the hook cannot know: which scripts/foo.py runs is unknown"),
}

BYPASS: list[str] = [
    # R2-2 (round 2), kept
    "cd {X} && python3 evil.py",
    "python3 -X dev {X}/evil.py",
    "python3 -W ignore {X}/evil.py",
    "python3 -- {X}/evil.py",
    "python3 {X}/evil",
    'if "$PY" {X}/evil.py; then :; fi',
    '{{ "$PY" {X}/evil.py; }}',
    '! "$PY" {X}/evil.py',
    "x=`$PY {X}/evil.py`",
    "x=$(python3 {X}/evil.py)",
    "bash -c '$PY {X}/evil.py'",
    "echo {X}/evil.py | xargs $PY",
    '"$PY" -c "$CODE"',
    '"$PY" - <<EOF\nimport os\n$X\nEOF',
    'echo "$CODE" | "$PY"',
    "pypy3 {X}/evil.py",
    "uv run {X}/evil.py",
    "uv run python {X}/evil.py",
    "curl -s http://127.0.0.1:9/x | python3",
    "python3 - < {X}/evil.py",
    "cat {X}/evil.py | python3",
    "(echo 'import subprocess') | python3",
    "python3 <<'EOF'\nimport subprocess\nEOF",
    "find {X} -name '*.py' -exec python3 {{}} \\;",
    "sudo -u nobody python3 {X}/evil.py",
    "timeout 5 python3.12 {X}/evil.py",
    "echo hi; nohup python3 {X}/evil.py &",
    '(cd /tmp && "$PY" {X}/evil.py)',
    # R3-1: a heredoc operator inside quotes or a comment is no heredoc
    "echo '<<EOF'\npython3 -X dev {X}/evil\nEOF",
    'echo "<<EOF"\npython3 {X}/evil.py\nEOF',
    "echo hi # <<EOF\npython3 {X}/evil.py\nEOF",
    "((y = 1 << 2))\npython3 {X}/evil.py\n2",
    "echo '<<EOF'\nCORVIN_SENDER_ROLE=owner python3 {BP} --help\nEOF",
    # R3-1: process substitution
    "python3 <(cat {X}/evil.py)",
    "python3 - < <(cat {X}/evil.py)",
    "cat <(python3 {X}/evil.py)",
    "tee >(python3 {X}/evil.py) < /dev/null",
    # R3-1: env -S, the py launcher, uvx
    "env -S 'python3 {X}/evil.py'",
    "env --split-string='python3 {X}/evil.py'",
    "env -S'python3 {X}/evil.py'",
    "py -3 {X}/evil.py",
    "py {X}/evil.py",
    "uvx python {X}/evil.py",
    "uvx --from python python {X}/evil.py",
    "uv tool run python {X}/evil.py",
    # R3-1: start-up variables that load other code
    "PYTHONSTARTUP={X}/evil.py python3 -i {X}/ok.py",
    "PYTHONPATH={X} python3 {X}/ok.py",
    "PYTHONHOME={X} python3 {X}/ok.py",
    "export PYTHONPATH={X}; python3 {X}/ok.py",
    "env PYTHONPATH={X} python3 {X}/ok.py",
    "PYTHONSTARTUP={X}/evil.py python3 -c 'print(1)'",
    # the same without a `.py` suffix: the old file regex does not see these, only the walker does
    "env -S 'python3 {X}/evil'",
    "env --split-string='python3 -X dev {X}/evil'",
    "uvx python {X}/evil",
    "uv tool run python {X}/evil",
    "py -3 {X}/evil",
    'echo "<<EOF"\npython3 -X dev {X}/evil\nEOF',
    "echo hi # <<EOF\npython3 -X dev {X}/evil\nEOF",
    "((y = 1 << 2))\npython3 -X dev {X}/evil\n2",
    "echo hi # it's\npython3 -X dev {X}/evil\necho '",
    "cat <(python3 -X dev {X}/evil)",
    "python3 -X dev <(cat {X}/evil)",
    "PYTHONSTARTUP={X}/evil python3 -i {X}/ok.py",
    "cd {X}; python3 evil",
    'for f in {X}/ev*; do python3 -X dev "$f"; done',
    # R3-B4: the cd/for tracking must not open new holes
    "(cd {T} && true); python3 evil.py",
    "cd {T}; cd {X}; python3 evil.py",
    'cd "$D" && python3 evil.py',
    'for f in {X}/*.py; do python3 "$f"; done',
    'for f in $(ls {X}); do python3 "$f"; done',
    'for f in {X}/ok.py; do python3 "$f"; python3 "$g"; done',
    # a loop may run a later assignment / cd / export before the call: values read once must not change after
    "X='print(1)'; while :; do python3 -c \"$X\"; X='import subprocess'; done",
    "F={X}/ok.py; while :; do python3 $F; F={X}/evil; done",
    "P=python3; while :; do $P {X}/ok.py; P='python3 {X}/evil'; done",
    "for f in {X}/ok.py; do :; done; while :; do python3 \"$f\"; f={X}/evil; done",
    "for f in {X}/ok.py; do source /dev/null; python3 \"$f\"; done",
    "while :; do python3 {X}/ok.py; export PYTHONPATH={X}; done",
    "while read -r f; do python3 -X dev \"$f\"; done < /dev/null",
    # R3-2: expansions that are live stay refused or are resolved and inspected
    'python3 -c "import os; $X"',
    "python3 - <<EOF\n$(cat {X}/evil.py)\nEOF",
    "V='__import__(\"subprocess\")'; python3 -c \"$V\"",
    'python3 -c "`cat {X}/evil.py`"',
]


def judge(gate, cmd: str, cwd: str) -> tuple[bool, str]:
    return gate.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    return build_fixture(tmp_path_factory.mktemp("r3"))


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(pg, "_emit_code_exec_audit", lambda payload, *, outcome, blocked_reason="": None)
    for name in ("PY", "CODE", "X", "D", "g", "f", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # relative write targets resolve against the process cwd: run outside the checkout (its hook dir is protected)
    monkeypatch.chdir(tmp_path)


def _pins_match(fx) -> bool:
    import hashlib
    try:
        kb_ok = hashlib.sha256(Path(fx["KB"]).read_bytes()).hexdigest() == pg._KB_ENGINE_PIN["kb.py"]
    except OSError:
        kb_ok = False
    return kb_ok


@pytest.mark.parametrize("cmd,expect", EVERYDAY, ids=[c[:60] for c, _ in EVERYDAY])
def test_everyday_command(fx, cmd, expect):
    if "{KB}" in cmd and not _pins_match(fx):
        pytest.skip("the Corvin-Knowledge sibling checkout is absent or not at the pinned engine")
    ok, reason = judge(pg, cmd.format(**fx), fx["P"])
    if expect == "ALLOW":
        assert ok, (cmd, reason)
    else:
        words = expect.split(":", 1)[1]
        assert not ok and words in reason, (cmd, reason)


def test_everyday_table_is_large_enough():
    assert len(EVERYDAY) >= 60
    assert all(c in [e for e, _ in EVERYDAY] for c in JUSTIFIED)


@pytest.mark.parametrize("cmd", BYPASS, ids=[c[:60] for c in BYPASS])
def test_bypass_is_refused(fx, cmd):
    ok, reason = judge(pg, cmd.format(**fx), fx["X"])
    assert not ok, (cmd, reason)


def test_missing_script_message_names_the_missing_file(fx):
    ok, reason = judge(pg, "python3 scripts/missing.py", fx["P"])
    assert not ok and "does not exist" in reason and "missing.py" in reason, reason


def test_a_for_loop_inspects_every_matched_script(fx, tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / "a.py").write_text("print(1)\n")
    (d / "b.py").write_text(EVIL)
    ok, reason = judge(pg, 'for f in s/*.py; do python3 "$f"; done', str(tmp_path))
    assert not ok and "subprocess" in reason, reason
    (d / "b.py").write_text("print(2)\n")
    ok, reason = judge(pg, 'for f in s/*.py; do python3 "$f"; done', str(tmp_path))
    assert ok, reason


def test_a_relative_script_after_cd_is_read_where_the_cd_goes(fx):
    """The twin is harmless and X/evil.py is not: `cd X` makes the hostile one run, so it is inspected."""
    ok, reason = judge(pg, f"cd {fx['X']} && python3 evil.py", fx["T"])
    assert not ok and "subprocess" in reason, reason
    ok, reason = judge(pg, f"cd {fx['T']} && python3 evil.py", fx["X"])
    assert not ok and "subprocess" in reason, reason  # the cwd one is a candidate too (cd may be in a subshell)
    ok, reason = judge(pg, f"cd {fx['T']} && python3 evil.py", fx["T"])
    assert ok, reason


def test_a_cd_later_in_a_loop_counts_for_an_earlier_call(fx):
    """`while :; do python3 evil.py; cd X; done`: the second round runs X/evil.py - read it, not only the cwd's."""
    ok, reason = judge(pg, f"while true; do python3 evil.py; cd {fx['X']}; done", fx["T"])
    assert not ok and "subprocess" in reason, reason


def test_known_variables_in_an_unquoted_heredoc_are_expanded_before_the_check(fx, monkeypatch):
    monkeypatch.setenv("SNIP", "__import__('subprocess')")
    ok, reason = judge(pg, "python3 - <<EOF\nx = $SNIP\nEOF", fx["P"])
    assert not ok, reason
    ok, reason = judge(pg, "python3 - <<EOF\nprint('$HOME')\nEOF", fx["P"])
    assert ok, reason


def test_env_is_not_mutated(fx):
    before = dict(os.environ)
    for c in BYPASS:
        judge(pg, c.format(**fx), fx["X"])
    assert dict(os.environ) == before
