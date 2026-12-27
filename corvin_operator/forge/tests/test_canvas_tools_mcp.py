"""The canvas tools on a FRESH installation, over the real MCP boundary.

Until 2026-12-27 ``assistant.canvas_draw`` existed only in one machine's forge store: every other
installation opened the canvas and the agent had no tool to draw with. Here the server starts on an
empty ``CORVIN_HOME`` with an empty store - what a new user has.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_datasource_query_rag_query import Mcp, _env  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def fresh(tmp_path):
    env = _env(tmp_path)
    client = Mcp(env, tmp_path / "forge-root")
    canvas = Path(env["CORVIN_HOME"]) / "tenants" / "_default" / "canvases" / "project" / "paint" / "c1"
    canvas.mkdir(parents=True)
    (canvas / "scene.json").write_text("{}", encoding="utf-8")      # the person has a drawing open
    try:
        yield client, canvas
    finally:
        client.close()


def _raw(client: Mcp, name: str, arguments: dict) -> tuple[str, bool]:
    reply = client.request("tools/call", {"name": name, "arguments": arguments})
    result = reply["result"]
    return result["content"][0]["text"], bool(result.get("isError"))


def _heart(**layer) -> dict:
    return {"layer_id": "h1", "type": "stroke_group", "strokes": [
        {"points": [[0, 0], [9, 9], [0, 9]], "color": "#c00", "width": 2, "fill": True}], **layer}


def test_both_tools_are_listed_once_with_every_op(fresh):
    client, _ = fresh
    tools = [t for t in client.request("tools/list")["result"]["tools"] if "canvas" in t["name"]]
    assert [t["name"] for t in tools] == ["assistant.canvas_draw", "assistant.canvas_import_image"]
    assert "merge_layers" in tools[0]["inputSchema"]["properties"]["op"]["enum"]


def test_a_drawing_reaches_the_canvas_inbox(fresh):
    client, canvas = fresh
    inbox = canvas / "agent_ops_inbox.jsonl"
    text, is_error = _raw(client, "assistant.canvas_draw", {
        "inbox_path": str(inbox), "op": "add_stroke_layer", "base_version": 0, "layer": _heart()})
    assert not is_error, text
    record = json.loads(inbox.read_text())
    assert (record["op"], record["rebase"], record["layer"]["layer_id"]) == ("add_stroke_layer", True, "h1")


def test_a_bad_drawing_and_a_foreign_path_are_told_to_the_agent(fresh, tmp_path):
    client, canvas = fresh
    text, is_error = _raw(client, "assistant.canvas_draw", {
        "inbox_path": str(canvas / "agent_ops_inbox.jsonl"), "op": "add_stroke_layer", "base_version": 0,
        "layer": _heart(strokes=[])})
    assert is_error and "at least one stroke" in text
    outside = tmp_path / "agent_ops_inbox.jsonl"
    text, is_error = _raw(client, "assistant.canvas_draw", {
        "inbox_path": str(outside), "op": "add_stroke_layer", "base_version": 0, "layer": _heart()})
    assert is_error and not outside.exists()


def test_a_deleted_canvas_is_said_so(fresh):
    client, canvas = fresh
    (canvas / "scene.json").unlink()
    text, is_error = _raw(client, "assistant.canvas_draw", {
        "inbox_path": str(canvas / "agent_ops_inbox.jsonl"), "op": "add_stroke_layer", "base_version": 0, "layer": _heart()})
    assert is_error and "no longer exists" in text


def test_import_takes_images_only(fresh):
    client, canvas = fresh
    tenant = canvas.parents[3]
    image, secret = tenant / "sessions" / "s" / "pic.png", tenant / "global" / "token.png"
    for path, data in ((image, PNG), (secret, b"api-key-123")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    dest = canvas / "assets" / "abc123.png"
    text, is_error = _raw(client, "assistant.canvas_import_image", {
        "source_image_path": str(image), "dest_asset_path": str(dest)})
    assert not is_error and json.loads(text)["asset_ref"] == "abc123"
    assert dest.read_bytes() == PNG
    stolen = canvas / "assets" / "def456.png"
    text, is_error = _raw(client, "assistant.canvas_import_image", {
        "source_image_path": str(secret), "dest_asset_path": str(stolen)})
    assert is_error and "not a PNG" in text and not stolen.exists()
