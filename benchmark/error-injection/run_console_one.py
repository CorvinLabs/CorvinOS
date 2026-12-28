#!/usr/bin/env python3
"""Runs ONE console error-injection scenario in a fresh interpreter (no reload needed,
since this process never ran the modules before). See run_console_scenarios.py's docstring
for the full method. Prints one JSON line to stdout.

Usage: python3 run_console_one.py <restart_no_effect|restart_with_effect> <home_dir>
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

_THIS = Path(__file__).resolve()
_REPO = _THIS.parents[2]
for _p in (_REPO, _REPO / "core" / "console", _REPO / "corvin_operator" / "bridges" / "shared",
           _REPO / "corvin_operator" / "bridges" / "shared" / "tests", _REPO / "corvin_operator" / "forge"):
    sys.path.insert(0, str(_p))


async def main() -> int:
    scenario = sys.argv[1]
    home = Path(sys.argv[2])
    t0 = time.monotonic()
    os.environ.update({
        "CORVIN_HOME": str(home / "corvin"), "XDG_CONFIG_HOME": str(home / "xdg"),
        "FORGE_ROOT": str(home / "forge"), "CORVIN_AUDIT_ANCHOR_KEY": str(home / "anchor.key"),
        "CORVIN_TENANT_ID": "_default", "CORVIN_OS_ENGINE": "claude_code",
    })
    os.environ.pop("VOICE_AUDIT_PATH", None)
    (home / "corvin").mkdir(parents=True, exist_ok=True)

    try:
        import bgscope_testkit as kit
        from corvin_console import chat_runtime
        import house_rules as _hr
        _hr._house_rules_classifier = lambda task, rules, auth, **kw: ("", 1.0, "test-benign")
        from corvin_console import turn_recovery

        sess = chat_runtime.create_session("_default")
        fixture = "bash_bg_ok" if scenario == "restart_no_effect" else "agent_resumed_sendmessage"
        os.environ.update(kit.fake_env(home, fixture, speedup=4.0, silent_s=30.0))
        pidfile = home / "fake.pid"
        pidfile.unlink(missing_ok=True)

        async def drain():
            async for _ in chat_runtime.stream_turn(sess, "please do it"):
                pass
        t = asyncio.create_task(drain())
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text(encoding="utf-8").strip():
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("fake CLI never started")
        if scenario == "restart_with_effect":
            # agent_resumed_sendmessage.jsonl's SendMessage tool_use event is at fixture _t=32.0;
            # at speedup=4.0 that is 8s real time. Wait past it (+2s margin) before killing, so the
            # outbound tool_use event is actually written to the task's events.jsonl before the
            # process dies -- killing too early (measured: 1.5s) means the event never gets
            # replayed at all, which looks like "recovered anyway" but is really "no outbound event
            # was ever logged", not a P4-guard bug.
            await asyncio.sleep(32.0 / 4.0 + 2.0)
        os.kill(int(pidfile.read_text(encoding="utf-8").strip()), signal.SIGTERM)
        await asyncio.wait_for(t, 30)

        turn_recovery.note_shutdown("_default")
        interrupted = turn_recovery.find_interrupted("_default")
        if not interrupted:
            print(json.dumps({"scenario": scenario, "recovered": None,
                               "outcome": "not_interrupted_detected",
                               "duration_s": time.monotonic() - t0, "error": None}))
            return 0

        os.environ.update(kit.fake_env(home, fixture, speedup=4.0))
        done = await turn_recovery.recover_all("_default", delay_s=0)

        if scenario == "restart_no_effect":
            recovered = bool(done) and done[0][1] == "recovered"
            outcome = done[0][1] if done else "no_action"
        else:
            recovered = not (bool(done) and done[0][1] == "recovered")
            outcome = done[0][1] if done else "refused_not_attempted"
        print(json.dumps({"scenario": scenario, "recovered": recovered, "outcome": outcome,
                           "duration_s": time.monotonic() - t0, "error": None}))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"scenario": scenario, "recovered": False, "outcome": "exception",
                           "duration_s": time.monotonic() - t0,
                           "error": f"{type(exc).__name__}: {exc}"}))
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
