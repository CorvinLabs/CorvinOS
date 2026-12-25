"""Schritt-0 safety probe: ONE real model turn through the console surface
(chat_runtime.stream_turn), full env isolation, run in a fresh interpreter.
Prints a JSON result line prefixed with RESULT: so the caller can parse it
without depending on stdout ordering.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
TASK_DIR = REPO / "benchmark" / "coding-benchmark" / "tasks" / "missing-tests-01-parse-version"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="corvin-probe-"))
    home = tmp / "corvin_home"
    for p in ("tenants/_default/global/auth", "tenants/_default/global/forge",
              "tenants/_default/global/console/sessions"):
        (home / p).mkdir(parents=True, exist_ok=True)
    # validate_location refuses a project root under a "system" prefix unless it is under
    # the REAL $HOME -- so project dirs live under the real home, not under /tmp, even
    # though CORVIN_HOME (console/audit state) is sandboxed in /tmp above.
    real_home = Path(os.path.expanduser("~"))
    under_home = real_home / f"corvin-benchmark-probe-{tmp.name}"
    under_home.mkdir(parents=True, exist_ok=True)
    project_root = under_home / "project"
    project_root.mkdir()
    projects_root_dir = under_home / "projects_root"
    projects_root_dir.mkdir()
    shutil.copy(TASK_DIR / "starting" / "solution.py", project_root / "solution.py")

    env_backup = {k: os.environ.get(k) for k in
                  ("CORVIN_HOME", "CORVIN_TENANT_ID", "CORVIN_PLUGIN_SLOT_DIR",
                   "VOICE_AUDIT_PATH")}
    os.environ["CORVIN_HOME"] = str(home)
    os.environ["CORVIN_TENANT_ID"] = "_default"
    os.environ["CORVIN_PLUGIN_SLOT_DIR"] = str(home / "plugin-slot")
    os.environ["VOICE_AUDIT_PATH"] = str(home / "audit.jsonl")
    # Deliberately NOT touching HOME/XDG_DATA_HOME this time: that redirected away from the
    # real ~/.claude/.credentials.json and made the first probe fail auth_missing (0 real
    # model usage, 1.2s). CORVIN_HOME is the audit-chain-relevant override; HOME is not.

    sys.path.insert(0, str(REPO))
    sys.path.insert(0, str(REPO / "core" / "console"))
    sys.path.insert(0, str(REPO / "corvin_operator" / "bridges" / "shared"))

    from corvin_console import projects_service as svc
    from corvin_console import chat_runtime
    from core.projects import registry

    registry.set_projects_root("_default", str(projects_root_dir))

    proj = svc.adopt_project("_default", str(project_root))
    pid = proj["project_id"] if "project_id" in proj else proj.get("id")
    svc.set_settings("_default", pid, assistant_access="write", confirm=True)

    sess = chat_runtime.create_session("_default", title="Benchmark probe: missing-tests-01")
    svc.attach_chat("_default", pid, sess.sid)

    prompt = (TASK_DIR / "task.md").read_text(encoding="utf-8")
    prompt = f"{prompt}\n\nThe file is solution.py in the project root. Write the tests."

    async def run():
        events = []
        async for ev in chat_runtime.stream_turn(sess, prompt):
            events.append(ev)
        return events

    t0 = time.time()
    events = asyncio.run(run())
    duration = time.time() - t0

    last_result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    last_error = next((e for e in reversed(events) if e.get("type") == "error"), None)

    result = {
        "ok": last_error is None,
        "duration_s": round(duration, 1),
        "n_events": len(events),
        "last_event_type": events[-1].get("type") if events else None,
        "usage": (last_result or {}).get("usage"),
        "error": (last_error or {}).get("message"),
        "sandbox_home": str(home),
    }
    print("RESULT:" + json.dumps(result))

    for k, v in env_backup.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    print("TMPDIR:" + str(tmp))
    print("UNDER_HOME_DIR:" + str(under_home))
    return 0 if last_error is None else 1


if __name__ == "__main__":
    sys.exit(main())
