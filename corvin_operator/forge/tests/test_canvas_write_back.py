"""assistant.canvas_draw / assistant.canvas_import_image / assistant.board_sketch used to write
their real target path from INSIDE the Forge sandbox via an ``x-bind`` schema field - and a real
canvas/session path is never under /tmp, so ``runner.py``'s ``_guard_bind_target`` (confines
every x-bind path, ro or rw, to /tmp) silently rejected every one of them before the tool's own
code ever ran (operator report 2026-12-24/25: "the agent did something, nothing appeared").

These tests exercise ``canvas_write_back.py`` directly - the trusted, UNSANDBOXED write-back
MCPServer now performs after a sandboxed run succeeds - proving both that a REAL (non-/tmp, in
production) tenant path is accepted and written correctly, and that this module's own
confinement (the sandbox's guard is gone for this path, so this module is now the only thing
standing between a bad argument and an arbitrary write) refuses a path outside the expected
tenant tree. The sandboxed test CORVIN_HOME itself happens to live under /tmp (conftest.py's
isolation) - that is a test-environment detail, not the property being proven here.
"""

from __future__ import annotations

import base64
import json

import pytest

from forge import canvas_write_back as cwb


@pytest.fixture
def tenant_id():
    return "_default"


@pytest.fixture
def canvases_root(tenant_id, request):
    # tenant_home(tenant_id) is the SAME physical directory for the whole pytest session (the
    # sandboxed CORVIN_HOME conftest.py sets once) - give every test its own canvas id so two
    # tests never collide on the same real file.
    from core.paths.tenant import tenant_home

    root = tenant_home(tenant_id) / "canvases" / "chat" / request.node.name
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def sessions_root(tenant_id, request):
    from core.paths.tenant import tenant_home

    root = tenant_home(tenant_id) / "sessions" / request.node.name
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_canvas_draw_writes_to_a_real_non_tmp_path(tenant_id, canvases_root):
    inbox = canvases_root / "cv1" / "agent_ops_inbox.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    (inbox.parent / "scene.json").write_text("{}", encoding="utf-8")
    layer = {"layer_id": "l1", "type": "text", "text": "hi"}
    args = {"inbox_path": str(inbox), "op": "add_text_layer", "base_version": 3, "layer": layer}
    data = {"record": {"op": "add_text_layer", "base_version": 3, "layer": layer}}

    out = cwb.apply_privileged_write(cwb.CANVAS_DRAW, tenant_id, args, data)

    assert out == {"wrote": str(inbox)}
    line = json.loads(inbox.read_text().strip())
    assert line == {"op": "add_text_layer", "base_version": 3, "layer": layer}


def test_canvas_draw_appends_a_second_line_without_clobbering_the_first(tenant_id, canvases_root):
    inbox = canvases_root / "cv1" / "agent_ops_inbox.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    (inbox.parent / "scene.json").write_text("{}", encoding="utf-8")
    for version, layer_id in ((1, "l1"), (2, "l2")):
        record = {"op": "add_text_layer", "base_version": version,
                  "layer": {"layer_id": layer_id, "type": "text", "text": "hi"}}
        args = {"inbox_path": str(inbox), **record}
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, tenant_id, args, {"record": record})
    lines = inbox.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["layer"]["layer_id"] == "l2"


def test_canvas_draw_refuses_a_path_outside_this_tenants_canvases_tree(tenant_id, canvases_root):
    from core.paths.tenant import tenant_home

    outside = tenant_home(tenant_id) / "not_canvases" / "agent_ops_inbox.jsonl"
    args = {"inbox_path": str(outside), "op": "add_text_layer", "base_version": 1, "layer": {}}

    with pytest.raises(cwb.PrivilegedWriteError, match="not under this tenant's own"):
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, tenant_id, args, {"record": {}})
    assert not outside.exists()


def test_canvas_draw_refuses_the_wrong_filename(tenant_id, canvases_root):
    wrong = canvases_root / "cv1" / "not_the_inbox.jsonl"
    args = {"inbox_path": str(wrong), "op": "add_text_layer", "base_version": 1, "layer": {}}

    with pytest.raises(cwb.PrivilegedWriteError, match="expected a path named"):
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, tenant_id, args, {"record": {}})
    assert not wrong.exists()


def test_canvas_draw_refuses_when_the_tool_itself_returned_no_record(tenant_id, canvases_root):
    inbox = canvases_root / "cv1" / "agent_ops_inbox.jsonl"
    args = {"inbox_path": str(inbox), "op": "add_text_layer", "base_version": 1, "layer": {}}

    with pytest.raises(cwb.PrivilegedWriteError, match="no 'record'"):
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, tenant_id, args, {})
    assert not inbox.exists()


def test_canvas_import_image_copies_real_bytes_between_two_real_non_tmp_paths(tenant_id, canvases_root):
    from core.paths.tenant import tenant_home

    src = tenant_home(tenant_id) / "sessions" / "some-session-for-import-copy-test" / "attachments" / "generated.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"\x89PNG\r\n\x1a\nFAKE-BUT-REAL-BYTES")
    dest = canvases_root / "cv1" / "assets" / "imported.png"
    args = {"source_image_path": str(src), "dest_asset_path": str(dest)}

    out = cwb.apply_privileged_write(cwb.CANVAS_IMPORT_IMAGE, tenant_id, args, {"ok": True})

    assert out["bytes"] == len(src.read_bytes())
    assert dest.read_bytes() == src.read_bytes()


