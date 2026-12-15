"""ADR-2348 review round 2 #2: the kb.py commands the console names to a chat with Corvin's knowledge base attached must pass the L10 path
gate. The gate runs a pinned tool only when the script is written as EXACTLY the pinned path (a plain string comparison, quotes are part
of the string), so ``shlex.quote`` around the path made every command a refusal on Windows (backslashes always get quoted) and for any path
with a space. Drives the real ``path_gate.check`` with the prompt's exact command strings (placeholders filled) against the real engine
bytes the Knowledge Graph plugin installs.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_HOOK = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[3]
for p in (str(_HOOK), str(_REPO)):
    if p not in sys.path:
        sys.path.insert(0, p)

import path_gate as pg  # type: ignore  # noqa: E402
from core.projects import builtin  # noqa: E402

def _projects_root() -> Path:
    """The folder holding the CorvinOS checkout and its siblings - for a git worktree, that of the MAIN checkout."""
    import subprocess  # noqa: PLC0415
    r = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return Path(r.stdout.strip()).parent.parent if r.returncode == 0 and r.stdout.strip() else _REPO.parent


_ENGINE_DIR = (_projects_root() / "Corvin-Marketplace" / "plugins" / "buildin" / "knowledge_management" / "corvin_knowledge" / "src"
               / "kb_engine")
_FILL = {"<type>": "note", "<T-id>": "T-0001", "<state>": "in_progress", "<files>": "notes/x.md"}


def _check(cmd: str) -> tuple[bool, str]:
    return pg.check({"tool_name": "Bash", "tool_input": {"command": cmd}})


def _commands(text: str) -> list[str]:
    out = []
    for c in re.findall(r"`(python3? [^`]+)`", text):
        for k, v in _FILL.items():
            c = c.replace(k, v)
        out.append(c)
    return out


def _install(kb: Path) -> None:
    if not (_ENGINE_DIR / "ENGINE.json").is_file():
        pytest.skip("no Corvin-Marketplace checkout beside this repo")
    d = kb / "scripts"
    d.mkdir(parents=True)
    for n in pg._KB_ENGINE_PIN:
        (d / n).write_bytes((_ENGINE_DIR / n).read_bytes().replace(b"\r\n", b"\n"))


@pytest.fixture(params=["corvin_home"])
def home(tmp_path, monkeypatch, request):
    h = tmp_path / request.param / "corvin_home"
    monkeypatch.setenv("CORVIN_HOME", str(h))
    monkeypatch.setenv("CORVIN_TENANT_ID", "_default")
    monkeypatch.delenv("CORVIN_KB_REPO", raising=False)
    monkeypatch.delenv("CORVIN_ACS_TENANT_ID", raising=False)
    monkeypatch.setattr(pg, "_PINNED_PYTHON_TOOLS", {})
    monkeypatch.setattr(pg, "_emit_code_exec_audit", lambda *a, **k: None)
    return h


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX spelling")
@pytest.mark.parametrize("home", ["corvin_home", "jürgen", "PROGRA~1", "~kb", "a,b=c%d+e@f"], indirect=True)
def test_the_prompts_commands_pass_the_gate_for_a_posix_tenant_kb(home):
    """Review round 3 #2: a non-ASCII user folder and a `~` inside a name (Windows 8.3 short names) are written unquoted and pass the
    gate; withholding the commands for them (the old shlex.quote test) falsely told the chat the path had a special character."""
    kb = home / "tenants" / "_default" / "knowledge"
    _install(kb)
    cmds = _commands(builtin.chat_guidance(str(kb), windows=False))
    assert len(cmds) == 3, cmds                             # new, task, check
    assert all(c.startswith("python3 ") for c in cmds), cmds
    for cmd in cmds:
        assert "'" not in cmd.split(" --title")[0], cmd     # the paths are never quoted
        ok, reason = _check(cmd)
        assert ok, (cmd, reason)
        # review round 5 #1: Windows names the interpreter `python`; the real gate treats it exactly like python3
        ok, reason = _check("python " + cmd[len("python3 "):])
        assert ok, ("python " + cmd[len("python3 "):], reason)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX spelling")
def test_control_the_quoted_spelling_the_prompt_used_before_is_refused(home):
    """Positive control for the test above: the gate really compares the string, so the old shlex.quote form is refused."""
    kb = home / "tenants" / "_default" / "knowledge"
    _install(kb)
    ok, reason = _check(f"python3 '{kb / 'scripts' / 'kb.py'}' --repo '{kb}' check")
    assert not ok, reason


def test_a_windows_path_is_written_with_forward_slashes_that_the_gate_maps_to_the_pin(monkeypatch):
    """The Windows spelling cannot be run on this host; what decides is string level: the command names ``C:/.../kb.py`` unquoted, the
    gate's own regex captures exactly that, and its ``_pin_key`` (as on Windows) maps it to the pinned ``str(Path)`` key."""
    root = r"C:\Users\me\.corvin\tenants\_default\knowledge"
    cmds = _commands(builtin.chat_guidance(root, windows=True))
    assert len(cmds) == 3, cmds
    # review round 5 #1: there is no python3 on Windows (kb_locator.python_cmd); the commands name `python`
    assert all(c.startswith("python ") for c in cmds), cmds
    monkeypatch.setattr(pg, "_IS_WIN", True)
    for cmd in cmds:
        named = [m.group(1) for m in pg._PY_FILE_RE.finditer(cmd)]
        assert named == ["C:/Users/me/.corvin/tenants/_default/knowledge/scripts/kb.py"], (cmd, named)
        assert pg._pin_key(named[0]) == root + r"\scripts\kb.py"
    # control: the old quoted spelling never reaches the pin key
    old = f"python3 '{root}\\scripts\\kb.py' check"
    named = [m.group(1) for m in pg._PY_FILE_RE.finditer(old)]
    assert all(pg._pin_key(n) != root + r"\scripts\kb.py" for n in named), named


