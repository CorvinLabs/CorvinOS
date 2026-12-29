"""Everything the storage can do with any office item, and everything one app can take from another.

Item ids: ``doc:<id>``, ``deck:<id>``, ``wb:<id>``, ``file:<id>``, ``drawing:<canvas_id>``.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from core.canvas import storage as canvas_storage
from core.canvas.models import Layer
from core.canvas.paths import tenant_canvas_dir
from core.documents import host as documents_host
from core.sheets import host as sheets_host
from core.slides import host as slides_host

from . import audit, index, paths

MAX_UPLOAD = 100 * 1024 * 1024
MAX_TABLE_ROWS, MAX_TABLE_COLUMNS = 200, 20  # of a table in a document
_HEX = re.compile(r"[0-9a-f]{12}")
_CANVAS = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FOLDER = re.compile(r"[0-9a-f]{8}")
PAINT = ("project", "paint")  # the Paint page's drawings
STORES = {"doc": ("documents", "document.json"), "deck": ("slides", "deck.json"),
          "wb": ("sheets", "workbook.json"), "file": ("files", "meta.json")}
APPS = {"doc": "documents", "deck": "slides", "wb": "sheets", "drawing": "paint"}
_MIME = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pdf": "application/pdf", ".csv": "text/csv; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
}


class OfficeError(ValueError):
    """A request that breaks a rule; the message says which."""


class ItemNotFound(LookupError):
    pass


# ── finding items ────────────────────────────────────────────────────────────

def _split(item_id: str) -> tuple[str, str]:
    kind, _, ident = str(item_id or "").partition(":")
    if kind == "drawing" and _CANVAS.fullmatch(ident):
        return kind, ident
    if kind in STORES and _HEX.fullmatch(ident):
        return kind, ident
    raise ItemNotFound(item_id)


def _data_path(tenant_id: str, item_id: str) -> Path:
    kind, ident = _split(item_id)
    if kind == "drawing":
        path = tenant_canvas_dir(tenant_id, *PAINT, ident) / "scene.json"
    else:
        store, name = STORES[kind]
        path = paths.store(tenant_id, store) / ident / name
    if not path.is_file():
        raise ItemNotFound(item_id)
    return path


def _entry(tenant_id: str, item_id: str, path: Path, meta: dict) -> dict | None:
    kind, ident = _split(item_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        name = str(data.get("name") if kind == "file" else data.get("title") or "Untitled")
        if kind == "file":
            size = int(data.get("size", 0))
            extension = Path(name).suffix.lower().lstrip(".")
        else:
            size = path.stat().st_size + sum(p.stat().st_size for p in (path.parent / "assets").glob("*"))
            extension = {"doc": "docx", "deck": "pptx", "wb": "xlsx", "drawing": "png"}[kind]
        stored = meta.get(item_id, {})
        return {"id": item_id, "kind": kind, "name": name, "extension": extension, "size": size,
                "updated_at": path.stat().st_mtime, "folder": stored.get("folder"),
                "starred": bool(stored.get("starred")), "trashed_at": stored.get("trashed_at")}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def item(tenant_id: str, item_id: str) -> dict:
    entry = _entry(tenant_id, item_id, _data_path(tenant_id, item_id), index.load(tenant_id)["items"])
    if entry is None:
        raise ItemNotFound(item_id)
    return entry


def trash_drawing(tenant_id: str, canvas_id: str, actor: str) -> None:
    """The Paint page's Delete: into the trash. A blank drawing is in no list of the storage, so it goes at once."""
    item_id = f"drawing:{canvas_id}"
    if _blank(_data_path(tenant_id, item_id)):
        canvas_storage.delete_canvas(tenant_id, *PAINT, canvas_id, added_by=actor)
    else:
        trash(tenant_id, item_id, actor)


def _blank(scene: Path) -> bool:
    try:
        return not json.loads(scene.read_text(encoding="utf-8")).get("layers")
    except (OSError, ValueError, AttributeError):
        return False


