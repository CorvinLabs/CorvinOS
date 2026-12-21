"""``ide_surface``: a Corvin plugin's own IDE window (ADR-2365, CONCEPT-0152; T-0657).

The fourth surface a plugin declares in its manifest, next to ``console_panel`` (ADR-0561), ``learning_loops``
(ADR-0906) and ``bridge_channel`` (ADR-2333). The ide_chat extension is the one host that renders it; nothing a plugin
declares here runs in the IDE: the window is data (a closed ``spec`` vocabulary or the name of a host tool such as
``sketch``), and its actions are intents the console carries out (``routes/ide_surfaces.py``).

``validate(decl, origin=..., loop_ids=...)`` returns ``(normalised, errors)``; it names every error at once and repairs
nothing. Protocol 1 refuses ``content.kind == "frame"`` (reserved for a later decision).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

PROTOCOL = 1
PLACES = ("slot", "tab", "chat_tool")
CONTENT_KINDS = ("spec", "tool")
ACTION_KINDS = ("chat_prompt", "none")
HOST_TOOLS = ("sketch",)
CONTEXT_KEYS = ("active_file", "selection", "diagnostics")

#: ide.control actions by tier (vscode/src/ideactions.js); a declaration REQUESTS some, the person's setting decides.
IDE_ACTION_TIERS: Dict[str, str] = {
    "ide.info": "read", "editor.active": "read", "tabs.list": "read", "diagnostics": "read", "file.read": "read",
    "file.open": "layout", "view.show": "layout", "layout.sidebar": "layout", "layout.panel": "layout",
    "decision.layout": "layout", "surface.open": "layout", "surface.focus": "layout", "surface.close": "layout",
    "edit.replace": "change", "terminal.run": "danger", "command.run": "danger",
}
#: The highest ide.control tier an origin may request (CONCEPT-0152 section 4).
ORIGIN_TIERS = {"community": ("read", "layout"), "vetted": ("read", "layout", "change"),
                "builtin": ("read", "layout", "change", "danger")}

SPEC_TYPES = ("heading", "markdown", "text", "list", "table", "field", "button", "image", "status", "tool")
FIELD_INPUTS = ("text", "textarea", "number", "select")
STATUS_TONES = ("info", "ok", "warn", "error")
MAX_ELEMENTS = 50
MAX_TEXT = 4000
MAX_TEMPLATE = 4000
MAX_ACTIONS = 10
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z0-9_]{1,48})\s*\}\}")
_HTML = re.compile(r"<\s*/?\s*[a-zA-Z!]")
_DATA_IMAGE = re.compile(r"data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+")
_TOP_KEYS = {"protocol", "title", "places", "default_place", "content", "actions", "ide_actions", "context",
             "learning_loop", "agent_control"}
#: Element control by the agent (ADR-2367): every declared field/button/tool element is controllable unless its author says
#: `agent: false`; a field with `sensitive: true` is never read back to the agent; `agent_control: false` excludes the window.
_AGENT_KEYS = {"field": {"agent", "sensitive"}, "button": {"agent"}, "tool": {"agent"}}


def _text(v: Any, limit: int, where: str, errs: List[str], *, required: bool = True, html_ok: bool = False) -> Optional[str]:
    if v is None and not required:
        return None
    if not isinstance(v, str) or (required and not v.strip()):
        errs.append(f"{where} must be a non-empty text")
        return None
    if len(v) > limit:
        errs.append(f"{where} is longer than {limit} characters")
        return None
    if not html_ok and _HTML.search(v):
        errs.append(f"{where} must not contain HTML")
        return None
    return v


def _spec_element(el: Any, i: int, errs: List[str], action_ids: set, ids: set) -> Optional[Dict[str, Any]]:
    at = f"content.spec.sections[{i}]"
    if not isinstance(el, dict):
        errs.append(f"{at} must be an object")
        return None
    t = el.get("type")
    if t not in SPEC_TYPES:
        errs.append(f"{at}.type must be one of {', '.join(SPEC_TYPES)}")
        return None
    allowed = {
        "heading": {"text"}, "markdown": {"text"}, "text": {"text"}, "list": {"items"},
        "table": {"columns", "rows"}, "field": {"id", "label", "input", "options", "max_length", "placeholder"},
        "button": {"action", "label"}, "image": {"src", "alt"}, "status": {"text", "tone"}, "tool": {"tool", "id", "label"},
    }[t] | {"type"} | _AGENT_KEYS.get(t, set())
    extra = sorted(set(el) - allowed)
    if extra:
        errs.append(f"{at}: unknown field(s) {extra}")
    out: Dict[str, Any] = {"type": t}
    for flag in sorted(_AGENT_KEYS.get(t, set()) & set(el)):
        if not isinstance(el[flag], bool):
            errs.append(f"{at}.{flag} must be true or false")
        else:
            out[flag] = el[flag]
    if t in ("heading", "text"):
        out["text"] = _text(el.get("text"), 200 if t == "heading" else MAX_TEXT, f"{at}.text", errs)
    elif t == "markdown":
        out["text"] = _text(el.get("text"), MAX_TEXT, f"{at}.text", errs)   # rendered by the host's markdown renderer, raw HTML refused
    elif t == "status":
        out["text"] = _text(el.get("text"), 300, f"{at}.text", errs)
        tone = el.get("tone", "info")
        if tone not in STATUS_TONES:
            errs.append(f"{at}.tone must be one of {', '.join(STATUS_TONES)}")
        out["tone"] = tone
    elif t == "list":
        items = el.get("items")
        if not isinstance(items, list) or not items or len(items) > 50:
            errs.append(f"{at}.items must be a list of 1-50 texts")
        else:
            out["items"] = [_text(x, 300, f"{at}.items[{k}]", errs) for k, x in enumerate(items)]
    elif t == "table":
        cols, rows = el.get("columns"), el.get("rows")
        if not isinstance(cols, list) or not 1 <= len(cols) <= 8:
            errs.append(f"{at}.columns must be a list of 1-8 texts")
            cols = []
        if not isinstance(rows, list) or len(rows) > 100:
            errs.append(f"{at}.rows must be a list of at most 100 rows")
            rows = []
        out["columns"] = [_text(c, 80, f"{at}.columns[{k}]", errs) for k, c in enumerate(cols)]
        out["rows"] = []
        for r, row in enumerate(rows):
            if not isinstance(row, list) or len(row) != len(cols):
                errs.append(f"{at}.rows[{r}] must have {len(cols)} cells")
                continue
            out["rows"].append([_text(c, 300, f"{at}.rows[{r}][{k}]", errs, required=False) or "" for k, c in enumerate(row)])
    elif t == "field":
        fid = el.get("id")
        if not isinstance(fid, str) or not _ID.fullmatch(fid) or fid in ids:
            errs.append(f"{at}.id must be a unique id ([a-z0-9_-], 1-48)")
        else:
            ids.add(fid)
        out["id"] = fid
        out["label"] = _text(el.get("label"), 80, f"{at}.label", errs)
        inp = el.get("input", "text")
        if inp not in FIELD_INPUTS:
            errs.append(f"{at}.input must be one of {', '.join(FIELD_INPUTS)}")
        out["input"] = inp
        if inp == "select":
            opts = el.get("options")
            if not isinstance(opts, list) or not 1 <= len(opts) <= 30:
                errs.append(f"{at}.options must be a list of 1-30 texts")
            else:
                out["options"] = [_text(o, 80, f"{at}.options[{k}]", errs) for k, o in enumerate(opts)]
        ml = el.get("max_length", 500)
        if not isinstance(ml, int) or isinstance(ml, bool) or not 1 <= ml <= MAX_TEXT:
            errs.append(f"{at}.max_length must be an integer 1-{MAX_TEXT}")
        out["max_length"] = ml
        if "placeholder" in el:
            out["placeholder"] = _text(el.get("placeholder"), 120, f"{at}.placeholder", errs)
    elif t == "button":
        a = el.get("action")
        if a not in action_ids:
            errs.append(f"{at}.action must name a declared action")
        out["action"] = a
        out["label"] = _text(el.get("label"), 60, f"{at}.label", errs)
    elif t == "image":
        src = el.get("src")
        if not isinstance(src, str) or len(src) > 400_000 or not _DATA_IMAGE.fullmatch(src):
            errs.append(f"{at}.src must be a data:image/(png|jpeg|gif|webp);base64 URL of at most 400 KB")
        out["src"] = src
        out["alt"] = _text(el.get("alt"), 200, f"{at}.alt", errs)
    elif t == "tool":
        tool = el.get("tool")
        if tool not in HOST_TOOLS:
            errs.append(f"{at}.tool must be a host tool ({', '.join(HOST_TOOLS)})")
        out["tool"] = tool
        tid = el.get("id")
        if not isinstance(tid, str) or not _ID.fullmatch(tid) or tid in ids:
            errs.append(f"{at}.id must be a unique id ([a-z0-9_-], 1-48)")
        else:
            ids.add(tid)
        out["id"] = tid
        if "label" in el:
            out["label"] = _text(el.get("label"), 80, f"{at}.label", errs)
    return out


def _action(a: Any, i: int, errs: List[str], seen: set) -> Optional[Dict[str, Any]]:
    at = f"actions[{i}]"
    if not isinstance(a, dict):
        errs.append(f"{at} must be an object")
        return None
    extra = sorted(set(a) - {"id", "kind", "label", "template", "inputs", "safe"})
    if extra:
        errs.append(f"{at}: unknown field(s) {extra}")
    aid = a.get("id")
    if not isinstance(aid, str) or not _ID.fullmatch(aid) or aid in seen:
        errs.append(f"{at}.id must be a unique id ([a-z0-9_-], 1-48)")
    else:
        seen.add(aid)
    kind = a.get("kind")
    if kind not in ACTION_KINDS:
        errs.append(f"{at}.kind must be one of {', '.join(ACTION_KINDS)}")
    out: Dict[str, Any] = {"id": aid, "kind": kind}
    # ADR-2369 Amendment 1: the author declares the action free of effects beyond the window (no data deleted, sent or
    # changed elsewhere). Only then - or for a chat_prompt, which only fills the chat's input - may an armed autonomy
    # level `press` run it without a question, and only in a builtin/vetted window. Absent means false.
    if "safe" in a:
        if not isinstance(a["safe"], bool):
            errs.append(f"{at}.safe must be true or false")
        else:
            out["safe"] = a["safe"]
    if "label" in a:
        out["label"] = _text(a.get("label"), 60, f"{at}.label", errs)
    inputs = a.get("inputs") or {}
    if not isinstance(inputs, dict) or len(inputs) > 20:
        errs.append(f"{at}.inputs must be an object of at most 20 inputs")
        inputs = {}
    norm_inputs: Dict[str, Any] = {}
    for name, spec in inputs.items():
        if not isinstance(name, str) or not _ID.fullmatch(name):
            errs.append(f"{at}.inputs: invalid input name {name!r}")
            continue
        if not isinstance(spec, dict) or spec.get("type", "string") not in ("string", "number", "drawing") \
                or set(spec) - {"type", "max_length", "required"}:
            errs.append(f"{at}.inputs.{name} must be {{type: string|number|drawing, max_length?, required?}}")
            continue
        ml = spec.get("max_length", 500)
        if not isinstance(ml, int) or isinstance(ml, bool) or not 1 <= ml <= MAX_TEXT:
            errs.append(f"{at}.inputs.{name}.max_length must be an integer 1-{MAX_TEXT}")
        norm_inputs[name] = {"type": spec.get("type", "string"), "max_length": ml, "required": bool(spec.get("required", False))}
    out["inputs"] = norm_inputs
    if kind == "chat_prompt":
        tpl = _text(a.get("template"), MAX_TEMPLATE, f"{at}.template", errs, html_ok=True)
        out["template"] = tpl
        if tpl:
            unknown = sorted({m for m in _PLACEHOLDER.findall(tpl)} - set(norm_inputs))
            if unknown:
                errs.append(f"{at}.template names inputs that are not declared: {unknown}")
    elif "template" in a:
        errs.append(f"{at}.template is only for chat_prompt")
    return out


def validate(decl: Any, *, origin: str = "community", loop_ids: Iterable[str] = ()) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """``(normalised declaration, [])`` or ``(None, [every error])``."""
    errs: List[str] = []
    if not isinstance(decl, dict):
        return None, ["ide_surface must be an object"]
    extra = sorted(set(decl) - _TOP_KEYS)
    if extra:
        errs.append(f"unknown field(s) {extra}")
    if decl.get("protocol", PROTOCOL) != PROTOCOL:
        errs.append(f"protocol must be {PROTOCOL}")
    out: Dict[str, Any] = {"protocol": PROTOCOL, "title": _text(decl.get("title"), 40, "title", errs)}
    places = decl.get("places", ["tab"])
    if not isinstance(places, list) or not places or any(p not in PLACES for p in places) or len(set(places)) != len(places):
        errs.append(f"places must be a non-empty list of distinct {', '.join(PLACES)}")
        places = []
    out["places"] = list(places)
    dp = decl.get("default_place", places[0] if places else None)
    if dp not in places:
        errs.append("default_place must be one of the declared places")
    out["default_place"] = dp

    actions_raw = decl.get("actions") or []
    if not isinstance(actions_raw, list) or len(actions_raw) > MAX_ACTIONS:
        errs.append(f"actions must be a list of at most {MAX_ACTIONS}")
        actions_raw = []
    seen_actions: set = set()
    out["actions"] = [a for a in (_action(a, i, errs, seen_actions) for i, a in enumerate(actions_raw)) if a]

    content = decl.get("content")
    if not isinstance(content, dict):
        errs.append("content must be an object")
        content = {}
    kind = content.get("kind")
    if kind == "frame":
        errs.append("content.kind 'frame' is reserved and refused in protocol 1")
    elif kind not in CONTENT_KINDS:
        errs.append(f"content.kind must be one of {', '.join(CONTENT_KINDS)}")
    norm_content: Dict[str, Any] = {"kind": kind}
    if kind == "spec":
        if set(content) - {"kind", "spec"}:
            errs.append(f"content: unknown field(s) {sorted(set(content) - {'kind', 'spec'})}")
        spec = content.get("spec")
        sections = spec.get("sections") if isinstance(spec, dict) and set(spec) <= {"sections"} else None
        if not isinstance(sections, list) or not sections:
            errs.append("content.spec must be {sections: [...]} with at least one element")
            sections = []
        if len(sections) > MAX_ELEMENTS:
            errs.append(f"content.spec has more than {MAX_ELEMENTS} elements")
            sections = sections[:MAX_ELEMENTS]
        ids: set = set()
        norm_content["spec"] = {"sections": [e for e in (_spec_element(el, i, errs, seen_actions, ids)
                                                         for i, el in enumerate(sections)) if e]}
    elif kind == "tool":
        if set(content) - {"kind", "tool"}:
            errs.append(f"content: unknown field(s) {sorted(set(content) - {'kind', 'tool'})}")
        if content.get("tool") not in HOST_TOOLS:
            errs.append(f"content.tool must be a host tool ({', '.join(HOST_TOOLS)})")
        norm_content["tool"] = content.get("tool")
    out["content"] = norm_content

    ia = decl.get("ide_actions") or []
    allowed_tiers = ORIGIN_TIERS.get(origin, ORIGIN_TIERS["community"])
    if not isinstance(ia, list):
        errs.append("ide_actions must be a list")
        ia = []
    for name in ia:
        tier = IDE_ACTION_TIERS.get(name)
        if tier is None:
            errs.append(f"ide_actions: unknown action {name!r}")
        elif tier not in allowed_tiers:
            errs.append(f"ide_actions: {name!r} is a {tier} action; a {origin} plugin may request at most {'/'.join(allowed_tiers)}")
    out["ide_actions"] = list(dict.fromkeys(ia))
    ctx = decl.get("context") or []
    if not isinstance(ctx, list) or any(c not in CONTEXT_KEYS for c in ctx):
        errs.append(f"context must be a list of {', '.join(CONTEXT_KEYS)}")
        ctx = []
    out["context"] = list(dict.fromkeys(ctx))
    if "agent_control" in decl:
        if not isinstance(decl["agent_control"], bool):
            errs.append("agent_control must be true or false")
        else:
            out["agent_control"] = decl["agent_control"]
    loop = decl.get("learning_loop")
    if loop is not None:
        if loop not in set(loop_ids):
            errs.append("learning_loop must name one of the plugin's own learning_loops")
        out["learning_loop"] = loop
    if errs:
        return None, errs
    return out, []


def fill_template(template: str, values: Dict[str, Any], inputs: Dict[str, Any]) -> str:
    """The prompt of a ``chat_prompt`` action. A value stays inside its slot: braces, control characters and line
    breaks are neutralised, so it can neither open another placeholder nor start a new instruction line."""
    def clean(name: str) -> str:
        v = values.get(name, "")
        s = "" if v is None else str(v)
        s = re.sub(r"[\x00-\x1f\x7f]+", " ", s).replace("{", "(").replace("}", ")")
        return s[: inputs.get(name, {}).get("max_length", 500)].strip()
    return _PLACEHOLDER.sub(lambda m: clean(m.group(1)), template)
