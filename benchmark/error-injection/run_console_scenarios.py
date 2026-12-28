#!/usr/bin/env python3
"""Driver: runs run_console_one.py N times per scenario, each in a FRESH interpreter
(so no module-reload tricks are needed -- a brand new process never saw CORVIN_HOME
before). Zero model cost -- see run_console_one.py's docstring for the method.

Usage: python3 run_console_scenarios.py [--runs 10] [--out results.json]
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def one_run(scenario: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        p = subprocess.run(
            [sys.executable, str(HERE / "run_console_one.py"), scenario, tmp],
            capture_output=True, text=True, timeout=90,
        )
        line = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
        if not line:
            return {"scenario": scenario, "recovered": False, "outcome": "no_output",
                     "duration_s": None, "error": (p.stderr or "")[-2000:]}
        return json.loads(line)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--out")
    a = ap.parse_args()

    results = []
    for scenario in ("restart_no_effect", "restart_with_effect"):
        for i in range(a.runs):
            r = one_run(scenario)
            r["run"] = i + 1
            results.append(r)
            print(f"[{scenario}] run {i+1}/{a.runs}: outcome={r['outcome']} recovered={r['recovered']}"
                  + (f" ERROR={r['error']}" if r.get("error") else ""))

    summary = {}
    for scenario in ("restart_no_effect", "restart_with_effect"):
        rows = [r for r in results if r["scenario"] == scenario]
        ok = sum(1 for r in rows if r["recovered"] is True)
        summary[scenario] = {"runs": len(rows), "behaved_as_expected": ok,
                              "outcomes": sorted({r["outcome"] for r in rows})}
    out = {"surface": "console", "layer_measured": "CorvinOS turn_recovery.py (not Claude Code's own retry)",
           "runs": results, "summary": summary}
    text = json.dumps(out, indent=2)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
