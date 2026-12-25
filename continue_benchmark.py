"""Continuation driver: runs exactly the remaining (task_id, run_idx) pairs
needed to reach 75/75, reusing the fixed run_one() from run_benchmark.py.
Appends to the same results file as the first 12 runs. Commits after each
completed task. Stops immediately on a real usage/rate-limit signal.
"""
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
from run_benchmark import run_one  # noqa: E402

RESULTS_FILE = REPO / "benchmark/coding-benchmark/results/raw-2026-12-25_000344.jsonl"

REMAINING = (
    [("bugfix-03-mutable-default", i) for i in (3, 4, 5)]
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


def signal_text_of(r: dict) -> str:
    return " ".join(str(r.get(k) or "") for k in ("turn_error", "exception")).lower()


def is_real_signal(text: str) -> bool:
    return any(s in text for s in (
        "usage limit", "usage_limit", "rate_limit", "rate limit",
        "429 too many requests", "too many requests",
        "quota exceeded", "overloaded_error",
    ))


def main() -> int:
    t_start = time.time()
    max_seconds = 3 * 3600
    n_done = 0
    stop_reason = None
    current_task = None

    with RESULTS_FILE.open("a", encoding="utf-8") as out:
        for task_id, run_idx in REMAINING:
            if stop_reason:
                break
            if time.time() - t_start > max_seconds:
                stop_reason = "max_seconds_exceeded"
                break

            r = run_one(task_id, run_idx)
            out.write(json.dumps(r) + "\n")
            out.flush()
            n_done += 1
            print(f"[{n_done}/{len(REMAINING)}] {task_id} run {run_idx}: "
                  f"ok_turn={r.get('ok_turn')} passed={r.get('passed')} "
                  f"model={r.get('model')} cost=${r.get('cost_usd')} "
                  f"exc={r.get('exception')}", flush=True)

            sig = signal_text_of(r)
            if is_real_signal(sig):
                stop_reason = f"usage/rate-limit signal in run {n_done} ({task_id}/{run_idx}): {sig[:200]!r}"
                break

            # mark task completion in the log; the orchestrator (outside this
            # script, to avoid an AST-gate-forbidden subprocess import) commits
            # a checkpoint whenever it sees this marker.
            is_last_run_of_task = run_idx == max(i for t, i in REMAINING if t == task_id)
            if is_last_run_of_task:
                print(f"TASK_COMPLETE {task_id}", flush=True)

            if n_done % 15 == 0:
                print(f"  -- checkpoint: {n_done} done, elapsed {round(time.time()-t_start,1)}s --", flush=True)

    print(f"DONE n_done={n_done}/{len(REMAINING)} stop_reason={stop_reason} "
          f"elapsed_s={round(time.time()-t_start,1)}")
    return 0 if stop_reason is None else 1


if __name__ == "__main__":
    sys.exit(main())