def _all(tenant_id: str) -> list[dict]:
    meta = index.load(tenant_id)["items"]
    found = []
    for kind, (store, name) in STORES.items():
        for path in paths.store(tenant_id, store).glob(f"*/{name}"):
            if _HEX.fullmatch(path.parent.name):
                found.append((f"{kind}:{path.parent.name}", path))
    drawings = tenant_canvas_dir(tenant_id, *PAINT, "x").parent
    for path in drawings.glob("*/scene.json"):
        if _CANVAS.fullmatch(path.parent.name) and not _blank(path):  # Paint makes a blank one just by opening
            found.append((f"drawing:{path.parent.name}", path))
    return [e for e in (_entry(tenant_id, i, p, meta) for i, p in found) if e]


def listing(tenant_id: str, *, folder: str | None = None, query: str = "", kind: str = "", view: str = "folder") -> dict:
    """``view``: "folder" (one folder), "all" (everything), "starred", "trash"."""
    everything = _all(tenant_id)
    folders = index.load(tenant_id)["folders"]
    if folder and folder not in folders:
        raise ItemNotFound(folder)
    wanted = query.strip().lower()
    items = []
    for entry in everything:
        if (entry["trashed_at"] is not None) != (view == "trash"):
            continue
        if view == "starred" and not entry["starred"]:
            continue
        if view == "folder" and not wanted and (entry["folder"] if entry["folder"] in folders else None) != folder:
            continue
        if wanted and wanted not in entry["name"].lower():
            continue
        if kind and entry["kind"] != kind:
            continue
        items.append(entry)
    trail, at = [], folder
    while at in folders and len(trail) < 20:
        trail.insert(0, {"id": at, "name": folders[at]["name"]})
        at = folders[at].get("parent")
    return {
        "items": sorted(items, key=lambda e: e["updated_at"], reverse=True),
        "folders": sorted(({"id": k, **v} for k, v in folders.items()), key=lambda f: f["name"].lower()),
        "path": trail,
    }


# ── folders and organising ───────────────────────────────────────────────────

def _name(value: str, limit: int = 120) -> str:
    value = (value or "").strip()
    if not value or len(value) > limit or any(ord(c) < 32 for c in value) or "/" in value or "\\" in value:
        raise OfficeError(f"a name has 1 to {limit} characters, without slashes")
    return value


def create_folder(tenant_id: str, name: str, parent: str | None, actor: str) -> dict:
    name = _name(name)
    with index.changing(tenant_id) as data:
        if parent and parent not in data["folders"]:
            raise ItemNotFound(parent)
        folder_id = uuid.uuid4().hex[:8]
        audit.emit("office.folder_created", tenant_id=tenant_id, item_id=folder_id, added_by=actor)
        data["folders"][folder_id] = {"name": name, "parent": parent or None}
    return {"id": folder_id, "name": name, "parent": parent or None}


def rename_folder(tenant_id: str, folder_id: str, name: str, actor: str) -> None:
    name = _name(name)
    with index.changing(tenant_id) as data:
        if folder_id not in data["folders"]:
            raise ItemNotFound(folder_id)
        audit.emit("office.item_renamed", tenant_id=tenant_id, item_id=folder_id, added_by=actor)
        data["folders"][folder_id]["name"] = name


def remove_folder(tenant_id: str, folder_id: str, actor: str) -> None:
    """The folder goes; what was in it moves up one level. Nothing is deleted."""
    with index.changing(tenant_id) as data:
        folder = data["folders"].get(folder_id)
        if folder is None:
            raise ItemNotFound(folder_id)
        audit.emit("office.folder_removed", tenant_id=tenant_id, item_id=folder_id, added_by=actor)
        parent = folder.get("parent")
        del data["folders"][folder_id]
        for other in data["folders"].values():
            if other.get("parent") == folder_id:
                other["parent"] = parent
        for meta in data["items"].values():
            if meta.get("folder") == folder_id:
                meta["folder"] = parent


