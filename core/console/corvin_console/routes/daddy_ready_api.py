"""DaddyReady - the console routes of the private plugin
``plugin:contributor-orchestration-daddy_ready`` (CorvinOS-Apps, operator's own repo).

Unlike CorvinTV/video_producer (an in-process import of the plugin's own package)
and Trading Agent (an iframe onto the plugin's own long-running server), DaddyReady's
``console_panel`` comment is explicit that this panel reads the plugin only through
console routes that run ``python -m daddy_ready api ...`` as a subprocess -
the plugin's own docstring (``daddy_ready/api.py``) says the console never imports
this package. pii_risk is HIGH (photos and notes about a child): every call here is
read-only except ``settings-save`` (which the plugin's own ``api.settings_save``
refuses to let touch anything that runs code - ``plugin_dirs``, ``interpreter.claude_bin``).

The subprocess environment is built from the SAME declared boundary the plugin's
manifest already uses for its other subprocess surface, ``bridge_channel.handler``
(ADR-2333: ``env_allow`` + ``pythonpath``) - there is no separate ``console_panel``-scoped
env declaration, and inventing a second one would be a second, divergent place to audit
what this plugin's subprocesses may see. A manifest without ``bridge_channel`` (none
declared, or it fails validation) falls back to the narrow default every subprocess here
needs at minimum (``HOME``, ``XDG_CONFIG_HOME``, ``XDG_DATA_HOME``, ``CORVIN_HOME``).

Every route needs a console session (CSRF on mutations) AND the plugin installed +
enabled for the session's tenant (404 otherwise, like every absent surface - the same
contract as ``daily_start_api.py``/``video_producer_api.py``). Every call is audited
FIRST (fail-closed on an unavailable chain) with the op name and outcome only - never
the id/query/content, which could name the child or a note about them.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .. import auth as session_auth
from ..deps import require_session_csrf_on_mutation

logger = logging.getLogger("corvin.daddy_ready")

INDEX_ID = "plugin:contributor-orchestration-daddy_ready"
PLUGIN_ID = "daddy_ready"
MODULE = "daddy_ready"

#: Read-only ops the plugin's own `api` subcommand exposes for the panel (api.py::run).
READ_OPS = ("overview", "kb", "entry", "episodes", "brief", "video", "videos",
            "video-file", "concepts", "graph", "settings")
ALL_OPS = READ_OPS + ("settings-save",)

#: Bounded: every exposed op is a read of the local data store, or (settings-save) a
#: validate+write of a small YAML file - never a sync/render/deliver (those stay CLI-only).
API_TIMEOUT_S = 30.0

#: Minimum environment a `python -m daddy_ready` subprocess needs even when the
#: manifest declares no `bridge_channel` (or it fails validation): without
#: HOME/XDG the plugin cannot find its per-user config at all.
_FALLBACK_ENV_ALLOW = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "CORVIN_HOME")

_load_lock = threading.Lock()
_cache: Dict[str, Any] = {"dir": None, "env_allow": None, "pythonpath": None}


def _plugin_dir() -> Path:
    from . import marketplace_resolve  # noqa: PLC0415
    return marketplace_resolve.resolve_builtin_dir(INDEX_ID)


def _declared_subprocess_env() -> tuple[Path, list[str], list[str]]:
    """``(plugin_dir, env_allow, pythonpath)`` - read from the manifest's own
    ``bridge_channel.handler`` declaration (ADR-2333), the only subprocess
    boundary this plugin declares. Cached until the manifest's mtime moves."""
    try:
        pdir = _plugin_dir()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503,
                            detail=f"DaddyReady source is not available here: {type(exc).__name__}") from None
    manifest_path = pdir / "plugin.yaml"
    try:
        stamp = manifest_path.stat().st_mtime_ns
    except OSError:
        stamp = None
    with _load_lock:
        if _cache["dir"] == str(pdir) and _cache.get("stamp") == stamp and _cache["env_allow"] is not None:
            return pdir, list(_cache["env_allow"]), list(_cache["pythonpath"])
        from . import marketplace_resolve  # noqa: PLC0415
        env_allow, pythonpath = list(_FALLBACK_ENV_ALLOW), ["src"]
        try:
            _dir, manifest = marketplace_resolve.load_manifest(INDEX_ID)
            decl = manifest.get("bridge_channel")
            if isinstance(decl, dict):
                from core.channel_bindings import BindingError, validate_declaration  # noqa: PLC0415
                try:
                    norm = validate_declaration(decl, pdir)
                    env_allow = sorted(set(_FALLBACK_ENV_ALLOW) | set(norm["handler"].get("env_allow", [])))
                    pythonpath = list(norm["handler"].get("pythonpath") or ["src"])
                except BindingError as exc:
                    logger.warning("daddy_ready: bridge_channel declaration invalid (%s); using the fallback "
                                   "environment for the api subprocess too", exc)
        except Exception as exc:  # noqa: BLE001 - a manifest read failure keeps the narrow fallback
            logger.warning("daddy_ready: could not read bridge_channel declaration (%s); using the fallback "
                           "environment for the api subprocess", type(exc).__name__)
        _cache.update(dir=str(pdir), stamp=stamp, env_allow=env_allow, pythonpath=pythonpath)
        return pdir, env_allow, pythonpath


