"""``/v1/console/ide/surfaces`` - Corvin plugins' own IDE windows and their sharing (ADR-2365, ADR-2366).

A plugin declares ``ide_surface`` (``corvin_plugins.ide_surface``); the ide_chat extension is the one host that
renders it. Nothing a window does runs in the IDE: a button is an intent the host relays here, this module audits it
BEFORE acting, records a run for the window's learning loop, and answers. A window of kind ``spec``/``tool`` can be
shared as a data-only ``corvin.surface`` v1 file (``corvin_plugins.surface_pack``), imported after a preview bound to
the file's hash.

Endpoints (under ``/v1/console``):
  GET    /ide/surfaces                          the tenant's enabled windows (what the IDE host shows)
  POST   /ide/surfaces/{plugin_id}/invoke       run one declared action: audit first, learning run, result
  POST   /ide/surfaces/import                   {file, mode: preview|confirm, sha256?} - install a shared window
  GET    /ide/surfaces/{plugin_id}/export       the window as a corvin.surface v1 file

The list is DERIVED from the tenant plugin registry (records with an ``ide_surface`` that are enabled) - no second
registry to drift. The tenant always comes from the session, never from the environment (ADR-0007).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Annotated, Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from pydantic import BaseModel, Field

from .. import audit as console_audit
from ..deps import require_csrf, require_session

log = logging.getLogger("corvin.console.ide_surfaces")
router = APIRouter()

_LISTED_KEYS = ("title", "places", "default_place", "content", "context", "ide_actions", "learning_loop", "protocol",
                "agent_control")   # ADR-2367: the host needs it to refuse element control of an excluded window
#: Seconds between two runs of one action of one window: a run is a person pressing a button, not a counter that
#: would let ratings pass the learning gate's reality check (same reasoning as plugins.AGENT_RUN_MIN_INTERVAL_S).
INVOKE_MIN_INTERVAL_S = 2.0
_last_invoke: Dict[tuple, float] = {}


def _registry(tenant_id: str):
    from corvin_plugins.state import TenantRegistry  # noqa: PLC0415
    return TenantRegistry.load(tenant_id=tenant_id)


def _lifecycle(tenant_id: str):
    from .plugins import _lifecycle as plugins_lifecycle  # noqa: PLC0415 - one gate: plugin_runtime_lifecycle
    return plugins_lifecycle(tenant_id)


def _window(tenant_id: str, plugin_id: str):
    record = _registry(tenant_id).records.get(plugin_id)
    if record is None or not record.ide_surface:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "no IDE window with this plugin_id")
    return record


def _public(record) -> Dict[str, Any]:
    s = record.ide_surface
    out = {"plugin_id": record.plugin_id, "plugin_type": record.plugin_type, "origin": record.origin.value,
           "version": record.version, **{k: s[k] for k in _LISTED_KEYS if k in s}}
    # the host needs ids, kinds, labels and inputs to draw a form - the template stays on the server
    out["actions"] = [{k: a[k] for k in ("id", "kind", "label", "inputs", "safe") if k in a} for a in s.get("actions", [])]
    return out


@router.get("/ide/surfaces")
def list_surfaces(rec: Annotated[Any, Depends(require_session)]) -> Dict[str, Any]:
    from corvin_plugins import ide_surface as _ide_surface  # noqa: PLC0415
    try:
        records = _registry(rec.tenant_id).records.values()
    except Exception as exc:  # noqa: BLE001 - an unreadable registry lists nothing, and says so
        log.error("plugin registry unreadable (%s)", type(exc).__name__)
        raise HTTPException(http_status.HTTP_503_SERVICE_UNAVAILABLE, "plugin registry unreadable") from None
    surfaces = [_public(r) for r in sorted(records, key=lambda r: r.plugin_id) if r.enabled and r.ide_surface]
    return {"tenant_id": rec.tenant_id, "protocol": _ide_surface.PROTOCOL, "surfaces": surfaces}


class InvokeIn(BaseModel):
    action: str = Field(..., min_length=1, max_length=48, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    values: Dict[str, Any] = Field(default_factory=dict)
    client_id: Optional[str] = Field(default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    model_config = {"extra": "forbid"}


def _loop_skill(record) -> Optional[str]:
    """The skill a window's runs are recorded for: the owner_skill of the loop it names, else ``surface.<id>``."""
    loop_id = (record.ide_surface or {}).get("learning_loop")
    if not loop_id:
        return None
    for loop in record.learning_loops or []:
        if isinstance(loop, dict) and loop.get("id") == loop_id:
            return str(loop.get("owner_skill") or f"surface.{record.plugin_id}")
    return f"surface.{record.plugin_id}"


