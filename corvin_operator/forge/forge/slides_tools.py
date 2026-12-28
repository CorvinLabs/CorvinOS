"""Built-in agent tool for the Slides panel (Marketplace plugin ``slides``, core/slides).

Runs in the trusted MCP server process. It reads and edits decks only; files an op names must lie inside
this tenant's home, so a deck can never pull in a file from elsewhere on the machine.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SLIDES_DECK = "assistant.slides_deck"
NAMES = frozenset({SLIDES_DECK})

DESCRIPTORS = [{
    "name": SLIDES_DECK,
    "description": (
        "Build and edit a slide deck together with the person (Slides panel; exported there as a real .pptx). "
        "action: list | create (title) | show (deck_id) | apply (deck_id, ops, base_version from show).\n"
        "Slide is 960x540. ops: {op:add_slide,slide_id?,after?,title,notes}, update_slide {slide_id,title?,notes?}, "
        "remove_slide, duplicate_slide, move_slide {slide_id,index}, set_theme {theme: light|dark|paper}, "
        "set_narration {slide_id,file}, add_element {slide_id,element}, "
        "update_element {element_id,fields}, remove_element {element_id}. element: {type,x,y,w,h,...}: "
        "text(text,size,bullets,bold,color), shape(shape: rect|round-rect|diamond|ellipse|triangle|star|hexagon|"
        "line|arrow; text,fill), image|audio|video(file: a path inside your workspace), drawing(file: a Paint "
        "scene.json). All ops apply or none. Changing what the person made needs the current base_version. "
        "A slide with narration gets a start/stop button bottom right: keep the area x>684, y>444 free."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "create", "show", "apply"]},
            "deck_id": {"type": "string"},
            "title": {"type": "string"},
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
    from core.slides import host

    return host


def _confine(tenant_id: str, ops: list) -> None:
    from core.paths.tenant import tenant_home

    home = tenant_home(tenant_id).resolve()
    for op in ops:
        element = op.get("element") if isinstance(op, dict) else None
        for holder in (op, element):
            for key in ("file", "poster"):
                if isinstance(holder, dict) and key in holder:
                    target = Path(str(holder[key])).resolve()
                    if home not in target.parents:
                        raise ValueError(f"{key} must be a file inside your workspace")
                    holder[key] = str(target)


def call(tenant_id: str, args: dict[str, Any]) -> dict[str, Any]:
    host = _host()
    action, deck_id = args.get("action"), str(args.get("deck_id") or "")
    try:
        if action == "list":
            return {"decks": host.list_decks(tenant_id)}
        if action == "create":
            return host.create(tenant_id, str(args.get("title") or ""), "agent")
        if action == "show":
            deck = host.get(tenant_id, deck_id)
            for slide in deck["slides"]:
                for element in slide["elements"]:
                    element.pop("layers", None)
            return deck
        if action == "apply":
            ops = args.get("ops")
            if not isinstance(ops, list):
                raise ValueError("apply needs ops")
            _confine(tenant_id, ops)
            deck = host.apply(tenant_id, deck_id, ops, "agent", args.get("base_version"))
            return {"ok": True, "version": deck["version"], "warnings": deck["warnings"],
                    "slide_ids": [s["slide_id"] for s in deck["slides"]]}
        raise ValueError("action must be list, create, show or apply")
    except host.DeckNotFound:
        raise ValueError(f"no deck {deck_id}") from None
