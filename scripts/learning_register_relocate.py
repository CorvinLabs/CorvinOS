#!/usr/bin/env python3
"""Move the line numbers in core/learning/learning_systems.yaml back onto their call sites.

The register cites production code as ``path:line:needle`` and its test fails when a line drifts by two or
more. Every edit further up in adapter.py or chat_runtime.py does that. Searching the file for the needle is
no answer: when the cited call was DELETED, another call of the same function would take its place and the
entry would stay "live" without its evidence. So this tool follows the cited LINE itself, from a tree in which
the register was right to this one:

* the reference must hold in the base tree, by the register test's own rule (``_ref_violation``);
* its line must still exist unchanged here - then the reference moves with it;
* a line that was changed or deleted is reported and left alone: a person decides what the entry means now.

    git worktree add /tmp/base <last commit with a green register test>
    python3 scripts/learning_register_relocate.py --base /tmp/base          # report, exit 1 when something drifted
    python3 scripts/learning_register_relocate.py --base /tmp/base --fix    # rewrite register and test
"""
from __future__ import annotations

import argparse
import difflib
import re
import sys
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests" / "learning"))
import test_learning_systems_register as rules  # noqa: E402

REGISTER = REPO / "core" / "learning" / "learning_systems.yaml"
TEST = REPO / "tests" / "learning" / "test_learning_systems_register.py"


def line_map(old: list[str], new: list[str]) -> dict[int, int]:
    """1-based old line -> new line, for lines that survived unchanged."""
    out: dict[int, int] = {}
    for a, b, size in difflib.SequenceMatcher(None, old, new).get_matching_blocks():
        out.update({a + i + 1: b + i + 1 for i in range(size)})
    return out


def plan(base: Path, repo: Path = REPO, refs: "list[tuple[str, str, str]] | None" = None):
    """(moves ``{(path, old, needle): new}``, problems)."""
    @lru_cache(maxsize=None)
    def moved(path: str) -> dict[int, int]:
        return line_map(*((root / path).read_text(encoding="utf-8").splitlines() for root in (base, repo)))

    moves: dict[tuple[str, int, str], int] = {}
    problems: list[str] = []
    for sys_id, kind, ref in sorted(set(refs if refs is not None else rules._all_refs())):
        kind = "caller" if kind == "caller" else "reader"
        if rules._ref_violation(ref, kind, repo) is None:
            continue
        m = rules._REF.match(ref)
        path, old, needle = m["path"], int(m["line"]), m["needle"].strip()
        if rules._ref_violation(ref, kind, base) is not None:
            problems.append(f"{sys_id} {ref}: not right in the base tree either")
            continue
        new = moved(path).get(old) if (repo / path).is_file() else None
        if new is None or rules._ref_violation(f"{path}:{new}:{needle}", kind, repo) is not None:
            problems.append(f"{sys_id} {ref}: the cited line was changed or deleted; decide what the entry means now")
        else:
            moves[(path, old, needle)] = new
    return moves, problems


def rewrite(text: str, moves: dict[tuple[str, int, str], int]) -> str:
    for (path, old, needle), new in moves.items():
        for name in (path, Path(path).name):      # the test also cites by file name
            text = re.sub(rf"(?<![\w/.]){re.escape(name)}:{old}:{re.escape(needle)}(?!\w)",
                          lambda _m, n=name, v=new, d=needle: f"{n}:\0{v}:{d}", text)
    return text.replace("\0", "")


def main() -> int:
    ap = argparse.ArgumentParser(description="Re-point drifted references of the learning register.")
    ap.add_argument("--base", required=True, type=Path, help="a checkout in which the register test is green")
    ap.add_argument("--fix", action="store_true")
    args = ap.parse_args()
    moves, problems = plan(args.base.resolve())
    for (path, old, needle), new in sorted(moves.items()):
        print(f"{path}:{old} -> {new}  {needle}")
    for p in problems:
        print(f"OPEN {p}")
    if args.fix and moves:
        for target in (REGISTER, TEST):
            target.write_text(rewrite(target.read_text(encoding="utf-8"), moves), encoding="utf-8")
    return 1 if problems or (moves and not args.fix) else 0


if __name__ == "__main__":
    sys.exit(main())
