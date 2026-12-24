#!/usr/bin/env python3
"""Runs the model router on fixed prompts in fresh processes and checks that every
process gives the same answers. Each process gets a different PYTHONHASHSEED and an
empty CORVIN_HOME. No model is called.

Usage: python scripts/repro/verify_routing_determinism.py [--runs 50] [--out FILE]
Exit: 0 all runs agree, 1 they differ, 2 the router could not be run.
"""
import argparse, collections, hashlib, json, os, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROMPTS = [
    "Hi, how are you?", "Thanks, that works.", "What does this function do?",
    "Rename the variable foo to bar in utils.py.", "Write a unit test for the date parser.",
    "Fix the failing test in tests/test_orders.py.", "Add pagination to the orders endpoint.",
    "Refactor the payment module across all services and keep the public API stable.",
    "Review this pull request for race conditions and security problems.",
    "Write an ADR on moving from polling to websockets, with alternatives and risks.",
    "Design a multi-tenant architecture with audit logging and explain the trade-offs.",
    "Erkläre mir diese Fehlermeldung.", "Schreibe eine Funktion, die CSV-Dateien einliest.",
    "Debug the intermittent deadlock in the scheduler and prove the root cause.",
    "Summarise the last commit in one sentence.",
]
CHILD = """
import json, sys
sys.path[:0] = [sys.argv[1] + "/corvin_operator/bridges/shared", sys.argv[1]]
import core.skills.os_skills.model_selector  # the router only classifies once this is loaded
import model_selector as m
print("RESULT" + json.dumps([m.resolve_os_model_with_source({}, task_input=p) for p in json.loads(sys.argv[2])]))
"""

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=50)
    ap.add_argument("--out")
    a = ap.parse_args()
    seen, sample = collections.Counter(), None
    for i in range(a.runs):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("CORVIN_", "ANTHROPIC_"))}
            env.update(PYTHONHASHSEED=str(i), CORVIN_HOME=home, HOME=home)
            r = subprocess.run([sys.executable, "-c", CHILD, str(ROOT),
                                json.dumps(PROMPTS)], env=env, capture_output=True, text=True, cwd=home)
        line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
        if r.returncode or not line:
            print(r.stderr[-2000:], file=sys.stderr)
            return 2
        sample = json.loads(line[6:])
        seen[hashlib.sha256(line.encode()).hexdigest()] += 1
    out = {"runs": a.runs, "prompts": len(PROMPTS), "decisions": a.runs * len(PROMPTS),
           "distinct_results": len(seen), "identical": len(seen) == 1,
           "routing": [{"prompt": p, "model": s[0], "decided_by": s[1]} for p, s in zip(PROMPTS, sample)]}
    if len({r["model"] for r in out["routing"]}) < 2:
        print("every prompt got the same model: the classifier did not run", file=sys.stderr)
        return 2
    text = json.dumps(out, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if out["identical"] else 1

if __name__ == "__main__":
    sys.exit(main())
