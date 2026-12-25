#!/usr/bin/env python3
"""Runs exactly ONE benchmark (task_id, run_idx) pair in its OWN fresh OS
process, so corvin_operator/license/validator.py's write-once CORVIN_HOME
snapshot (a deliberate security guard, C1/C2/C4: "snapshot env vars write-once
so post-boot mutations cannot redirect path resolution to an attacker-
controlled directory") binds correctly to THIS run's sandbox instead of
whichever run happened to be first in a shared long-lived process.

Reuses run_one() from run_benchmark.py unchanged -- that function was always
correct for a single call; the bug was calling it many times in one process.

Appends the JSON result as one line to --out. Prints a one-line JSON summary
to stdout for the orchestrator to read. Always exits 0 once run_one() returns
(run_one() itself captures exceptions into the result dict); a non-zero exit
here means this wrapper crashed before even calling run_one(), which the
orchestrator treats as a harness failure, not a task failure.
"""
import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
from run_benchmark import run_one  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--run-idx", type=int, required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    r = run_one(args.task_id, args.run_idx)
    with open(args.out, "a", encoding="utf-8") as f:
        f.write(json.dumps(r) + "\n")

    summary = {
        "task_id": r.get("task_id"), "run_idx": r.get("run_idx"),
        "ok_turn": r.get("ok_turn"), "passed": r.get("passed"),
        "model": r.get("model"), "cost_usd": r.get("cost_usd"),
        "turn_error": r.get("turn_error"), "exception": r.get("exception"),
    }
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
