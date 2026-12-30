"""``GET /v1/console/capabilities`` — the versioned capability manifest (ADR-0357, P3).

The shell renders its navigation and routes from THIS manifest instead of trusting
its own hardcoded panel list. A panel in the frontend registry declares a
``requiredCapability`` and/or ``requiredFlag`` (ADR-0353 P1 already added those
fields); the shell mounts a panel only when the manifest reports the capability
present and the flag on. The ``contract_version`` lets the shell refuse to render
against a manifest whose shape it does not understand — the forward-compat hinge
for P4 (panel SDK) and P7 (loader-supplied panels).

Why a server manifest at all: today the panel list lives in the SPA bundle, so a
headless or stripped install, an operator who disabled a subsystem, or (P7) a
loader-supplied external panel would all be invisible to the shell's own idea of
"what exists". The backend is the only place that knows which capabilities are
actually wired and which flags are on for THIS tenant. This route is that SSOT.

Scope (P3): the capability list is the set the backend provides; the flags are
read live per tenant. Deriving the capability list dynamically from the mounted
routers — so it can never drift from what is actually served — is a later
refinement (P7, when panels register as plugins). The version discipline is what
makes that later change non-breaking.
"""
from __future__ import annotations

import asyncio
import re
import threading
import time

from typing import Any

from fastapi import APIRouter, Depends

from ..deps import require_session

router = APIRouter(prefix="/capabilities", tags=["console-capabilities"])

#: Bump when the manifest SHAPE changes in a way the shell must understand
#: (a renamed/removed field, a changed gating semantic). Adding a capability id or
#: a flag to the lists below is NOT a shape change and does NOT bump this.
CONTRACT_VERSION = "1"

#: The capabilities the backend provides, keyed by the id the frontend registry
#: gates against (ConsolePanel.requiredCapability / the panel route id). SSOT for
#: "what panels may the shell mount". Keep in sync with the panel registry until
#: P7 derives this from the plugin loader.
CORE_CAPABILITIES: tuple[str, ...] = (
    "dashboard", "sessions", "audit", "tasks", "personas", "engines",
    "bridges", "voice", "forge", "skills", "packages", "ldd",
    "compliance", "files", "memory", "compute", "space",
    "talent", "settings", "vibe-engineering",
)

#: Timeout for os.capabilities Skill execution (seconds). On cold-start, the
#: Skill may not be loaded yet; we fail-closed (all flags False) after 1 second
#: to avoid hanging the manifest endpoint and hiding the Vibe sidebar.
_OS_CAPABILITIES_TIMEOUT_S = 1.0

#: Feature flags a panel may gate on (ConsolePanel.requiredFlag). Read live per
#: tenant. A flag absent from the flags module resolves to False (ship-dark safe).
#: ALL FLAGS FROM feature_flags.REGISTRY MUST BE HERE to be discoverable in the
#: Settings UI. Missing here = manifest never carries the key = flag stays hidden forever.
GATED_FLAGS: tuple[str, ...] = (
    # Core UI flags
    "vibe_engineering",
    "vibe_engineering_active",
    "console_web_surface_plugin",
    "console_auto_reload",
    "console_marketplace_panel",
    "frontend_forge",
    "package_marketplace_ui",

    # Validation & Security
    "validator_factory_enabled",
    "file_permissions_enabled",
    "dual_gate_pipeline_enabled",
    "dual_gate_pii_detection_enabled",
    "dual_gate_queue_integrity_enabled",
    "queue_corruption_detection_enabled",

    # Execution & Context
    "execution_context_badge",
    "vibe_engineering_active",
    "auto_load_github_repo",
    "cel_cache_stable",
    "cel_brief_includes_content",
    "cel_load_bearing_anchor",

    # Delegation & Models
    "ccc_command_routing",
    "acs_context_sync",
    "tde_shadow_measurement",
    "tde_measurement_collection",
    "bridge_task_supervision",
    "bridge_task_progress_updates",
    "bridge_big_data_delegation",
    "bridge_worker_engine_parity",
    "bridge_tde_execution",
    "delegation_badge",
    "live_model_discovery",
    "model_catalog_auto_refresh",

    # Plugins & Extensions
    "plugin_health_monitoring",
    "plugin_runtime_lifecycle",
    "plugin_trust_enforcement",
    "plugin_self_healing",
    "plugin_console_surface",
    "plugin_extension_points",
    "admin_control_plane",
    "bridge_supervisor_plugins",

    # Plugin Builder
    "plugin_builder_enabled",
    "plugin_builder_idea_first_interview",
    "plugin_builder_checkpoint_review",
    "plugin_builder_generate_e2e_tests",
    "plugin_builder_ideas_mode",

    # A2A & Network
    "a2a_relay_fallback",
    "a2a_lan_bind",

    # Advanced Features
    "headless_api_mode",
    "browser_automation",

    # Learning Infrastructure
    "outcome_feedback_loop",
    "cross_device_sync",
    "memory_confidence_gate_enabled",
    "per_stage_token_budgeting",
    "adaptive_context_routing",
    "learning_gap_3_attribution",
    "learning_gap_6_cost_learning",
    "learning_gap_7_operator_feedback",
    "learning_enabled",
    "skill_forge_enabled",

    # Video Producer
    "video_producer_enabled",
)


