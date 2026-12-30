"""scripts/learning_register_relocate.py follows the cited line, never just the needle."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import learning_register_relocate as rel  # noqa: E402

REF = "core/x.py:4:record_outcome"
BASE = "def a(m):\n    x = 1\n    # the gate\n    m.record_outcome(x)\n\n\ndef b(m):\n    m.record_outcome(2)\n"


def _plan(tmp_path: Path, now: str):
    for name, text in (("base", BASE), ("now", now)):
        f = tmp_path / name / "core" / "x.py"
        f.parent.mkdir(parents=True)
        f.write_text(text, encoding="utf-8")
    return rel.plan(tmp_path / "base", tmp_path / "now", [("L99", "caller", REF)])


def test_a_shifted_call_is_followed(tmp_path):
    moves, problems = _plan(tmp_path, "import os\nimport re\nimport sys\n" + BASE)
    assert moves == {("core/x.py", 4, "record_outcome"): 7} and problems == []
    assert rel.rewrite(f"- {REF}\n- x.py:4:record_outcome\n- x.py:40:record_outcome\n", moves) == (
        "- core/x.py:7:record_outcome\n- x.py:7:record_outcome\n- x.py:40:record_outcome\n")


def test_a_deleted_call_never_moves_to_another_call_of_the_same_function(tmp_path):
    moves, problems = _plan(tmp_path, BASE.replace("    m.record_outcome(x)\n", "    pass\n"))
    assert moves == {} and "changed or deleted" in problems[0]


def test_a_changed_call_is_left_to_a_person(tmp_path):
    moves, problems = _plan(tmp_path, "import os\nimport re\n" + BASE.replace("(x)", "(x, shadow=True)"))
    assert moves == {} and len(problems) == 1
