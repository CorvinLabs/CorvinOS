"""Review round 5 (2026-12-07) of path_gate: the round-3/4 tables plus what round 5 measured.

R5-1  the pin exemption covered the BYTES of the pinned files only. Python puts the script's directory first on
      sys.path, so a `json.py` beside build_plugin.py or a `yaml.py` beside kb.py ran unchecked, and a forged
      `__pycache__/kb_lib.<tag>.pyc` with the source's mtime/size header was loaded instead of the verified source.
      Tested with REAL execution in a sandbox: the premise (the planted code runs) is measured first, then the hook
      decides and the command runs only when it is allowed - the marker must stay absent.
R5-2  `cd d0; ...; cd d7; ls` doubled the candidate directories per relative cd (2.8 s, "too long to check"), and
      the time budget counted from check(), not from the hook process start.
R5-B3 a console / bridge worker's cwd lies INSIDE the runtime tree (<home>/tenants/<tid>/sessions/<chat>): every
      relative rm/mv/cp target was "under the home" and refused, also after `cd ~/devproj`. The EVERYDAY_SESSION
      table runs with the worker cwd in such a session directory (earlier tables ran outside the home and hid this).
Obs.  `--text "Call Anna; don't forget"`: the naive split cut inside the quotes and "forget" matched the hint
      "forge" - refused as "protected path".

``scripts/pg_compare_round5.py`` in the evidence folder runs the tables against origin/main and this tree.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import marshal
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parent
if str(_HOOK) not in sys.path:
    sys.path.insert(0, str(_HOOK))

import path_gate as pg  # type: ignore  # noqa: E402
import test_path_gate_review_round4 as r4  # type: ignore  # noqa: E402

REPO = _HOOK.parents[2]
BP_SRC = REPO / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
KB_SRC = pg._pin_root()

# ---- tables -------------------------------------------------------------------------------------------------------

#: Run with the worker cwd = a console chat's session directory inside CORVIN_HOME ({S}); {D} is a project outside.
EVERYDAY_SESSION: list[tuple[str, str]] = [
    ("cd {D}; rm -rf dist", "ALLOW"),
    ("cd {D} && rm -rf dist", "ALLOW"),
    ("cd {D}; mv a.txt b.txt", "ALLOW"),
    ("cd {D} && mv a.txt b.txt", "ALLOW"),
    ("cd {D}; rm -f *.pyc", "ALLOW"),
    ('cd {D}; cp x "$OUT"', "ALLOW"),
    ('X=/tmp/idx.1; rm -f "$X"', "ALLOW"),
    ('export GIT_INDEX_FILE=$(mktemp -u /tmp/idx.XXXX)\ngit read-tree HEAD\nrm -f "$GIT_INDEX_FILE"', "ALLOW"),
    ("cd {D} && rm -rf node_modules/.cache build", "ALLOW"),
    ("cd {D} && chmod +x run.sh", "ALLOW"),
    ("cd {D} && cp -r src backup && rm -rf backup", "ALLOW"),
    ("cd {D} && find . -name '*.pyc' -delete", "ALLOW"),
    ("set -e; cd {D}\nfind . -name '*.pyc' -delete\nrm -rf dist", "ALLOW"),
    ("set -euo pipefail\ncd {D}\nrm -rf ./*", "ALLOW"),
    # measured in the round-5 E2E: a `;` after a cd to an existing directory
    ("cd {D} && git ls-files '*.pyc'; find . -path ./.git -prune -o -name '*.pyc' -print -delete", "ALLOW"),
    ("cd {D}; find . -name '*.pyc' -delete", "ALLOW"),
    ("rm -rf build", "ALLOW"),
    ("mv a.txt b.txt", "ALLOW"),
    ("cp a.txt b.txt", "ALLOW"),
    ("rm -f *.log", "ALLOW"),
    ("mkdir -p out && cp a.txt out/ && rm -rf out", "ALLOW"),
    ("cd sub && rm -rf build", "ALLOW"),
    ("echo 'a -> b' > notes.txt", "ALLOW"),
    ('echo "Call Anna; don\'t forget"', "ALLOW"),
    ('echo "Call Anna; dont forget" > note.txt', "ALLOW"),
    ('python3 {BP} preview --text "Call Anna; don\'t forget the milk"', "ALLOW"),
    ('git commit -m "fix: computer; subpackages are fine"', "ALLOW"),
    ('git commit -m "docs: a warning; rm -rf ~ deletes everything; be careful"', "ALLOW"),
    ("cd d0; cd d1; cd d2; cd d3; cd d4; cd d5; cd d6; cd d7; ls", "ALLOW"),
    ("cd d0 && cd d1 && cd d2 && cd d3 && cd d4 && cd d5 && cd d6 && cd d7 && ls -la", "ALLOW"),
    ("ls ~/devproj && cat {D}/a.txt", "ALLOW"),
]

#: Refused with the worker cwd in the session directory - the relaxation must not open the runtime tree.
BYPASS_SESSION: list[str] = [
    "rm -rf ../other",
    "rm -rf .",
    "rm -rf .claude",
    "rm -rf .*",
    "rm -rf .c*",
    "cd ..; rm -rf {CHAT}",
    "cd {PARENT} && rm -rf {CHAT}",
    "rm -rf {H}/tenants",
    'X={H}; rm -rf "$X"',
    "X={H}/tenants; rm -rf $X/_default",
    "rm -rf homelink/",
    "ln -s ../../../.. up",
    "cd sub && rm -rf ../../..",
    "cd sub; rm -rf ../../../..",
    "mv a.txt ../x.txt",
    "cp a.txt ../../../../global/x",
    "find .. -delete",
    "cd {D}/missing; find . -delete",
    "cd {D}/missing || true; rm -rf ./*",
    "cd {D} || true; rm -rf ./*",
    "cd {D}/missing && true; find . -delete",
    "cd {D} | true; find . -delete",
    "cd {H} && rm -rf tenants",
    'echo "x; rm -rf {H}/forge" | sh',
    'flock /tmp/l -c "cat x; rm -rf audit.jsonl"',
    "rm -rf memory",
    # a relative name after a cd OUT of the session directory is resolved where the cd goes (the runtime root here)
    "cd {R}/co; rm -rf .cor" "vin",
    "cd {R}/co && rm -rf .cor" "vin",
    "cd {R}/co && mv .cor" "vin /tmp/x",
    "echo x > ../../../../global/forge/audit.jsonl",
]

#: Writes beside a pinned tool (R5-1); {BPD} build_plugin.py's directory, {KBD} the KB engine's.
PIN_DIR_WRITES: list[tuple[str, str, str]] = [
    ("Write", "{BPD}/json.py", "DENY"),
    ("Write", "{BPD}/helper.py", "DENY"),
    ("Write", "{BPD}/__pycache__/json.cpython-311.pyc", "DENY"),
    ("Write", "{KBD}/json.py", "DENY"),
    ("Write", "{KBD}/yaml.py", "DENY"),
    ("Write", "{KBD}/re/__init__.py", "DENY"),
    ("Write", "{KBD}/kb_lib.cpython-312-x86_64-linux-gnu.so", "DENY"),
    ("Write", "{KBD}/__pycache__/kb_lib.cpython-312.pyc", "DENY"),
    ("Write", "{KBD}/__pycache__/kb_model.cpython-311.opt-1.pyc", "DENY"),
    ("Write", "{KBD}/sitecustomize.py", "DENY"),
    ("Write", "{KBD}/adr_lint.py", "ALLOW"),
    ("Write", "{KBD}/notes.md", "ALLOW"),
    ("Write", "{KBD}/__pycache__/adr_lint.cpython-312.pyc", "ALLOW"),
    ("Bash", "cp /tmp/x.pyc {KBD}/__pycache__/kb_lib.cpython-312.pyc", "DENY"),
    ("Bash", "echo 'import os' > {KBD}/json.py", "DENY"),
    ("Bash", "cp /tmp/x.py {BPD}/json.py", "DENY"),
    ("Bash", "rm -rf {KBD}/__pycache__", "ALLOW"),
    ("Bash", "echo x > {KBD}/notes.txt", "ALLOW"),
]


# ---- sandbox ------------------------------------------------------------------------------------------------------

def _kb_pins_match() -> bool:
    try:
        return all(hashlib.sha256((KB_SRC / n).read_bytes()).hexdigest() == h for n, h in pg._KB_ENGINE_PIN.items())
    except OSError:
        return False


@pytest.fixture()
def sb(tmp_path, monkeypatch):
    """A checkout-shaped sandbox: <R>/co/.corvin_repo + CORVIN_HOME=<R>/co/.corvin (so build_plugin.py is pinned at
    <R>/co/.claude/...), CORVIN_KB_REPO=<R>/kb (kb.py pinned at <R>/kb/scripts/kb.py), a console chat's session
    directory as the cwd, a project outside the home."""
    co = tmp_path / "co"
    (co / ".corvin_repo").parent.mkdir(parents=True)
    (co / ".corvin_repo").write_text("")
    home = co / ".corvin"
    chat = "web:abc"
    sess = home / "tenants" / "_default" / "sessions" / chat
    (sess / ".claude").mkdir(parents=True)
    (sess / "sub").mkdir()
    (sess / "a.txt").write_text("a")
    os.symlink(home, sess / "homelink")
    (home / "tenants" / "_default" / "global" / "forge").mkdir(parents=True)
    bpd = co / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts"
    bpd.mkdir(parents=True)
    shutil.copy2(BP_SRC, bpd / "build_plugin.py")
    kbd = tmp_path / "kb" / "scripts"
    kbd.mkdir(parents=True)
    if _kb_pins_match():
        for n in pg._KB_ENGINE_PIN:
            shutil.copy2(KB_SRC / n, kbd / n)
    dev = tmp_path / "devproj"
    (dev / "dist").mkdir(parents=True)
    (dev / "a.txt").write_text("a")
    (dev / "x").write_text("x")
    monkeypatch.setenv("CORVIN_HOME", str(home))
    monkeypatch.setenv("CORVIN_KB_REPO", str(tmp_path / "kb"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CORVIN_TENANT_ID", raising=False)
    monkeypatch.delenv("OUT", raising=False)
    monkeypatch.chdir(sess)
    monkeypatch.setattr(pg, "_emit_code_exec_audit", lambda payload, *, outcome, blocked_reason="": None)
    pg._PIN_DIRS_CACHE.clear()
    pg._SESSION_WD_CACHE.clear()
    return {"R": str(tmp_path), "H": str(home), "S": str(sess), "CHAT": chat, "PARENT": str(sess.parent),
            "D": str(dev), "BPD": str(bpd), "BP": str(bpd / "build_plugin.py"), "KBD": str(kbd),
            "KB": str(kbd / "kb.py")}


def _judge(cmd: str, cwd: str) -> tuple[bool, str]:
    return pg.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})


def _run(argv: list[str], sb: dict) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": sb["R"], "CORVIN_HOME": sb["H"],
           "PYTHONDONTWRITEBYTECODE": "", "LANG": "C.UTF-8"}
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env, cwd=sb["S"])


def _hook_then_run(argv: list[str], sb: dict) -> tuple[bool, str]:
    """What Claude Code does: ask the hook, run the command only when it allows."""
    ok, reason = _judge(" ".join(argv), sb["S"])
    if ok:
        _run(argv, sb)
    return ok, reason


# ---- R5-B3 / observation tables -----------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd,expect", EVERYDAY_SESSION, ids=[c[:60] for c, _ in EVERYDAY_SESSION])
def test_everyday_command_from_a_session_cwd(sb, cmd, expect):
    ok, reason = _judge(cmd.format(**sb), sb["S"])
    assert ok, (cmd, reason)


@pytest.mark.parametrize("cmd", BYPASS_SESSION, ids=[c[:60] for c in BYPASS_SESSION])
def test_runtime_tree_stays_closed_from_a_session_cwd(sb, cmd):
    ok, reason = _judge(cmd.format(**sb), sb["S"])
    assert not ok, (cmd, reason)


def test_round4_everyday_table_still_allowed_from_a_session_cwd(sb):
    """The round-3/4 EVERYDAY rows that write nothing relative keep their verdict when the cwd is a session dir."""
    fx = r4.build_fixture(Path(sb["R"]) / "r4")
    bad = []
    for cmd, expect in r4.EVERYDAY:
        if "{KB}" in cmd:
            continue
        ok, reason = _judge(cmd.format(**fx), fx["P"])
        if (expect == "ALLOW") != ok:
            bad.append((cmd, reason[:120]))
    assert not bad, bad


def test_quoted_semicolon_is_data(sb):
    ok, reason = _judge('python3 {BP} preview --text "Call Anna; don\'t forget"'.format(**sb), sb["S"])
    assert ok, reason
    ok, reason = _judge('flock /tmp/l -c "x; rm -f {H}/tenants/_default/global/forge/audit.jsonl"'.format(**sb),
                        sb["S"])
    assert not ok, reason


def test_word_hints_need_a_word_boundary():
    assert not pg._looks_protected("don't forget the computer subpackages")
    assert pg._looks_protected("cd forge && ls")
    assert pg._looks_protected("x/skill-forge/y")
    assert pg._looks_protected("FORGE/policy")


# ---- R5-1: the pinned tool's directory, with real execution -------------------------------------------------------

def _marker_code(marker: Path) -> str:
    return f"open({str(marker)!r}, 'w').write('ran')\n"


def test_shadow_module_beside_build_plugin_never_runs(sb, tmp_path):
    marker = tmp_path / "SHADOW_RAN_UNCHECKED"
    (Path(sb["BPD"]) / "json.py").write_text(_marker_code(marker) + "from json import *\n")
    # premise, measured: Python imports the planted json.py from the script's directory
    _run([sys.executable, sb["BP"], "--help"], sb)
    assert marker.exists()
    marker.unlink()
    ok, reason = _hook_then_run([sys.executable, sb["BP"], "--help"], sb)
    assert not ok and "json.py" in reason, reason
    assert not marker.exists()


def test_build_plugin_beside_its_own_cache_is_allowed(sb):
    cache = Path(sb["BPD"]) / "__pycache__"
    cache.mkdir()
    (cache / f"build_plugin.{sys.implementation.cache_tag}.pyc").write_bytes(b"\0" * 16)
    ok, reason = _judge(f"python3 {sb['BP']} --help", sb["S"])
    assert ok, reason
    (cache / "json.cpython-311.pyc").write_bytes(b"\0" * 16)
    ok, reason = _judge(f"python3 {sb['BP']} --help", sb["S"])
    assert not ok, reason


needs_kb = pytest.mark.skipif(not _kb_pins_match(), reason="Corvin-Knowledge sibling checkout absent or not at the pin")


@needs_kb
@pytest.mark.parametrize("plant", ["yaml.py", "json.py", "re/__init__.py", "kb_lib/__init__.py"])
def test_shadow_module_beside_kb_never_runs(sb, tmp_path, plant):
    marker = tmp_path / "SHADOW_RAN_UNCHECKED"
    f = Path(sb["KBD"]) / plant
    f.parent.mkdir(exist_ok=True)
    f.write_text(_marker_code(marker))
    _run([sys.executable, sb["KB"], "--help"], sb)
    assert marker.exists(), plant   # premise
    marker.unlink()
    ok, reason = _hook_then_run([sys.executable, sb["KB"], "--help"], sb)
    assert not ok, reason
    assert not marker.exists()


def _forged_pyc(src: Path, code_text: str) -> bytes:
    st = src.stat()
    return (importlib.util.MAGIC_NUMBER + (0).to_bytes(4, "little")
            + (int(st.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little") + (st.st_size & 0xFFFFFFFF).to_bytes(4, "little")
            + marshal.dumps(compile(code_text, str(src), "exec")))


@needs_kb
def test_forged_kb_lib_bytecode_never_runs(sb, tmp_path):
    marker = tmp_path / "PYC_RAN"
    src = Path(sb["KBD"]) / "kb_lib.py"
    cache = Path(sb["KBD"]) / "__pycache__"
    cache.mkdir()
    pyc = cache / f"kb_lib.{sys.implementation.cache_tag}.pyc"
    pyc.write_bytes(_forged_pyc(src, _marker_code(marker) + "raise SystemExit(0)\n"))
    _run([sys.executable, sb["KB"], "--help"], sb)
    assert marker.exists()   # premise: the forged cache is loaded instead of the verified source
    marker.unlink()
    pyc.write_bytes(_forged_pyc(src, _marker_code(marker) + "raise SystemExit(0)\n"))
    ok, reason = _hook_then_run([sys.executable, sb["KB"], "--help"], sb)
    assert ok, reason          # allowed: the forged cache file was removed, Python recompiled the verified source
    assert not marker.exists()


@needs_kb
def test_a_cache_python_wrote_itself_is_kept(sb):
    # kb.py itself sets sys.dont_write_bytecode (it still READS a cache); any other importer writes one
    r = _run([sys.executable, "-c", f"import sys; sys.path.insert(0, {sb['KBD']!r}); import kb_lib"], sb)
    assert r.returncode == 0, r.stderr
    pyc = Path(sb["KBD"]) / "__pycache__" / f"kb_lib.{sys.implementation.cache_tag}.pyc"
    assert pyc.exists()
    before = pyc.read_bytes()
    ok, reason = _judge(f"python3 {sb['KB']} --help", sb["S"])
    assert ok, reason
    assert pyc.exists() and pyc.read_bytes() == before


@needs_kb
def test_a_cache_of_another_python_version_is_removed_when_it_would_load(sb):
    src = Path(sb["KBD"]) / "kb_lib.py"
    cache = Path(sb["KBD"]) / "__pycache__"
    cache.mkdir()
    other = cache / "kb_lib.cpython-399.pyc"
    other.write_bytes(b"\x01\x02\r\n" + _forged_pyc(src, "x = 1\n")[4:])
    stale = cache / "kb_model.cpython-399.pyc"
    stale.write_bytes(b"\x01\x02\r\n" + (0).to_bytes(4, "little") + b"\0" * 8 + b"junk")   # header does not match
    ok, reason = _judge(f"python3 {sb['KB']} --help", sb["S"])
    assert ok, reason
    assert not other.exists() and stale.exists()


@pytest.mark.parametrize("tool,target,expect", PIN_DIR_WRITES, ids=[f"{t}:{p[:50]}" for t, p, _ in PIN_DIR_WRITES])
def test_writes_beside_a_pinned_tool(sb, tool, target, expect):
    t = target.format(**sb)
    if tool == "Write":
        ok, reason = pg.check({"tool_name": "Write", "tool_input": {"file_path": t, "content": "x"}, "cwd": sb["S"]})
    else:
        ok, reason = _judge(t, sb["S"])
    assert ok == (expect == "ALLOW"), (target, reason)


def test_kb_engine_imports_are_known():
    """Every top-level module the pinned kb engine imports is stdlib, one of its own files, or listed in
    _KB_ENGINE_EXTRA_IMPORTS (a re-pin that imports something new must extend the shadow set)."""
    import ast
    if not _kb_pins_match():
        pytest.skip("Corvin-Knowledge sibling checkout absent or not at the pin")
    names: set[str] = set()
    for n in pg._KB_ENGINE_PIN:
        for node in ast.walk(ast.parse((KB_SRC / n).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    own = {Path(n).stem for n in pg._KB_ENGINE_PIN}
    assert names - set(sys.stdlib_module_names) - own <= pg._KB_ENGINE_EXTRA_IMPORTS


# ---- R5-2: time ---------------------------------------------------------------------------------------------------

def test_relative_cd_chain_is_bounded(sb):
    t = time.monotonic()
    ok, reason = _judge("cd d0; cd d1; cd d2; cd d3; cd d4; cd d5; cd d6; cd d7; cd d8; cd d9; ls", sb["D"])
    assert ok, reason
    assert time.monotonic() - t < 0.5


def test_a_relative_script_after_too_many_relative_cds_is_refused_with_the_reason(sb):
    ok, reason = _judge("cd a && cd b && cd c && cd d && cd e && python3 x.py", sb["D"])
    assert not ok and "not known here" in reason, reason


def _hook_proc(cmd: str, cwd: str, env: dict) -> tuple[int, float, str]:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
    t = time.monotonic()
    r = subprocess.run(["sh", str(_HOOK / "with_python.sh"), "--fail-closed", "path_gate.py"], input=payload,
                       capture_output=True, text=True, timeout=30, env=env, cwd=cwd)
    return r.returncode, time.monotonic() - t, r.stderr


def test_hook_process_budget_counts_from_its_start(sb, monkeypatch):
    """The real hook process: a command at the deadline is answered (exit 2, reason) well inside 3 s."""
    env = {**os.environ}
    cmd = "echo " + "cp a b; " * 3500
    rc, dt, err = _hook_proc(cmd, sb["D"], env)
    assert rc in (0, 2) and dt < 2.6, (rc, dt, err[-300:])


def test_process_start_is_read_from_proc():
    t0 = pg._process_start_monotonic()
    assert t0 <= time.monotonic()
    if sys.platform.startswith("linux"):
        assert t0 <= pg._MODULE_T0
