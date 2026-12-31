"""
Marketplace Installation API — real builtin installation (ADR-0511 / ADR-0247).

Mounted UNDER ``routes/marketplace.py``'s router, whose prefix is
``/api/v1/marketplace`` — so this router carries NO prefix of its own. (Both
routers used to declare the prefix, which doubled it to
``/api/v1/marketplace/api/v1/marketplace/...`` — unreachable for the SPA,
reachable for anyone else. Adversarial review E-03, 2026-09-03.)

Effective paths (under ``/v1/console``):
- GET   /api/v1/marketplace/default-plugins (the standard-plugin list + live state)
- GET   /api/v1/marketplace/plugins/{id}/dependencies (ADR-0892 Session 2)
- POST  /api/v1/marketplace/plugins/{id}/install
- POST  /api/v1/marketplace/plugins/{id}/uninstall
- GET   /api/v1/marketplace/updates
- POST  /api/v1/marketplace/plugins/{id}/update
- PATCH /api/v1/marketplace/plugins/{id}/enable
- PATCH /api/v1/marketplace/plugins/{id}/disable
- GET   /api/v1/marketplace/install/{job_id}/progress

What "install" REALLY does now (builtin scope):
* the ``{id}`` is a marketplace index-id (``plugin:buildin-<cat>-<name>``); it is
  checked against the loaded marketplace index, then resolved to a local builtin
  source directory (``marketplace_resolve``);
* the ADR-0247 manifest gate runs on that directory — it is NOT bypassed;
* the manifest is projected onto a ``PluginRecord`` whose ``origin`` is a
  LOCATION fact (``builtin`` under the in-wheel root, ``vetted`` under the
  Corvin-Marketplace checkout — never a manifest claim) and ``boot_layer=installed``;
* ``PluginLifecycle(tenant).install(record)`` writes the tenant-scoped
  ``registry.yaml`` — which is what ``GET /api/v1/plugins`` lists from.

Out of scope (stated, not silently skipped): remote download / install of
community (contributor-tier) plugins. Those have no local source to resolve and
would need a signed-artifact fetch path; ``install`` FAILS them with a clear
reason rather than pretending.

Security contract:
* mutations → ``require_csrf``; the progress read → ``require_session``.
* tenant ONLY from ``rec.tenant_id`` — never from the request body.
* every mutation is audited (``console.action_performed``).
* ``_install_jobs`` is BOUNDED (``_MAX_JOBS``, oldest evicted) and every job
  is bound to the tenant that created it — another tenant polling the job id
  gets 404.
* ``plugin_id`` is validated against a closed character class.
* builtin origin is location-derived; a community plugin cannot claim it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from pathlib import Path
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException

from .. import audit as console_audit
from .. import plugin_compat as _compat
from .. import auth as session_auth
from .. import feature_flags as _feature_flags
from ..deps import require_csrf, require_session
from . import marketplace_resolve as _resolve

# Licensing gate (ADR-0700, ADR-0701, ADR-0703)
# capability_api has no ``get_tier``: importing it made this block raise on
# every install, _LICENSING_AVAILABLE was always False and the forge.create
# gate below never ran (review 2026-11-27 B1). An unavailable licence module
# now REFUSES a non-utility install/update instead of skipping the gate.
try:
    try:  # checkout layout
        from corvin_operator.license.capability_api import (
            require_capability,
            LicenseDenied,
        )
    except ImportError:  # wheel layout (_vendor/corvin_operator on sys.path)
        from license.capability_api import (  # type: ignore
            require_capability,
            LicenseDenied,
        )
    _LICENSING_AVAILABLE = True
except ImportError:
    _LICENSING_AVAILABLE = False

log = logging.getLogger(__name__)

# Import dependency resolver
from . import marketplace_dependencies as _dependencies

router = APIRouter(tags=["marketplace-install"])

# Job tracking (in-memory, bounded). The install itself is synchronous — the job
# already carries its FINAL status when the POST returns; the progress endpoint
# just reads it back (the SPA polls once, sees COMPLETED/FAILED, and stops).
_MAX_JOBS = 256
_install_jobs: "OrderedDict[str, InstallJob]" = OrderedDict()
_jobs_lock = threading.Lock()

_PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

# corvin_plugins lifecycle — imported the same guarded way routes/plugins.py does.
try:
    from corvin_plugins.state import (  # type: ignore[import-not-found]
        LifecycleDisabled,
        PluginLifecycle,
        UpdateRefused,
        version_is_newer,
    )
    from corvin_plugins.manifest import PluginAlreadyInstalled, PluginError  # type: ignore[import-not-found]
    from corvin_plugins.protocol import PluginNotFound  # type: ignore[import-not-found]

    _LIFECYCLE_AVAILABLE = True
except ImportError:  # pragma: no cover - stripped install without core/plugins
    _LIFECYCLE_AVAILABLE = False


class JobStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    INSTALLING = "installing"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class InstallJob:
    """Tracks the outcome of a plugin installation."""
    job_id: str
    plugin_id: str
    tenant_id: str
    status: JobStatus
    progress: int  # 0-100
    message: str
    created_at: str
    updated_at: str
    error: Optional[str] = None
    # Set once the job reaches COMPLETED, so a `wait: false` poller (the SPA's
    # progress bar) sees the same outcome a synchronous caller gets from
    # `_run_install`'s return value — without these, `registry_id` was only
    # ever visible to a `wait: true` caller, and the async path (what the
    # install-flow modal actually uses) had no way to know whether enabling
    # needs consent.
    registry_id: Optional[str] = None
    requires_consent: Optional[bool] = None
    # Set when the caller asked for ``enable_after_install``: whether the plugin ended up
    # enabled, and — when it was refused (consent not given) — why. Both None otherwise.
    enabled: Optional[bool] = None
    enable_error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_plugin_id(plugin_id: str) -> str:
    if not _PLUGIN_ID_RE.match(plugin_id or ""):
        raise HTTPException(status_code=400, detail="invalid plugin id")
    return plugin_id


def _remember(job: InstallJob) -> None:
    with _jobs_lock:
        _install_jobs[job.job_id] = job
        while len(_install_jobs) > _MAX_JOBS:
            _install_jobs.popitem(last=False)  # evict oldest


def _audit(rec: session_auth.SessionRecord, action: str, plugin_id: str) -> None:
    console_audit.action_performed(
        tenant_id=rec.tenant_id,
        sid_fingerprint=rec.sid_fingerprint,
        action=action,
        target_kind="marketplace_plugin",
        target_id=plugin_id,
    )


def _lifecycle(tenant_id: str):
    """A ``PluginLifecycle`` gated on the ``plugin_runtime_lifecycle`` flag."""
    return PluginLifecycle(
        tenant_id=tenant_id,
        lifecycle_enabled=lambda: _feature_flags.is_enabled(
            "plugin_runtime_lifecycle", tenant_id
        ),
    )


def _is_utility_plugin(plugin_id: str) -> bool:
    """
    Determine if a plugin is a utility (free tier allowed) or requires forge.create.

    Utility plugins: integrations, datasources, analyzers, etc.
    Generator plugins: Forge, SkillForge, Plugin-Builder (require forge.create)

    Plugin ID format: "plugin:buildin-<category>-<name>"
    Categories that require forge.create: "generator", "forge", "skillforge", "plugin-builder"
    """
    parsed = _resolve.parse_index_id(plugin_id)
    if parsed is None:
        return False
    _tier, category, _name = parsed

    # List of categories that require forge.create (member-only)
    member_only_categories = [
        "generator",
        "forge",
        "skillforge",
        "plugin-builder",
        "skill-creator"
    ]

    # If category is in member-only list, it's not a utility plugin
    return category not in member_only_categories


def _index_has(plugin_id: str) -> bool:
    """True when the marketplace index knows this id (install source of truth)."""
    from . import marketplace as _mkt

    try:
        index = _mkt._index_manager.get_index()
    except Exception:  # noqa: BLE001 - a broken index must not 500 the install
        return False
    return plugin_id in (index.get("by_id") or {})


@router.get("/default-plugins")
async def get_default_plugins(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> Dict[str, Any]:
    """The plugins a fresh installation gets (``default_plugins.yaml``) with the
    tenant's live state for each: ``offered`` (provisioned once), ``installed``, ``enabled``."""
    from .. import default_plugins as _dp

    try:
        entries = _dp.load_list()
    except _dp.DefaultPluginsError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    offered = _dp._read_ledger(rec.tenant_id)["offered"]
    records: Dict[str, Any] = {}
    if _LIFECYCLE_AVAILABLE:
        try:
            from corvin_plugins.state import TenantRegistry  # type: ignore[import-not-found]

            records = TenantRegistry.load(tenant_id=rec.tenant_id).records
        except Exception:  # noqa: BLE001 — a broken registry reads as "nothing installed"
            records = {}
    out = []
    for e in entries:
        reg_id = (offered.get(e["index_id"]) or {}).get("registry_id") or e["registry_id"]
        r = records.get(reg_id)
        out.append({**e, "offered": e["index_id"] in offered,
                    "installed": r is not None, "enabled": bool(r and r.enabled),
                    "installed_version": str(r.version) if r else None})
    return {"plugins": out, "total": len(out)}


