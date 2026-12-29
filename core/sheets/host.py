"""Workbooks of one tenant under ``<tenant_home>/office/sheets/<wb_id>/``, changed only through audited calls."""
from __future__ import annotations

import datetime
import importlib
import importlib.util
import json
import re
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

from core.office import index, paths

from . import audit

PLUGIN_ID = "sheets"
_PACKAGE = "corvin_sheets_plugin"
_WB_ID = re.compile(r"[0-9a-f]{12}")
_lock = threading.Lock()
_computed: dict[tuple, dict] = {}  # the values of the few workbooks that are open


class SheetsUnavailable(RuntimeError):
    """The plugin is not enabled for this tenant, or its source is not reachable."""


class WorkbookNotFound(LookupError):
    pass


def enabled(tenant_id: str) -> bool:
    from core.documents import host as documents_host

    try:
        documents_host._plugins_on_path()
        from corvin_plugins.state import TenantRegistry

        record = TenantRegistry.load(tenant_id=tenant_id).records.get(PLUGIN_ID)
        return bool(record is not None and record.enabled)
    except Exception:  # noqa: BLE001
        return False


def plugin_source() -> Path:
    from core.documents import host as documents_host

    documents_host._plugins_on_path()
    from corvin_plugins import bootstrap

    return bootstrap._marketplace_root() / "media" / "sheets" / "src" / "sheets"


def engine(tenant_id: str, module: str = "model") -> Any:
    if not enabled(tenant_id):
        raise SheetsUnavailable("the Sheets plugin is not installed and enabled")
    with _lock:
        source = plugin_source()
        if not (source / "model.py").is_file():
            raise SheetsUnavailable("the Sheets plugin source is not reachable")
        stamp = (str(source), max(p.stat().st_mtime_ns for p in source.glob("*.py")))
        package = sys.modules.get(_PACKAGE)
        if package is None or package._loaded_stamp != stamp:
            for name in [n for n in sys.modules if n == _PACKAGE or n.startswith(_PACKAGE + ".")]:
                del sys.modules[name]
            spec = importlib.util.spec_from_file_location(
                _PACKAGE, source / "__init__.py", submodule_search_locations=[str(source)])
            package = importlib.util.module_from_spec(spec)
            sys.modules[_PACKAGE] = package
            spec.loader.exec_module(package)
            package._loaded_stamp = stamp
        return importlib.import_module(f"{_PACKAGE}.{module}")


def root(tenant_id: str) -> Path:
    return paths.store(tenant_id, "sheets")


def workbook_path(tenant_id: str, wb_id: str) -> Path:
    path = root(tenant_id) / (wb_id or "") / "workbook.json"
    if not _WB_ID.fullmatch(wb_id or "") or not path.is_file():
        raise WorkbookNotFound(wb_id)
    return path


def list_workbooks(tenant_id: str) -> list[dict]:
    engine(tenant_id)
    hidden = index.trashed(tenant_id)
    out = []
    for path in root(tenant_id).glob("*/workbook.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if f"wb:{data['wb_id']}" in hidden:
                continue
            out.append({"wb_id": data["wb_id"], "title": data["title"], "version": data["version"],
                        "sheet_count": len(data["sheets"]), "updated_at": path.stat().st_mtime})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda d: d["updated_at"], reverse=True)


def templates(tenant_id: str) -> list[dict]:
    return [{"id": k, "label": v["label"]} for k, v in engine(tenant_id, "templates").TEMPLATES.items()]


def load(tenant_id: str, wb_id: str) -> dict:
    return engine(tenant_id).load(workbook_path(tenant_id, wb_id))


def get(tenant_id: str, wb_id: str) -> dict:
    model = engine(tenant_id)
    path = workbook_path(tenant_id, wb_id)
    # An open page asks every two seconds: an unchanged workbook is computed once (a day, because of TODAY()).
    key = (str(path), path.stat().st_mtime_ns, datetime.date.today(), id(model))
    workbook = model.load(path)
    values = _computed.get(key)
    if values is None:
        values = model.calculate(workbook)
        with _lock:
            for old in [k for k in _computed if k[0] == key[0]] + list(_computed)[:-7]:
                _computed.pop(old, None)
            _computed[key] = values
    return {**model.view(workbook, values), **model.stats(workbook), "warnings": model.warnings(workbook, values),
            "can_undo": any(path.with_name("history").glob("*.json")),
            "can_redo": any(path.with_name("redo").glob("*.json"))}


def store_new(tenant_id: str, workbook: dict) -> Path:
    folder = root(tenant_id) / workbook["wb_id"]
    folder.mkdir(parents=True, mode=0o700)
    path = folder / "workbook.json"
    engine(tenant_id).save(path, workbook)
    return path


