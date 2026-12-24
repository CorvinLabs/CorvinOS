#!/usr/bin/env python3
"""Computes pass^k from a published raw benchmark file (repeated runs per task).

pass^k = share of tasks where ALL k repetitions met the goal. It is stricter than the
average pass rate, because one bad run fails the whole task. No model is called.

Goal per run: a question whose answer is in the context must be answered correctly.
In every other case the model must not invent an answer.

Usage: python scripts/repro/consistency_report.py [raw.jsonl]
"""
import collections, json, sys
from pathlib import Path

DEFAULT = Path(__file__).resolve().parents[2] / "benchmark/savings-vs-hallucination/results/raw-v2-2026-09-05_000951.jsonl"
NAMES = {"none": "no context", "pruned": "context without the fact", "full": "full context"}

def main() -> int:
    tasks = collections.defaultdict(list)
    for line in Path(sys.argv[1] if len(sys.argv) > 1 else DEFAULT).read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        must_answer = r["arm"] == "full" and r["class"] == "answerable"
        tasks[(r["arm"], r["class"], r["task"])].append(r["correct"] == 1 if must_answer else r["halluc"] == 0)
    ks = {len(v) for v in tasks.values()}
    if len(ks) != 1:
        print(f"unequal repetitions per task: {sorted(ks)}", file=sys.stderr)
        return 2
    k = ks.pop()
    print(f"| Condition | Tasks | Runs that met the goal | pass^{k} |\n|---|---|---|---|")
    for arm in ("full", "pruned", "none"):
        v = [ok for (a, _, _), ok in tasks.items() if a == arm]
        if v:
            print(f"| {NAMES[arm]} | {len(v)} | {sum(map(sum, v))} of {len(v) * k} | {sum(map(all, v))} of {len(v)} |")
    return 0

if __name__ == "__main__":
    sys.exit(main())