def move(tenant_id: str, item_id: str, folder: str | None, actor: str) -> None:
    with index.changing(tenant_id) as data:
        if folder and folder not in data["folders"]:
            raise ItemNotFound(folder)
        if _FOLDER.fullmatch(item_id):  # a folder into a folder
            if item_id not in data["folders"]:
                raise ItemNotFound(item_id)
            at = folder
            while at:
                if at == item_id:
                    raise OfficeError("a folder cannot be moved into itself")
                at = data["folders"][at].get("parent")
            audit.emit("office.item_moved", tenant_id=tenant_id, item_id=item_id, added_by=actor)
            data["folders"][item_id]["parent"] = folder or None
            return
        _data_path(tenant_id, item_id)
        audit.emit("office.item_moved", tenant_id=tenant_id, item_id=item_id, added_by=actor)
        data["items"].setdefault(item_id, {})["folder"] = folder or None


def star(tenant_id: str, item_id: str, on: bool) -> None:
    _data_path(tenant_id, item_id)
    with index.changing(tenant_id) as data:
        data["items"].setdefault(item_id, {})["starred"] = bool(on)


def trash(tenant_id: str, item_id: str, actor: str) -> None:
    _data_path(tenant_id, item_id)
    with index.changing(tenant_id) as data:
        audit.emit("office.item_trashed", tenant_id=tenant_id, item_id=item_id, added_by=actor)
        data["items"].setdefault(item_id, {})["trashed_at"] = time.time()


def restore(tenant_id: str, item_id: str, actor: str) -> None:
    _data_path(tenant_id, item_id)
    with index.changing(tenant_id) as data:
        audit.emit("office.item_restored", tenant_id=tenant_id, item_id=item_id, added_by=actor)
        data["items"].setdefault(item_id, {}).pop("trashed_at", None)


def delete_forever(tenant_id: str, item_id: str, actor: str) -> None:
    """Only from the trash: the second, deliberate step."""
    kind, ident = _split(item_id)
    path = _data_path(tenant_id, item_id)
    if not index.load(tenant_id)["items"].get(item_id, {}).get("trashed_at"):
        raise OfficeError("move it to the trash first")
    audit.emit("office.item_deleted", tenant_id=tenant_id, item_id=item_id, added_by=actor)
    if kind == "drawing":
        canvas_storage.delete_canvas(tenant_id, *PAINT, ident, added_by=actor)
    else:
        shutil.rmtree(path.parent)
        if kind == "doc":
            for canvases in tenant_canvas_dir(tenant_id, "project", "x", "x").parent.parent.glob(f"documents-{ident}*"):
                shutil.rmtree(canvases, ignore_errors=True)
        if kind == "deck":
            shutil.rmtree(tenant_canvas_dir(tenant_id, "project", f"slides-{ident}", "x").parent, ignore_errors=True)
    with index.changing(tenant_id) as data:
        data["items"].pop(item_id, None)


def rename(tenant_id: str, item_id: str, name: str, actor: str) -> None:
    kind, ident = _split(item_id)
    name = _name(name, 200)
    path = _data_path(tenant_id, item_id)
    audit.emit("office.item_renamed", tenant_id=tenant_id, item_id=item_id, added_by=actor)
    if kind == "doc":
        documents_host.apply(tenant_id, ident, [{"op": "set_title", "title": name}], actor)
    elif kind == "deck":
        slides_host.apply(tenant_id, ident, [{"op": "set_title", "title": name}], actor)
    elif kind == "wb":
        sheets_host.apply(tenant_id, ident, [{"op": "set_title", "title": name}], actor)
    elif kind == "drawing":
        canvas_storage.rename_canvas(tenant_id, *PAINT, ident, title=name, added_by=actor)
    else:
        meta = json.loads(path.read_text(encoding="utf-8"))
        old = Path(meta["name"]).suffix
        meta["name"] = name if Path(name).suffix.lower() == old.lower() else name + old  # the type stays
        path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