def test_canvas_import_image_refuses_a_dest_not_inside_an_assets_directory(tenant_id, canvases_root):
    from core.paths.tenant import tenant_home

    src = tenant_home(tenant_id) / "sessions" / "some-session-for-shape-test" / "a.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"x")
    dest = canvases_root / "cv1" / "not_assets" / "imported.png"
    args = {"source_image_path": str(src), "dest_asset_path": str(dest)}

    with pytest.raises(cwb.PrivilegedWriteError, match="assets"):
        cwb.apply_privileged_write(cwb.CANVAS_IMPORT_IMAGE, tenant_id, args, {"ok": True})
    assert not dest.exists()


def test_canvas_import_image_refuses_a_source_outside_the_tenants_own_tree(tenant_id, canvases_root, tmp_path):
    outside_src = tmp_path / "somewhere_else.png"
    outside_src.write_bytes(b"x")
    dest = canvases_root / "cv1" / "assets" / "imported.png"
    args = {"source_image_path": str(outside_src), "dest_asset_path": str(dest)}

    with pytest.raises(cwb.PrivilegedWriteError, match="not under this tenant's own"):
        cwb.apply_privileged_write(cwb.CANVAS_IMPORT_IMAGE, tenant_id, args, {"ok": True})
    assert not dest.exists()


def test_board_sketch_writes_png_json_and_inbox_under_the_sessions_tree(tenant_id, sessions_root):
    png_bytes = b"\x89PNG\r\n\x1a\nFAKE-PNG-BYTES"
    drawing = {"format": "corvin.drawing", "version": 1, "width": 100, "height": 80, "strokes": []}
    dest_png = sessions_root / "attachments" / "sketch.png"
    dest_json = sessions_root / "attachments" / "sketch.json"
    inbox = sessions_root / "agent_board_inbox.jsonl"
    args = {"dest_png_path": str(dest_png), "dest_json_path": str(dest_json), "inbox_path": str(inbox)}
    data = {"png_b64": base64.b64encode(png_bytes).decode("ascii"), "drawing": drawing, "caption": "a dog"}

    out = cwb.apply_privileged_write(cwb.BOARD_SKETCH, tenant_id, args, data)

    assert dest_png.read_bytes() == png_bytes
    assert json.loads(dest_json.read_text()) == drawing
    entry = json.loads(inbox.read_text().strip())
    assert entry == {"png": "sketch.png", "text": "a dog"}
    assert out["wrote"] == [str(dest_png), str(dest_json), str(inbox)]


def test_board_sketch_refuses_an_inbox_path_with_the_wrong_filename(tenant_id, sessions_root):
    dest_png = sessions_root / "attachments" / "sketch.png"
    dest_json = sessions_root / "attachments" / "sketch.json"
    wrong_inbox = sessions_root / "not_the_board_inbox.jsonl"
    args = {"dest_png_path": str(dest_png), "dest_json_path": str(dest_json), "inbox_path": str(wrong_inbox)}
    data = {"png_b64": base64.b64encode(b"x").decode("ascii"), "drawing": {"strokes": []}}

    with pytest.raises(cwb.PrivilegedWriteError, match="expected a path named"):
        cwb.apply_privileged_write(cwb.BOARD_SKETCH, tenant_id, args, data)
    assert not dest_png.exists()
    assert not dest_json.exists()


def test_board_sketch_refuses_a_target_outside_the_sessions_tree(tenant_id, sessions_root, tmp_path):
    dest_png = tmp_path / "escape" / "sketch.png"
    dest_json = sessions_root / "attachments" / "sketch.json"
    inbox = sessions_root / "agent_board_inbox.jsonl"
    args = {"dest_png_path": str(dest_png), "dest_json_path": str(dest_json), "inbox_path": str(inbox)}
    data = {"png_b64": base64.b64encode(b"x").decode("ascii"), "drawing": {"strokes": []}}

    with pytest.raises(cwb.PrivilegedWriteError, match="not under this tenant's own"):
        cwb.apply_privileged_write(cwb.BOARD_SKETCH, tenant_id, args, data)
    assert not dest_png.exists()


def test_apply_privileged_write_is_a_noop_for_any_other_tool_name(tenant_id):
    assert cwb.apply_privileged_write("assistant.something_else", tenant_id, {}, {}) is None


def test_apply_privileged_write_refuses_without_a_resolved_tenant_id():
    with pytest.raises(cwb.PrivilegedWriteError, match="no tenant_id resolved"):
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, None, {"inbox_path": "/x/agent_ops_inbox.jsonl"}, {"record": {}})
    with pytest.raises(cwb.PrivilegedWriteError, match="no tenant_id resolved"):
        cwb.apply_privileged_write(cwb.CANVAS_DRAW, "", {"inbox_path": "/x/agent_ops_inbox.jsonl"}, {"record": {}})
