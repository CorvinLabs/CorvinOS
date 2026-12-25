"""Real coding-benchmark runner: N tasks x M runs each, through the console
surface (chat_runtime.stream_turn), real model, fresh CORVIN_HOME per run,
real HOME preserved for Claude Code credentials. Applies hidden tests after
each run (never shown to the agent). Writes one JSON line per run to
benchmark/coding-benchmark/results/raw-<date>.jsonl as it goes.

Usage: uv run python3 run_benchmark.py [--runs-per-task N] [--tasks a,b,c] [--max-seconds S]
"""
import argparse
import asyncio
import io
import json
import os
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent
TASKS_DIR = REPO / "benchmark" / "coding-benchmark" / "tasks"
HIDDEN_DIR = REPO / "benchmark" / "coding-benchmark" / "hidden-tests"
RESULTS_DIR = REPO / "benchmark" / "coding-benchmark" / "results"

RATE = {  # USD per Mtok, (input, output); cache write 1.25x input, cache read 0.1x input
    "claude-haiku-4-5": (1, 5), "claude-haiku-5-5": (1, 5),
    "claude-sonnet-5": (2, 10), "claude-sonnet-5-5": (2, 10),
    "claude-opus-5-5": (4, 20), "claude-opus-5": (8, 40),
}


def cost_usd(model: str, usage: dict) -> float | None:
    rate = RATE.get(model)
    if rate is None:
        return None
    in_rate, out_rate = rate
    inp = usage.get("input_tokens") or 0
    out = usage.get("output_tokens") or 0
    cw = usage.get("cache_creation_input_tokens") or 0
    cr = usage.get("cache_read_input_tokens") or 0
    return (inp * in_rate + cw * in_rate * 1.25 + cr * in_rate * 0.1 + out * out_rate) / 1_000_000


