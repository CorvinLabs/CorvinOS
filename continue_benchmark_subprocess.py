#!/usr/bin/env python3
"""Continuation driver v2: spawns run_one_subprocess.py as a FRESH OS process
per (task_id, run_idx) pair, so each run's CORVIN_HOME binds correctly in the
license validator's write-once snapshot. This replaces continue_benchmark.py
(v1), which called run_one() repeatedly inside one long-lived process and
stalled/died silently as a result.

NOT yet run to completion -- see the parent report for why (the per-run
instance-seed CRITICAL message reappeared even with correct process isolation;
stopped after 1 run per the safety directive, pending the operator's call on
whether that message is a benign sandbox-bootstrap artifact or a real signal).

Usage: uv run python3 continue_benchmark_subprocess.py
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
RUN_ONE = REPO / "run_one_subprocess.py"
RESULTS_FILE = REPO / "benchmark/coding-benchmark/results/raw-2026-12-25_000344.jsonl"

REMAINING = (
    [("bugfix-03-mutable-default", i) for i in (4, 5)]
    + [("bugfix-04-off-by-one-comparison", i) for i in range(1, 6)]
    + [("bugfix-05-naive-datetime", i) for i in range(1, 6)]
    + [("feature-01-retry-decorator", i) for i in range(1, 6)]
    + [("feature-02-table-csv-export", i) for i in range(1, 6)]
    + [("feature-03-validated-parse-int-list", i) for i in range(1, 6)]
    + [("feature-04-deep-merge-dicts", i) for i in range(1, 6)]
    + [("missing-tests-01-parse-version", i) for i in range(1, 6)]
    + [("missing-tests-02-is-palindrome", i) for i in range(1, 6)]
    + [("missing-tests-03-chunk-list", i) for i in range(1, 6)]
    + [("refactor-01-extract-duplicated-validation", i) for i in range(1, 6)]
    + [("refactor-02-quadratic-dedup", i) for i in range(1, 6)]
    + [("refactor-03-split-god-function", i) for i in range(1, 6)]
)

SIGNAL_PHRASES = (
    "usage limit", "usage_limit", "rate_limit", "rate limit",
    "429 too many requests", "too many requests",
    "quota exceeded", "overloaded_error",
)


def is_real_signal(text: str) -> bool:
    t = (text or "").lower()
    return any(s in t for s in SIGNAL_PHRASES)


def main() -> int:
    t_start = time.time()
    max_seconds = 3 * 3600
    n_done = 0
    stop_reason = None
    last_task_of = {}
    for t, i in REMAINING:
        last_task_of[t] = max(last_task_of.get(t, 0), i)

    base_env = {k: v for k, v in os.environ.items()
                if not k.startswith(("CORVIN_", "VOICE_AUDIT_PATH"))}

    for task_id, run_idx in REMAINING:
        if stop_reason:
            break
        if time.time() - t_start > max_seconds:
            stop_reason = "max_seconds_exceeded"
            break

        env = dict(base_env)
        try:
            proc = subprocess.run(
                [sys.executable, str(RUN_ONE), "--task-id", task_id,
                 "--run-idx", str(run_idx), "--out", str(RESULTS_FILE)],
                env=env, timeout=240, capture_output=True, text=True,
            )
        except subprocess.TimeoutExpired:
            n_done += 1
            print(f"[{n_done}/{len(REMAINING)}] {task_id} run {run_idx}: TIMEOUT after 240s", flush=True)
            with open(RESULTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"task_id": task_id, "run_idx": run_idx,
                                     "ok_turn": False, "passed": False,
                                     "harness_failure": "timeout"}) + "\n")
            continue

        n_done += 1
        stdout_lines = (proc.stdout or "").strip().splitlines()
        summary_line = stdout_lines[-1] if stdout_lines else "{}"
        try:
            s = json.loads(summary_line)
        except Exception:
            s = {}
        print(f"[{n_done}/{len(REMAINING)}] {task_id} run {run_idx}: "
              f"returncode={proc.returncode} ok_turn={s.get('ok_turn')} "
              f"passed={s.get('passed')} model={s.get('model')} cost=${s.get('cost_usd')}", flush=True)

        if proc.returncode != 0:
            print(f"  -- nonzero exit, stderr tail: {(proc.stderr or '')[-500:]}", flush=True)
            with open(RESULTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"task_id": task_id, "run_idx": run_idx,
                                     "ok_turn": False, "passed": False,
                                     "harness_failure": f"nonzero_exit:{proc.returncode}",
                                     "stderr_tail": (proc.stderr or "")[-2000:]}) + "\n")

        sig = " ".join(str(s.get(k) or "") for k in ("turn_error", "exception"))
        if is_real_signal(sig):
            stop_reason = f"usage/rate-limit signal in run {n_done} ({task_id}/{run_idx}): {sig[:200]!r}"
            break

        if run_idx == last_task_of[task_id]:
            print(f"TASK_COMPLETE {task_id}", flush=True)

        if n_done % 15 == 0:
            print(f"  -- checkpoint: {n_done} done, elapsed {round(time.time()-t_start,1)}s --", flush=True)

    print(f"DONE n_done={n_done}/{len(REMAINING)} stop_reason={stop_reason} "
          f"elapsed_s={round(time.time()-t_start,1)}")
    return 0 if stop_reason is None else 1


if __name__ == "__main__":
    sys.exit(main())