def _enabled_for(tenant_id: str) -> bool:
    from .capabilities import _plugin_is_enabled  # noqa: PLC0415
    return bool(tenant_id) and _plugin_is_enabled(tenant_id, PLUGIN_ID)


def _require_enabled(rec: session_auth.SessionRecord = Depends(require_session_csrf_on_mutation)):
    if not _enabled_for(rec.tenant_id):
        raise HTTPException(status_code=404, detail="The DaddyReady plugin is not installed and enabled for this tenant")
    return rec


router = APIRouter(prefix="/daddy-ready", tags=["daddy-ready"],
                   dependencies=[Depends(require_session_csrf_on_mutation), Depends(_require_enabled)])


def _register_audit_allowlists() -> None:
    """Register this module's two event types with the core writer's positive
    allowlist (ADR-0129 M2) at import time - the CLAUDE.md-canonical
    ``_EVENT_ALLOWLIST``/``EVENT_SEVERITY`` literals in
    ``corvin_operator/forge/forge/security_events.py`` are a path-gate-protected
    file this session's Edit/Bash tools cannot write to; ``register_event_allowlist``
    is the module's own sanctioned runtime extension point for exactly this case
    (``plugin_panel_registry._register_panel_audit_allowlists`` is the precedent).
    Severity is not registered: both events default to the writer's own INFO
    default, which is what they should be. Never raises: a missing/incompatible
    writer leaves both events on the universal vocabulary floor (op/outcome dropped,
    the record itself still written) rather than breaking the route."""
    try:
        import sys as _sys  # noqa: PLC0415
        _shared = Path(__file__).resolve().parents[4] / "corvin_operator" / "bridges" / "shared"
        if _shared.is_dir() and str(_shared) not in _sys.path:
            _sys.path.append(str(_shared))
        from forge.security_events import register_event_allowlist  # noqa: PLC0415
        register_event_allowlist("daddy_ready.api_called", frozenset({"op", "outcome", "tenant_id"}))
        register_event_allowlist("daddy_ready.settings_saved", frozenset({"outcome", "tenant_id"}))
    except Exception as exc:  # noqa: BLE001 - never block the route module from loading
        logger.warning("daddy_ready: could not register audit allowlists (%s); records land on the "
                       "generic vocabulary floor", type(exc).__name__)


_register_audit_allowlists()


# -- audit --------------------------------------------------------------------------------------------------------

def _chain(tenant_id: str, event: str, **details: Any) -> None:
    from core.task_tracking import service as _tt  # noqa: PLC0415
    try:
        _tt._chain(tenant_id, event, {k: v for k, v in details.items() if v is not None})
    except _tt.AuditUnavailable:
        raise HTTPException(status_code=503, detail="The audit log is unavailable; nothing was run") from None