def run_one(task_id: str, run_idx: int) -> dict:
    task_dir = TASKS_DIR / task_id
    task_text = (task_dir / "task.md").read_text(encoding="utf-8")
    start_file = next((task_dir / "starting").glob("*.py"))
    fname = start_file.name

    tmp = Path(tempfile.mkdtemp(prefix="corvin-bench-"))
    home = tmp / "corvin_home"
    for p in ("tenants/_default/global/auth", "tenants/_default/global/forge",
              "tenants/_default/global/console/sessions"):
        (home / p).mkdir(parents=True, exist_ok=True)
    real_home = Path(os.path.expanduser("~"))
    under_home = real_home / f"corvin-benchmark-probe-{tmp.name}"
    project_root = under_home / "project"
    project_root.mkdir(parents=True)
    projects_root_dir = under_home / "projects_root"
    projects_root_dir.mkdir()
    (project_root / fname).write_text(start_file.read_text(encoding="utf-8"), encoding="utf-8")

    env_backup = {k: os.environ.get(k) for k in
                  ("CORVIN_HOME", "CORVIN_TENANT_ID", "CORVIN_PLUGIN_SLOT_DIR", "VOICE_AUDIT_PATH")}
    os.environ["CORVIN_HOME"] = str(home)
    os.environ["CORVIN_TENANT_ID"] = "_default"
    os.environ["CORVIN_PLUGIN_SLOT_DIR"] = str(home / "plugin-slot")
    os.environ["VOICE_AUDIT_PATH"] = str(home / "audit.jsonl")

    sys.path.insert(0, str(REPO))
    sys.path.insert(0, str(REPO / "core" / "console"))
    sys.path.insert(0, str(REPO / "corvin_operator" / "bridges" / "shared"))
    for mod in list(sys.modules):
        if mod.startswith("corvin_console") or mod.startswith("core.projects") or mod == "core":
            del sys.modules[mod]

    from corvin_console import projects_service as svc
    from corvin_console import chat_runtime
    from core.projects import registry

    result = {"task_id": task_id, "run_idx": run_idx, "ts": datetime.now(timezone.utc).isoformat()}
    try:
        registry.set_projects_root("_default", str(projects_root_dir))
        proj = svc.adopt_project("_default", str(project_root))
        pid = proj.get("project_id") or proj.get("id")
        svc.set_settings("_default", pid, assistant_access="write", confirm=True)
        sess = chat_runtime.create_session("_default", title=f"Benchmark {task_id} run {run_idx}")
        svc.attach_chat("_default", pid, sess.sid)
        prompt = f"{task_text}\n\nThe file is {fname} in the project root. Make the change directly in that file."

        async def run():
            events = []
            async for ev in chat_runtime.stream_turn(sess, prompt):
                events.append(ev)
            return events

        t0 = time.time()
        events = asyncio.run(run())
        wall_s = time.time() - t0

        last_error = next((e for e in reversed(events) if e.get("type") == "error"), None)
        result["ok_turn"] = last_error is None
        result["wall_s"] = round(wall_s, 1)
        result["turn_error"] = (last_error or {}).get("message")

        # pull the authoritative record from THIS sandbox's own audit chain
        audit_file = home / "audit.jsonl"
        model, usage, duration_ms = None, {}, None
        if audit_file.is_file():
            for line in audit_file.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("event_type") == "os_turn.completed":
                    d = rec["details"]
                    model = d.get("model")
                    duration_ms = d.get("duration_ms")
                    usage = {k: d.get(k) for k in
                              ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
        result["model"] = model
        result["usage"] = usage
        result["duration_ms"] = duration_ms
        result["cost_usd"] = cost_usd(model, usage) if model else None

        # apply the hidden test, never shown to the agent, only now
        hidden = HIDDEN_DIR / f"{task_id}_test.py"
        passed = None
        if hidden.is_file():
            test_copy = project_root / "test_hidden.py"
            test_copy.write_text(hidden.read_text(encoding="utf-8"), encoding="utf-8")
            for mod in ("solution", "test_hidden"):
                sys.modules.pop(mod, None)
            old_path = list(sys.path)
            sys.path.insert(0, str(project_root))
            buf = io.StringIO()
            try:
                with redirect_stdout(buf):
                    rc = pytest.main(["-q", str(project_root)])
            finally:
                sys.path[:] = old_path
                for mod in ("solution", "test_hidden"):
                    sys.modules.pop(mod, None)
            passed = rc == 0
            result["hidden_test_returncode"] = int(rc)
            result["hidden_test_tail"] = buf.getvalue()[-800:]
        result["passed"] = passed
    except Exception as exc:
        result["ok_turn"] = False
        result["exception"] = f"{type(exc).__name__}: {exc}"
        result["passed"] = False
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    result["sandbox_home"] = str(home)
    result["project_under_home"] = str(under_home)
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs-per-task", type=int, default=5)
    ap.add_argument("--tasks", default="")
    ap.add_argument("--max-seconds", type=int, default=3 * 3600)
    ap.add_argument("--out-file", default="")
    args = ap.parse_args()

    all_tasks = sorted(p.name for p in TASKS_DIR.iterdir() if p.is_dir())
    tasks = args.tasks.split(",") if args.tasks else all_tasks
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out_file) if args.out_file else (
        RESULTS_DIR / f"raw-{datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S')}.jsonl")

    t_start = time.time()
    n_done = 0
    stop_reason = None
    with out_path.open("a", encoding="utf-8") as out:
        for task_id in tasks:
            if stop_reason:
                break
            for run_idx in range(1, args.runs_per_task + 1):
                if time.time() - t_start > args.max_seconds:
                    stop_reason = "max_seconds_exceeded"
                    break
                r = run_one(task_id, run_idx)
                out.write(json.dumps(r) + "\n")
                out.flush()
                n_done += 1
                print(f"[{n_done}] {task_id} run {run_idx}: ok_turn={r.get('ok_turn')} "
                      f"passed={r.get('passed')} model={r.get('model')} cost=${r.get('cost_usd')}"
                      f" exc={r.get('exception')}", flush=True)
                # Only inspect actual error-text fields -- never the whole dumped
                # result (duration_ms/wall_s/usage counts are plain numbers that can
                # contain "429" etc. as a substring with no relation to a real signal).
                signal_text = " ".join(
                    str(r.get(k) or "") for k in ("turn_error", "exception")
                ).lower()
                if any(s in signal_text for s in (
                    "usage limit", "usage_limit", "rate_limit", "rate limit",
                    "429 too many requests", "too many requests",
                    "quota exceeded", "overloaded_error",
                )):
                    stop_reason = f"usage/rate-limit signal in run {n_done} ({task_id}/{run_idx}): {signal_text[:200]!r}"
                    break
    print(f"DONE n_done={n_done} stop_reason={stop_reason} elapsed_s={round(time.time()-t_start,1)} out={out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