#: Short per-tenant cache of the gated-flag manifest. The SPA re-fetches the
#: manifest continuously (build-freshness poll, panel gating); executing
#: ``os.capabilities`` for every request produced hundreds of audited skill
#: executions per ten minutes (F31). Five seconds is well under any operator
#: expectation, and the features toggle route invalidates explicitly, so a
#: toggle is still reflected on the very next request.
_FLAGS_TTL_S = 5.0
_flags_cache: dict[str, tuple[float, dict[str, bool]]] = {}
_flags_lock = threading.Lock()


def invalidate_flags_cache(tenant_id: str | None = None) -> None:
    """Drop the cached manifest flags (one tenant, or all)."""
    with _flags_lock:
        if tenant_id is None:
            _flags_cache.clear()
        else:
            _flags_cache.pop(tenant_id, None)


def _read_flags(tenant_id: str) -> dict[str, bool]:
    """Read the gated flags for a tenant via os.capabilities Skill (cached ≤5 s)."""
    now = time.monotonic()
    with _flags_lock:
        hit = _flags_cache.get(tenant_id)
        if hit is not None and now - hit[0] < _FLAGS_TTL_S:
            return dict(hit[1])
    flags = _read_flags_uncached(tenant_id)
    with _flags_lock:
        _flags_cache[tenant_id] = (now, dict(flags))
    return flags


def _read_flags_uncached(tenant_id: str) -> dict[str, bool]:
    """Read the gated flags for a tenant via os.capabilities Skill.

    Phase 1 k=2-5 refactoring: Uses Skill instead of feature_flags module.
    Every failure mode (Skill unavailable, flag unregistered, timeout) resolves the flag to
    False — a panel gated on an unreadable flag stays hidden, which is the safe direction.

    On cold-start, the os.capabilities Skill may not be loaded yet. We use a 1-second
    timeout (OS_CAPABILITIES_TIMEOUT_S) to prevent hanging the manifest endpoint, which
    would hide the Vibe sidebar for the operator.
    """
    try:
        from core.skills.skill_registry_phase1 import get_registry
    except Exception:  # noqa: BLE001
        return {flag: False for flag in GATED_FLAGS}

    try:
        registry = get_registry()
        start_time = time.monotonic()
        result = registry.execute(
            "os.capabilities",
            {"tenant_id": tenant_id, "gated_flags": list(GATED_FLAGS)},
            lom="core/console/corvin_console/routes/capabilities.py:_read_flags_uncached",
        )
        elapsed = time.monotonic() - start_time

        # Check if execution took too long (cold-start timeout scenario)
        if elapsed > _OS_CAPABILITIES_TIMEOUT_S:
            # Skill took too long; degrade gracefully
            return {flag: False for flag in GATED_FLAGS}

        if result.status == "success":
            return result.output.get("flags", {flag: False for flag in GATED_FLAGS})
        return {flag: False for flag in GATED_FLAGS}
    except Exception:  # noqa: BLE001 — Skill execution failure (timeout, unavailable, etc.) → all flags off
        return {flag: False for flag in GATED_FLAGS}


#: ADR-2368 (T-0669): a page bundled in the core frontend that frames a plugin's own loopback server names that server here - pinned
#: against the page's constant by test_panel_catalog_e2e.py (trading-agent.tsx TRADING_AGENT_PANEL_BASE).
COMPONENT_FRAME_ORIGINS: dict[str, tuple[str, ...]] = {"TradingAgentPage": ("http://127.0.0.1:8780",)}
_LOOPBACK_ORIGIN = re.compile(r"http://(127\.0\.0\.1|localhost):\d{1,5}")


