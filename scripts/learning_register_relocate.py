#!/usr/bin/env python3
"""Move the line numbers in core/learning/learning_systems.yaml back onto their call sites.

The register cites production code as ``path:line:needle`` and its test fails when a line drifts by two or
more. Every edit further up in adapter.py or chat_runtime.py does that. This tool re-points a drifted
reference at the same needle, judged by the register test's own rule (``_ref_violation``):

* one place left in the file where the needle satisfies the rule -> that place;
* as many places as references -> in the order they had;
* otherwise the one place between the neighbouring references whose new line is certain, or the one that moved as far
  as those neighbours did;
* anything else is reported and left alone: a person decides which call the entry means.

A needle that is gone is reported, never dropped: then the register entry itself is wrong.

    python3 scripts/learning_register_relocate.py          # report, exit 1 when something drifted
    python3 scripts/learning_register_relocate.py --fix    # rewrite register and test, exit 1 when some are left
"""
from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests" / "learning"))
import test_learning_systems_register as rules  # noqa: E402

REGISTER = REPO / "core" / "learning" / "learning_systems.yaml"
TEST = REPO / "tests" / "learning" / "test_learning_systems_register.py"


def places(path: str, needle: str, kind: str) -> list[int]:
    """Lines where the needle itself stands and satisfies the register's rule."""
    text = (REPO / path).read_text(encoding="utf-8").splitlines()
    word = re.match(r"[\w$]+", needle).group(0)
    return [n for n, line in enumerate(text, 1)
            if word in line and rules._ref_violation(f"{path}:{n}:{needle}", kind) is None]


def plan() -> tuple[dict[tuple[str, int, str], int], list[str]]:
    refs = {(m["path"], int(m["line"]), m["needle"].strip(), kind)
            for _sys, kind, ref in rules._all_refs() if (m := rules._REF.match(ref))}
    sure: dict[str, dict[int, int]] = defaultdict(dict)      # path -> old line -> new line
    moves: dict[tuple[str, int, str], int] = {}
    open_: list[tuple[str, int, str, list[int]]] = []
    problems: list[str] = []
    groups: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for path, line, needle, kind in refs:
        groups[(path, needle, kind)].append(line)
    for (path, needle, kind), olds in sorted(groups.items()):
        olds.sort()
        if all(rules._ref_violation(f"{path}:{o}:{needle}", kind) is None for o in olds):
            sure[path].update({o: o for o in olds})
            continue
        found = places(path, needle, kind)
        if not found:
            problems.append(f"{path}: {needle!r} is no {kind} any more (was line {olds})")
        elif len(found) == len(olds):
            for o, n in zip(olds, found):
                sure[path][o] = n
                moves[(path, o, needle)] = n
        else:
            open_ += [(path, o, needle, found) for o in olds]
    for path, old, needle, found in open_:
        known = sorted(sure[path].items())
        low = max((n for o, n in known if o < old), default=0)
        high = min((n for o, n in known if o > old), default=10**9)
        fit = [n for n in found if low <= n <= high]
        before = [n - o for o, n in known if o < old][-1:]
        after = [n - o for o, n in known if o > old][:1]
        if len(fit) > 1 and before and after:             # moved about as far as both neighbours did
            near = [n for n in fit if min(before + after) <= n - old <= max(before + after)]
            fit = near if len(near) == 1 else fit
        if len(fit) == 1:
            moves[(path, old, needle)] = fit[0]
        else:
            problems.append(f"{path}:{old}:{needle} could be {fit or found}: decide by hand")
    return {k: v for k, v in moves.items() if v != k[1]}, problems


def main() -> int:
    fix = "--fix" in sys.argv[1:]
    moves, problems = plan()
    for (path, old, needle), new in sorted(moves.items()):
        print(f"{path}:{old} -> {new}  {needle}")
    for p in problems:
        print(f"OPEN {p}")
    if fix and moves:
        for target in (REGISTER, TEST):
            text = target.read_text(encoding="utf-8")
            for (path, old, needle), new in moves.items():
                for name in (path, Path(path).name):      # the test also cites by file name
                    text = re.sub(rf"(?<![\w/.]){re.escape(name)}:{old}:{re.escape(needle)}(?!\w)",
                                  lambda _m, n=name, v=new, d=needle: f"{n}:\0{v}:{d}", text)
            target.write_text(text.replace("\0", ""), encoding="utf-8")
    return 1 if problems or (moves and not fix) else 0


if __name__ == "__main__":
    sys.exit(main())
