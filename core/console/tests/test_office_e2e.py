"""The office suite through the real HTTP routes: one storage, and every app can use what the others made."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

pytest.importorskip("docx")
pytest.importorskip("openpyxl")
pytest.importorskip("pptx")

from fastapi.testclient import TestClient  # noqa: E402

MARKETPLACE = Path("/home/shumway/projects/Corvin-Marketplace/plugins/buildin")
CSV = "Stadt;Umsatz\r\nBerlin;1.250,50\r\nHamburg;900,00\r\n".encode("cp1252")


@pytest.fixture()
def office(tmp_path, monkeypatch):
    if not (MARKETPLACE / "media" / "sheets").is_dir():
        pytest.skip("no Corvin-Marketplace checkout with the office plugins")
    home = tmp_path / "home"
    (home / "tenants" / "_default" / "global").mkdir(parents=True)
    monkeypatch.setenv("CORVIN_HOME", str(home))
    monkeypatch.setenv("CORVIN_MARKETPLACE_ROOT", str(MARKETPLACE))
    monkeypatch.setenv("CORVIN_AUDIT_ANCHOR_KEY", str(tmp_path / "anchor.key"))
    monkeypatch.delenv("FORGE_ROOT", raising=False)

    from core.documents import host as documents_host
    from core.sheets import host as sheets_host
    from core.slides import host as slides_host

    for host in (documents_host, sheets_host, slides_host):
        monkeypatch.setattr(host, "enabled", lambda tenant_id: True)

    from fastapi import FastAPI

    from corvin_console import deps
    from corvin_console.auth import SessionRecord
    from corvin_console.routes import documents_api, office_api, sheets_api, slides_api

    app = FastAPI()
    for module in (documents_api, office_api, sheets_api, slides_api):
        app.include_router(module.router)
    record = SessionRecord.__new__(SessionRecord)
    object.__setattr__(record, "tenant_id", "_default")
    app.dependency_overrides[deps.require_session] = lambda: record
    app.dependency_overrides[deps.require_csrf] = lambda: record
    return TestClient(app), home / "tenants" / "_default"


def ok(response):
    assert response.status_code == 200, f"{response.request.url}: {response.text}"
    return response.json()


def names(client, **params):
    return [i["name"] for i in ok(client.get("/office/items", params=params))["items"]]


def test_one_storage_for_all_apps(office):
    client, tenant = office
    # a CSV lands in the storage and becomes a workbook
    upload = ok(client.post("/office/upload", files={"file": ("umsatz.csv", CSV, "text/csv")}))
    assert upload["id"].startswith("file:") and upload["extension"] == "csv"
    opened = ok(client.post(f"/office/items/{upload['id']}/open", json={"app": "sheets"}))
    wb = opened["id"]
    book = ok(client.get(f"/sheets/{wb}"))
    sheet = book["sheets"][0]
    assert sheet["cells"]["B2"]["text"] == "1250.5"
    book = ok(client.post(f"/sheets/{wb}/ops", json={"base_version": book["version"], "ops": [
        {"op": "set_cells", "cells": {"A4": "Summe", "B4": "=SUM(B2:B3)"}},
        {"op": "add_chart", "range": "A1:B3", "type": "bar", "title": "Umsatz"}]}))
    chart = book["sheets"][0]["charts"][0]["chart_id"]
    assert book["sheets"][0]["cells"]["B4"]["text"] == "2150.5"
    assert client.get(f"/sheets/{wb}/charts/{chart}").content.startswith(b"\x89PNG")
    xlsx = client.get(f"/sheets/{wb}/export?format=xlsx").content
    again = ok(client.post("/sheets/import", files={"file": ("back.xlsx", xlsx)}))
    assert again["sheets"][0]["cells"]["B4"]["f"] == "SUM(B2:B3)"

    # a document takes the range (linked), the chart and a drawing
    doc = ok(client.post("/documents", json={"title": "Bericht"}))["doc_id"]
    ok(client.post("/office/insert", json={"source": f"wb:{wb}", "target": f"doc:{doc}", "range": "A1:B4"}))
    ok(client.post("/office/insert", json={"source": f"wb:{wb}", "target": f"doc:{doc}", "chart_id": chart}))
    blocks = ok(client.get(f"/documents/{doc}"))["blocks"]
    assert [b["type"] for b in blocks] == ["table", "image"] and blocks[0]["rows"][3] == ["Summe", "2150.5"]
    ok(client.post(f"/sheets/{wb}/ops", json={"ops": [{"op": "set_cells", "cells": {"B2": "2000"}}]}))
    assert ok(client.post(f"/office/documents/{doc}/refresh"))["refreshed"] == 1
    assert ok(client.get(f"/documents/{doc}"))["blocks"][0]["rows"][3] == ["Summe", "2900"]

    # a presentation takes the range and the chart as pictures
    deck = ok(client.post("/slides/decks", json={"title": "Zahlen"}))["deck_id"]
    ok(client.post("/office/insert", json={"source": f"wb:{wb}", "target": f"deck:{deck}", "range": "A1:B4"}))
    ok(client.post("/office/insert", json={"source": f"wb:{wb}", "target": f"deck:{deck}", "chart_id": chart}))
    assert [e["type"] for e in ok(client.get(f"/slides/decks/{deck}"))["slides"][0]["elements"]] == ["image", "image"]

    # the chart becomes a Paint drawing; the drawing goes into the document and the deck again
    drawing = ok(client.post(f"/office/items/wb:{wb}/open", json={"app": "paint"}))["item_id"]
    assert drawing.startswith("drawing:")
    ok(client.post("/office/insert", json={"source": drawing, "target": f"doc:{doc}"}))
    ok(client.post("/office/insert", json={"source": drawing, "target": f"deck:{deck}"}))
    assert ok(client.get(f"/documents/{doc}"))["blocks"][-1]["type"] == "drawing"
    assert client.get(f"/office/items/{drawing}/download").content.startswith(b"\x89PNG")

    # the document's tables become a workbook; its .docx download opens again as a document
    tables = ok(client.post(f"/office/items/doc:{doc}/open", json={"app": "sheets"}))
    assert ok(client.get(f"/sheets/{tables['id']}"))["sheets"][0]["cells"]["A4"]["text"] == "Summe"
    docx = client.get(f"/office/items/doc:{doc}/download").content
    back = ok(client.post("/office/upload", files={"file": ("Bericht kopie.docx", docx)}))
    assert ok(client.post(f"/office/items/{back['id']}/open", json={"app": "documents"}))["created"]
    pptx = client.get(f"/office/items/deck:{deck}/download").content
    deck_file = ok(client.post("/office/upload", files={"file": ("z.pptx", pptx)}))
    assert ok(client.post(f"/office/items/{deck_file['id']}/open", json={"app": "slides"}))["created"]

    # folders, search, star, rename, copy
    folder = ok(client.post("/office/folders", json={"name": "Quartal"}))["id"]
    ok(client.post(f"/office/items/doc:{doc}/move", json={"folder": folder}))
    assert names(client, folder=folder) == ["Bericht"]
    assert f"doc:{doc}" not in [i["id"] for i in ok(client.get("/office/items"))["items"]]
    assert names(client, q="beri", view="all") and names(client, kind="wb", view="all")
    ok(client.post(f"/office/items/doc:{doc}/star", json={"on": True}))
    assert names(client, view="starred") == ["Bericht"]
    ok(client.post(f"/office/items/wb:{wb}/rename", json={"name": "Umsatz 2026"}))
    assert ok(client.get(f"/sheets/{wb}"))["title"] == "Umsatz 2026"
    ok(client.post(f"/office/items/{upload['id']}/rename", json={"name": "roh"}))
    assert ok(client.get(f"/office/items/{upload['id']}"))["name"] == "roh.csv"
    copy = ok(client.post(f"/office/items/wb:{wb}/duplicate"))
    assert copy["name"] == "Umsatz 2026 (copy)" and copy["id"] != f"wb:{wb}"
    ok(client.delete(f"/office/folders/{folder}"))
    assert "Bericht" in names(client)

    # trash hides the file in every app; restore brings it back; deleting for good needs the trash
    assert client.delete(f"/office/items/wb:{wb}").status_code == 400
    ok(client.delete(f"/sheets/{wb}"))
    assert wb not in [w["wb_id"] for w in ok(client.get("/sheets"))["workbooks"]]
    assert "Umsatz 2026" in names(client, view="trash")
    ok(client.post(f"/office/items/wb:{wb}/restore"))
    assert wb in [w["wb_id"] for w in ok(client.get("/sheets"))["workbooks"]]
    ok(client.post(f"/office/items/wb:{wb}/trash"))
    ok(client.delete(f"/office/items/wb:{wb}"))
    assert client.get(f"/sheets/{wb}").status_code == 404

    # everything is in one place, and the audit trail names no file and no content
    assert {p.name for p in (tenant / "office").iterdir() if p.is_dir()} == {"documents", "slides", "sheets", "files"}
    chain = (tenant / "global" / "forge" / "audit.jsonl").read_text()
    assert {"office.file_uploaded", "office.item_inserted", "office.item_deleted", "sheets.ops_applied"} <= {
        json.loads(line)["event_type"] for line in chain.splitlines()}
    for secret in ("Berlin", "Bericht", "Umsatz", "Quartal", "umsatz.csv"):
        assert secret not in chain, secret


def test_refusals(office):
    client, _ = office
    doc = ok(client.post("/documents", json={"title": "d"}))["doc_id"]
    for bad in ("doc:../../etc", "file:xyz", "nothing:1", "drawing:.."):
        assert client.get(f"/office/items/{bad}").status_code == 404
    assert client.post("/office/insert", json={"source": f"doc:{doc}", "target": f"doc:{doc}"}).status_code == 400
    assert client.post(f"/office/items/doc:{doc}/open", json={"app": "sheets"}).status_code == 400
    assert client.post("/office/folders", json={"name": "a/b"}).status_code == 400
    one = ok(client.post("/office/folders", json={"name": "one"}))["id"]
    two = ok(client.post("/office/folders", json={"name": "two", "parent": one}))["id"]
    assert client.post(f"/office/items/{one}/move", json={"folder": two}).status_code == 400
    blob = ok(client.post("/office/upload", files={"file": ("../../x.bin", io.BytesIO(b"\x00\x01"))}))
    assert blob["name"] == "x.bin"
    assert client.post(f"/office/items/{blob['id']}/open", json={"app": "sheets"}).status_code == 400
    assert client.post("/sheets/import", files={"file": ("a.xlsx", io.BytesIO(b"nope"))}).status_code == 400
    assert client.post("/sheets/import", files={"file": ("a.exe", io.BytesIO(b"MZ"))}).status_code == 400


def test_older_installs_are_moved_into_the_storage(office):
    client, tenant = office
    legacy = tenant / "documents" / "aaaaaaaaaaaa"
    legacy.mkdir(parents=True)
    (legacy / "document.json").write_text(json.dumps({
        "doc_id": "aaaaaaaaaaaa", "title": "Old letter", "version": 1, "blocks": [],
        "settings": {"page": "A4", "orientation": "portrait", "margins": "normal", "theme": "corvin",
                     "header": "", "footer": "", "page_numbers": True}}))
    assert "Old letter" in names(client)
    assert ok(client.get("/documents/aaaaaaaaaaaa"))["title"] == "Old letter"
    assert (tenant / "office" / "documents" / "aaaaaaaaaaaa").is_dir() and not (tenant / "documents").exists()


def test_the_agent_uses_the_same_storage(office, tmp_path):
    client, tenant = office
    from forge import sheets_tools

    made = sheets_tools.call("_default", "assistant.sheet", {"action": "create", "title": "Agent"})
    result = sheets_tools.call("_default", "assistant.sheet", {
        "action": "apply", "wb_id": made["wb_id"], "base_version": made["version"],
        "ops": [{"op": "set_rows", "rows": [["n", "v"], ["a", 2], ["b", "=B2*3"]]},
                {"op": "add_chart", "range": "A1:B3", "type": "pie"}]})
    chart = result["sheets"][0]["charts"][0]
    shown = sheets_tools.call("_default", "assistant.sheet", {"action": "show", "wb_id": made["wb_id"]})
    assert shown["sheets"][0]["cells"]["B3"] == {"text": "6", "formula": "=B2*3"}
    doc = ok(client.post("/documents", json={"title": "Mine"}))["doc_id"]
    sheets_tools.call("_default", "assistant.files", {
        "action": "insert", "source": f"wb:{made['wb_id']}", "target": f"doc:{doc}", "chart_id": chart})
    assert ok(client.get(f"/documents/{doc}"))["blocks"][0]["added_by"] == "agent"
    found = sheets_tools.call("_default", "assistant.files", {"action": "list", "q": "agent"})
    assert [i["name"] for i in found["items"]] == ["Agent"]
    out = sheets_tools.call("_default", "assistant.sheet", {"action": "export", "wb_id": made["wb_id"]})
    assert Path(out["file"]).read_bytes().startswith(b"PK")
    with pytest.raises(ValueError, match="inside your workspace"):
        sheets_tools.call("_default", "assistant.files", {"action": "add", "file": "/etc/hostname"})
