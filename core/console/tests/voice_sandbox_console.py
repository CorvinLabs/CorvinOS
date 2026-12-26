#!/usr/bin/env python3
"""A SANDBOX console with a scripted turn and a scripted voice, for the voice end-to-end tests of the IDE plugins.

Real: the console app, its HTTP and WebSocket routes, ``chat_runtime.stream_turn``, the turn log, the voice claims, the voice archive,
the task voice summaries, and every subprocess hop. Scripted: the ``claude`` CLI's stream (narration, a tool call, then the closing
answer - the shape whose recording used to get lost) and the two voice scripts, which echo the text and write a short tone.

    python core/console/tests/voice_sandbox_console.py PORT HOME      # prints READY <port> once it listens; ends on SIGTERM

``HOME`` becomes CORVIN_HOME, XDG_CONFIG_HOME and the audit anchor's folder, so nothing touches a live install. Port 8765 is refused.
Environment: VOICE_SB_SYNTH_LOG (one line per ``/voice/tts`` synthesis), VOICE_SB_TURN_S (length of the turn, default 0.3).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
MODEL = "claude-opus-5-5"
ANSWER = "The clock says noon. This is the closing answer."

_SAY = '''import shutil, sys
from pathlib import Path
shutil.copyfile(Path(__file__).with_name("tone.mp3"), sys.argv[1])
print(sys.argv[1])
'''
_SUMMARIZE = '''import sys
print(sys.stdin.read()[:400] or "summary")
'''


def stream_lines(turn_s: float) -> list[str]:
    sid = {"session_id": "voice-sandbox"}

    def said(content: dict) -> dict:
        return {"type": "assistant", "message": {"role": "assistant", "content": [content]}, **sid}

    head = [
        {"type": "system", "subtype": "init", "model": MODEL, **sid, "_t": 0},
        {**said({"type": "text", "text": "I look at the clock first."}), "_t": 0.05},
        {**said({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "date"}}), "_t": 0.1},
        {**said({"type": "text", "text": ANSWER}), "_t": turn_s},
        {"type": "result", "subtype": "success", "is_error": False, "result": ANSWER, **sid, "_t": turn_s,
         "usage": {"input_tokens": 1, "output_tokens": 1}, "total_cost_usd": 0.0},
    ]
    return [json.dumps(x) for x in head]


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    port, home = int(sys.argv[1]), Path(sys.argv[2]).resolve()
    if port == 8765:
        print("refused: 8765 is the operator's console", file=sys.stderr)
        return 2
    for sub in ("xdg", "fake-bin", "voice-scripts"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    fixture = home / "stream.jsonl"
    fixture.write_text("\n".join(stream_lines(float(os.environ.get("VOICE_SB_TURN_S", "0.3")))) + "\n", encoding="utf-8")
    shared = REPO / "corvin_operator" / "bridges" / "shared"
    for p in (REPO, REPO / "core" / "console", shared, shared / "tests", REPO / "corvin_operator" / "forge"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    os.environ.update({
        "CORVIN_HOME": str(home), "XDG_CONFIG_HOME": str(home / "xdg"), "CORVIN_AUDIT_ANCHOR_KEY": str(home / "anchor.key"),
        "CORVIN_TENANT_ID": "_default", "CORVIN_OS_ENGINE": "claude_code", "CORVIN_CONSOLE_NO_AUTOBUILD": "1",
        "ANTHROPIC_API_KEY": "sk-ant-sandbox-dummy-not-a-credential",
    })
    for k in ("FORGE_ROOT", "OPENAI_API_KEY"):
        os.environ.pop(k, None)
    import bgscope_testkit as kit  # noqa: PLC0415
    os.environ.update(kit.fake_env(home, fixture))
    import house_rules as hr  # noqa: PLC0415
    hr._house_rules_classifier = lambda task, rules, auth, **kw: ("", 1.0, "sandbox-benign")
    import uvicorn  # noqa: PLC0415
    from corvin_console import standalone  # noqa: PLC0415
    from corvin_console.routes import voice  # noqa: PLC0415

    scripts = home / "voice-scripts"
    shutil.copytree(voice._VOICE_SCRIPTS, scripts, dirs_exist_ok=True, ignore=shutil.ignore_patterns("test_*", "__pycache__"))
    (scripts / "say.py").write_text(_SAY, encoding="utf-8")
    (scripts / "summarize.py").write_text(_SUMMARIZE, encoding="utf-8")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2",
                    "-b:a", "48k", str(scripts / "tone.mp3")], check=True)
    voice._VOICE_SCRIPTS = scripts
    voice._say_interpreter = lambda: [sys.executable]
    synthesise = voice._voice_tts_sync

    def _logged(body, rec):
        resp = synthesise(body, rec)
        if (log := os.environ.get("VOICE_SB_SYNTH_LOG")) and resp.status_code == 200:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"tts sid={body.sid} turn={body.turn_id} text={body.text[:80]!r}\n")
        return resp

    voice._voice_tts_sync = _logged
    server = uvicorn.Server(uvicorn.Config(standalone.create_app(), host="127.0.0.1", port=port, log_level="warning"))

    def _announce() -> None:
        while not server.started:
            time.sleep(0.1)
        print(f"READY {port}", flush=True)

    threading.Thread(target=_announce, daemon=True).start()
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