@contextlib.contextmanager
def _audited(tenant_id: str, event: str, **details: Any):
    """Audit-first, fail-closed: ``requested`` before the subprocess runs, ``ok``/``error`` after -
    never the op's id/query/content (pii_risk: high)."""
    _chain(tenant_id, event, outcome="requested", **details)
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        try:
            _chain(tenant_id, event, outcome=outcome, **details)
        except HTTPException:
            logger.warning("daddy_ready: closing audit record for %s not written", event)


# -- the subprocess call -------------------------------------------------------------------------------------------

def _run_api(op: str, args: list[str], *, stdin_text: Optional[str] = None) -> Any:
    """Run ``python -m daddy_ready api <op> <args>`` and return the parsed JSON document.

    The console never imports the plugin package (its own docstring, api.py) - this runs it as
    its own process, with a CLEARED environment carrying only the declared names, and reads
    exactly one JSON document from stdout. Exit codes per the plugin's cli.py docstring and
    ``NotFound`` (6): mapped to HTTP status, never re-raised as a 500 with the plugin's raw
    stderr (which can name the child or quote a note - redacted by the plugin's own ``redact()``
    before it reaches stderr, but the console does not forward it to the audit trail regardless).
    """
    pdir, env_allow, pythonpath = _declared_subprocess_env()
    argv = [sys.executable, "-m", MODULE, "api", op, *args]
    env: Dict[str, str] = {}
    for name in env_allow:
        if name in os.environ:
            env[name] = os.environ[name]
    env["PYTHONPATH"] = os.pathsep.join(str((pdir / p).resolve()) for p in pythonpath)
    env.setdefault("PATH", os.environ.get("PATH", "/usr/bin:/bin"))
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = subprocess.run(argv, cwd=str(pdir), env=env, capture_output=True, timeout=API_TIMEOUT_S,
                          input=stdin_text.encode("utf-8") if stdin_text is not None else None, check=False)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="DaddyReady did not answer in time") from None
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"DaddyReady could not be started: {type(exc).__name__}") from None
    if r.returncode != 0:
        msg = (r.stderr or b"").decode("utf-8", "replace").strip() or f"exit code {r.returncode}"
        status = {2: 422, 3: 403, 4: 502, 6: 404}.get(r.returncode, 500)
        raise HTTPException(status_code=status, detail=msg[:500])
    try:
        return json.loads(r.stdout.decode("utf-8"))
    except ValueError:
        raise HTTPException(status_code=502, detail="DaddyReady's answer was not valid JSON") from None


# -- routes ------------------------------------------------------------------------------------------------------

@router.get("/api/{op}")
def get_api(op: str, id: Optional[str] = None, type: Optional[str] = Query(None, alias="type"),
           q: Optional[str] = None, limit: Optional[int] = None, offset: int = 0,
           rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Any:
    if op not in READ_OPS:
        raise HTTPException(status_code=404, detail=f"unknown op {op!r}; one of {READ_OPS}")
    args: list[str] = []
    if id is not None:
        if len(id) > 200:
            raise HTTPException(status_code=422, detail="id is too long")
        args.append(id)
    if type is not None:
        args += ["--type", type]
    if q is not None:
        args += ["--q", q]
    if limit is not None:
        args += ["--limit", str(limit)]
    if offset:
        args += ["--offset", str(offset)]
    with _audited(rec.tenant_id, "daddy_ready.api_called", op=op):
        return _run_api(op, args)


class SettingsSaveBody(BaseModel):
    model_config = {"extra": "allow"}  # the plugin's own config schema decides the shape; api.settings_save validates it


@router.post("/api/settings-save", status_code=200)
def post_settings_save(body: SettingsSaveBody,
                       rec: session_auth.SessionRecord = Depends(_require_enabled)) -> Any:
    payload = json.dumps(body.model_dump(), ensure_ascii=False)
    with _audited(rec.tenant_id, "daddy_ready.settings_saved"):
        return _run_api("settings-save", [], stdin_text=payload)
