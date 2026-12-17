"""ADR-2355 / T-0615: an agent session may run Corvin-Knowledge's read-only line-index queries through the REAL path gate.

`scripts/kb_anchors_query.py` answers "what knowledge is bound to this code line" and "where is this entry in code" without starting a
process, so the gate's Python check has nothing to refuse and no pin is needed. `scripts/code_anchors.py` (which runs git to build the index)
stays refused: it is not a pinned tool. If someone adds a process call to the query module, the first vector fails - that is the point.

Every vector runs the real hook as a subprocess, payload on stdin, exit 2 = deny, 0 = allow (the same harness as
test_path_gate_review_20261119.py). The KB scripts come from the sibling Corvin-Knowledge checkout, or CORVIN_KB_SCRIPTS.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "corvin_operator" / "voice" / "hooks" / "path_gate.py"
KB_SCRIPTS = Path(os.environ.get("CORVIN_KB_SCRIPTS") or (REPO.parent / "Corvin-Knowledge" / "scripts"))
QUERY = KB_SCRIPTS / "kb_anchors_query.py"
BUILDER = KB_SCRIPTS / "code_anchors.py"

pytestmark = pytest.mark.skipif(not QUERY.is_file(), reason=f"{QUERY} not found (set CORVIN_KB_SCRIPTS)")


@pytest.fixture()
def box(tmp_path):
    home = tmp_path / "rt" / ".corvin"
    forge = home / "tenants" / "_default" / "global" / "forge"
    forge.mkdir(parents=True)
    (forge / "audit.jsonl").write_text("", encoding="utf-8")
    user = tmp_path / "user"
    (user / ".claude").mkdir(parents=True)
    key = tmp_path / "keys" / "audit_anchor.key"
    key.parent.mkdir()
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(user), "USERPROFILE": str(user), "CORVIN_HOME": str(home),
           "XDG_CONFIG_HOME": str(tmp_path / "xdg"), "CORVIN_AUDIT_ANCHOR_KEY": str(key)}
    work = tmp_path / "work"
    work.mkdir()
    return env, work, tmp_path


def _bash(box, cmd: str) -> tuple[int, str]:
    env, work, _ = box
    proc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                          capture_output=True, text=True, env=env, cwd=str(work), timeout=60)
    assert proc.returncode in (0, 2), (proc.returncode, proc.stderr[-2000:])
    return proc.returncode, proc.stderr


@pytest.mark.parametrize("args", [
    "at CorvinOS:core/console/corvin_console/kb_projection.py:120",
    "at CorvinOS:core/console/corvin_console/kb_projection.py --json",
    "of ADR-2355 --kind blame mention --json",
    "context CorvinOS:core/console/corvin_console/kb_projection.py:120 --limit 3",
    "status",
])
def test_the_read_only_queries_pass_the_gate(box, args):
    rc, err = _bash(box, f"python3 {QUERY} {args}")
    assert rc == 0, err


def test_the_builder_that_runs_git_stays_refused(box):
    """Negative control: the same gate refuses the module that starts git - so the allow above is a real decision, not a pass-all."""
    if not BUILDER.is_file():
        pytest.skip("code_anchors.py not next to the query module")
    rc, _ = _bash(box, f"python3 {BUILDER} at CorvinOS:core/x.py")
    assert rc == 2


def test_a_query_module_that_starts_a_process_is_refused(box):
    """Positive control on the content: a copy of the query module with one process call is refused, so the gate reads the file."""
    _, _, tmp = box
    bad = tmp / "kb_anchors_query.py"
    shutil.copy(QUERY, bad)
    with open(bad, "a", encoding="utf-8") as fh:
        fh.write("\nimport subprocess\nsubprocess.run(['true'])\n")
    rc, _ = _bash(box, f"python3 {bad} status")
    assert rc == 2