def frame_origins_of(p: dict) -> list[str]:
    """ADR-2368: the loopback origins a plugin panel may frame - its declared ``frame_origins``, the origin of an iframe panel's ``src``,
    and what the core declares for a bundled page. Anything not ``http://127.0.0.1|localhost:<port>`` is dropped. The IDE's console
    window lets its page frame exactly these (and itself), nothing else."""
    found: list[str] = []
    for o in p.get("frame_origins") or []:
        if isinstance(o, str):
            found.append(o.rstrip("/"))
    if p.get("element_kind") == "iframe" and isinstance(p.get("src"), str):
        m = re.match(r"(http://[^/]+)", p["src"])
        if m:
            found.append(m.group(1))
    found.extend(COMPONENT_FRAME_ORIGINS.get(p.get("component") or "", ()))
    return sorted({o for o in found if _LOOPBACK_ORIGIN.fullmatch(o)})


def _plugin_panel_element(p: dict) -> dict:
    """Build the PanelElement for a registered plugin panel.

    Defaults to the generic "plugin-inspector" kind — a plugin gets a working
    Console panel (config + audit + enable/disable) with zero bundled frontend
    code, which is what makes install/uninstall not require a redeploy. A
    plugin that ships its own bundled React page instead declared
    element_kind="react-component" (+ component) or "iframe" (+ src) when it
    registered (see PluginPanelRegistry.register_panel/ensure_panel).
    """
    kind = p.get("element_kind") or "plugin-inspector"
    if kind == "react-component" and p.get("component"):
        return {"kind": "react-component", "component": p["component"]}
    if kind == "iframe" and p.get("src"):
        return {"kind": "iframe", "src": p["src"]}
    return {"kind": "plugin-inspector", "plugin_id": p["plugin_id"]}


def _plugin_is_enabled(tenant_id: str, plugin_id: str) -> bool:
    """True iff the tenant registry has ``plugin_id`` installed and enabled.
    Fail-closed: an unreadable registry lists no plugin panels."""
    try:
        from .plugins import _PLUGINS_AVAILABLE, _load

        if not _PLUGINS_AVAILABLE:
            return False
        record = _load(tenant_id).records.get(plugin_id)
        return bool(record is not None and getattr(record, "enabled", False))
    except Exception:  # noqa: BLE001
        return False


def _installed_records(tenant_id: str) -> dict[str, Any]:
    """The tenant registry's records, read once per request ({} when unreadable: no plugin panel is listed)."""
    try:
        from .plugins import _PLUGINS_AVAILABLE, _load

        return dict(_load(tenant_id).records) if _PLUGINS_AVAILABLE else {}
    except Exception:  # noqa: BLE001
        return {}


def _unregistered_panels(records: dict[str, Any], known: set[str]) -> list[dict]:
    """Entries for plugins enabled before every plugin got one: enabled, but no row in the panel registry."""
    from corvin_plugins.state import default_console_panel

    return [{"plugin_id": pid, **(r.console_panel or default_console_panel(r))}
            for pid, r in sorted(records.items()) if r.enabled and pid not in known]


def _listed_panel_element(record: Any, p: dict) -> dict:
    """What the sidebar entry mounts. A plugin without a page of its own - and any plugin not enabled yet -
    gets the shell's registry panel (real state, settings, enable): the shell mounts it for a component name
    it does not ship. The bare ``plugin-inspector`` kind shows none of that."""
    element = _plugin_panel_element(p)
    if element["kind"] == "plugin-inspector" or not record.enabled:
        return {"kind": "react-component", "component": "InstalledPluginPage"}
    return element


