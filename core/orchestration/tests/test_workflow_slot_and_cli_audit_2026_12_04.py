"""Refutation round of the 2026-12-04 Workflows review (ADR-2338).

* The MCP slot counter applies the console's own staleness rules (2 h without a sign of life, and
  a start reservation whose stream never began after the reservation TTL) — the two numbers are
  pinned to the console's constants.
* A CLI run (what the scheduler spawns) stamps its run id on every audit record it writes.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in ("core/orchestration", "core/workflows", "core/console", "corvin_operator/bridges/shared",
           "corvin_operator/forge"):
    if str(_REPO / _p) not in sys.path:
        sys.path.insert(0, str(_REPO / _p))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("CORVIN_HOME", str(h))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("ADAPTER_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.setenv("CORVIN_TENANT_ID", "_default")
    monkeypatch.delenv("CORVIN_CHANNEL_ID", raising=False)
    return h


def test_the_mcp_staleness_constants_equal_the_consoles():
    from corvin_console.routes import workflows as cw
    from corvin_orchestration import mcp_server as m
    assert m._CONSOLE_STALE_RUN_S == cw._STALE_RUN_S
    assert m._CONSOLE_RESERVATION_TTL_S == cw._RESERVATION_TTL_S


def test_a_stale_reservation_or_a_dead_console_run_holds_no_mcp_slot(home):
    from corvin_orchestration import mcp_server as m
    runs = m._tenant_home("_default") / "workflows" / "wf" / "runs"
    runs.mkdir(parents=True)
    now = time.time()
    (runs / "old_res.meta.json").write_text(json.dumps(
        {"status": "running", "reserved": True, "started_at": now - 600}))
    (runs / "dead.meta.json").write_text(json.dumps({"status": "running", "started_at": now - 3 * 3600}))
    assert m._count_console_running("_default") == 0
    (runs / "live.meta.json").write_text(json.dumps(
        {"status": "running", "started_at": now - 3 * 3600, "heartbeat_at": now - 5}))
    (runs / "fresh_res.meta.json").write_text(json.dumps(
        {"status": "running", "reserved": True, "started_at": now - 5}))
    assert m._count_console_running("_default") == 2


def test_every_audit_record_of_a_cli_run_carries_its_run_id(home, tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(str(_REPO / p) for p in (
        "core/workflows", "corvin_operator/bridges/shared", "corvin_operator/forge"))
    out = subprocess.run([sys.executable, "-m", "corvin_workflows", "run", "news_sentiment_research",
                          "--engine", "stub", "--format", "json"],
                         env=env, capture_output=True, text=True, timeout=180, cwd=str(tmp_path))
    assert out.returncode == 0, out.stderr[-1500:]
    rid = json.loads(out.stdout)["run_id"]
    from forge.paths import tenant_audit_chain
    rows = [json.loads(line) for line in Path(tenant_audit_chain("_default")).read_text().splitlines()
            if line.strip()]
    wf = [r for r in rows if str(r.get("event", r.get("event_type", ""))).startswith("workflow.")]
    assert len(wf) > 5, [r.get("event") for r in rows][:10]
    assert {r.get("run_id") for r in wf} == {rid}, {r.get("run_id") for r in wf}
