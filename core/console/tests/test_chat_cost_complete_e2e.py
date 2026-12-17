"""A chat's cost is complete: the turn's whole-process cost, subagents included, is persisted and served.

Real path, nothing in it mocked but the login lookup: a real ``claude``-shaped subprocess replays a stream-json
file (``CORVIN_CLAUDE_BIN``), ``chat_runtime.stream_turn`` parses it, ``_append_turn`` writes ``turns.jsonl`` and
``GET /chat/sessions/{sid}/efficiency`` answers over HTTP. The replayed ``result`` events have the shape measured
from a real CLI 2026-12-17: ``usage`` holds the MAIN loop only, ``modelUsage`` / ``total_cost_usd`` hold the
whole process (subagent models included) and are cumulative within a process.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (_REPO, _REPO / "core" / "console", _REPO / "corvin_operator" / "bridges" / "shared",
           _REPO / "corvin_operator" / "bridges" / "shared" / "tests", _REPO / "corvin_operator" / "forge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from test_chat_turn_usage_stream_e2e import _replay, _sandbox  # noqa: E402

MAIN = "claude-opus-5-5"
SUB = "claude-haiku-5-5"
MAIN_USAGE = {"input_tokens": 4, "output_tokens": 357, "cache_read_input_tokens": 46522,
              "cache_creation_input_tokens": 24400}
MODEL_USAGE = {
    MAIN: {"inputTokens": 4, "outputTokens": 357, "cacheReadInputTokens": 46522, "cacheCreationInputTokens": 24400,
           "costUSD": 0.0300},
    SUB: {"inputTokens": 2, "outputTokens": 904, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 25690,
          "costUSD": 0.0080},
}


def _result(*, usage=MAIN_USAGE, model_usage=MODEL_USAGE, total=0.038, text="done") -> dict:
    ev = {"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "cost-test"}
    if usage is not None:
        ev["usage"] = usage
    if model_usage is not None:
        ev["modelUsage"] = model_usage
    if total is not None:
        ev["total_cost_usd"] = total
    return ev


def _lines(*results: dict) -> list[str]:
    head = [{"type": "system", "subtype": "init", "session_id": "cost-test", "model": MAIN},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
             "session_id": "cost-test"}]
    return [json.dumps(x) for x in (*head, *results)]


def _run_turn(tmp_path, monkeypatch, lines):
    _sandbox(tmp_path, monkeypatch)
    _replay(tmp_path, monkeypatch, lines)
    from corvin_console import chat_runtime as cr
    sess = cr.create_session("_default")

    async def _collect():
        return [ev async for ev in cr.stream_turn(sess, "say done")]

    return sess, asyncio.run(_collect())


def _efficiency_over_http(sid: str) -> dict:
    from corvin_console.routes import chat as chat_routes
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    rec = MagicMock()
    rec.tenant_id = "_default"
    rec.sid_fingerprint = "fp-cost"
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/v1/console")
    with patch.object(chat_routes.session_auth, "load_session", return_value=rec):
        client = TestClient(app)
        client.cookies.set("corvin_console_sid", "valid-sid")
        r = client.get(f"/v1/console/chat/sessions/{sid}/efficiency")
    assert r.status_code == 200, r.text
    return r.json()


posix = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX process semantics in the harness")


@posix
def test_a_turn_with_a_subagent_persists_and_serves_the_complete_cost(tmp_path, monkeypatch):
    sess, events = _run_turn(tmp_path, monkeypatch, _lines(_result()))
    tu = [e for e in events if e.get("type") == "turn_usage"]
    assert len(tu) == 1 and tu[0]["usage"] == MAIN_USAGE, "the main-loop usage is unchanged"
    assert tu[0]["cli_cost"]["total_usd"] == 0.038
    assert {m["model"] for m in tu[0]["cli_cost"]["models"]} == {MAIN, SUB}

    from corvin_console import chat_runtime as cr
    persisted = [t for t in cr.read_turns("_default", sess.sid) if t["role"] == "assistant"][-1]["turn_usage"]
    assert persisted["cli_cost"]["total_usd"] == 0.038, "a reload keeps it"

    eff = _efficiency_over_http(sess.sid)
    assert eff["cost"]["total_all_usd"] == pytest.approx(0.038)
    assert eff["cost"]["basis"] == {"cli_reported": 1, "rate_card": 0, "unpriced": 0}
    assert eff["cost"]["subagents"]["turns"] == 1
    assert eff["cost"]["subagents"]["output_tokens"] == 904, "the subagent's output: process total minus the main loop"
    assert {m["model"] for m in eff["cost"]["by_model_cli"]} == {MAIN, SUB}
    assert eff["includes"] == {"main_loop": True, "subagents": True, "delegated_workers": False, "side_calls": False}
    # the main-loop-only rate-card figure stays what it was, so the two can be compared
    assert eff["cost"]["total_usd"] is not None and eff["cost"]["total_usd"] < eff["cost"]["total_all_usd"] + 1


@posix
def test_the_last_result_of_a_process_is_the_turn_total_because_the_cli_figures_are_cumulative(tmp_path, monkeypatch):
    first = _result(total=0.010, model_usage={MAIN: {**MODEL_USAGE[MAIN], "costUSD": 0.010}})
    second = _result(total=0.038)   # an injected /btw: the second result holds the SUM
    sess, _ = _run_turn(tmp_path, monkeypatch, _lines(first, second))
    eff = _efficiency_over_http(sess.sid)
    assert eff["cost"]["total_all_usd"] == pytest.approx(0.038), "summing the two would count the first twice"


@posix
def test_a_turn_without_a_reported_cost_falls_back_to_the_rate_card_and_says_so(tmp_path, monkeypatch):
    sess, events = _run_turn(tmp_path, monkeypatch, _lines(_result(model_usage=None, total=None)))
    assert "cli_cost" not in [e for e in events if e.get("type") == "turn_usage"][0]
    eff = _efficiency_over_http(sess.sid)
    assert eff["cost"]["basis"] == {"cli_reported": 0, "rate_card": 1, "unpriced": 0}
    assert eff["includes"]["subagents"] is False, "no turn carries the figure: subagents are NOT claimed"
    assert eff["cost"]["subagents"] == {"turns": 0, "output_tokens": 0, "input_side_tokens": 0}


def test_cli_cost_from_result_keeps_only_real_numbers():
    from corvin_console.chat_efficiency import cli_cost_from_result as f
    assert f(None) is None and f({}) is None and f({"total_cost_usd": True}) is None
    assert f({"total_cost_usd": float("nan")}) is None and f({"total_cost_usd": -1}) is None
    got = f({"total_cost_usd": 0.5, "modelUsage": {"m": {"costUSD": "x", "outputTokens": -3, "inputTokens": 7}, 5: {}}})
    assert got == {"total_usd": 0.5, "models": [{"model": "m", "cost_usd": None, "input": 7, "output": None,
                                                 "cache_read": None, "cache_write": None}]}  # unknown is not zero
