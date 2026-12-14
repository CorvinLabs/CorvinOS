"""Pure logic of the install chaos harness (no docker, no network) - unit-tested offline
by tests/test_install_chaos_lib.py.

* fingerprint parsing / diffing (the idempotency proof)
* parsing of ``install.sh --check`` output (the detection contract)
* duplicate-line detection in shell rc files (a re-run must never append twice)
"""
from __future__ import annotations

import re
from collections import Counter

CHECK_LINE = re.compile(r"^\[(PASS|FAIL|WARN|SKIP)\] ([a-z0-9_.\-]+): (.*)$")
SUMMARY_LINE = re.compile(r"^check: (\d+) passed, (\d+) failed, (\d+) warnings?\b")


def parse_fingerprint(text: str) -> dict[tuple[str, str], str]:
    """``KIND\\tPATH\\tMODE\\tDETAIL`` lines -> {(kind, path): "mode detail"}."""
    out: dict[tuple[str, str], str] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        out[(parts[0], parts[1])] = f"{parts[2]} {parts[3]}"
    return out


def diff_fingerprints(before: dict, after: dict, *, ignore: tuple[str, ...] = ()) -> list[str]:
    """Human-readable differences; an empty list means 'nothing changed'."""
    def skip(path: str) -> bool:
        return any(i in path for i in ignore)

    diffs: list[str] = []
    for key in sorted(set(before) | set(after)):
        if skip(key[1]):
            continue
        b, a = before.get(key), after.get(key)
        if b == a:
            continue
        if b is None:
            diffs.append(f"ADDED    {key[0]} {key[1]}  ({a})")
        elif a is None:
            diffs.append(f"REMOVED  {key[0]} {key[1]}  ({b})")
        else:
            diffs.append(f"CHANGED  {key[0]} {key[1]}  {b}  ->  {a}")
    return diffs


def duplicate_lines(text: str, *, needles: tuple[str, ...]) -> list[str]:
    """Lines containing one of ``needles`` that occur more than once (rc-file hygiene)."""
    counts = Counter(line.strip() for line in text.splitlines()
                     if line.strip() and any(n in line for n in needles))
    return [line for line, n in counts.items() if n > 1]


def parse_check_output(text: str) -> dict:
    """Parse ``install.sh --check`` output.

    Returns ``{"checks": {id: (status, detail)}, "failed": [ids], "summary": (p, f, w) | None}``.
    A FAIL line carries its repair as ``... -> repair: <action>``.
    """
    checks: dict[str, tuple[str, str]] = {}
    summary = None
    for raw in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw).rstrip()
        m = CHECK_LINE.match(line)
        if m:
            checks[m.group(2)] = (m.group(1), m.group(3))
            continue
        s = SUMMARY_LINE.match(line)
        if s:
            summary = tuple(int(x) for x in s.groups())
    return {"checks": checks,
            "failed": [k for k, (st, _d) in checks.items() if st == "FAIL"],
            "summary": summary}


def every_fail_names_a_repair(parsed: dict) -> list[str]:
    """FAIL lines that do not say what would fix them (the contract demands one)."""
    return [k for k, (st, d) in parsed["checks"].items() if st == "FAIL" and "repair:" not in d]