# ── uploaded files ───────────────────────────────────────────────────────────

def add_file(tenant_id: str, source: Path, name: str, actor: str, folder: str | None = None) -> dict:
    given = Path(re.sub(r"[\x00-\x1f]", "", str(name).replace("\\", "/"))).name or "file"
    suffix = Path(given).suffix if len(Path(given).suffix) <= 20 else ""
    name = _name(given if len(given) <= 200 else given[:200 - len(suffix)].rstrip() + suffix, 200)
    size = source.stat().st_size
    if size > MAX_UPLOAD:
        raise OfficeError("the file is larger than 100 MB")
    if folder and folder not in index.load(tenant_id)["folders"]:
        raise ItemNotFound(folder)
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    ident = uuid.uuid4().hex[:12]
    audit.emit("office.file_uploaded", tenant_id=tenant_id, item_id=f"file:{ident}", added_by=actor,
               bytes=size, sha256=digest.hexdigest())
    target = paths.store(tenant_id, "files") / ident
    target.mkdir(parents=True, mode=0o700)
    shutil.copyfile(source, target / "blob")
    (target / "meta.json").write_text(json.dumps({"name": name, "size": size, "sha256": digest.hexdigest()},
                                                 ensure_ascii=False), encoding="utf-8")
    if folder:
        with index.changing(tenant_id) as data:
            data["items"].setdefault(f"file:{ident}", {})["folder"] = folder
    return item(tenant_id, f"file:{ident}")


def _render_drawing(tenant_id: str, ident: str) -> bytes:
    """A Paint drawing as PNG, through the renderer of the Documents plugin."""
    render = documents_host.engine(tenant_id, "render")
    folder = tenant_canvas_dir(tenant_id, *PAINT, ident)
    layers = json.loads((folder / "scene.json").read_text(encoding="utf-8"))["layers"]
    for layer in layers:
        if layer.get("type") == "image":
            found = sorted((folder / "assets").glob(f"{layer.get('asset_ref')}.*"))
            if not found:
                raise OfficeError("a picture of the drawing is missing")
            layer["asset"] = found[0].name
    return render.render_png(layers, folder / "assets")


def download(tenant_id: str, item_id: str, out_dir: Path, fmt: str, actor: str) -> tuple[Path, str, str]:
    """``(file, download name, mime type)`` - native files in their office format."""
    kind, ident = _split(item_id)
    entry = item(tenant_id, item_id)
    safe = re.sub(r"[^\w .()-]+", "_", entry["name"]).strip(" .")[:100] or "file"
    if kind == "file":
        suffix = re.sub(r"[^\w.]+", "", Path(entry["name"]).suffix)[:20]  # a shortened name keeps its type
        stem = re.sub(r"[^\w .()-]+", "_", Path(entry["name"]).stem).strip(" .")[:100] or "file"
        out, name = _data_path(tenant_id, item_id).with_name("blob"), stem + suffix
    elif kind == "doc":
        fmt = fmt or "docx"
        out, _ = documents_host.export(tenant_id, ident, out_dir, fmt, actor)
        name = f"{safe}.{fmt}"
    elif kind == "deck":
        fmt, out = "pptx", out_dir / "deck.pptx"
        slides_host.export(tenant_id, ident, out, actor)
        name = f"{safe}.pptx"
    elif kind == "wb":
        fmt = fmt or "xlsx"
        out, _ = sheets_host.export(tenant_id, ident, out_dir, fmt, actor)
        name = f"{safe}.{fmt}"
    else:
        fmt, out = "png", out_dir / "drawing.png"
        out.write_bytes(_render_drawing(tenant_id, ident))
        name = f"{safe}.png"
    audit.emit("office.file_downloaded", tenant_id=tenant_id, item_id=item_id, added_by=actor,
               format=Path(name).suffix.lstrip(".")[:8])
    return out, name, _MIME.get(Path(name).suffix.lower(), "application/octet-stream")