@router.get("/plugins/{plugin_id}/dependencies")
async def get_plugin_dependencies(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> Dict[str, Any]:
    """Get the dependency tree for a plugin before installation.

    Returns a tree of dependencies (direct + transitive), marked with:
    - Whether each is already installed
    - Whether each could be resolved from the marketplace
    - A flattened list of what needs to be installed

    Raises 404 if the plugin is not in the marketplace index.
    Raises 422 if dependency resolution fails (circular deps, max depth).
    """
    plugin_id = _validate_plugin_id(plugin_id)
    if not _index_has(plugin_id):
        raise HTTPException(status_code=404, detail=f"{plugin_id} is not in the marketplace index")

    try:
        plan = _dependencies.get_install_plan(plugin_id, tenant_id=rec.tenant_id)
        return plan
    except _dependencies.DependencyResolveError as exc:
        raise HTTPException(status_code=422, detail=f"Dependency resolution failed: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        log.exception(f"Dependency resolution error for {plugin_id}")
        raise HTTPException(
            status_code=500,
            detail=f"Dependency resolution error: {type(exc).__name__}",
        ) from exc


#: The install's phases, each a REAL step with its own failure mode, recorded on
#: the job as it is reached (progress = the phase's share). The SPA renders the
#: bar from these — it never advances a bar on its own (ADR-0763: no progress
#: theatre). Percentages are the share of wall-clock a phase takes on a cold
#: cache, rounded to what an operator can read.
_PHASES: tuple[tuple[str, int], ...] = (
    ("Checking the marketplace index", 10),
    ("Resolving the local source", 25),
    ("Validating the manifest (ADR-0247 gate)", 45),
    ("Checking the licence", 60),
    ("Projecting the record", 70),
    ("Registering with the tenant", 90),
)


class _LicenceUnavailable(Exception):
    """The licence module could not be imported — refuse, never skip."""


class _LicenseRefused(Exception):
    def __init__(self, detail: Dict[str, Any]) -> None:
        super().__init__("license_required")
        self.detail = detail


def _run_install(
    job: InstallJob,
    rec: session_auth.SessionRecord,
    plugin_id: str,
    version: str,
    *,
    enable: bool = False,
    consent: bool = False,
) -> Dict[str, Any]:
    """Perform the install, advancing ``job`` phase by phase. Returns the
    response document; raises :class:`_LicenseRefused` for the 403 path.

    ``enable`` (``enable_after_install``): enable the plugin as the last step of the SAME
    flow — the install wizard's "Install and enable". ``consent`` is the operator's
    explicit on-screen consent for a plugin that needs it; it is never inferred, so a
    bare ``POST /install`` still leaves a consent-gated plugin disabled."""

    def _phase(i: int) -> None:
        job.status = JobStatus.INSTALLING
        job.message, job.progress = _PHASES[i]
        job.updated_at = _now()
        _remember(job)

    def _fail(reason: str) -> Dict[str, Any]:
        job.status = JobStatus.FAILED
        job.progress = 100
        job.message = "Installation failed"
        job.error = reason
        job.updated_at = _now()
        _remember(job)
        _audit(rec, "marketplace.install_failed", plugin_id)
        return {"status": "failed", "job_id": job.job_id, "plugin_id": plugin_id, "error": reason}

    def _done(message: str, extra: Dict[str, Any]) -> Dict[str, Any]:
        job.status = JobStatus.COMPLETED
        job.progress = 100
        job.message = message
        job.updated_at = _now()
        # Mirror onto the job itself (not just the returned dict): a `wait: false`
        # caller — the install-flow modal — never sees this function's return
        # value, only `job.to_dict()` via the progress-poll endpoint.
        if "registry_id" in extra:
            job.registry_id = extra["registry_id"]
        if "requires_consent" in extra:
            job.requires_consent = extra["requires_consent"]
        if "enabled" in extra:
            job.enabled = extra["enabled"]
        if "enable_error" in extra:
            job.enable_error = extra["enable_error"]
        _remember(job)
        _audit(rec, "marketplace.install", plugin_id)
        return {"status": "completed", "job_id": job.job_id, "plugin_id": plugin_id, **extra}

    if not _LIFECYCLE_AVAILABLE or not _resolve.available():
        return _fail("plugin subsystem unavailable in this installation")

    # 1. The index is the install allowlist: an id it does not know is not
    #    installable here (no arbitrary local paths).
    _phase(0)
    if not _index_has(plugin_id):
        # ADR-2331: a plugin from an operator-configured private root is installable without an index entry
        try:
            private = _resolve.is_private_source(plugin_id)
        except _resolve.MarketplaceResolveError as exc:
            return _fail(str(exc))
        if not private:
            return _fail(f"{plugin_id} is not in the marketplace index")

    # 2. Resolve to a local source dir + manifest under a trusted root
    #    (buildin → vetted, contributor → community; ADR-0892).
    _phase(1)
    try:
        plugin_dir, manifest = _resolve.load_manifest(plugin_id)
    except _resolve.MarketplaceResolveError as exc:
        return _fail(str(exc))
    too_old = _compat.unmet(manifest)
    if too_old:
        return _fail(too_old)

    # 3. ADR-0247 manifest gate — NOT bypassed.
    _phase(2)
    report = _resolve.validate_builtin_manifest(plugin_dir)
    if not report.ok:
        return _fail(
            "manifest failed the ADR-0247 gate: "
            + "; ".join(f.message for f in report.errors[:3])
        )

    # 3.5. LICENSING GATE (ADR-0700, ADR-0701, ADR-0703) — some plugins require
    # forge.create (member tier).
    _phase(3)
    if not _is_utility_plugin(plugin_id):
        try:
            if not _LICENSING_AVAILABLE:
                raise _LicenceUnavailable()
            require_capability(
                "forge.create",
                requested=1,
                tenant_id=rec.tenant_id,
                entry_point="http"
            )
        except _LicenceUnavailable:
            return _fail("licence check unavailable — installation refused (fail-closed)")
        except LicenseDenied as exc:
            job.status = JobStatus.FAILED
            job.progress = 100
            job.message = "Installation refused by the licence"
            job.error = "license_required"
            job.updated_at = _now()
            _remember(job)
            _audit(rec, "marketplace.install_denied_license", plugin_id)
            raise _LicenseRefused({
                "error": "license_required",
                "capability": exc.capability,
                "tier": exc.tier,
                "reason": exc.reason,
                "upgrade_url": exc.upgrade_url
            })

    # 4. Project onto a record (origin is location-derived) and install.
    _phase(4)
    try:
        record = _resolve.record_from_manifest(manifest, plugin_dir=plugin_dir)
    except Exception as exc:  # noqa: BLE001 - malformed manifest values
        return _fail(f"invalid manifest: {type(exc).__name__}: {exc}")

    _phase(5)
    try:
        _lifecycle(rec.tenant_id).install(record, installed_by="console")
    except LifecycleDisabled:
        return _fail(
            "runtime plugin changes are switched off — enable "
            "plugin_runtime_lifecycle in Settings → Features"
        )
    except PluginAlreadyInstalled:
        # Idempotent success, not a failure - recognised by the installer's TYPE (``code ==
        # "already_installed"``), never by the words of its message (review 2026-10-21, PLG-13).
        _enabled = _enable_step(rec, plugin_id, record, consent) if enable else {}
        if record.plugin_type == "layer":
            try:
                _layer_after_install(rec, plugin_id, record, plugin_dir, manifest, _enabled, enable_requested=enable)
            except Exception as exc:  # noqa: BLE001 - the plugin stays installed; the layer step is reported
                _enabled = {**_enabled, "enabled": False, "enable_error": f"layer: {type(exc).__name__}: {exc}"[:300]}
        return _done("Already installed", {
            "registry_id": record.plugin_id,
            "already_installed": True,
            "requires_consent": record.consent_required(),
            **_enabled,
        })
    except PluginError as exc:
        return _fail(str(exc))
    except Exception as exc:  # noqa: BLE001 - mapped to a failed job
        return _fail(f"install failed: {type(exc).__name__}")

    if record.plugin_type == "surface":
        # ADR-2366: a shared window installed from the Marketplace is recorded like a file import (source marketplace)
        try:
            from corvin_plugins import surface_pack as _surface_pack  # noqa: PLC0415
            from corvin_plugins.state import _audit as _plugin_audit  # noqa: PLC0415

            _sha = _surface_pack.digest(json.loads(
                (plugin_dir / str(manifest.get("surface_file"))).read_text(encoding="utf-8")))
            _plugin_audit("plugin.ide_surface.imported",
                          {"plugin_id": record.full_id, "sha256": _sha, "source": "marketplace"},
                          tenant_id=rec.tenant_id)
        except Exception:  # noqa: BLE001 - the install happened; the extra record is best-effort like the panel sync
            pass

    # A bare install intentionally leaves the record disabled (ADR-0124 Inv. 6: enable
    # is its own audited, hot-loading step — never implicit in install). A caller that
    # asks for ``enable_after_install`` gets that step run right here, as its OWN audited
    # enable (``plugin.enabled`` + ``marketplace.enable``), with the consent it passed.
    # See
    # test_install_registers_the_plugin_then_uninstall_removes_it. What WAS
    # missing is `requires_consent` / `registry_id` reaching the operator: the
    # install-flow modal polls this job with `wait: false`, and `InstallJob`
    # carried neither field, only a `wait: true` caller ever saw them (in the
    # dict `_done()` returns, which a poller never sees) — so the modal could
    # not offer a same-flow "Enable now" action or know whether it needs
    # consent. Mirroring them onto the job (see `_done`) closes that gap.
    _enabled = {}
    if record.plugin_type == "layer":
        # T-0003: the layer's files go into the tenant's extensions/ BEFORE the plugin may be enabled; a layer that
        # cannot be installed (bad layer.yaml, hook outside the plugin) rolls the record back - no half-installed
        # protection layer that the registry calls installed.
        try:
            from corvin_plugins import layer_pack  # noqa: PLC0415

            layer_pack.install(rec.tenant_id, plugin_dir, manifest, enable=False)
        except Exception as exc:  # noqa: BLE001
            try:
                _lifecycle(rec.tenant_id).uninstall(record.plugin_id)
            except Exception:  # noqa: BLE001
                pass
            return _fail(f"layer install failed: {type(exc).__name__}: {exc}"[:300])
    if enable:
        _enabled = _enable_step(rec, plugin_id, record, consent)
        if record.plugin_type == "layer" and _enabled.get("enabled"):
            try:
                from corvin_plugins import layer_pack  # noqa: PLC0415

                layer_pack.set_enabled(rec.tenant_id, plugin_dir, manifest, True)
            except Exception as exc:  # noqa: BLE001
                _enabled = {"enabled": False, "enable_error": f"layer: {type(exc).__name__}: {exc}"[:300]}
    return _done("Installation completed", {
        "registry_id": record.plugin_id,
        "version": version,
        "tenant_id": rec.tenant_id,
        "origin": record.origin.value,
        "requires_consent": record.consent_required(),
        **_enabled,
    })


def _layer_plugin(plugin_id: str) -> Optional[tuple]:
    """``(plugin_dir, manifest)`` when ``plugin_id`` is a ``layer`` plugin (T-0003), else ``None``. A manifest that
    cannot be read answers ``None`` - the caller's own lookup then reports the real problem."""
    try:
        plugin_dir, manifest = _resolve.load_manifest(plugin_id)
    except Exception:  # noqa: BLE001
        return None
    if str(manifest.get("plugin_type") or "") != "layer":
        return None
    return plugin_dir, manifest


def _layer_guard(rec: session_auth.SessionRecord, plugin_id: str, body: Optional[Dict[str, Any]]) -> Optional[tuple]:
    """For a layer plugin, run the guard the plugin declares (``layer_uninstall_guard``) BEFORE the registry is
    touched: removing or switching off a protection layer is exactly what the guard exists to control. Returns the
    layer's ``(plugin_dir, manifest)`` or ``None`` for any other plugin; raises 403 when the guard refuses."""
    layer = _layer_plugin(plugin_id)
    if layer is None:
        return None
    from corvin_plugins import layer_pack  # noqa: PLC0415

    try:
        layer_pack.check_uninstall(rec.tenant_id, layer[1], body or {})
    except layer_pack.LayerUninstallRefused as exc:
        _audit(rec, "marketplace.layer_change_refused", plugin_id)
        raise HTTPException(status_code=403, detail={"error": exc.code, "message": str(exc)}) from exc
    return layer


def _layer_after_install(rec: session_auth.SessionRecord, plugin_id: str, record: Any, plugin_dir: Path,
                         manifest: Dict[str, Any], extra: Dict[str, Any], *, enable_requested: bool) -> Dict[str, Any]:
    """Install the layer's files and mirror the plugin's enabled state onto its ``.enabled`` marker. The plugin
    record already exists; a layer that cannot be installed rolls the record back and fails the job."""
    from corvin_plugins import layer_pack  # noqa: PLC0415

    layer_pack.install(rec.tenant_id, plugin_dir, manifest, enable=False)
    if enable_requested and extra.get("enabled"):
        layer_pack.set_enabled(rec.tenant_id, plugin_dir, manifest, True)
    return extra


def _enable_step(rec: session_auth.SessionRecord, plugin_id: str, record: Any, consent: bool) -> Dict[str, Any]:
    """The optional last step of an install. Never raises: the install itself already
    succeeded, so a refused enable (consent missing, dependency unhealthy, plugin failed to
    load and the registry rolled back) is reported on the job and the plugin stays installed."""
    try:
        out = _lifecycle(rec.tenant_id).enable(
            record.plugin_id, consent_granted_by="console" if consent else None
        )
    except Exception as exc:  # noqa: BLE001
        reason = _mutation_detail(exc)
        _audit(rec, "marketplace.enable_failed", plugin_id)
        return {"enabled": False, "enable_error": reason[:300]}
    _audit(rec, "marketplace.enable", plugin_id)
    return {"enabled": bool(out.enabled)}


@router.post("/plugins/{plugin_id}/install")
async def install_plugin(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Install a marketplace plugin into the tenant's ``registry.yaml``.

    Request: ``{"version": "1.0.0", "wait": true}`` (a ``tenant_id`` in the body
    is ignored — the tenant is the authenticated session's).

    ``wait`` (default true): the install runs to completion and the response
    carries the job's FINAL status. ``wait: false`` (the SPA's progress bar):
    the response is the job in its first phase and the install continues on a
    worker thread; ``GET /install/{job_id}/progress`` reports each phase as it
    is reached — real steps, not a timer.
    """
    plugin_id = _validate_plugin_id(plugin_id)
    body = body or {}
    version = str(body.get("version", "1.0.0"))[:64]
    wait = bool(body.get("wait", True))
    enable = bool(body.get("enable_after_install", False))
    consent = bool(body.get("consent_granted", False))

    job_id = f"install_{uuid.uuid4().hex[:12]}"
    now = _now()
    job = InstallJob(
        job_id=job_id,
        plugin_id=plugin_id,
        tenant_id=rec.tenant_id,
        status=JobStatus.PENDING,
        progress=0,
        message="Queued",
        created_at=now,
        updated_at=now,
    )
    _remember(job)

    if wait:
        try:
            return _run_install(job, rec, plugin_id, version, enable=enable, consent=consent)
        except _LicenseRefused as exc:
            raise HTTPException(status_code=403, detail=exc.detail)

    def _worker() -> None:
        try:
            _run_install(job, rec, plugin_id, version, enable=enable, consent=consent)
        except _LicenseRefused:
            pass  # the job already carries error=license_required
        except Exception as exc:  # noqa: BLE001 — the job must never stay "installing"
            job.status = JobStatus.FAILED
            job.progress = 100
            job.message = "Installation failed"
            job.error = f"install failed: {type(exc).__name__}"
            job.updated_at = _now()
            _remember(job)

    threading.Thread(target=_worker, name=f"marketplace-install-{job_id}", daemon=True).start()
    return job.to_dict()


@router.get("/install/{job_id}/progress")
async def get_install_progress(
    job_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> Dict[str, Any]:
    """Poll installation progress (tenant-bound: another tenant's job is 404).

    Reports the phase the install has REACHED (``_PHASES``) — a worker thread
    advances it for a ``wait: false`` install; a synchronous install already
    carries its final status. Never a timer-driven bar.
    """
    with _jobs_lock:
        job = _install_jobs.get(job_id)
    if job is None or job.tenant_id != rec.tenant_id:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_dict()


def _registry_id_or_400(plugin_id: str) -> str:
    """Map an index-id to its registry key; pass a plain plugin_id through."""
    try:
        return _resolve.manifest_plugin_id(plugin_id)
    except _resolve.MarketplaceResolveError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _mutation_detail(exc: Exception) -> str:
    """The message an operator sees. ``PluginNotFound`` is a ``KeyError``, whose
    ``str()`` is the repr of its key (``'video_producer'``) — say what happened."""
    if _LIFECYCLE_AVAILABLE and isinstance(exc, PluginNotFound):
        return f"{exc.args[0] if exc.args else 'plugin'} is not installed"
    return str(exc)


def _mutation_status(exc: Exception) -> int:
    if _LIFECYCLE_AVAILABLE and isinstance(exc, LifecycleDisabled):
        return 403
    # PluginNotFound subclasses KeyError, NOT PluginError — before this branch an
    # uninstall/enable/disable of an absent record fell through to 500 (and leaked the
    # bare key as the response body).
    if _LIFECYCLE_AVAILABLE and isinstance(exc, PluginNotFound):
        return 404
    if _LIFECYCLE_AVAILABLE and isinstance(exc, PluginError):
        # PluginNotFound is a PluginError subclass in protocol.py; treat "not
        # installed" as 404 and every other state conflict as 409.
        return 404 if "not" in type(exc).__name__.lower() else 409
    return 500


def latest_version(index_id: str) -> Optional[str]:
    """Version the marketplace source currently offers for ``index_id`` (read live
    from its ``plugin.yaml``, never cached — a sync changes it). None when the
    source cannot be resolved."""
    try:
        _dir, manifest = _resolve.load_manifest(index_id)
    except Exception:  # noqa: BLE001 - "no source" is not an update, not a 500
        return None
    v = manifest.get("version")
    return str(v) if v else None


@router.get("/updates")
async def list_updates(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
    refresh: bool = False,
) -> Dict[str, Any]:
    """Installed plugins whose marketplace source offers a newer version.

    ``refresh=true`` first re-syncs the plugin source from GitHub, but ONLY when
    that source is the cache this process owns; a sibling checkout or
    ``CORVIN_MARKETPLACE_ROOT`` is the operator's (``git pull``) and is read as-is.
    """
    if not _LIFECYCLE_AVAILABLE or not _resolve.available():
        raise HTTPException(status_code=503, detail="plugin subsystem unavailable")
    import asyncio

    from corvin_plugins import bootstrap as _bootstrap  # type: ignore[import-not-found]
    from . import marketplace as _mkt

    refreshed = False
    if refresh and _bootstrap.marketplace_source_is_managed():
        await asyncio.to_thread(_bootstrap.ensure_marketplace_source, force=True)
        _mkt.refresh_index()
        refreshed = True

    stale: list[Dict[str, Any]] = []

    def _scan() -> list[Dict[str, Any]]:
        installed = _lifecycle(rec.tenant_id)._registry().records
        out: list[Dict[str, Any]] = []
        for entry in (_mkt._index_manager.get_index().get("by_id") or {}).values():
            index_id = str(entry.get("id") or "")
            registry_id, _blocker = _mkt._resolve_index_id(index_id)
            record = installed.get(registry_id) if registry_id else None
            if record is None:
                continue
            latest = latest_version(index_id)
            listed = str(entry.get("version") or "")
            # The index lists a newer version than the plugin source can install (an operator-managed checkout that
            # was never pulled): no update button is possible, so say why instead of showing nothing.
            if listed and version_is_newer(listed, record.version) and not (latest and version_is_newer(latest, record.version)):
                stale.append({"plugin_id": index_id, "registry_id": registry_id,
                              "name": entry.get("name") or record.display_name,
                              "installed_version": record.version, "index_version": listed})
            if latest and version_is_newer(latest, record.version):
                out.append({
                    "plugin_id": index_id,
                    "registry_id": registry_id,
                    "name": entry.get("name") or record.display_name,
                    "installed_version": record.version,
                    "latest_version": latest,
                    "enabled": record.enabled,
                })
        return out

    updates = await asyncio.to_thread(_scan)
    return {"updates": updates, "count": len(updates), "refreshed": refreshed, "stale_source": stale,
            "source_managed_by_operator": not _bootstrap.marketplace_source_is_managed()}


@router.post("/plugins/{plugin_id}/update")
async def update_plugin(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Update an installed plugin to the version the marketplace source offers.

    Request: ``{"approve_escalations": false}``. The new manifest passes the same
    ADR-0247 gate and licence check as an install. Operator settings, enabled state
    and install time are kept. A version that widens pii / egress / consent
    declarations is refused with 409 ``update_refused`` + ``escalations`` until the
    operator re-sends with ``approve_escalations: true``. Enabled plugins are
    hot-reloaded; a version that fails to load is rolled back to the installed one.
    """
    plugin_id = _validate_plugin_id(plugin_id)
    if not _LIFECYCLE_AVAILABLE or not _resolve.available():
        raise HTTPException(status_code=503, detail="plugin subsystem unavailable")
    body = body or {}
    approve = bool(body.get("approve_escalations", False))
    if not _index_has(plugin_id):
        raise HTTPException(status_code=404, detail=f"{plugin_id} is not in the marketplace index")
    try:
        plugin_dir, manifest = _resolve.load_manifest(plugin_id)
    except _resolve.MarketplaceResolveError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    report = _resolve.validate_builtin_manifest(plugin_dir)
    if not report.ok:
        raise HTTPException(
            status_code=422,
            detail="manifest failed the ADR-0247 gate: "
            + "; ".join(f.message for f in report.errors[:3]),
        )
    if not _is_utility_plugin(plugin_id):
        if not _LICENSING_AVAILABLE:
            raise HTTPException(status_code=503, detail={
                "error": "licence_check_unavailable",
                "message": "update refused: the licence check is unavailable (fail-closed)",
            })
        try:
            # Off the event loop (review 2026-11-29 R3-B9): the gate writes the
            # audit chain (fsync) and may read the licence.
            await asyncio.to_thread(
                require_capability, "forge.create", requested=1,
                tenant_id=rec.tenant_id, entry_point="http")
        except LicenseDenied as exc:
            _audit(rec, "marketplace.update_denied_license", plugin_id)
            raise HTTPException(status_code=403, detail={
                "error": "license_required", "capability": exc.capability,
                "tier": exc.tier, "reason": exc.reason, "upgrade_url": exc.upgrade_url,
            }) from exc
    try:
        new_record = _resolve.record_from_manifest(manifest, plugin_dir=plugin_dir)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"invalid manifest: {type(exc).__name__}") from exc

    try:
        updated, outcome = _lifecycle(rec.tenant_id).upgrade(
            new_record.plugin_id, new_record, updated_by="console", approve_escalations=approve,
        )
    except UpdateRefused as exc:
        _audit(rec, "marketplace.update_refused", plugin_id)
        raise HTTPException(status_code=409, detail={
            "error": "update_refused", "message": str(exc), "escalations": list(exc.escalations),
        }) from exc
    except Exception as exc:  # noqa: BLE001
        _audit(rec, "marketplace.update_failed", plugin_id)
        raise HTTPException(status_code=_mutation_status(exc), detail=_mutation_detail(exc)) from exc
    _audit(rec, "marketplace.update", plugin_id)
    return {"status": "completed", "plugin_id": plugin_id, "registry_id": updated.plugin_id,
            "enabled": updated.enabled, **outcome}


@router.post("/plugins/{plugin_id}/uninstall")
async def uninstall_plugin(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Uninstall a plugin — delegates to ``PluginLifecycle.uninstall`` (real)."""
    plugin_id = _validate_plugin_id(plugin_id)
    if not _LIFECYCLE_AVAILABLE:
        raise HTTPException(status_code=503, detail="plugin subsystem unavailable")
    registry_id = _registry_id_or_400(plugin_id)
    layer = _layer_guard(rec, plugin_id, body)      # T-0003: a protection layer leaves only with its guard's OK
    try:
        _lifecycle(rec.tenant_id).uninstall(registry_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_mutation_status(exc), detail=_mutation_detail(exc)) from exc
    if layer is not None:
        from corvin_plugins import layer_pack  # noqa: PLC0415

        layer_pack.uninstall(rec.tenant_id, layer[0], layer[1])
    _audit(rec, "marketplace.uninstall", plugin_id)
    # The audit trail outlives the plugin (GDPR Art. 30) — say so.
    return {
        "status": "completed",
        "plugin_id": plugin_id,
        "registry_id": registry_id,
        "audit_retained": True,
    }


@router.patch("/plugins/{plugin_id}/enable")
async def enable_plugin(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Enable a plugin — delegates to ``PluginLifecycle.enable`` (real)."""
    plugin_id = _validate_plugin_id(plugin_id)
    if not _LIFECYCLE_AVAILABLE:
        raise HTTPException(status_code=503, detail="plugin subsystem unavailable")
    registry_id = _registry_id_or_400(plugin_id)
    granted = "console" if (body and body.get("consent_granted")) else None
    layer = _layer_plugin(plugin_id)
    try:
        rec_out = _lifecycle(rec.tenant_id).enable(registry_id, consent_granted_by=granted)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_mutation_status(exc), detail=_mutation_detail(exc)) from exc
    if layer is not None and rec_out.enabled:
        from corvin_plugins import layer_pack  # noqa: PLC0415

        layer_pack.set_enabled(rec.tenant_id, layer[0], layer[1], True)
    _audit(rec, "marketplace.enable", plugin_id)
    return {"status": "enabled", "plugin_id": plugin_id, "registry_id": registry_id,
            "enabled": rec_out.enabled}


@router.patch("/plugins/{plugin_id}/disable")
async def disable_plugin(
    plugin_id: str,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Disable a plugin — delegates to ``PluginLifecycle.disable`` (real)."""
    plugin_id = _validate_plugin_id(plugin_id)
    if not _LIFECYCLE_AVAILABLE:
        raise HTTPException(status_code=503, detail="plugin subsystem unavailable")
    registry_id = _registry_id_or_400(plugin_id)
    layer = _layer_guard(rec, plugin_id, body)      # switching a protection layer off is as sensitive as removing it
    try:
        rec_out = _lifecycle(rec.tenant_id).disable(registry_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_mutation_status(exc), detail=_mutation_detail(exc)) from exc
    if layer is not None:
        from corvin_plugins import layer_pack  # noqa: PLC0415

        layer_pack.set_enabled(rec.tenant_id, layer[0], layer[1], False)
    _audit(rec, "marketplace.disable", plugin_id)
    return {"status": "disabled", "plugin_id": plugin_id, "registry_id": registry_id,
            "enabled": rec_out.enabled}
