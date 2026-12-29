"""Built-in agent tool for the Documents panel (Marketplace plugin ``documents``, core/documents).

Runs in the trusted MCP server process. It reads and edits documents only; files an op names must lie inside
this tenant's home, so a document can never pull in a file from elsewhere on the machine.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

DOCUMENT = "assistant.document"
NAMES = frozenset({DOCUMENT})

DESCRIPTORS = [{
    "name": DOCUMENT,
    "description": (
        "Write and edit a Word document together with the person (Documents panel; downloadable there as .docx, "
        "PDF, Markdown). action: list | create (title, template: blank|letter|minutes|report|offer, lang: de|en) "
        "| show (doc_id) | apply (doc_id, ops, base_version from show) | export (doc_id, format: docx|pdf|md).\n"
        "Best way to write: {op:add_markdown,markdown,after?} - headings, lists, tables, > quotes, ``` code, "
        "[TOC], <!-- pagebreak -->. Other ops: add_block {block, after?|index?}, update_block {block_id,fields}, "
        "convert_block {block_id,type: heading|paragraph|list,level?,ordered?,style?}, remove_block, "
        "duplicate_block, move_block {block_id,index}, replace_text {find,replace}, set_title {title}, "
        "set_settings {settings:{page:A4|Letter,orientation,margins:narrow|normal|wide,theme:corvin|plain|business,"
        "header,footer,page_numbers}}. block: heading(text,level 1-3) | paragraph(text,align,style:normal|quote) | "
        "list(items,ordered) | table(rows,header) | code(text) | page_break | toc | image(file inside your "
        "workspace,width_mm,caption) | drawing(layers,width_mm,caption): you draw it yourself on a 960x600 white "
        "sheet, layers = [{type:'stroke_group',strokes:[{points:[[x,y],[x,y]],shape?:rect|round-rect|diamond|"
        "ellipse|triangle|star|hexagon|line|arrow,color,width,fill?,fill_color?}]},{type:'text',x,y,text,"
        "style:{size,color,bold}}]; without shape the points are a freehand path. The picture is cropped to what "
        "you drew. Inline markup in any text: **bold** *italic* __underline__ [label](https://...). All ops apply "
        "or none. Changing what the person wrote needs the current base_version."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "create", "show", "apply", "export"]},
            "doc_id": {"type": "string"},
            "title": {"type": "string"},
            "template": {"type": "string"},
            "lang": {"type": "string", "enum": ["de", "en"]},
            "format": {"type": "string", "enum": ["docx", "pdf", "md"]},
            "ops": {"type": "array", "items": {"type": "object"}},
            "base_version": {"type": "integer"},
        },
        "required": ["action"],
    },
}]


def _host():
    repo = str(Path(__file__).resolve().parents[3])
    if repo not in sys.path:
        sys.path.insert(0, repo)  # this checkout's core, not another one an editable install points at
    from core.documents import host

    return host


def _confine(tenant_id: str, ops: list) -> None:
    from core.paths.tenant import tenant_home

    home = tenant_home(tenant_id).resolve()
    for op in ops:
        holders = (op, op.get("block"), op.get("fields")) if isinstance(op, dict) else ()
        for holder in holders:
            if not isinstance(holder, dict):
                continue
            holder.pop("asset", None)
            if "file" in holder:
                target = Path(str(holder["file"])).resolve()
                if home not in target.parents:
                    raise ValueError("file must be a file inside your workspace")
                holder["file"] = str(target)


def _brief(document: dict) -> dict:
    return {"ok": True, "doc_id": document["doc_id"], "title": document["title"], "version": document["version"],
            "words": document["words"], "warnings": document["warnings"],
            "block_ids": [b["block_id"] for b in document["blocks"]]}


def call(tenant_id: str, args: dict[str, Any]) -> dict[str, Any]:
    host = _host()
    action, doc_id = args.get("action"), str(args.get("doc_id") or "")
    try:
        if action == "list":
            return {"documents": host.list_documents(tenant_id), "templates": host.templates(tenant_id)}
        if action == "create":
            return _brief(host.create(tenant_id, str(args.get("title") or ""), "agent",
                                      str(args.get("template") or "blank"), str(args.get("lang") or "en")))
        if action == "show":
            document = host.get(tenant_id, doc_id)
            for block in document["blocks"]:
                block.pop("layers", None)
                block.pop("asset", None)
            return document
        if action == "apply":
            ops = args.get("ops")
            if not isinstance(ops, list):
                raise ValueError("apply needs ops")
            _confine(tenant_id, ops)
            return _brief(host.apply(tenant_id, doc_id, ops, "agent", args.get("base_version")))
        if action == "export":
            folder = host.document_path(tenant_id, doc_id).with_name("exports")
            folder.mkdir(exist_ok=True)
            out, document = host.export(tenant_id, doc_id, folder, str(args.get("format") or "docx"), "agent")
            return {"ok": True, "file": str(out), "title": document["title"]}
        raise ValueError("action must be list, create, show, apply or export")
    except host.DocumentNotFound:
        raise ValueError(f"no document {doc_id}") from None