def _get_plugin_panels(tenant_id: str = "_default") -> list[dict]:
    """Get all auto-registered plugin panels (Phase 3 Integration).

    Returns panels registered by installed plugins via PluginPanelRegistry,
    scoped to the caller's tenant (plugins — and their panels — are
    tenant-scoped state; CLAUDE.md § Multi-tenant axis). Schema matches
    frontend PanelDescriptor (ADR-0561 Phase 3). Degrades gracefully if the
    registry is unavailable.
    """
    try:
        from core.plugins.plugin_panel_registry import get_panel_registry
        registry = get_panel_registry(tenant_id)
        panels = registry.get_all_enabled_panels()
        # ADR-0892: the panel registry is a cache of what plugins declared; the
        # tenant plugin registry is the truth about what is installed and
        # enabled. A stale entry (a plugin uninstalled by another tool, or a
        # panel registered by a script on 2026-09-09 for a plugin that was never
        # installed) put "Video Producer" in the sidebar with nothing behind it.
        # An installed plugin is listed at once; a disabled one hides its panel entry
        # (PluginLifecycle._sync_console_panel), so "installed" is the test here.
        records = _installed_records(tenant_id)
        panels = [p for p in panels if p.get("plugin_id", "") in records]
        panels += _unregistered_panels(records, {p.get("plugin_id", "") for p in registry.data.get("panels", [])})
        return [
            {
                "id": f"plugin-{p['plugin_id']}",
                "title": p.get("label", p["plugin_id"]),
                "route": p["route"],
                "icon": p.get("icon", "Package"),
                "kind": "plugin",
                "source": "installed",
                "nav_group": p.get("group", "marketplace"),
                "requiredFlag": None,
                "requiredCapability": None,
                "element": _listed_panel_element(records[p["plugin_id"]], p),
                "version": p.get("version", "1.0.0"),
                "audit_events": ["console_panel_opened", "plugin_executed"],
                "tenant_scoped": True,
                # ADR-2368: the author keeps the panel out of the IDE (`ide: false`) or marks it sensitive (offered in the IDE
                # only after the person allows it)
                "ide": p.get("ide", True) is not False,
                "sensitive": p.get("sensitive") is True,
                "frame_origins": frame_origins_of(p),
            }
            for p in panels
        ]
    except Exception:  # noqa: BLE001
        # Registry unavailable: no plugin panels available, but Console still works
        return []


@router.get("")
async def get_capabilities(session: Any = Depends(require_session)) -> dict:
    """Return the versioned capability manifest for the caller's tenant."""
    tenant_id = getattr(session, "tenant_id", None) or "_default"
    return {
        "contract_version": CONTRACT_VERSION,
        "capabilities": list(CORE_CAPABILITIES),
        "flags": _read_flags(tenant_id),
        "plugin_panels": await asyncio.to_thread(_get_plugin_panels, tenant_id),  # Phase 3: auto-registered panels
    }


def _loaded_web_surfaces() -> list[dict]:
    """List the web_surface plugins the plugin loader actually loaded (ADR-0365 P7).

    Closes the P2.5→P7 loop: the Console (and any future UI) is DECLARED as a
    web_surface plugin (ADR-0356), the loader loads it when its ship-dark flag is on,
    and this reads them back from the live registry so the shell can see which
    surfaces exist — not what the SPA bundle happened to hardcode. Every failure
    (registry absent, plugin missing an attr) degrades to an empty list: on a default
    install no web_surface is declared, so this is empty, and the shell falls back to
    its built-in panel list exactly as before (ship-dark)."""
    try:
        from corvin_plugins.registry import plugins_by_boot_layer  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return []
    surfaces: list[dict] = []
    seen: set[str] = set()
    for boot_layer in ("bundled", "installed"):
        try:
            plugins = plugins_by_boot_layer(boot_layer)
        except Exception:  # noqa: BLE001
            continue
        for p in plugins:
            if getattr(p, "plugin_type", None) != "web_surface":
                continue
            pid = getattr(p, "plugin_id", None)
            if not pid or pid in seen:
                continue
            seen.add(pid)
            has_spa = False
            try:
                fn = getattr(p, "spa_dist_dir", None)
                has_spa = callable(fn) and fn() is not None
            except Exception:  # noqa: BLE001 — a surface that can't answer is not mounted
                has_spa = False
            surfaces.append({
                "id": pid,
                "mount_path": getattr(p, "mount_path", None),
                "boot_layer": boot_layer,
                "has_spa": has_spa,
            })
    return surfaces


@router.get("/surfaces")
async def get_surfaces(session: Any = Depends(require_session)) -> dict:
    """Return the web_surface plugins the loader has loaded (ADR-0365 P7)."""
    return {"surfaces": _loaded_web_surfaces()}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# ADR-0561: Console UI System Redesign — Unified Panel Manifest
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Optional


