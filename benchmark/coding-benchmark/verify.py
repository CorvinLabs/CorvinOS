#!/usr/bin/env python3
"""Pre-registration check: for every task, the STARTING state must FAIL the hidden tests
and the REFERENCE solution must PASS them. For missing-tests tasks, additionally checks that
the hidden tests (written as ground truth here) fail against the historically buggy variant
and pass against the current correct implementation -- proof the tests have real teeth.

Runs pytest in-process (pytest.main) to avoid spawning subprocesses; module caches for
`solution`/`test_hidden` are evicted between variants so each check sees fresh code. Never
touches CorvinOS's own modules, audit chain, or CORVIN_HOME -- these are throwaway tmp dirs
with their own tiny solution.py files, unrelated to the console/chat_runtime work in this PR.

Usage: python3 verify.py [--out results.json]
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
HIDDEN = HERE / "hidden-tests"


def run_pytest(workdir: Path) -> tuple[bool, str]:
    for name in ("solution", "test_hidden"):
        sys.modules.pop(name, None)
    old_path = list(sys.path)
    sys.path.insert(0, str(workdir))
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = pytest.main(["-q", str(workdir)])
    finally:
        sys.path[:] = old_path
        for name in ("solution", "test_hidden"):
            sys.modules.pop(name, None)
    return rc == 0, buf.getvalue()[-1500:]


def check_variant(task_id: str, solution_src: Path) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmp:
        wd = Path(tmp)
        shutil.copy(solution_src, wd / "solution.py")
        shutil.copy(HIDDEN / f"{task_id}_test.py", wd / "test_hidden.py")
        return run_pytest(wd)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    a = ap.parse_args()

    buggy_variants = json.loads((HERE / "missing_tests_buggy_variants.json").read_text(encoding="utf-8")) \
        if (HERE / "missing_tests_buggy_variants.json").exists() else {}

    results = []
    all_ok = True
    for d in sorted(TASKS.iterdir()):
        if not d.is_dir():
            continue
        task_id = d.name
        starting_passed, starting_log = check_variant(task_id, d / "starting" / "solution.py")
        reference_passed, reference_log = check_variant(task_id, d / "reference" / "solution.py")

        if task_id in buggy_variants:
            with tempfile.TemporaryDirectory() as tmp:
                wd = Path(tmp)
                (wd / "solution.py").write_text(buggy_variants[task_id], encoding="utf-8")
                shutil.copy(HIDDEN / f"{task_id}_test.py", wd / "test_hidden.py")
                buggy_passed, buggy_log = run_pytest(wd)
            ok = (not buggy_passed) and reference_passed
            detail = {"buggy_variant_passed": buggy_passed, "reference_passed": reference_passed,
                       "starting_equals_reference": starting_passed == reference_passed}
            if not ok:
                detail["buggy_log"] = buggy_log[-500:]
        else:
            ok = (not starting_passed) and reference_passed
            detail = {"starting_passed": starting_passed, "reference_passed": reference_passed}
            if not ok:
                detail["starting_log"] = starting_log[-500:]
                detail["reference_log"] = reference_log[-500:]

        all_ok = all_ok and ok
        results.append({"task_id": task_id, "ok": ok, **detail})
        print(f"{'OK  ' if ok else 'FAIL'} {task_id}")

    out = {"total": len(results), "all_ok": all_ok, "results": results}
    text = json.dumps(out, indent=2)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    print()
    print(f"{sum(1 for r in results if r['ok'])}/{len(results)} tasks verified correctly "
          f"(starting fails, reference passes)")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
