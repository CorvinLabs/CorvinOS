#!/usr/bin/env python3
"""A SANDBOX console whose model turn is scripted, for the IDE plugins' end-to-end tests of the cost chip.

Real: the console app (``corvin_console.standalone``), its HTTP and WebSocket routes, ``chat_runtime.stream_turn``, the turn log, and a
real subprocess standing in for the ``claude`` CLI (``CORVIN_CLAUDE_BIN`` -> ``fake_claude.py``). Scripted: the CLI's stream, which is
shaped like a real one measured 2026-12-17: ``result.usage`` holds the main loop only, ``modelUsage`` / ``total_cost_usd`` the whole
process (a haiku subagent included). Stubbed: only the house-rules classifier (no model call in a sandbox).

    python core/console/tests/cost_sandbox_console.py PORT HOME [--port PORT]   # prints READY <port> once it listens; ends on SIGTERM

(a trailing ``--port PORT`` is accepted and ignored: jetbrains/test/ide-e2e.sh stops a console by finding that text in its command line)

``HOME`` becomes CORVIN_HOME, XDG_CONFIG_HOME and the audit anchor's folder, so nothing touches a live install. Port 8765 is refused.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
MAIN, SUB = "claude-opus-5-5", "claude-haiku-5-5"
MAIN_USAGE = {"input_tokens": 4, "output_tokens": 357, "cache_read_input_tokens": 46522, "cache_creation_input_tokens": 24400}
MODEL_USAGE = {
    MAIN: {"inputTokens": 4, "outputTokens": 357, "cacheReadInputTokens": 46522, "cacheCreationInputTokens": 24400, "costUSD": 0.0300},
    SUB: {"inputTokens": 2, "outputTokens": 904, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 25690, "costUSD": 0.0080},
}
TOTAL_COST = 0.038


def stream_lines() -> list[str]:
    head = [{"type": "system", "subtype": "init", "session_id": "cost-sandbox", "model": MAIN},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
             "session_id": "cost-sandbox"},
            {"type": "result", "subtype": "success", "is_error": False, "result": "done", "session_id": "cost-sandbox",
             "usage": MAIN_USAGE, "modelUsage": MODEL_USAGE, "total_cost_usd": TOTAL_COST}]
    return [json.dumps(x) for x in head]


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    port, home = int(sys.argv[1]), Path(sys.argv[2]).resolve()
    if port == 8765:
        print("refused: 8765 is the operator's console", file=sys.stderr)
        return 2
    home.mkdir(parents=True, exist_ok=True)
    for sub in ("xdg", "fake-bin"):
        (home / sub).mkdir(exist_ok=True)
    fixture = home / "stream.jsonl"
    fixture.write_text("\n".join(stream_lines()) + "\n", encoding="utf-8")
    shared_tests = REPO / "corvin_operator" / "bridges" / "shared" / "tests"
    for p in (REPO, REPO / "core" / "console", REPO / "corvin_operator" / "bridges" / "shared", shared_tests, REPO / "corvin_operator" / "forge"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    os.environ.update({
        "CORVIN_HOME": str(home), "XDG_CONFIG_HOME": str(home / "xdg"), "CORVIN_AUDIT_ANCHOR_KEY": str(home / "anchor.key"),
        "CORVIN_TENANT_ID": "_default", "CORVIN_OS_ENGINE": "claude_code", "CORVIN_CONSOLE_NO_AUTOBUILD": "1",
        "ANTHROPIC_API_KEY": "sk-ant-sandbox-dummy-not-a-credential",
    })
    os.environ.pop("FORGE_ROOT", None)
    import bgscope_testkit as kit  # noqa: PLC0415
    os.environ.update(kit.fake_env(home, fixture, speedup=20.0))
    import house_rules as hr  # noqa: PLC0415
    hr._house_rules_classifier = lambda task, rules, auth, **kw: ("", 1.0, "sandbox-benign")
    import uvicorn  # noqa: PLC0415
    from corvin_console import standalone  # noqa: PLC0415
    app = standalone.create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    import threading  # noqa: PLC0415

    def _announce() -> None:
        import time  # noqa: PLC0415
        while not server.started:
            time.sleep(0.1)
        print(f"READY {port}", flush=True)

    threading.Thread(target=_announce, daemon=True).start()
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
