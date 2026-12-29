"""The storage-side findings of the review of 2026-12-29, each held by a test that failed before its fix."""
from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from test_office_e2e import office, ok  # noqa: F401 - the fixture

SHARED = str(Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared")
FORGE = str(Path(__file__).resolve().parents[3] / "corvin_operator" / "forge")


def test_linked_tables_show_cell_text_literally_and_say_what_was_cut(office):  # noqa: F811
    client, _ = office
    wb = ok(client.post("/sheets", json={"title": "B"}))["wb_id"]
    rows = [["2*3*4", "__init__"]] + [["x"] * 22 for _ in range(210)]
    ok(client.post(f"/sheets/{wb}/ops", json={"ops": [{"op": "set_rows", "at": "A1", "rows": rows}]}))
    doc = ok(client.post("/documents", json={"title": "D"}))["doc_id"]
    done = ok(client.post("/office/insert", json={"source": f"wb:{wb}", "target": f"doc:{doc}"}))
    assert "11 rows and 2 columns" in done["note"]
    table = ok(client.get(f"/documents/{doc}"))["blocks"][0]
    assert table["rows"][0][0] == "2*3*4" and table["rows"][0][1] == r"\_\_init\_\_"
    assert ok(client.post(f"/office/documents/{doc}/refresh"))["refreshed"] == 0
    back = ok(client.post(f"/office/items/doc:{doc}/open", json={"app": "sheets"}))["id"]
    assert ok(client.get(f"/sheets/{back}"))["sheets"][0]["cells"]["B1"]["text"] == "__init__"


def test_long_names_keep_their_type_and_broken_pictures_are_refused(office):  # noqa: F811
    client, _ = office
    long = "a" * 300 + ".csv"
    item = ok(client.post("/office/upload", files={"file": (long, b"a;b\n", "text/csv")}))
    assert item["extension"] == "csv"
    assert ".csv" in client.get(f"/office/items/{item['id']}/download").headers["content-disposition"]
    broken = ok(client.post("/office/upload", files={"file": ("p.png", b"\x89PNG\r\n\x1a\nnope", "image/png")}))
    assert client.post(f"/office/items/{broken['id']}/open", json={"app": "paint"}).status_code == 400


def test_a_copy_does_not_carry_the_undo_history(office):  # noqa: F811
    client, tenant = office
    deck = ok(client.post("/slides/decks", json={"title": "S"}))["deck_id"]
    ok(client.post(f"/slides/decks/{deck}/ops", json={"ops": [{"op": "add_slide", "title": "secret draft"}]}))
    copy = ok(client.post(f"/office/items/deck:{deck}/duplicate"))["id"].split(":")[1]
    assert not (tenant / "office" / "slides" / copy / "deck.json.history").exists()


def test_a_damaged_index_is_kept_and_not_silently_replaced(office):  # noqa: F811
    client, tenant = office
    ok(client.post("/office/folders", json={"name": "Alt"}))
    index = tenant / "office" / "index.json"
    index.write_text('{"folders": {"broken', encoding="utf-8")
    ok(client.post("/office/folders", json={"name": "Neu"}))
    kept = list((tenant / "office").glob("index.damaged-*.json"))
    assert len(kept) == 1 and "broken" in kept[0].read_text(encoding="utf-8")
    assert [f["name"] for f in json.loads(index.read_text(encoding="utf-8"))["folders"].values()] == ["Neu"]


def test_paint_delete_goes_to_the_trash_and_leaves_paints_list(office):  # noqa: F811
    client, _ = office
    from corvin_console import deps
    from corvin_console.routes import canvas_routes

    client.app.include_router(canvas_routes.router)
    png = io.BytesIO()
    from PIL import Image

    Image.new("RGB", (30, 20), "red").save(png, "PNG")
    item = ok(client.post("/office/upload", files={"file": ("p.png", png.getvalue(), "image/png")}))
    drawing = ok(client.post(f"/office/items/{item['id']}/open", json={"app": "paint"}))["id"]
    assert deps.require_session in client.app.dependency_overrides
    assert [c["canvas_id"] for c in ok(client.get("/canvas/sets/project/paint"))["canvases"]] == [drawing]
    ok(client.delete(f"/canvas/project/paint/{drawing}"))
    assert ok(client.get("/canvas/sets/project/paint"))["canvases"] == []
    assert [i["id"] for i in ok(client.get("/office/items", params={"view": "trash"}))["items"]] == [f"drawing:{drawing}"]
    ok(client.post(f"/office/items/drawing:{drawing}/restore"))
    assert len(ok(client.get("/canvas/sets/project/paint"))["canvases"]) == 1


def test_a_failed_libreoffice_is_an_answer_not_a_crash(office, monkeypatch):  # noqa: F811
    import subprocess

    from core.documents import host

    client, _ = office
    doc = ok(client.post("/documents", json={"title": "D"}))["doc_id"]

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("soffice", 1)

    monkeypatch.setattr(host.engine("_default", "export"), "to_pdf", fail)
    assert client.get(f"/documents/{doc}/export?format=pdf").status_code == 503


def test_the_agent_can_take_work_files_only(office):  # noqa: F811
    _, tenant = office
    sys.path.insert(0, FORGE)
    from forge import sheets_tools

    secret = tenant / "global" / "settings.csv"
    secret.write_text("key;1\n")
    work = tenant / "sessions" / "s1" / "data.csv"
    work.parent.mkdir(parents=True)
    work.write_text("a;1\n")
    other = work.with_name("notes.json")
    other.write_text("{}")
    for tool, action in ((sheets_tools.SHEET, "import"), (sheets_tools.FILES, "add")):
        with pytest.raises(ValueError, match="workspace"):
            sheets_tools.call("_default", tool, {"action": action, "file": str(secret)})
        assert sheets_tools.call("_default", tool, {"action": action, "file": str(work)})
    with pytest.raises(ValueError, match="import takes"):
        sheets_tools.call("_default", sheets_tools.SHEET, {"action": "import", "file": str(other)})


def test_an_agent_import_never_overwrites_a_picture_and_needs_a_record(office, monkeypatch):  # noqa: F811
    _, tenant = office
    sys.path.insert(0, FORGE)
    from core.canvas import audit
    from forge import canvas_write_back as back

    source = tenant / "sessions" / "s1" / "p.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x89PNG\r\n\x1a\nnew")
    target = tenant / "canvases" / "chat" / "c" / "v" / "assets" / "abc.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    args = {"source_image_path": str(source), "dest_asset_path": str(target)}
    with pytest.raises(back.PrivilegedWriteError, match="already exists"):
        back.apply_privileged_write(back.CANVAS_IMPORT_IMAGE, "_default", args, {})
    assert target.read_bytes() == b"old"

    def broken(*a, **k):
        raise audit.CanvasAuditError("no chain")

    monkeypatch.setattr(audit, "emit", broken)
    args["dest_asset_path"] = str(target.with_name("def.png"))
    with pytest.raises(back.PrivilegedWriteError, match="recorded"):
        back.apply_privileged_write(back.CANVAS_IMPORT_IMAGE, "_default", args, {})
    assert not target.with_name("def.png").exists()