def _write_run(tenant_id: str, plugin_id: str, skill: str, action: str, run_id: str) -> str:
    """One ``skill_executed`` learning event for the window's run, chain FIRST (``EventStore.write_event``,
    fail-closed). Ids only: the person's input and the result never enter the store (ADR-0613)."""
    from core.learning.event_store import EventStore  # noqa: PLC0415
    from core.learning.learning_events import EventType, LearningEvent  # noqa: PLC0415
    from core.paths.tenant import tenant_home  # noqa: PLC0415

    event = LearningEvent.create(
        event_type=EventType.SKILL_EXECUTED, skill_id=skill, tenant_id=tenant_id,
        signal={"source": "ide_surface_invoke", "plugin_id": plugin_id, "action": action, "run_id": run_id,
                "output": {"plugin_id": plugin_id, "run_id": run_id}},
        lom="corvin_console.routes.ide_surfaces:invoke",
    )
    return EventStore(tenant_home(tenant_id), tenant_id=tenant_id).write_event(event)


def _check_values(action: Dict[str, Any], values: Dict[str, Any]) -> list:
    errs = []
    inputs = action.get("inputs") or {}
    for name in values:
        if name not in inputs:
            errs.append(f"{name}: not an input of this action")
    for name, spec in inputs.items():
        v = values.get(name)
        if v is None or v == "":
            if spec.get("required"):
                errs.append(f"{name}: required")
            continue
        if spec.get("type") == "number":
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                errs.append(f"{name}: must be a number")
        elif spec.get("type") == "drawing":
            # a corvin.drawing v1 document from the sketch tool; only its shape is checked here, it is not stored
            if not isinstance(v, dict) or v.get("format") != "corvin.drawing":
                errs.append(f"{name}: must be a corvin.drawing document")
        elif not isinstance(v, str) or len(v) > spec.get("max_length", 500):
            errs.append(f"{name}: must be a text of at most {spec.get('max_length', 500)} characters")
    return errs


def _drawing_summary(doc: Dict[str, Any]) -> str:
    strokes = doc.get("strokes") if isinstance(doc.get("strokes"), list) else []
    tools: Dict[str, int] = {}
    texts = []
    for s in strokes:
        if isinstance(s, dict):
            tools[str(s.get("tool"))] = tools.get(str(s.get("tool")), 0) + 1
            if s.get("tool") == "text" and isinstance(s.get("text"), str):
                texts.append(s["text"][:60])
    parts = [f"{n} {t}" for t, n in sorted(tools.items())]
    return f"a sketch ({', '.join(parts) or 'empty'}{'; labels: ' + ', '.join(texts) if texts else ''})"


@router.post("/ide/surfaces/{plugin_id}/invoke")
async def invoke(plugin_id: str, body: InvokeIn, rec: Annotated[Any, Depends(require_csrf)]) -> Dict[str, Any]:
    """Run one declared action of an enabled window. The audit record is written BEFORE anything else happens
    (``strict=True``: no record, no action); then a run is recorded for the window's learning loop; then the result."""
    from corvin_plugins import ide_surface as _ide_surface  # noqa: PLC0415

    record = _window(rec.tenant_id, plugin_id)
    if not record.enabled:
        raise HTTPException(http_status.HTTP_409_CONFLICT, "the plugin of this window is not enabled")
    action = next((a for a in record.ide_surface.get("actions", []) if a.get("id") == body.action), None)
    if action is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "the window declares no such action")
    errs = _check_values(action, body.values)
    if errs:
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errs))
    key = (rec.tenant_id, plugin_id, body.action)
    now = time.monotonic()
    prev = _last_invoke.get(key, -1e9)
    if now - prev < INVOKE_MIN_INTERVAL_S:
        raise HTTPException(http_status.HTTP_429_TOO_MANY_REQUESTS, "this action ran a moment ago")
    _last_invoke[key] = now
    try:
        await asyncio.to_thread(
            console_audit.action_performed, tenant_id=rec.tenant_id, sid_fingerprint=rec.sid_fingerprint,
            action="ide.surface.invoke", target_kind="plugin", target_id=plugin_id, trigger=body.action, strict=True)
    except Exception as exc:  # noqa: BLE001 - audit first: without the record nothing runs
        _last_invoke[key] = prev
        log.error("ide.surface.invoke not recorded (%s) - action refused", type(exc).__name__)
        raise HTTPException(http_status.HTTP_503_SERVICE_UNAVAILABLE, "audit chain unavailable - not run") from None
    run_id = uuid.uuid4().hex
    skill = _loop_skill(record)
    audit_ref = None
    if skill:
        try:
            audit_ref = await asyncio.to_thread(_write_run, rec.tenant_id, plugin_id, skill, body.action, run_id)
        except RuntimeError:  # the learning store refuses without a chain record: the run counts for nothing
            log.warning("learning run of %s not recorded (chain)", plugin_id)
            skill = None
    out: Dict[str, Any] = {"ok": True, "plugin_id": plugin_id, "action": body.action, "kind": action["kind"],
                           "run_id": run_id if skill else None, "learning_skill": skill,
                           **({"client_id": body.client_id} if body.client_id else {}),
                           **({"audit_ref": audit_ref} if audit_ref else {})}
    if action["kind"] == "chat_prompt":
        values = {k: (_drawing_summary(v) if isinstance(v, dict) else v) for k, v in body.values.items()}
        out["prompt"] = _ide_surface.fill_template(action["template"], values, action.get("inputs") or {})
    return out