def _get_builtin_panels() -> list[dict]:
    """All builtin (hardcoded) Console panels (ADR-0561 Phase 1)."""
    return [
        # Primary group
        {
            "id": "chat",
            "title": "Chat",
            "route": "chat",
            "icon": "MessagesSquare",
            "kind": "feature",
            "source": "builtin",
            "nav_group": "primary",
            "requiredFlag": None,
            "requiredCapability": None,
            "element": {"kind": "react-component", "component": "ChatPage"},
            "version": "1.0.0",
            "audit_events": ["console_panel_opened"],
            "tenant_scoped": True,
        },
        {
            "id": "dashboard",
            "title": "Dashboard",
            "route": "dashboard",
            "icon": "LayoutDashboard",
            "kind": "feature",
            "source": "builtin",
            "nav_group": "primary",
            "requiredFlag": None,
            "requiredCapability": None,
            "element": {"kind": "react-component", "component": "DashboardPage"},
            "version": "1.0.0",
            "audit_events": ["console_panel_opened"],
            "tenant_scoped": True,
        },
        # Vibe Engineering group (ADR-0561 Phase 4-5)
        {
            "id": "vibe-engineering",
            # Named after what it shows since 2026-09-05: the route id stays
            # `vibe-engineering` (sidebar, registry, bookmarks all address it),
            # only the visible title changed.
            "title": "Learning Dashboard",
            "route": "vibe-engineering",
            "icon": "TrendingUp",
            "kind": "feature",
            "source": "builtin",
            "nav_group": "vibe",
            # Ungated on purpose (mirrors src/panels/registry.tsx, where only the
            # sidebar entry gates on `vibe_engineering`). The key MUST be present:
            # the gating loop below indexes it strictly, and dropping the line in
            # 4fdd32a5 turned every manifest request into a 500 (2026-09-04).
            "requiredFlag": None,
            "requiredCapability": None,
            "element": {"kind": "react-component", "component": "VibeDashboard"},
            "version": "1.0.0",
            "audit_events": ["console_panel_opened"],
            "tenant_scoped": True,
        },
        # More builtin panels...
        # The standalone "skills" panel was removed on 2026-09-20: it served
        # the SAME records as Forge's Skills tab (/v1/console/skills and
        # /v1/console/forge/skills both return the tenant's 643 skills), so
        # the page was a duplicate view. The frontend redirects /app/skills
        # to /app/forge?tab=skills.
        #
        # It has to go HERE too, not only from the frontend's NAV_GROUPS:
        # mergeManifestNav() appends any manifest panel whose route is not
        # already linked in the sidebar, so leaving this entry would have
        # silently re-added the very item that was just removed — and
        # manifestPanelRoutes() would have tried to mount /app/skills from a
        # "SkillsPage" component name the frontend no longer resolves,
        # racing the redirect for the same path.
        {
            # ONE marketplace (ADR-0892). Until 2026-09-19 this declared route
            # "plugin-center" → component "PluginCenterPage", which the SPA had
            # deleted: the sidebar showed a second "Marketplace" entry that opened
            # the 404 page. The route and component now match the static panel,
            # so mergeManifestNav dedupes it by path instead of doubling it.
            "id": "plugins",
            "title": "Marketplace",
            "route": "marketplace",
            "icon": "Blocks",
            "kind": "feature",
            "source": "builtin",
            "nav_group": "marketplace",
            "requiredFlag": None,
            "requiredCapability": None,
            "element": {"kind": "react-component", "component": "MarketplacePage"},
            "version": "1.0.0",
            "audit_events": ["console_panel_opened"],
            "tenant_scoped": True,
        },
        {
            "id": "settings",
            "title": "Settings",
            "route": "settings",
            "icon": "Settings",
            "kind": "feature",
            "source": "builtin",
            "nav_group": "system",
            "requiredFlag": None,
            "requiredCapability": None,
            "element": {"kind": "react-component", "component": "SettingsPage"},
            "version": "1.0.0",
            "audit_events": ["console_panel_opened"],
            "tenant_scoped": True,
        },
    ]


def _get_skill_panels(gated_flags: dict[str, bool]) -> list[dict]:
    """Auto-registered panels for all installed Skills (ADR-0561 Phase 3)."""
    try:
        from core.skills.skill_registry_phase1 import get_registry
        registry = get_registry()
        skills = registry.list_all()

        panels = []
        for skill in skills:
            skill_id = getattr(skill, "id", None)
            if not skill_id:
                continue

            # Only OS-skills get auto-panels for now
            if not skill_id.startswith("os."):
                continue

            panels.append({
                "id": f"skill-{skill_id.replace('.', '-')}",
                "title": getattr(skill, "title", skill_id),
                "route": f"skills/{skill_id.replace('.', '-')}",
                "icon": "Zap",
                "kind": "skill",
                "source": "builtin",
                "nav_group": "build",
                "requiredFlag": None,
                "requiredCapability": None,
                "element": {
                    "kind": "skill-inspector",
                    "skill_id": skill_id,
                },
                "version": getattr(skill, "version", "1.0.0"),
                "audit_events": ["console_panel_opened", "skill_executed"],
                "tenant_scoped": True,
            })
        return panels
    except Exception:  # noqa: BLE001
        return []