def duplicate(tenant_id: str, item_id: str, actor: str) -> dict:
    kind, ident = _split(item_id)
    entry = item(tenant_id, item_id)
    path = _data_path(tenant_id, item_id)
    new = uuid.uuid4().hex[:12]
    new_id = f"{kind}:{new}"
    if kind == "drawing":
        raise OfficeError("duplicate a drawing in Paint")
    audit.emit("office.item_copied", tenant_id=tenant_id, item_id=new_id, source_id=item_id, added_by=actor)
    target = path.parent.parent / new
    shutil.copytree(path.parent, target, ignore=shutil.ignore_patterns("history", "*.history", "redo", "exports", "*.lock"))
    data = json.loads((target / path.name).read_text(encoding="utf-8"))
    if kind == "file":
        stem, suffix = Path(data["name"]).stem, Path(data["name"]).suffix
        data["name"] = f"{stem} (copy){suffix}"
    else:
        data["title"] = f"{data['title'][:190]} (copy)"
        data[{"doc": "doc_id", "deck": "deck_id", "wb": "wb_id"}[kind]] = new
        data["version"] = 0
    (target / path.name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if entry["folder"]:
        with index.changing(tenant_id) as stored:
            stored["items"].setdefault(new_id, {})["folder"] = entry["folder"]
    return item(tenant_id, new_id)


# ── one app takes from another ───────────────────────────────────────────────

def _picture_of(tenant_id: str, source_id: str, out_dir: Path, *, sheet: str | None, area: str | None,
                chart_id: str | None) -> Path:
    """Any source as one PNG or JPEG file in ``out_dir``."""
    kind, ident = _split(source_id)
    if kind == "wb":
        if chart_id:
            data = sheets_host.chart_png(tenant_id, ident, chart_id)
        else:
            rows, _, _ = sheets_host.range_table(tenant_id, ident, sheet, area)
            data = sheets_host.table_png(tenant_id, rows)
    elif kind == "drawing":
        data = _render_drawing(tenant_id, ident)
    elif kind == "file":
        blob = _data_path(tenant_id, source_id).with_name("blob")
        data = blob.read_bytes()
        if not data.startswith((b"\x89PNG", b"\xff\xd8\xff")):
            raise OfficeError("only PNG and JPEG files are pictures")
    else:
        raise OfficeError("this item cannot be used as a picture")
    out = out_dir / ("picture.jpg" if data.startswith(b"\xff\xd8\xff") else "picture.png")
    out.write_bytes(data)
    return out


def _size(picture: Path, max_w: float, max_h: float) -> tuple[float, float]:
    from PIL import Image

    try:
        with Image.open(picture) as image:
            w, h = image.size
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise OfficeError("the picture is damaged or not readable") from None
    scale = min(max_w / w, max_h / h, 1.0)
    return round(w * scale, 1), round(h * scale, 1)


def _linked_rows(tenant_id: str, rows: list[list[str]]) -> tuple[list[list[str]], str | None]:
    """What a document's table takes from a range, and what it had to leave out. Cell text is no markup."""
    literal = documents_host.engine(tenant_id, "inline").literal
    wide = max((len(r) for r in rows), default=0)
    cut = []
    if len(rows) > MAX_TABLE_ROWS:
        cut.append(f"{len(rows) - MAX_TABLE_ROWS} rows")
    if wide > MAX_TABLE_COLUMNS:
        cut.append(f"{wide - MAX_TABLE_COLUMNS} columns")
    note = f"left out: {' and '.join(cut)} (a table in a document holds {MAX_TABLE_ROWS} x {MAX_TABLE_COLUMNS} cells)"
    return [[literal(c) for c in r[:MAX_TABLE_COLUMNS]] for r in rows[:MAX_TABLE_ROWS]], note if cut else None


def insert(tenant_id: str, source_id: str, target_id: str, actor: str, *, sheet: str | None = None,
           area: str | None = None, chart_id: str | None = None, after: str | None = None,
           slide_id: str | None = None, as_picture: bool = False) -> dict:
    """Put ``source`` into ``target``. A sheet range into a document stays a linked table unless ``as_picture``."""
    source_kind, source = _split(source_id)
    kind, ident = _split(target_id)
    _data_path(tenant_id, source_id)
    _data_path(tenant_id, target_id)
    if kind not in ("doc", "deck"):
        raise OfficeError("insert into a document or a presentation")

    def record() -> None:  # once everything needed is there, before the target changes
        audit.emit("office.item_inserted", tenant_id=tenant_id, item_id=target_id, source_id=source_id, added_by=actor)

    note = None
    with tempfile.TemporaryDirectory() as tmp:
        if kind == "doc":
            if source_kind == "wb" and not chart_id and not as_picture:
                rows, sheet_id, found = sheets_host.range_table(tenant_id, source, sheet, area)
                rows, note = _linked_rows(tenant_id, rows)
                block: dict[str, Any] = {"type": "table", "header": True, "rows": rows,
                                         "source": {"wb_id": source, "sheet_id": sheet_id, "range": found}}
            elif source_kind == "drawing":
                block = {"type": "drawing", "file": str(_data_path(tenant_id, source_id))}
            else:
                block = {"type": "image", "file": str(_picture_of(
                    tenant_id, source_id, Path(tmp), sheet=sheet, area=area, chart_id=chart_id))}
            op: dict[str, Any] = {"op": "add_block", "block": block}
            if after:
                op["after"] = after
            record()
            return {**documents_host.apply(tenant_id, ident, [op], actor, None if actor == "user" else -1), "note": note}
        picture = _picture_of(tenant_id, source_id, Path(tmp), sheet=sheet, area=area, chart_id=chart_id)
        w, h = _size(picture, 840, 380)
        record()
        deck = slides_host.get(tenant_id, ident)
        if not deck["slides"]:
            deck = slides_host.apply(tenant_id, ident, [{"op": "add_slide", "title": deck["title"]}], actor)
        wanted = slide_id or deck["slides"][-1]["slide_id"]
        element = {"type": "image", "file": str(picture), "x": round((960 - w) / 2, 1), "y": 110, "w": w, "h": h}
        return slides_host.apply(tenant_id, ident,
                                 [{"op": "add_element", "slide_id": wanted, "element": element}], actor)


def refresh_links(tenant_id: str, doc_id: str, actor: str) -> dict:
    """Read every linked table of a document again from its workbook."""
    document = documents_host.get(tenant_id, doc_id)
    ops = []
    for block in document["blocks"]:
        source = block.get("source")
        if block["type"] != "table" or not source:
            continue
        try:
            rows, _, _ = sheets_host.range_table(tenant_id, source["wb_id"], source["sheet_id"], source["range"])
        except (sheets_host.WorkbookNotFound, ValueError):
            continue  # the workbook or sheet is gone: the table keeps what it shows
        rows, _ = _linked_rows(tenant_id, rows)
        if rows != block["rows"]:
            ops.append({"op": "update_block", "block_id": block["block_id"], "fields": {"rows": rows}})
    if ops:
        document = documents_host.apply(tenant_id, doc_id, ops, actor, document["version"])
    return {**document, "refreshed": len(ops)}


def open_in(tenant_id: str, item_id: str, app: str, actor: str) -> dict:
    """Open any item in an app: as it is when it belongs there, else converted into a new native item."""
    kind, ident = _split(item_id)
    entry = item(tenant_id, item_id)
    title = Path(entry["name"]).stem if kind == "file" else entry["name"]
    if APPS.get(kind) == app:
        return {"app": app, "id": ident, "item_id": item_id, "created": False}
    suffix = f".{entry['extension']}" if kind == "file" else ""
    created: str | None = None
    report: list[str] = []
    if kind == "file":
        blob = _data_path(tenant_id, item_id).with_name("blob")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / f"source{suffix}"
            shutil.copyfile(blob, source)
            if app == "documents" and suffix in (".docx", ".dotx"):
                made = documents_host.import_file(tenant_id, source, title, actor)
                created, report = f"doc:{made['doc_id']}", made["report"]
            elif app == "documents" and suffix in (".md", ".txt"):
                made = documents_host.create(tenant_id, title, actor)
                text = source.read_text(encoding="utf-8", errors="replace")[:400_000]
                if text.strip():
                    documents_host.apply(tenant_id, made["doc_id"], [{"op": "add_markdown", "markdown": text}], actor)
                created = f"doc:{made['doc_id']}"
            elif app == "sheets" and suffix in (".xlsx", ".xlsm", ".csv", ".tsv"):
                made = sheets_host.import_file(tenant_id, source, title, actor,
                                               "xlsx" if suffix in (".xlsx", ".xlsm") else "csv")
                created, report = f"wb:{made['wb_id']}", made["report"]
            elif app == "slides" and suffix in (".pptx", ".potx"):
                made = slides_host.import_file(tenant_id, source, title, actor)
                created, report = f"deck:{made['deck_id']}", made["report"]
    elif kind == "doc" and app == "sheets":
        model = sheets_host.engine(tenant_id)
        tables = [b for b in documents_host.get(tenant_id, ident)["blocks"] if b["type"] == "table"]
        if not tables:
            raise OfficeError("the document has no tables")
        workbook = model.new_workbook(title[:200])
        workbook["sheets"] = []
        for number, table in enumerate(tables[:20], 1):
            sheet = model.new_sheet(f"Table {number}")
            plain = documents_host.engine(tenant_id, "inline").plain
            rows = [["'" + c if c.startswith(("=", "'")) else c for c in map(plain, row)] for row in table["rows"]]
            model._rows(sheet, "A1", rows, actor, model._Guard(actor, False))
            sheet["freeze"] = 1 if table.get("header") else 0
            workbook["sheets"].append(sheet)
        created = f"wb:{sheets_host.add_workbook(tenant_id, workbook, actor)['wb_id']}"
    if app == "paint" and (kind in ("file", "wb")):
        with tempfile.TemporaryDirectory() as tmp:
            charts = []
            if kind == "wb":
                charts = [c for s in sheets_host.load(tenant_id, ident)["sheets"] for c in s["charts"]]
            picture = _picture_of(tenant_id, item_id, Path(tmp), sheet=None, area=None,
                                  chart_id=charts[0]["chart_id"] if charts else None)
            created = f"drawing:{_new_drawing(tenant_id, picture, title, actor)}"
    if created is None:
        raise OfficeError(f"{entry['name']} cannot be opened in {app.capitalize()}")
    audit.emit("office.item_copied", tenant_id=tenant_id, item_id=created, source_id=item_id, added_by=actor)
    if entry["folder"]:
        with index.changing(tenant_id) as data:
            data["items"].setdefault(created, {})["folder"] = entry["folder"]
    return {"app": app, "id": created.split(":", 1)[1], "item_id": created, "created": True, "report": report}


def _new_drawing(tenant_id: str, picture: Path, title: str, actor: str) -> str:
    canvas = canvas_storage.create_canvas(tenant_id, *PAINT, title=title[:200], added_by=actor)
    asset = canvas_storage.save_asset(tenant_id, *PAINT, canvas.canvas_id, data=picture.read_bytes(),
                                      ext=picture.suffix.lstrip("."), added_by=actor)
    w, h = _size(picture, 940, 580)
    layer = Layer.from_input({"layer_id": uuid.uuid4().hex[:12], "type": "image", "asset_ref": asset,
                              "x": round((960 - w) / 2, 1), "y": round((600 - h) / 2, 1), "w": w, "h": h},
                             added_by=actor)
    canvas_storage.append_op(tenant_id, *PAINT, canvas.canvas_id, op="add_layer", layer=layer, added_by=actor,
                             base_version=0, rebase=True)
    return canvas.canvas_id