class ImportIn(BaseModel):
    file: Any = Field(...)  # the corvin.surface document (object) or its text
    mode: Literal["preview", "confirm"] = "preview"
    sha256: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source: Literal["file", "marketplace"] = "file"
    model_config = {"extra": "forbid"}


def _refused(rec, reason: str, source: str) -> None:
    from corvin_plugins.state import _audit  # noqa: PLC0415
    _audit("plugin.ide_surface.import_refused", {"reason": reason[:200], "source": source}, tenant_id=rec.tenant_id)


@router.post("/ide/surfaces/import")
async def import_surface(body: ImportIn, rec: Annotated[Any, Depends(require_csrf)]) -> Dict[str, Any]:
    """Install a shared window. ``preview`` shows what it shows, does and asks for, with its hash; ``confirm``
    installs exactly that hash (another file, or a changed one, is refused) and enables it - the confirmation IS the
    consent a community plugin needs (``PluginRecord.consent_required``)."""
    from corvin_plugins import surface_pack  # noqa: PLC0415
    from corvin_plugins.state import _audit  # noqa: PLC0415

    doc, errors, sha = surface_pack.check(body.file)
    if doc is None:
        await asyncio.to_thread(_refused, rec, "invalid_file", body.source)
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_file", "errors": errors})
    if body.mode == "preview":
        prev = surface_pack.preview(doc, sha)
        existing = _registry(rec.tenant_id).records.get(prev["plugin_id"])
        prev["update_of"] = existing.version if existing is not None else None
        return {"ok": True, "preview": prev}
    if body.sha256 != sha:
        await asyncio.to_thread(_refused, rec, "hash_mismatch", body.source)
        raise HTTPException(http_status.HTTP_409_CONFLICT, "the file is not the one that was previewed (hash differs)")
    lifecycle = _lifecycle(rec.tenant_id)
    record = surface_pack.record_from_pack(doc)
    reg = _registry(rec.tenant_id)
    old = reg.records.get(record.plugin_id)
    if old is not None:
        if old.plugin_type != "surface":
            await asyncio.to_thread(_refused, rec, "id_taken", body.source)
            raise HTTPException(http_status.HTTP_409_CONFLICT, "a plugin with this id exists and is not a shared window")
        # an update replaces the previous version: the lifecycle uninstalls only a disabled record
        if old.enabled:
            await asyncio.to_thread(lifecycle.disable, record.plugin_id)
        await asyncio.to_thread(lifecycle.uninstall, record.plugin_id)
    try:
        stored = await asyncio.to_thread(lifecycle.install, record, installed_by="console")
        if not stored.ide_surface:   # the lifecycle's own check refused what the file check accepted: never half-install
            await asyncio.to_thread(lifecycle.uninstall, record.plugin_id)
            raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, "the window was refused by the plugin lifecycle")
        enabled = await asyncio.to_thread(lifecycle.enable, record.plugin_id, consent_granted_by="console")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(_refused, rec, f"install_failed:{type(exc).__name__}", body.source)
        raise HTTPException(http_status.HTTP_409_CONFLICT, f"the window could not be installed: {exc}") from None
    await asyncio.to_thread(_audit, "plugin.ide_surface.imported",
                            {"plugin_id": enabled.full_id, "sha256": sha, "source": body.source},
                            tenant_id=rec.tenant_id)
    return {"ok": True, "plugin_id": enabled.plugin_id, "sha256": sha, "surface": _public(enabled),
            "updated": old is not None}


@router.get("/ide/surfaces/{plugin_id}/export")
async def export_surface(plugin_id: str, rec: Annotated[Any, Depends(require_session)]) -> Response:
    """The window as a ``corvin.surface`` v1 file: canonical, no settings, grades or tenant data."""
    import json  # noqa: PLC0415

    from corvin_plugins import surface_pack  # noqa: PLC0415
    from corvin_plugins.state import _audit  # noqa: PLC0415

    record = _window(rec.tenant_id, plugin_id)
    try:
        doc = surface_pack.export(record, host_version=_host_version())
    except ValueError as exc:
        raise HTTPException(http_status.HTTP_409_CONFLICT, str(exc)) from None
    await asyncio.to_thread(_audit, "plugin.ide_surface.exported",
                            {"plugin_id": record.full_id, "sha256": doc["integrity"]["sha256"]}, tenant_id=rec.tenant_id)
    body = json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    name = f"{doc['surface']['id']}{surface_pack.FILE_SUFFIX}"
    return Response(content=body, media_type="application/vnd.corvin.surface+json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


def _host_version() -> str:
    try:
        from importlib.metadata import version  # noqa: PLC0415
        return version("corvinos")
    except Exception:  # noqa: BLE001
        return ""