def _get_nav_groups(panels: list[dict], flags: dict[str, bool]) -> list[dict]:
    """Generate nav groups from gated panels (ADR-0561).

    Until 2026-09-12, ``kind == "plugin"`` panels were included in ``panels``
    (so their ROUTE mounted) but never referenced by any group here — so an
    installed, enabled plugin panel was reachable only by typing its URL, and
    invisible in the sidebar (the video-producer plugin panel report). Every
    plugin panel now lands in the "marketplace" group, alongside the
    Marketplace hub itself (the renamed "Plugins & Extensions" panel). This
    group is rebuilt from the live PluginPanelRegistry on every manifest
    request, so installing/enabling a plugin panel makes it appear directly
    under Marketplace and disabling/uninstalling makes it disappear — no
    frontend redeploy. The frontend's static "marketplace" NAV_GROUPS entry
    (layout.tsx) already links the hub panel itself; mergeManifestNav is
    additive-only, so listing "plugins" here too is a documented no-op (same
    pattern as the "vibe" group below), not a duplicate.
    """
    plugin_items = [{"panel_id": p["id"]} for p in panels if p["kind"] == "plugin"]
    return [
        {
            "id": "primary",
            "label": None,
            "collapsible": False,
            "defaultOpen": True,
            "items": [
                {"panel_id": "chat"},
                {"panel_id": "dashboard"},
            ],
        },
        {
            "id": "vibe",
            "label": "Vibe Engineering",
            "collapsible": True,
            "defaultOpen": True,
            "items": [
                {"panel_id": "vibe-engineering"},
            ],
        },
        {
            "id": "marketplace",
            "label": "Plugins",
            "collapsible": True,
            "defaultOpen": True,
            "items": [{"panel_id": "plugins"}] + plugin_items,
        },
        {
            "id": "build",
            "label": "Build",
            "collapsible": True,
            "defaultOpen": True,
            "items": [
                {"panel_id": p["id"]} for p in panels
                if p["kind"] == "skill" and p["nav_group"] == "build"
            ],
        },
        {
            "id": "system",
            "label": "System",
            "collapsible": True,
            "defaultOpen": False,
            "items": [
                {"panel_id": "settings"},
            ],
        },
    ]


def _get_learning_loops(tenant_id: str = "_default") -> list[dict]:
    """Learning loops declared by the tenant's installed, enabled plugins (ADR-0906).

    The declarations were validated when the plugin was installed
    (``marketplace_resolve.record_from_manifest``) and live on its registry record,
    exactly like ``console_panel``. Until 2026-10-26 this function imported a
    ``PluginRegistry`` that ``plugin_manager_v2`` does not define; the ``ImportError``
    was swallowed, so it returned ``[]`` for every install and no plugin loop could
    ever appear. A record that is installed but disabled declares nothing: its loop
    cannot produce events.

    Fail-closed: an unreadable registry yields no loops, never a guess. Runtime
    metrics are NOT part of a declaration and are not invented here; the panel
    measures them (``learning_analytics``).
    """
    try:
        from .plugins import _PLUGINS_AVAILABLE, _load

        if not _PLUGINS_AVAILABLE:
            return []
        records = _load(tenant_id).records
    except Exception:  # noqa: BLE001
        return []

    loops: list[dict] = []
    for plugin_id, record in sorted(records.items()):
        if not getattr(record, "enabled", False):
            continue
        for loop in getattr(record, "learning_loops", None) or []:
            if not isinstance(loop, dict) or not loop.get("id"):
                continue
            loops.append({
                "loop_id": f"{plugin_id}:{loop['id']}",
                "plugin_id": plugin_id,
                "description": loop.get("description", ""),
                "event_source": loop.get("event_source", ""),
                "feedback_types": list(loop.get("feedback_types") or []),
                "aggregation": loop.get("aggregation", "rolling_mean_7d"),
                "health_threshold": loop.get("health_threshold"),
                "dormancy_alert_hours": loop.get("dormancy_alert_hours", 24),
                "owner_skill": loop.get("owner_skill"),
            })
    return loops


