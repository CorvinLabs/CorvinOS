"""Built-in agent tools of the office suite: ``assistant.sheet`` (spreadsheets) and ``assistant.files`` (storage).

Runs in the trusted MCP server process. Files an op names must lie inside this tenant's home. Neither tool
deletes anything for good: the agent can only move items to the trash.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SHEET = "assistant.sheet"
FILES = "assistant.files"
NAMES = frozenset({SHEET, FILES})

DESCRIPTORS = [{
    "name": SHEET,
    "description": (
        "Build and edit a spreadsheet together with the person (Sheets panel; downloadable as .xlsx or .csv). "
        "action: list | create (title, template: blank|budget|invoice|tasks, lang: de|en) | show (wb_id) | "
        "apply (wb_id, ops, base_version from show) | export (wb_id, format: xlsx|csv) | import (file inside your "
        "workspace: .xlsx or .csv).\nops (sheet = id or name, default first): {op:set_rows,sheet?,at:'A1',rows:[[...]]} "
        "(best way to write a table; '=...' is a formula), set_cells {cells:{A1:value|'=SUM(B2:B9)'}}, clear {range}, "
        "set_style {range,style:{bold,italic,color:'#rrggbb',fill,align,format:general|number|integer|currency|percent|date|datetime|time,"
        "symbol:'€'|'$'|'£'}}, "
        "set_width {column,width}, freeze {rows}, insert_rows|delete_rows|insert_cols|delete_cols {at,count?}, "
        "sort {range,column,descending?}, add_sheet {name}, rename_sheet {sheet,name}, delete_sheet, duplicate_sheet, "
        "add_chart {sheet?,type:bar|line|pie,range,title} (first row = series names, first column = labels), "
        "update_chart/remove_chart {chart_id}, set_title {title}. All ops apply or none; changing what the person "
        "wrote needs the current base_version."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "create", "show", "apply", "export", "import"]},
            "wb_id": {"type": "string"}, "title": {"type": "string"}, "template": {"type": "string"},
            "lang": {"type": "string", "enum": ["de", "en"]}, "format": {"type": "string", "enum": ["xlsx", "csv"]},
            "file": {"type": "string"}, "ops": {"type": "array", "items": {"type": "object"}},
            "base_version": {"type": "integer"},
        },
        "required": ["action"],
    },
}, {
    "name": FILES,
    "description": (
        "The office storage that Documents, Sheets, Slides and Paint share. Items: doc:<id>, deck:<id>, wb:<id>, "
        "file:<id> (uploads), drawing:<id> (Paint). action: list (q?, kind?) | move (item, folder) | new_folder "
        "(name) | trash (item) | add (file inside your workspace) | open_in (item, app: documents|sheets|slides|"
        "paint; converts, e.g. a .csv upload into a workbook or a document's tables into Sheets) | insert (source, "
        "target: doc: or deck:, sheet?, range?, chart_id?, slide_id?, as_picture?): a sheet range into a document "
        "becomes a linked table, charts, drawings and pictures become pictures | refresh (item: doc:) re-reads the "
        "linked tables."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["list", "move", "new_folder", "trash", "add", "open_in", "insert", "refresh"]},
            "item": {"type": "string"}, "folder": {"type": "string"}, "name": {"type": "string"},
            "q": {"type": "string"}, "kind": {"type": "string"}, "file": {"type": "string"},
            "app": {"type": "string"}, "source": {"type": "string"}, "target": {"type": "string"},
            "sheet": {"type": "string"}, "range": {"type": "string"}, "chart_id": {"type": "string"},
            "slide_id": {"type": "string"}, "as_picture": {"type": "boolean"},
        },
        "required": ["action"],
    },
}]


def _repo() -> None:
    repo = str(Path(__file__).resolve().parents[3])
    if repo not in sys.path:
        sys.path.insert(0, repo)  # this checkout's core, not another one an editable install points at


#: Where a person's and the agent's own files are. Not the tenant's settings, keys, logs or learned data.
_WORK_DIRS = ("sessions", "office", "canvases", "projects")


def _confined(tenant_id: str, value: Any) -> Path:
    from core.paths.tenant import tenant_home

    home = tenant_home(tenant_id).resolve()
    target = Path(str(value or "")).resolve()
    if not any(home / name in target.parents for name in _WORK_DIRS) or not target.is_file():
        raise ValueError("file must be a file inside your workspace")
    if any(part.startswith(".") for part in target.relative_to(home).parts):
        raise ValueError("hidden files stay where they are")
    return target


def _brief(workbook: dict) -> dict:
    return {"ok": True, "wb_id": workbook["wb_id"], "title": workbook["title"], "version": workbook["version"],
            "sheets": [{"sheet_id": s["sheet_id"], "name": s["name"],
                        "charts": [c["chart_id"] for c in s["charts"]]} for s in workbook["sheets"]],
            "warnings": workbook["warnings"]}


def _sheet(tenant_id: str, args: dict) -> dict:
    from core.sheets import host

    action, wb_id = args.get("action"), str(args.get("wb_id") or "")
    try:
        if action == "list":
            return {"workbooks": host.list_workbooks(tenant_id), "templates": host.templates(tenant_id)}
        if action == "create":
            return _brief(host.create(tenant_id, str(args.get("title") or ""), "agent",
                                      str(args.get("template") or "blank"), str(args.get("lang") or "en")))
        if action == "show":
            workbook = host.get(tenant_id, wb_id)
            for sheet in workbook["sheets"]:  # compact: what a cell shows, and its formula
                sheet["cells"] = {k: ({"text": v.get("text", ""), "formula": "=" + v["f"]} if "f" in v
                                      else v.get("text", "")) for k, v in sheet["cells"].items()}
            return workbook
        if action == "apply":
            ops = args.get("ops")
            if not isinstance(ops, list):
                raise ValueError("apply needs ops")
            return _brief(host.apply(tenant_id, wb_id, ops, "agent", args.get("base_version")))
        if action == "export":
            folder = host.workbook_path(tenant_id, wb_id).with_name("exports")
            folder.mkdir(exist_ok=True)
            out, workbook = host.export(tenant_id, wb_id, folder, str(args.get("format") or "xlsx"), "agent")
            return {"ok": True, "file": str(out), "title": workbook["title"]}
        if action == "import":
            source = _confined(tenant_id, args.get("file"))
            suffix = source.suffix.lower()
            if suffix not in (".xlsx", ".xlsm", ".csv", ".tsv"):
                raise ValueError("import takes an .xlsx, .xlsm, .csv or .tsv file")
            kind = "xlsx" if suffix in (".xlsx", ".xlsm") else "csv"
            workbook = host.import_file(tenant_id, source, str(args.get("title") or source.stem), "agent", kind)
            return {**_brief(workbook), "not_taken_over": workbook["report"]}
        raise ValueError("action must be list, create, show, apply, export or import")
    except host.WorkbookNotFound:
        raise ValueError(f"no workbook {wb_id}") from None


def _files(tenant_id: str, args: dict) -> dict:
    from core.office import service

    action, item = args.get("action"), str(args.get("item") or "")
    try:
        if action == "list":
            listing = service.listing(tenant_id, view="all", query=str(args.get("q") or ""),
                                      kind=str(args.get("kind") or ""))
            return {"items": [{k: e[k] for k in ("id", "name", "extension", "folder")} for e in listing["items"][:200]],
                    "folders": listing["folders"]}
        if action == "move":
            service.move(tenant_id, item, str(args.get("folder") or "") or None, "agent")
            return {"ok": True}
        if action == "new_folder":
            return service.create_folder(tenant_id, str(args.get("name") or ""), str(args.get("folder") or "") or None,
                                         "agent")
        if action == "trash":
            service.trash(tenant_id, item, "agent")
            return {"ok": True, "note": "in the trash; the person can restore it"}
        if action == "add":
            source = _confined(tenant_id, args.get("file"))
            return service.add_file(tenant_id, source, str(args.get("name") or source.name), "agent",
                                    str(args.get("folder") or "") or None)
        if action == "open_in":
            return service.open_in(tenant_id, item, str(args.get("app") or ""), "agent")
        if action == "insert":
            done = service.insert(tenant_id, str(args.get("source") or ""), str(args.get("target") or ""), "agent",
                                  sheet=args.get("sheet"), area=args.get("range"), chart_id=args.get("chart_id"),
                                  slide_id=args.get("slide_id"), as_picture=bool(args.get("as_picture")))
            return {"ok": True, **({"note": done["note"]} if done.get("note") else {})}
        if action == "refresh":
            document = service.refresh_links(tenant_id, item.partition(":")[2], "agent")
            return {"ok": True, "refreshed": document["refreshed"]}
        raise ValueError("unknown action")
    except LookupError as exc:
        raise ValueError(f"not found: {exc}") from None


def call(tenant_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    _repo()
    return _sheet(tenant_id, args) if name == SHEET else _files(tenant_id, args)
