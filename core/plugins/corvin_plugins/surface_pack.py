"""``corvin.surface`` v1: a data-only file to share a Corvin IDE window (ADR-2366, CONCEPT-0152 Amendment 1; T-0659).

One JSON file (``*.corvin-surface.json``) holding an ``ide_surface`` declaration (ADR-2365) plus requirements,
provenance and an integrity hash. It never carries code: the content is a closed ``spec`` or the name of a host tool,
actions are ``chat_prompt``/``none``, ``frame`` is refused, IDE actions stop at read/layout.

* ``check(raw)`` -> ``(doc, errors, sha256)``: every error at once; nothing is repaired.
* ``record_from_pack(doc)`` -> the ``PluginRecord`` an import installs (type ``surface``, origin ``community``).
* ``export(record)`` -> the canonical file of an installed window (no settings, grades, tenant data).

``integrity.sha256`` is computed over the canonical JSON of the file WITHOUT its ``integrity`` block: it detects a
damaged or edited file, it does not prove who made it (signatures are an open question in CONCEPT-0152).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import ide_surface as _ide_surface

FORMAT = "corvin.surface"
VERSION = 1
MAX_BYTES = 256 * 1024
FILE_SUFFIX = ".corvin-surface.json"
_TOP = {"format", "version", "surface", "skills", "requires", "provenance", "integrity"}
_ID = re.compile(r"[a-z][a-z0-9_-]{1,47}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_SPDX = re.compile(r"[A-Za-z0-9.+-]{2,40}")
_SHA = re.compile(r"[0-9a-f]{64}")
HOST_TOOL_VERSIONS = {"sketch": 2}


def canonical(doc: Dict[str, Any]) -> bytes:
    """The file's bytes for hashing and export: sorted keys, no insignificant whitespace, UTF-8."""
    body = {k: v for k, v in doc.items() if k != "integrity"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(doc: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical(doc)).hexdigest()


def _version_ok(spec: Any, have: int) -> bool:
    m = re.fullmatch(r">=\s*(\d{1,3})", spec) if isinstance(spec, str) else None
    return bool(m) and have >= int(m.group(1))


def check(raw: Any) -> Tuple[Optional[Dict[str, Any]], List[str], Optional[str]]:
    """``(document, [], sha256)`` for a valid file, ``(None, [every error], sha256-or-None)`` otherwise."""
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_BYTES:
            return None, [f"the file is larger than {MAX_BYTES} bytes"], None
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, ["the file is not UTF-8"], None
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > MAX_BYTES:
            return None, [f"the file is larger than {MAX_BYTES} bytes"], None
        try:
            raw = json.loads(raw)
        except ValueError as e:
            return None, [f"the file is not JSON: {e}"], None
    if not isinstance(raw, dict):
        return None, ["the file must be a JSON object"], None
    if len(json.dumps(raw, ensure_ascii=False).encode("utf-8")) > MAX_BYTES:
        return None, [f"the file is larger than {MAX_BYTES} bytes"], None
    errs: List[str] = []
    extra = sorted(set(raw) - _TOP)
    if extra:
        errs.append(f"unknown field(s) {extra}")
    if raw.get("format") != FORMAT:
        errs.append(f'format must be "{FORMAT}"')
    if raw.get("version") != VERSION:
        errs.append(f"version must be {VERSION}")
    sha = digest(raw)
    integ = raw.get("integrity")
    if not isinstance(integ, dict) or set(integ) != {"sha256"} or not isinstance(integ.get("sha256"), str) \
            or not _SHA.fullmatch(integ["sha256"]):
        errs.append("integrity must be {sha256: <64 hex>}")
    elif integ["sha256"] != sha:
        errs.append("integrity.sha256 does not match the file's content (damaged or edited)")
    if raw.get("skills"):
        # ADR-2366 allows bundled SkillForge skills; v1 of the importer does not install them yet (T-0659 Notes),
        # and a file is refused rather than imported with part of its content silently left out.
        errs.append("skills: bundled skills are not supported by this importer yet")
    surface = raw.get("surface")
    norm_surface = None
    if not isinstance(surface, dict):
        errs.append("surface must be an object")
    else:
        sid = surface.get("id")
        if not isinstance(sid, str) or not _ID.fullmatch(sid):
            errs.append("surface.id must be a lower-case id ([a-z][a-z0-9_-], 2-48)")
        decl = {k: v for k, v in surface.items() if k != "id"}
        loop = decl.get("learning_loop")
        norm, serrs = _ide_surface.validate(decl, origin="community", loop_ids=[loop] if isinstance(loop, str) else [])
        errs += [f"surface: {e}" for e in serrs]
        if norm is not None:
            norm_surface = {"id": sid, **norm}
    req = raw.get("requires") or {}
    if not isinstance(req, dict) or set(req) - {"host_protocol", "tools"}:
        errs.append("requires must be {host_protocol?, tools?}")
        req = {}
    if "host_protocol" in req and not _version_ok(req["host_protocol"], _ide_surface.PROTOCOL):
        errs.append(f"requires.host_protocol {req['host_protocol']!r} is not met by protocol {_ide_surface.PROTOCOL}")
    tools = req.get("tools") or []
    if not isinstance(tools, list):
        errs.append("requires.tools must be a list")
        tools = []
    for k, t in enumerate(tools):
        if not isinstance(t, dict) or set(t) - {"name", "version"} or t.get("name") not in HOST_TOOL_VERSIONS:
            errs.append(f"requires.tools[{k}] must name a host tool ({', '.join(HOST_TOOL_VERSIONS)})")
        elif "version" in t and not _version_ok(t["version"], HOST_TOOL_VERSIONS[t["name"]]):
            errs.append(f"requires.tools[{k}]: {t['name']} {t['version']} is newer than this host's version")
    prov = raw.get("provenance") or {}
    if not isinstance(prov, dict) or set(prov) - {"author", "license", "created", "source", "exported_from_version"}:
        errs.append("provenance must be {author?, license?, created?, source?, exported_from_version?}")
        prov = {}
    author = prov.get("author")
    if author is not None and (not isinstance(author, str) or len(author) > 80 or _EMAIL.search(author)):
        errs.append("provenance.author must be a display name of at most 80 characters, never an e-mail address")
    if "license" in prov and (not isinstance(prov["license"], str) or not _SPDX.fullmatch(prov["license"])):
        errs.append("provenance.license must be an SPDX identifier")
    if prov.get("source", "hand") not in ("hand", "forge"):
        errs.append("provenance.source must be hand or forge")
    if errs:
        return None, errs, sha
    doc = dict(raw)
    doc["surface"] = norm_surface
    return doc, [], sha


def plugin_id_for(doc: Dict[str, Any]) -> str:
    return f"surface-{doc['surface']['id']}"


def record_from_pack(doc: Dict[str, Any], *, plugin_id: Optional[str] = None):
    """The tenant-local plugin an imported file becomes: type ``surface``, ``community``, ``installed``, local, no
    egress, no code. A ``learning_loop`` named by the window gets a matching declared loop (it starts empty)."""
    from .manifest import BootLayer, Locality, NetworkEgress, PIIRisk, PluginOrigin, PluginRecord  # noqa: PLC0415

    surface = dict(doc["surface"])
    sid = surface.pop("id")
    pid = plugin_id or f"surface-{sid}"
    loops = []
    if surface.get("learning_loop"):
        loops = [{"id": surface["learning_loop"],
                  "description": f"Ratings of the IDE window '{surface['title']}' (a shared corvin.surface)",
                  "event_source": "SkillExecutedEvent", "feedback_types": ["outcome_feedback"],
                  "aggregation": "rolling_mean_7d", "health_threshold": None, "dormancy_alert_hours": 168,
                  "owner_skill": f"surface.{pid}"}]
    return PluginRecord(
        plugin_id=pid, version="1.0.0", display_name=surface["title"], plugin_type="surface",
        origin=PluginOrigin.COMMUNITY, boot_layer=BootLayer.INSTALLED, pii_risk=PIIRisk.LOW,
        locality=Locality.LOCAL, network_egress=NetworkEgress.NONE, egress_hosts=[],
        learning_loops=loops, ide_surface=surface,
    )


def preview(doc: Dict[str, Any], sha256: str) -> Dict[str, Any]:
    """What a person sees before installing: everything the window shows, does and asks for."""
    s = doc["surface"]
    return {
        "sha256": sha256, "id": s["id"], "plugin_id": plugin_id_for(doc), "title": s["title"],
        "places": s["places"], "content_kind": s["content"]["kind"],
        "tool": s["content"].get("tool"),
        "elements": [e["type"] for e in s["content"].get("spec", {}).get("sections", [])],
        "actions": [{"id": a["id"], "kind": a["kind"], "label": a.get("label"), "template": a.get("template"),
                     "safe": a.get("safe", False)}      # ADR-2369: shown before installing (an imported window is never pressed unasked)
                    for a in s["actions"]],
        "context": s["context"], "ide_actions": s["ide_actions"], "learning_loop": s.get("learning_loop"),
        # ADR-2367: whether Corvin may operate its fields and buttons (each change asked in VS Code), said before installing
        "agent_control": s.get("agent_control", True),
        "provenance": doc.get("provenance") or {}, "requires": doc.get("requires") or {},
    }


def export(record, *, host_version: str = "") -> Dict[str, Any]:
    """The canonical ``corvin.surface`` file of an installed window (``spec``/``tool`` only)."""
    surface = dict(record.ide_surface or {})
    if surface.get("content", {}).get("kind") not in _ide_surface.CONTENT_KINDS:
        raise ValueError("only spec and tool windows can be shared")
    sid = record.plugin_id[len("surface-"):] if record.plugin_id.startswith("surface-") else record.plugin_id
    sid = re.sub(r"[^a-z0-9_-]", "-", sid.lower())[:48]
    used = {e.get("tool") for e in surface["content"].get("spec", {}).get("sections", []) if e.get("type") == "tool"}
    if surface["content"].get("tool"):
        used.add(surface["content"]["tool"])
    tools = sorted(t for t in used if t)
    doc: Dict[str, Any] = {
        "format": FORMAT, "version": VERSION,
        "surface": {"id": sid, **surface},
        "requires": {"host_protocol": f">={_ide_surface.PROTOCOL}",
                     **({"tools": [{"name": t, "version": f">={HOST_TOOL_VERSIONS[t]}"} for t in tools if t]} if tools else {})},
        "provenance": {"source": "hand", "created": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                       **({"exported_from_version": host_version} if host_version else {})},
    }
    doc["integrity"] = {"sha256": digest(doc)}
    return doc
