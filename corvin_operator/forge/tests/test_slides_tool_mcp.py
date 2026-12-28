"""The slides tool over the real MCP boundary: listed on a fresh installation, refused without the plugin."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_datasource_query_rag_query import Mcp, _env  # noqa: E402


@pytest.fixture
def client(tmp_path):
    env = _env(tmp_path)
    # ``core`` must come from THIS checkout; an editable install may point at another one
    env["PYTHONPATH"] += os.pathsep + str(Path(__file__).resolve().parents[3])
    mcp = Mcp(env, tmp_path / "forge-root")
    try:
        yield mcp
    finally:
        mcp.close()


def test_listed_once_and_refused_while_the_plugin_is_not_enabled(client):
    tools = [t["name"] for t in client.request("tools/list")["result"]["tools"]]
    assert tools.count("assistant.slides_deck") == 1
    reply = client.request("tools/call", {"name": "assistant.slides_deck", "arguments": {"action": "list"}})["result"]
    assert reply.get("isError") and "not installed and enabled" in reply["content"][0]["text"]
