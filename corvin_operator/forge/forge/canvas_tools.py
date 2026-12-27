"""The agent's two canvas tools, built into the forge MCP server (ADR-2371, ADR-2372).

Until 2026-12-27 both were forged tools: they lived only in one machine's forge store, so on any
other installation the canvas opened and the agent had nothing to draw with. They need no sandbox
either - neither runs supplied code; each validates its arguments and hands them to
``canvas_write_back``, which confines the target to this tenant's own canvas tree and audits.

The names stay those of the forged tools (the canvas hint in the chats names them). The server lists
these and skips a forged copy of the same name, so an old copy in a store cannot shadow them.
"""
from __future__ import annotations

import uuid
from typing import Any

from . import canvas_write_back

CANVAS_DRAW = canvas_write_back.CANVAS_DRAW
CANVAS_IMPORT_IMAGE = canvas_write_back.CANVAS_IMPORT_IMAGE

_OPS = ("add_stroke_layer", "add_text_layer", "add_image_layer", "merge_layers", "remove_layers", "update_layer")

DESCRIPTORS: list[dict[str, Any]] = [
    {
        "name": CANVAS_DRAW,
        "description": (
            "Draw on the shared canvas the person has open (960x600, origin top left, white). One call = one op, "
            "broadcast live; make several small calls so the person sees the picture build up. Ops: "
            "add_stroke_layer {layer_id,type:\"stroke_group\",group,strokes:[{points:[[x,y],...],color,width,"
            "shape?:rect|round-rect|diamond|ellipse|triangle|star|hexagon|line|arrow (a shape uses two opposite corner "
            "points of its box; triangle points upward; arrow points at the second point; without shape the points are "
            "a freehand path, which fill closes),fill?:true,fill_color?,dash?:solid|dashed|dotted,opacity?:0..1,"
            "shadow?:{color,blur,dx,dy}}],opacity?,shadow?} | "
            "add_text_layer {layer_id,type:\"text\",group,x,y (top-left corner of the block),text (\\n for lines),font?,"
            "style?:{size,bold,italic,align,color}} | "
            "add_image_layer {layer_id,type:\"image\",group,asset_ref,x,y} (import the asset first; shown at its own size, change w/h with update_layer) | "
            "merge_layers {layer_id:<new>,source_ids:[...],group} (stroke layers only) | remove_layers {source_ids:[...]} | "
            "update_layer {layer_id, any of group,opacity,shadow,style,text,font,x,y,w,h}. "
            "Give every layer of one turn or task the same group. layer_id must be new and unique for each add and merge. "
            "Adds, and changes to layers YOU added, apply to the current canvas, so pass the base_version you know; changing "
            "a layer the person drew needs the exact current version (scene.json next to inbox_path). ok:true means queued "
            "and format-checked; it is applied while the person has the canvas open."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "inbox_path": {"type": "string", "description": "The inbox_path from the [Canvas open: ...] hint."},
                "op": {"type": "string", "enum": list(_OPS)},
                "base_version": {"type": "integer", "description": "Canvas version from the hint."},
                "layer": {"type": "object", "description": "Op payload, see the tool description."},
            },
            "required": ["inbox_path", "op", "base_version", "layer"],
        },
    },
    {
        "name": CANVAS_IMPORT_IMAGE,
        "description": (
            "Copy an image (one you just generated, or one already on a canvas) into a canvas's assets directory, so an "
            "add_image_layer op can reference it. dest_asset_path is <directory of inbox_path>/assets/<new uuid hex>.<png|jpg|webp>; "
            "the asset_ref for the layer is that file name without its extension and is returned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_image_path": {"type": "string", "description": "The PNG, JPEG or WebP to import."},
                "dest_asset_path": {"type": "string", "description": "Destination under the canvas's assets/ directory."},
            },
            "required": ["source_image_path", "dest_asset_path"],
        },
    },
]

NAMES = frozenset(d["name"] for d in DESCRIPTORS)


def call(name: str, tenant_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run one canvas tool. Raises ``canvas_write_back.PrivilegedWriteError`` with a message for the agent."""
    data: dict[str, Any] = {}
    if name == CANVAS_DRAW:
        data["record"] = {
            "op": args.get("op"),
            "base_version": args.get("base_version"),
            "layer": args.get("layer"),
            # The console applies the op to the current document when it cannot overwrite the person's
            # work (an append, or a change to the agent's own layers); replay-safe there.
            "rebase": True,
            # Two identical requests are two ops; one delivered twice is one.
            "op_id": uuid.uuid4().hex,
        }
    canvas_write_back.apply_privileged_write(name, tenant_id, args, data)
    if name == CANVAS_IMPORT_IMAGE:
        file_name = str(args["dest_asset_path"]).replace("\\", "/").rsplit("/", 1)[-1]
        return {"ok": True, "asset_ref": file_name.split(".", 1)[0]}
    return {"ok": True, "queued": args.get("op")}
