"""corvin-plugin-from-idea end to end: the skill's script as a SUBPROCESS against a real uvicorn console.

Review round 1 (2026-12-06), test gap: every earlier proof drove the console routes in-process or a stub server.
Here the real script (`.claude/skills/corvin-plugin-from-idea/scripts/build_plugin.py`) runs as its own process,
logs in through `GET /v1/console/auth/local-login` like it does on an install, and drives a real uvicorn console of
THIS checkout in a sandboxed home:

    spec-path -> preview (consent code) -> build (project + private plugin written + installed + enabled with
    consent + helper skill + seed + verify) -> run (RUN RECORDED <id>) -> feedback (RATING COUNTED) ->
    feedback again on the same run (NOT COUNTED: already rated) -> set (merge) -> verify

The private plugin source is a sandbox directory (`CORVIN_PRIVATE_PLUGIN_ROOTS` for the console,
`CORVIN_PLUGIN_SOURCE` for the script) - never the operator's CorvinOS-Apps. The project step needs the
"Plugin and panel" template, which is installed from the marketplace into the sandbox tenant first; its create then
fails in the sandbox (git is shimmed, so no knowledge base) - which is the honest-failure proof of review C2.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ._preconditions import require

require()

from . import harness  # noqa: E402
from .harness import Sandbox, Server  # noqa: E402

SCRIPT = harness.REPO_ROOT / ".claude" / "skills" / "corvin-plugin-from-idea" / "scripts" / "build_plugin.py"
PID = "e2e_week_helper"
SPEC = {"idea": "a helper that drafts my weekly note", "title": "E2E Week Helper", "language": "en",
        "plugin_id": PID, "project_id": "e2e-week-helper",
        "fields": [{"name": "This week", "example": "dentist"}, {"name": "Shopping", "example": "milk"}],
        "agent": {"job": "Draft the weekly note.", "steps": ["Ask what happened.", "Draft five bullets."]}}


@pytest.fixture(scope="module")
def world(live_tripwire):
    if "CORVIN_PRIVATE_PLUGIN_ROOTS" not in harness.ENV_ALLOWLIST:
        pytest.fail("harness.ENV_ALLOWLIST must allow CORVIN_PRIVATE_PLUGIN_ROOTS (else the console reads the "
                    "operator's real CorvinOS-Apps)")
    sb = Sandbox.create()
    live_tripwire.sandboxes.append(sb)
    source = sb.root / "apps" / "plugins"
    source.mkdir(parents=True)
    sb.env["CORVIN_PRIVATE_PLUGIN_ROOTS"] = str(source)
    # managed projects live under <XDG data>/corvin/projects; the location rule refuses /tmp (a system prefix) except
    # below the own HOME - so the sandbox's data dir moves under its home (still inside the sandbox root)
    sb.env["XDG_DATA_HOME"] = str(sb.home / ".local" / "share")
    srv = Server(sb, Server.STANDALONE, "pfi").start()  # what corvinos-serve runs: /v1/console + local-login
    try:
        yield sb, srv, source
    finally:
        srv.stop()
        live_tripwire.capture()
        shutil.rmtree(sb.root, ignore_errors=True)


def _bp(world, *args: str, **env: str) -> tuple[int, str]:
    sb, srv, source = world
    e = dict(sb.env)
    e.pop("CORVIN_PRIVATE_PLUGIN_ROOTS", None)
    e.update({"CORVIN_URL": srv.base, "CORVIN_PLUGIN_SOURCE": str(source), "CORVIN_DIR": str(harness.REPO_ROOT),
              "BUILD_PLUGIN_PLAN_TRIES": "3", "CORVIN_SENDER_ROLE": "owner"})  # the operator's turn (R2-3)
    e.update(env)
    p = subprocess.run([sys.executable, str(SCRIPT), *args], env=e, capture_output=True, text=True, timeout=600,
                       cwd=str(sb.root))
    return p.returncode, p.stdout + p.stderr


def _install_templates(world) -> None:
    """The project step needs the project_templates plugin (a marketplace builtin) in the sandbox tenant."""
    sb, srv, _ = world
    sess = harness.mint_session(sb, "_default")
    r = harness.fetch(srv, sess, "/v1/console/api/v1/marketplace/plugins/plugin:buildin-knowledge_management-project_templates/"
                      "install", method="POST", json_body={"wait": True, "enable_after_install": True})
    assert r.status_code == 200 and r.json().get("status") == "completed", r.text[:400]


def test_the_script_builds_runs_and_rates_a_helper_against_a_real_console(world):
    sb, srv, source = world
    _install_templates(world)
    rc, out = _bp(world, "spec-path", TMPDIR=str(sb.root / "tmp"))
    assert rc == 0 and out.startswith("SPEC "), out
    spec = Path(out.split(" ", 1)[1].strip())
    spec.write_text(json.dumps(SPEC), encoding="utf-8")

    rc, out = _bp(world, "preview", str(spec))
    assert rc == 0, out
    code = next(x.split()[2] for x in out.splitlines() if x.startswith("CONSENT CODE "))
    assert not (source / "contributor").exists(), "the preview wrote something"

    rc, out = _bp(world, "build", str(spec), "--consent", "--expect", PID)  # the id is no consent code
    assert rc == 5, out
    # The sandbox shims git (exit 97), so the tenant knowledge base cannot be created and the template's create
    # fails inside the console (create_failed, 409). That is review C2 under a real console: the script reports it
    # verbatim and stops (exit 1), and the console keeps no half project in its list.
    rc, out = _bp(world, "build", str(spec), "--consent", "--expect", code)
    # Without a Corvin-Knowledge checkout there is no engine at all and the console says that instead.
    assert rc == 1 and "project not created (HTTP 409)" in out, out
    assert "creating the project failed" in out or "no knowledge base is bound" in out, out
    assert "exists - skipped" not in out
    sess = harness.mint_session(sb, "_default")
    assert harness.fetch(srv, sess, "/v1/console/projects/e2e-week-helper").status_code == 404
    # the remaining steps, each bound to the same consent code
    for step in ("plugin", "skill", "seed"):
        rc, out = _bp(world, step, str(spec), "--consent", "--expect", code)
        assert rc == 0, (step, out, srv.log_tail(3000))
    rc, out = _bp(world, "verify", str(spec))
    for needle in ("OK      plugin installed and enabled", "OK      origin 'community'",
                   f"OK      helper skill 'assistant.agent_{PID}' exists as this card's own skill",
                   f"OK      learning loop '{PID}:feedback' listed", "OK      card: all 4 fields filled",
                   "MISSING project 'e2e-week-helper' exists"):
        assert needle in out, (needle, out)
    assert (source / "contributor" / "productivity" / PID / "plugin.yaml").is_file()

    rc, out = _bp(world, "helpers")
    assert rc == 0 and f"HELPER {PID} | E2E Week Helper | job: Draft the weekly note. | ready" in out, out

    rc, out = _bp(world, "run", "--plugin", PID)
    assert rc == 0, out
    run_id = next(x.split()[2] for x in out.splitlines() if x.startswith("RUN RECORDED "))

    rc, out = _bp(world, "feedback", "--plugin", PID, "--run-id", run_id, "--rating", "4",
                  "--lesson", "shorter bullets, risks first")
    assert rc == 0 and "RATING COUNTED 4/5" in out, out
    rc, out = _bp(world, "feedback", "--plugin", PID, "--run-id", run_id, "--rating", "1")
    assert rc == 0 and "RATING NOT COUNTED" in out and "already rated" in out, out

    rc, out = _bp(world, "set", "--plugin", PID, "--field", "Shopping", "--text", "bread")
    assert rc == 0 and "Shopping: bread" in out, out
    rc, out = _bp(world, "run", "--plugin", PID)
    assert "- shorter bullets, risks first" in out, "the next run reads the lesson"

    rc, out = _bp(world, "verify", "--plugin", PID)
    assert "OK      plugin installed and enabled" in out, out


def test_a_non_owner_bridge_turn_and_the_quality_switch_stop_the_script(world):
    sb, srv, source = world
    rc, out = _bp(world, "helpers", CORVIN_CHANNEL_ID="discord:1", CORVIN_SENDER_ROLE="member")
    assert rc == 7, out
    sess = harness.mint_session(sb, "_default")
    r = harness.fetch(srv, sess, "/v1/console/quality-layers/layers/plugin_from_idea", method="PUT", json_body={"enabled": False})
    assert r.status_code == 200, r.text[:300]
    try:
        rc, out = _bp(world, "ready-preview", "daily-start")
        assert rc == 6 and "Quality page" in out, out
    finally:
        harness.fetch(srv, sess, "/v1/console/quality-layers/layers/plugin_from_idea", method="PUT", json_body={"enabled": True})