def _compute_manifest_hash(manifest: dict) -> str:
    """Compute a stable hash of the manifest for caching/invalidation (ADR-0561)."""
    # Hash panels + nav_groups + learning_loops (ignore timestamps and hash itself)
    data = {
        "panels": [
            {k: v for k, v in p.items() if k != "lom"}
            for p in manifest.get("panels", [])
        ],
        "nav_groups": manifest.get("nav_groups", []),
        "learning_loops": [
            {k: v for k, v in l.items() if k not in ("last_event_ts", "event_count_7d", "health_score", "status")}
            for l in manifest.get("learning_loops", [])
        ],
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True).encode()
    ).hexdigest()


#: ADR-2368: panel ids that are sensitive whatever the build says (secrets, backup/restore, audit exports, users/roles, licence,
#: consent). A panel here or marked `sensitive` is listed with `sensitive: true`; the IDE offers it only after the person allows it.
SENSITIVE_PANEL_IDS = frozenset({"api-keys", "tenant-backup", "compliance", "people", "orgs", "license", "licensing-audit",
                                 "consent", "secrets", "vault"})
#: The catalog of the served build (the same dist/ that app.py mounts).
_CATALOG_FILE = Path(__file__).resolve().parents[1] / "web-next" / "dist" / "panel-catalog.json"


def _served_catalog() -> dict:
    """The panel catalog of the build this console serves (``dist/panel-catalog.json``, written by vite-panel-catalog.mjs).
    Missing or unreadable: an empty list plus the reason - never invented entries."""
    p = _CATALOG_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        panels = data.get("panels") if isinstance(data, dict) else None
        if not isinstance(panels, list):
            return {"panels": [], "reason": "the served build has no readable panel catalog"}
        return {"panels": [x for x in panels if isinstance(x, dict)], "reason": None}
    except FileNotFoundError:
        return {"panels": [], "reason": "the served build has no panel catalog (built before ADR-2368)"}
    except Exception:  # noqa: BLE001
        return {"panels": [], "reason": "the served build's panel catalog is unreadable"}


_ELEMENT_ID = re.compile(r"[a-z0-9-]+\.[a-z0-9][a-z0-9-]{0,47}")


def _declared_elements(panel_id: str, raw: Any) -> list[dict]:
    """ADR-2370: a panel's build-time declared elements, re-validated here (the build checks the same): id ``<panel>.<element>`` of THIS
    panel, kind field|button, a label; ``safe`` only on a button. Anything else is dropped."""
    out: list[dict] = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict):
            continue
        eid, kind, label = e.get("id"), e.get("kind"), e.get("label")
        if not (isinstance(eid, str) and _ELEMENT_ID.fullmatch(eid) and eid.split(".")[0] == panel_id):
            continue
        if kind not in ("field", "button") or not isinstance(label, str) or not label.strip() or len(label) > 80:
            continue
        out.append({"id": eid, "kind": kind, "label": label, "safe": kind == "button" and e.get("safe") is True})
    return out


def _generated_panels(tenant_id: str) -> list[dict]:
    """The tenant's generated panels (ADR-0366) as catalog entries: a page like any other, no declared elements."""
    try:
        from .panels import _stored_panels

        return [{"id": pid, "title": str(meta.get("title") or pid), "route": f"/app/{pid}", "group": "Plugins",
                 "icon": "Sparkles", "source": "ai", "ide": True, "sensitive": False, "elements": []}
                for pid, meta in sorted(_stored_panels(tenant_id).items())]
    except Exception:  # noqa: BLE001 - unreadable generated panels must not empty the catalog
        return []


