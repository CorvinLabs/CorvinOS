"""Documents through the real HTTP routes: create, write, draw, export, import, undo, audit, refusals."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

pytest.importorskip("docx")

from fastapi.testclient import TestClient  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
MARKETPLACE = Path("/home/shumway/projects/Corvin-Marketplace/plugins/buildin")
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
                    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    if not (MARKETPLACE / "media" / "documents").is_dir():
        pytest.skip("no Corvin-Marketplace checkout with the documents plugin")
    home = tmp_path / "home"
    (home / "tenants" / "_default" / "global").mkdir(parents=True)
    monkeypatch.setenv("CORVIN_HOME", str(home))
    monkeypatch.setenv("CORVIN_MARKETPLACE_ROOT", str(MARKETPLACE))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    monkeypatch.delenv("FORGE_ROOT", raising=False)

    from core.documents import host

    monkeypatch.setattr(host, "enabled", lambda tenant_id: True)

    from fastapi import FastAPI

    from corvin_console import deps
    from corvin_console.auth import SessionRecord
    from corvin_console.routes import documents_api

    app = FastAPI()
    app.include_router(documents_api.router)
    record = SessionRecord.__new__(SessionRecord)
    object.__setattr__(record, "tenant_id", "_default")
    app.dependency_overrides[deps.require_session] = lambda: record
    app.dependency_overrides[deps.require_csrf] = lambda: record
    return TestClient(app), home


def ops(client, doc_id, *operations, version=None):
    return client.post(f"/documents/{doc_id}/ops", json={"ops": list(operations), "base_version": version})


def test_write_draw_export_import_undo_and_audit(client):
    client, home = client
    made = client.post("/documents", json={"title": "Secret Title", "template": "report", "lang": "de"}).json()
    doc_id = made["doc_id"]
    assert made["words"] > 5 and made["blocks"][0]["type"] == "heading"

    r = ops(client, doc_id, {"op": "add_markdown", "markdown": "## Extra\n\nSecret sentence."})
    assert r.status_code == 200 and r.json()["can_undo"]

    r = client.post(f"/documents/{doc_id}/image", files={"file": ("dot.png", PNG, "image/png")})
    picture = next(b for b in r.json()["blocks"] if b["type"] == "image")
    assert client.get(f"/documents/{doc_id}/assets/{picture['asset']}").content == PNG

    # a drawing made in Paint: a canvas of this document, taken over and opened again
    from core.canvas import storage
    from core.canvas.models import Layer

    owner = client.post(f"/documents/{doc_id}/drawing/open", json={}).json()["owner_ref"]
    canvas = storage.create_canvas("_default", "project", owner, title="d", added_by="user")
    layer = Layer.from_input({"layer_id": "a1", "type": "stroke_group", "strokes": [
        {"points": [[10, 10], [200, 120]], "color": "#000000", "width": 3, "shape": "ellipse"}]}, added_by="user")
    storage.append_op("_default", "project", owner, canvas.canvas_id, op="add_layer", layer=layer,
                      added_by="user", base_version=0)
    r = client.post(f"/documents/{doc_id}/drawing",
                    json={"owner_ref": owner, "canvas_id": canvas.canvas_id})
    assert r.status_code == 200, r.text
    drawing = next(b for b in r.json()["blocks"] if b["type"] == "drawing")

    again = client.post(f"/documents/{doc_id}/drawing/open", json={"block_id": drawing["block_id"]}).json()
    sets = storage.list_canvas_set("_default", "project", again["owner_ref"])
    assert len(sets) == 1 and [l.layer_id for l in sets[0].layers] == ["a1"]
    client.post(f"/documents/{doc_id}/drawing/open", json={"block_id": drawing["block_id"]})
    assert len(storage.list_canvas_set("_default", "project", again["owner_ref"])) == 1  # not copied twice
    client.post(f"/documents/{doc_id}/drawing/open", json={})  # the next new drawing starts empty
    newest = max(storage.list_canvas_set("_default", "project", owner), key=lambda c: c.updated_at)
    assert not newest.layers

    docx = client.get(f"/documents/{doc_id}/export?format=docx")
    assert docx.status_code == 200 and docx.content.startswith(b"PK")
    assert 'filename="Secret Title.docx"' in docx.headers["content-disposition"] or \
        "Secret%20Title.docx" in docx.headers["content-disposition"]
    assert "Secret sentence." in client.get(f"/documents/{doc_id}/export?format=md").text
    if shutil.which("soffice"):
        assert client.get(f"/documents/{doc_id}/export?format=pdf").content.startswith(b"%PDF")

    imported = client.post("/documents/import", files={"file": ("Back.docx", docx.content)})
    assert imported.status_code == 200, imported.text
    assert imported.json()["report"] == [] and imported.json()["title"] == "Back"

    before = client.get(f"/documents/{doc_id}").json()["blocks"]
    assert len(client.post(f"/documents/{doc_id}/undo").json()["blocks"]) == len(before) - 1
    assert len(client.post(f"/documents/{doc_id}/redo").json()["blocks"]) == len(before)

    chain = (home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl").read_text()
    events = {json.loads(line)["event_type"] for line in chain.splitlines()}
    assert {"documents.document_created", "documents.ops_applied", "documents.exported",
            "documents.document_imported", "documents.undone", "documents.redone"} <= events
    assert "Secret" not in chain

    # "Delete" in the app is the trash; deleting for good is the storage's second step
    assert client.delete(f"/documents/{doc_id}").status_code == 200
    assert doc_id not in [d["doc_id"] for d in client.get("/documents").json()["documents"]]
    from core.office import service

    service.delete_forever("_default", f"doc:{doc_id}", "user")
    assert client.get(f"/documents/{doc_id}").status_code == 404
    assert not list((home / "tenants" / "_default" / "canvases" / "project").glob(f"documents-{doc_id}*"))


def test_refusals(client):
    client, _ = client
    doc_id = client.post("/documents", json={"title": "x"}).json()["doc_id"]
    for block in ({"type": "image", "file": "/etc/hostname"}, {"type": "drawing", "layers": []}):
        assert ops(client, doc_id, {"op": "add_block", "block": block}).status_code == 400
    assert client.post("/documents", json={"title": "x", "template": "nope"}).status_code == 400
    assert client.post(f"/documents/{doc_id}/drawing",
                       json={"owner_ref": "documents-ffffffffffff", "canvas_id": "c"}).status_code == 400
    assert client.post("/documents/import", files={"file": ("a.docx", io.BytesIO(b"nope"))}).status_code == 400
    assert client.get("/documents/..%2F..%2Fetc").status_code == 404
    assert len(client.get("/documents").json()["documents"]) == 1
