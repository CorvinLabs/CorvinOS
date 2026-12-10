"""`corvin-serve --port N` tells the console its own port (2026-12-10).

The console hands its address to what it spawns (CORVIN_URL of a chat worker). It reads CORVIN_CONSOLE_PORT, which nothing
set: a chat on a console at 8799 created the user's plugin project in the Corvin that listened on 8765.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # ops/launcher

from corvin import serve_backend as sb  # noqa: E402


def test_serve_passes_its_port_to_the_console(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CORVIN_CONSOLE_PORT", "8765")             # an inherited value of another console never wins
    monkeypatch.setattr(sb, "_console_already_running", lambda *_a: False)
    for name in ("_show_telemetry_notice_once", "_fire_startup_ping", "_start_heartbeat", "_seed_builtin_tools"):
        monkeypatch.setattr(sb, name, lambda *_a, **_k: None)

    def fake_run(cmd, env=None, **_k):
        if "uvicorn" in cmd:
            seen.update(cmd=cmd, env=env)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sb.subprocess, "run", fake_run)
    sb.start(host="127.0.0.1", port=8799, open_browser=False)
    assert seen["cmd"][seen["cmd"].index("--port") + 1] == "8799"
    assert seen["env"]["CORVIN_CONSOLE_PORT"] == "8799"