def create(tenant_id: str, title: str, actor: str, template: str = "blank", lang: str = "en") -> dict:
    model = engine(tenant_id)
    ops = engine(tenant_id, "templates").ops(template, lang)
    workbook = model.new_workbook(title)
    audit.emit("sheets.workbook_created", tenant_id=tenant_id, wb_id=workbook["wb_id"], added_by=actor)
    path = store_new(tenant_id, workbook)
    if ops:
        model.apply(path, ops, actor, 0)
    return get(tenant_id, workbook["wb_id"])


def add_workbook(tenant_id: str, workbook: dict, actor: str) -> dict:
    """A workbook built from something else (an import, a document's tables)."""
    audit.emit("sheets.workbook_imported", tenant_id=tenant_id, wb_id=workbook["wb_id"], added_by=actor)
    store_new(tenant_id, workbook)
    return get(tenant_id, workbook["wb_id"])


def import_file(tenant_id: str, source: Path, title: str, actor: str, kind: str) -> dict:
    """From ``.xlsx``/``.xlsm`` (kind "xlsx") or ``.csv``/``.tsv`` (kind "csv"); ``report``: what was left out."""
    files = engine(tenant_id, "files")
    workbook, report = (files.import_xlsx if kind == "xlsx" else files.import_csv)(source, title)
    return {**add_workbook(tenant_id, workbook, actor), "report": report}


def delete(tenant_id: str, wb_id: str, actor: str) -> None:
    folder = workbook_path(tenant_id, wb_id).parent
    audit.emit("sheets.workbook_deleted", tenant_id=tenant_id, wb_id=wb_id, added_by=actor)
    shutil.rmtree(folder)


def apply(tenant_id: str, wb_id: str, ops: list, actor: str, base_version: int | None = None) -> dict:
    model = engine(tenant_id)
    path = workbook_path(tenant_id, wb_id)
    who = {"tenant_id": tenant_id, "wb_id": wb_id, "added_by": actor}
    try:
        model.apply(path, ops, actor, base_version,
                    before_commit=lambda d: audit.emit("sheets.ops_applied", version=d["version"],
                                                       op_count=len(ops), **who))
    except model.WorkbookError:
        audit.emit("sheets.op_refused", **who)
        raise
    return get(tenant_id, wb_id)


def undo(tenant_id: str, wb_id: str, actor: str, *, redo: bool = False) -> dict:
    model = engine(tenant_id)
    step, event = (model.redo, "sheets.redone") if redo else (model.undo, "sheets.undone")
    step(workbook_path(tenant_id, wb_id), before_commit=lambda d: audit.emit(
        event, tenant_id=tenant_id, wb_id=wb_id, added_by=actor, version=d["version"]))
    return get(tenant_id, wb_id)


def export(tenant_id: str, wb_id: str, out_dir: Path, fmt: str, actor: str,
           sheet: str | None = None) -> tuple[Path, dict]:
    workbook = load(tenant_id, wb_id)
    if fmt not in ("xlsx", "csv"):
        raise ValueError("format must be xlsx or csv")
    files = engine(tenant_id, "files")
    out = out_dir / f"workbook.{fmt}"
    result = (files.export_xlsx(workbook, out) if fmt == "xlsx" else files.export_csv(workbook, out, sheet))
    audit.emit("sheets.exported", tenant_id=tenant_id, wb_id=wb_id, added_by=actor, format=fmt,
               sha256=result["sha256"], bytes=result["bytes"], sheet_count=result["sheets"])
    return out, workbook


def chart_png(tenant_id: str, wb_id: str, chart_id: str) -> bytes:
    return engine(tenant_id, "charts").chart_png(load(tenant_id, wb_id), chart_id)


def range_table(tenant_id: str, wb_id: str, sheet: str | None, area: str | None) -> tuple[list[list[str]], str, str]:
    """``(rows, sheet_id, range)`` of the shown texts."""
    model = engine(tenant_id)
    workbook = load(tenant_id, wb_id)
    found = model.find_sheet(workbook, sheet)
    if not area:
        rows, columns = model.used(found)
        if not rows:
            raise model.WorkbookError("the sheet is empty")
        from_fx = engine(tenant_id, "formulas")
        area = f"A1:{from_fx.cell_name(rows, columns)}"
    return model.table(workbook, found["sheet_id"], area), found["sheet_id"], area.upper()


def table_png(tenant_id: str, rows: list[list[str]]) -> bytes:
    return engine(tenant_id, "charts").table_png(rows)