def panels_catalog(gated_panels: list[dict], flags: dict, tier: Any, tenant_id: str | None = None) -> dict:
    """ADR-2368: the build's core panels gated like the sidebar (flag, capability, tier) plus the gated plugin panels; each with
    ``ide`` and ``sensitive``. The chat itself is not a window of this kind (the IDE has its own chat)."""
    served = _served_catalog()
    out: list[dict] = []
    seen: set[str] = set()
    for c in served["panels"]:
        pid, route = c.get("id"), c.get("route")
        if not isinstance(pid, str) or not isinstance(route, str) or not route.startswith("/app/") or pid == "chat" or pid in seen:
            continue
        if c.get("requiredFlag") and not flags.get(c["requiredFlag"], False):
            continue
        if c.get("requiredCapability") and c["requiredCapability"] not in CORE_CAPABILITIES:
            continue
        tiers = c.get("requiredTier")
        if isinstance(tiers, list) and tier not in tiers:
            continue
        seen.add(pid)
        sensitive = c.get("sensitive") is True or pid in SENSITIVE_PANEL_IDS
        out.append({"id": pid, "title": str(c.get("title") or pid), "route": route, "group": c.get("group_label") or c.get("group"),
                    "icon": c.get("icon"), "source": "core", "ide": c.get("ide", True) is not False,
                    "sensitive": sensitive,
                    # ADR-2370: the elements Corvin may operate - declared in the source, read at build time; NEVER for a sensitive panel
                    "elements": [] if sensitive else _declared_elements(pid, c.get("elements"))})
    for p in gated_panels:
        if p.get("kind") != "plugin" or not isinstance(p.get("route"), str):
            continue
        route = p["route"] if p["route"].startswith("/") else f"/app/{p['route']}"
        out.append({"id": p["id"], "title": p.get("title") or p["id"], "route": route, "group": "Plugins", "icon": p.get("icon"),
                    "source": "plugin", "element_kind": (p.get("element") or {}).get("kind"), "ide": p.get("ide", True) is not False,
                    "sensitive": p.get("sensitive") is True, "frame_origins": list(p.get("frame_origins") or []), "elements": []})
    if tenant_id:
        taken = {p["id"] for p in out}
        out.extend(p for p in _generated_panels(tenant_id) if p["id"] not in taken)
    return {"panels": out, "reason": served["reason"]}


@router.get("/manifest")
async def get_console_manifest(session: Any = Depends(require_session)) -> dict:
    """
    GET /api/console/manifest — Unified panel manifest (ADR-0561, Phase 1).

    Backend-driven Console: all panels (builtin, plugin, skill, ai-generated),
    nav structure, gating, versioned. Frontend renders from this manifest.

    Constraints (ADR-0561 Synthesis):
    - 200ms timeout; fallback to cached/builtin on slow endpoint
    - Hash-based invalidation on registry changes
    - Dual-layer gating (manifest + route)
    - Bundle review for custom plugins
    - Manifest v2.0 with forward compat
    """
    tenant_id = getattr(session, "tenant_id", None) or "_default"

    # Read flags (gating logic)
    flags = _read_flags(tenant_id)

    # Projects with a plugin/ folder are the operator's plugins: register the ones not seen yet.
    from ..project_plugins import sync_project_plugins

    await asyncio.to_thread(sync_project_plugins, tenant_id)

    # Collect all panels (builtin + plugin + skill + ai-generated)
    all_panels = _get_builtin_panels()
    plugin_panels = await asyncio.to_thread(_get_plugin_panels, tenant_id)
    all_panels.extend(plugin_panels)
    all_panels.extend(_get_skill_panels(flags))

    # Gate panels by capability + flag
    gated_panels = [
        p for p in all_panels
        if (
            (p["requiredCapability"] is None or p["requiredCapability"] in CORE_CAPABILITIES)
            and (p["requiredFlag"] is None or flags.get(p["requiredFlag"], False))
        )
    ]

    # Build nav structure from gated panels
    nav_groups = _get_nav_groups(gated_panels, flags)

    # Construct manifest
    learning_loops = _get_learning_loops(tenant_id)

    manifest = {
        "version": "2.0",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "contract_version": CONTRACT_VERSION,
        "capabilities": list(CORE_CAPABILITIES),
        "flags": flags,
        "panels": gated_panels,
        "nav_groups": nav_groups,
        "learning_loops": learning_loops,
        # ADR-2368 (T-0668): every panel this session may open - the build's own catalog + plugin panels - for derived IDE windows
        "panels_catalog": panels_catalog(gated_panels, flags, getattr(session, "tier", None), tenant_id),
    }

    # Compute hash for caching + invalidation
    manifest_hash = _compute_manifest_hash(manifest)
    manifest["hash"] = manifest_hash

    # Audit
    try:
        from core.learning.event_emitter import audit_log
        audit_log("console_manifest_generated", {
            "num_panels": len(gated_panels),
            "hash": manifest_hash,
            "tenant_id": tenant_id,
        })
    except Exception:  # noqa: BLE001
        pass

    return manifest