@pytest.mark.parametrize("name", ["my knowledge", "a'b", "a$b", "a`b", "a;b", "a&b", "a|b", "a(b)", "a*b", "a\\b"])
def test_a_path_the_shell_or_the_gate_breaks_on_names_no_command_and_says_why(home, name):
    kb = home / "tenants" / "_default" / name
    text = builtin.chat_guidance(str(kb), windows=False)
    assert _commands(text) == [], text
    assert "cannot be run from this chat" in text and "space" in text
    assert builtin.kb_commands(str(kb), windows=False) is None


def test_a_path_starting_with_a_tilde_is_withheld():
    """Bash expands a tilde that starts a word, so such a path is not the path the gate compares; inside an absolute path it is a letter."""
    assert builtin.kb_commands("~/knowledge", windows=False) is None
    assert builtin.kb_commands("/home/u/~kb", windows=False) is not None


def test_a_non_ascii_and_a_short_name_windows_path_keep_their_commands():
    for root in (r"C:\Users\Jürgen\.corvin\tenants\_default\knowledge", r"C:\PROGRA~1\Corvin\tenants\_default\knowledge"):
        cmds = _commands(builtin.chat_guidance(root, windows=True))
        assert len(cmds) == 3, (root, cmds)
        assert all(c.startswith("python " + root.replace("\\", "/") + "/scripts/kb.py") for c in cmds), cmds


def test_the_interpreter_follows_the_same_rule_as_kb_locator():
    """One rule for the interpreter name: builtin.python_cmd and the bridges' kb_locator.python_cmd agree on this host."""
    sys.path.insert(0, str(_REPO / "corvin_operator" / "bridges" / "shared"))
    try:
        import kb_locator  # noqa: PLC0415
        assert builtin.python_cmd() == kb_locator.python_cmd()
    finally:
        sys.path.remove(str(_REPO / "corvin_operator" / "bridges" / "shared"))
    assert (builtin.python_cmd(True), builtin.python_cmd(False)) == ("python", "python3")