def test_erasure_reads_what_is_written_and_reports_what_it_cannot_read(office):  # noqa: F811
    client, tenant = office
    sys.path.insert(0, SHARED)
    from erasure_handlers import DocumentsHandler, OfficeStorageHandler, SlidesDeckHandler

    who = "anna.meyer"
    doc = ok(client.post("/documents", json={"title": "D"}))["doc_id"]
    ok(client.post(f"/documents/{doc}/ops", json={"ops": [
        {"op": "add_block", "block": {"type": "paragraph", "text": f"Hello\n{who}"}}]}))
    deck = ok(client.post("/slides/decks", json={"title": f"About {who}"}))["deck_id"]
    canvases = tenant / "canvases" / "project" / f"slides-{deck}"
    canvases.mkdir(parents=True)

    split = io.BytesIO()
    with zipfile.ZipFile(split, "w") as archive:
        archive.writestr("word/document.xml", "<w:p><w:r><w:t>anna.</w:t></w:r><w:r><w:t>meyer</w:t></w:r></w:p>")
    files = {"utf16.txt": f"x {who}".encode("utf-16"), "split.docx": split.getvalue(), "broken.docx": b"PK\x03\x04junk",
             "scan.pdf": b"%PDF-1.7", "other.txt": b"nothing"}
    for name, data in files.items():
        ok(client.post("/office/upload", files={"file": (name, data)}))

    assert DocumentsHandler().purge(who, "r").count == 1
    assert SlidesDeckHandler().purge(who, "r").count == 1 and not canvases.exists()
    result = OfficeStorageHandler().purge(who, "r")
    assert result.count == 2 and "2 file(s) cannot be searched" in result.reason
    assert sorted(i["name"] for i in ok(client.get("/office/items"))["items"]) == ["broken.docx", "other.txt", "scan.pdf"]
    again = OfficeStorageHandler().purge(who, "r")
    assert again.code == "not_erasable" and again.count == 0


def test_a_full_restore_keeps_what_the_backup_never_held(tmp_path, monkeypatch):
    from corvin_console.routes import tenant_backup as backup

    cache, root = tmp_path / "cache", tmp_path / "tenant"
    (cache / "voice").mkdir(parents=True)
    (cache / "voice" / "a").write_text("new")
    (root / "office").mkdir(parents=True)
    (root / "office" / "doc").write_text("mine")
    monkeypatch.setattr(backup, "_ensure_repo_cache", lambda *a: cache)
    monkeypatch.setattr(backup, "_tenant_root", lambda t: root)
    monkeypatch.setattr(backup, "_excluded_relpaths", lambda t: set())
    monkeypatch.setattr(backup, "_snapshot_dir", lambda t: tmp_path / "snap")
    done = backup._do_restore("_default", {"repo_url": "x"}, mode="full", ref="HEAD")
    assert (root / "office" / "doc").read_text() == "mine" and done["dirs_restored"] == ["voice"]
