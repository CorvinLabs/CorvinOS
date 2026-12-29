"""The agent tool: listed by the MCP server, writes and draws, confines files to the workspace."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("docx")

MARKETPLACE = Path("/home/shumway/projects/Corvin-Marketplace/plugins/buildin")


def test_tool_is_listed():
    from forge import documents_tools

    assert documents_tools.DESCRIPTORS[0]["name"] == "assistant.document"
    source = (Path(__file__).resolve().parents[1] / "forge" / "mcp_server.py").read_text()
    assert "tools.extend(_documents_tools.DESCRIPTORS)" in source and 'name == "assistant.document"' in source


def test_agent_writes_draws_and_exports(tmp_path, monkeypatch):
    if not (MARKETPLACE / "media" / "documents").is_dir():
        pytest.skip("no Corvin-Marketplace checkout with the documents plugin")
    home = tmp_path / "home"
    (home / "tenants" / "_default" / "global").mkdir(parents=True)
    monkeypatch.setenv("CORVIN_HOME", str(home))
    monkeypatch.setenv("CORVIN_MARKETPLACE_ROOT", str(MARKETPLACE))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    monkeypatch.delenv("FORGE_ROOT", raising=False)

    from forge import documents_tools

    documents_tools._host()
    from core.documents import host

    monkeypatch.setattr(host, "enabled", lambda tenant_id: True)

    made = documents_tools.call("_default", {"action": "create", "title": "Plan"})
    result = documents_tools.call("_default", {
        "action": "apply", "doc_id": made["doc_id"], "base_version": made["version"], "ops": [
            {"op": "add_markdown", "markdown": "# Plan\n\nText."},
            {"op": "add_block", "block": {"type": "drawing", "layers": [
                {"type": "stroke_group", "strokes": [{"points": [[0, 0], [90, 60]], "shape": "rect"}]},
                {"type": "text", "x": 10, "y": 10, "text": "A"}]}},
        ]})
    assert result["ok"] and len(result["block_ids"]) == 3
    shown = documents_tools.call("_default", {"action": "show", "doc_id": made["doc_id"]})
    assert "layers" not in shown["blocks"][2]
    out = documents_tools.call("_default", {"action": "export", "doc_id": made["doc_id"], "format": "docx"})
    assert Path(out["file"]).read_bytes().startswith(b"PK")

    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG")
    with pytest.raises(ValueError, match="inside your workspace"):
        documents_tools.call("_default", {"action": "apply", "doc_id": made["doc_id"], "ops": [
            {"op": "add_block", "block": {"type": "image", "file": str(outside)}}]})
