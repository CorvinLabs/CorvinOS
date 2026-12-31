"""FastAPI router for the console-UI plugin.

Exposes a single ``router: APIRouter`` that the gateway's ``app.py``
mounts at ``/v1/console``. Single-operator deployments that never
bootstrap this plugin see an ``ImportError`` on the gateway side and
the include is silently skipped.

Phase A — Auth + Dashboard. Phase B+ adds Sessions, Runs, Personas,
Tools, Skills, Memory, Compute, Workspaces, Audit-Explorer, Settings,
Members.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as _StarletteHTTPException
from corvin_core.process_signals import run_tree_safe as _run_tree_safe  # Windows: no hang on timeout


def _is_asset_path(path: str) -> bool:
    """True for anything under the build's hashed ``assets/`` directory.

    Matches the bare directory (``assets``) as well as files below it: the
    first form is what a request for ``/console/assets/`` normalises to, and a
    plain ``startswith("assets/")`` let it through to the SPA fallback (R2-C4).
    """
    head = path.lstrip("/").split("/", 1)[0]
    return head == "assets"


class _SPAStaticFiles(StaticFiles):
    """StaticFiles that falls back to index.html for unknown paths.

    This makes React Router's BrowserRouter work on hard refresh and
    direct URL access: any path under /console/ that does not match a
    real asset (JS chunk, CSS, image) is served as index.html so the
    SPA can handle the route client-side.
    """

    async def get_response(self, path: str, scope: dict):  # type: ignore[override]
        try:
            response = await super().get_response(path, scope)
        except _StarletteHTTPException as exc:
            # R2-C4 (2026-09-07): a missing hashed bundle under assets/ is a
            # real 404, never the SPA shell. Answering 200 text/html for
            # `assets/index-<stale>.js` made a browser holding an old shell
            # execute HTML as a script (blank page) and hid the deploy
            # mismatch `console-deploy.sh` exists to surface. Only
            # client-side ROUTES fall back to index.html.
            if (exc.status_code == 404 and path != "index.html"
                    and not _is_asset_path(path)):
                # Let the SPA handle the route
                response = await super().get_response("index.html", scope)
                response.headers["Cache-Control"] = "no-cache"
                return response
            raise
        # Cache policy by asset type. Hashed assets under assets/ are
        # immutable by name and may cache forever. EVERYTHING ELSE served as
        # HTML is the SPA shell and MUST be revalidated on every load —
        # otherwise browsers heuristically cache it (ETag/Last-Modified only)
        # and keep referencing OLD hashed bundles after a deploy, which 404
        # and leave the app stuck on a perpetual "Loading…" screen.
        #
        # The HTML check is keyed on content-type rather than the path string
        # so it also covers the bare directory index ("/console/", path ""
        # or ".") — the most common entry point — which is NOT named
        # index.html and therefore slipped through the old path-based check.
        ctype = response.headers.get("content-type", "")
        if _is_asset_path(path):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif ctype.startswith("text/html") or response.status_code == 304:
            # 304 Not-Modified responses carry no Content-Type so the text/html
            # branch never fires — guard by status_code so the browser still
            # revalidates the SPA shell on every load after a redeploy.
            response.headers["Cache-Control"] = "no-cache"
        return response

from . import __version__
from .api import feature_status_endpoints, multi_instance_sync
from .routes import (
    auth_routes, dashboard, sessions, audit_tail, runs,
    canvas_routes as canvas_route,
    slides_api as slides_route,
    documents_api as documents_route,
    office_api as office_route,
    sheets_api as sheets_route,
    mail_api as mail_route,
    child_safety_api as child_safety_route,
    tasks as tasks_route,
    task_audit as task_audit_route,
    tools, skills, memory, streams, promote,
    workspaces, members, compute, settings as settings_route,
    features as features_route,
    features_phase2 as features_phase2_route,
    profile as profile_route, chat_settings as chat_settings_route,
    landing as landing_route,
    bridges as bridges_route,
    ldd as ldd_route,
    quality_layers as quality_layers_route,
    quality_gates as quality_gates_route,
    quality_health_monitor as quality_health_monitor_route,
    telemetry_overview as telemetry_overview_route,
    initiatives as initiatives_route,
    task_tracking as task_tracking_route,
    skill_creator_api as skill_creator_route,
    forge_creator as forge_creator_route,
    forge_runs_api as forge_runs_route,
    forge_intake_api as forge_intake_route,
    chat as chat_route,
    chat_groups as chat_groups_route,
    workflow_composer as workflow_composer_route,
    workflow_readiness as workflow_readiness_route,
    workflow_verify as workflow_verify_route,
    voice as voice_route,
    voice_call as voice_call_route,
    voice_summary as voice_summary_route,
    remediation_routes,
    # workflows_route replaced by PluginLoader (ADR-0039 Phase 6)
    connectors as connectors_route,
    setup as setup_route,
    forge_unified as forge_unified_route,
    settings_stream as settings_stream_route,
    byok as byok_route,
    engine as engine_route,
    engine_pref as engine_pref_route,
    remote_trigger_log as remote_trigger_log_route,
    a2a_feed as a2a_feed_route,
    a2a_pair as a2a_pair_route,
    flow_guard as flow_guard_route,
    a2a_discovery as a2a_discovery_route,
    files as files_route,
    space as space_route,
    grants as grants_route,
    orgs as orgs_route,
    tokens as tokens_route,
    assistant as assistant_route,
    license as license_route,
    a2a_licensing_gate_routes as a2a_licensing_gate_route,
    licensing_verify as licensing_verify_route,
    instance as instance_route,
    rag as rag_route,
    rag_hub as rag_hub_route,
    rag_hub_analytics as rag_hub_analytics_route,
    custom_provider as custom_provider_route,
    mcp_plugins as mcp_plugins_route,
    plugins as plugins_route,
    marketplace as marketplace_route,
    marketplace_custom_repos as marketplace_custom_repos_route,
    marketplace_discovery_routes as marketplace_discovery_route,
    plugins_loader,
    learning as learning_route,
    learning_dashboard as learning_dashboard_route,
    learning_metrics as learning_metrics_route,
    learning_analytics as learning_analytics_route,
    feedback_portal_routes as feedback_portal_routes_route,
    stream4_skill_feedback as stream4_skill_feedback_route,
    # deprecated_api_metrics: NOT mounted (see the note at its former include_router)
    world_map as world_map_route,
    infinite_session_api as infinite_session_route,
    method_discovery_api as method_discovery_api_route,
    # Consent self-service (grant/revoke the caller's own consent scopes)
    consent as consent_route,
    # Layer Forge (ADR-2222) — layer-definition pipeline
    layer_forge as layer_forge_route,
    l5_metrics_api as l5_metrics_route,
    vibe as vibe_route,
    admin as admin_route,
    data_sources as data_sources_route,
    chain_dual_track as chain_dual_track_route,
    flows as flows_route,
    packages as packages_route,
    # GitHub Cross-Device-Learning Sync (Iteration 1-5)
    github as github_route,
    # ADR-0124 — Open Platform Extensibility (M1–M7)
    custom_engines as custom_engines_route,
    connectors_custom as connectors_custom_route,
    compute_jobs as compute_jobs_route,
    datasources_http as datasources_http_route,
    skills_manual as skills_manual_route,
    skills_monitoring as skills_monitoring_route,
    phase3_monitor as phase3_monitor_route,
    tools_manual as tools_manual_route,
    audit_layers as audit_layers_route,
    webhooks as webhooks_route,
    # ADR-0131 — Agent Lifecycle Governance
    agents as agents_route,
    # ADR-0142 — Layer Extension API
    extensions as extensions_route,
    # UAH — Universal Activity Hub (Chat as Kommandozentrale)
    activity as activity_route,
    # ADR-0163 — User-Defined Learning Objectives
    ulo as ulo_route,
    # ADR-0174 — Autonomous Chat Observatory (ACO)
    aco as aco_route,
    # ADR-0178 / ADR-0180 — Self-healing config (ACO L5 toggles + healing telemetry)
    healing_config as healing_config_route,
    # ADR-0182 — Browser automation (agent-driven browser + live view)
    browser as browser_route,
    # IDE control: the assistant steers the IDE its chat is open in (loopback, per-turn token only)
    ide as ide_route,
    # ADR-2365/2366: plugins' own IDE windows and their sharing as corvin.surface files
    ide_surfaces as ide_surfaces_route,
    # Local instance stats (no remote API)
    local_stats as local_stats_route,
    # ADR-0212 — Ecosystem Feature Telemetry
    stats_features as stats_features_route,
    # ADR-0245 — Live Model Discovery
    models as models_route,
    talent as talent_route,
    vibe_engineering as vibe_engineering_route,
    api_vibe_maturity as api_vibe_maturity_route,
    api_vibe_maturity_phase3 as api_vibe_maturity_phase3_route,
    api_vibe_maturity_export as api_vibe_maturity_export_route,
    # ADR-0357 P3 — versioned capability manifest (shell renders nav from it)
    capabilities as capabilities_route,
    # ADR-0366 — AI-generated Console panels
    panels as panels_route,
    # ADR-0275/0277 — Multi-Instance Cross-Device Learning
    multi_instance as multi_instance_route,
    # ADR-0001 (local KB) — tenant backup & restore control
    tenant_backup as tenant_backup_route,
    # ADR-0400 — Task Graph Visualization (Phase 1-2)
    task_graph_api as task_graph_api_route,
    # ADR-0641/0642 — Engine Configuration Console + Model Selector Skill
    engine_api as engine_api_route,
    # ADR-2153 — real Bayesian confidence analytics (core.learning.model_selection_optimizer)
    model_selection_analytics as model_selection_analytics_route,
    # ADR-0377 Phase 2b, renamed ADR-0696 — Learned threshold persistence and console UI
    model_cost_optimizer_api as model_cost_optimizer_api_route,
    # ADR-0695 — Video Producer Skill 2.0 (Phase 4b console UI)
    video_producer_api as video_producer_route,
    daily_start_api as daily_start_route,
    # Private plugin plugin:contributor-orchestration-daddy_ready — console_panel runs
    # `python -m daddy_ready api ...` as a subprocess (see routes/daddy_ready_api.py)
    daddy_ready_api as daddy_ready_route,
    # Private plugin plugin:contributor-data_processing-trading_agent — the one console
    # route it needs: hand the sandboxed iframe its panel token (see routes/trading_agent_panel_token.py)
    trading_agent_panel_token as trading_agent_token_route,
    # ADR-0695 Phase 2 — Video Quality Metrics Dashboard & Learning Integration
    video_learning_api as video_learning_api_route,
    # ADR-0677 — Skill Forge v2.0 Phase 3: ZIP Packaging & Distribution
    skill_forge_distribution_routes as skill_forge_distribution_route,
    # ADR-0902 — Autonomous Skill Forge Console Integration
    autonomous_forge_routes as autonomous_forge_route,
    # ADR-0906 — Production Monitoring Dashboard
    monitoring_routes as monitoring_route,
    # TRACK I — DataHub Creator (6-phase project workspace + learning visualization)
    # DataHub Phase 3 — Console UI + HTTP Wiring (ADR-0510)
    datahub_api as datahub_route,
    # Corvin-Knowledge Marketplace Plugin API
    plugins_corvin_knowledge_api as plugins_corvin_knowledge_api_route,
    # ADR-2315 - projects (registry, templates, features)
    projects as projects_route,
    # ADR-2028 — Natural Language Intent Router (Phase 9a)
    intents as intents_route,
    # ADR-2029 — User-Centric CorvinOS Control Plane (Phase 9b)
    control_plane_plugins as control_plane_plugins_route,
    control_plane_subsystems as control_plane_subsystems_route,
    control_plane_overrides as control_plane_overrides_route,
    control_plane_snapshots as control_plane_snapshots_route,
    # Cost Insights Stream 3 — Daily spend, breakdown, guardrails
    cost_insights_routes as cost_insights_route,
    skill_manager as skill_manager_route,
    marketplace_routes as marketplace_skill_routes,
    # Layer 1-4: Console Plugin File Upload (ADR-2085)
    plugin_upload as plugin_upload_route,
    # ADR-0721/0722/0723 — Definition-of-Done Verifier Skill Dashboard (Wave 3)
    dod_verifier_dashboard as dod_verifier_dashboard_route,
    # ADR-2229 Phase 3 — Forge Bundle Import Routes
    forge_bundle_routes as forge_bundle_route,
    # CONCEPT-0097 Phase 1 — Federation Local Agent Registry
    federation_routes as federation_route,
    # ADR-2325/2326/2327 — personal knowledge base (owner-bound, encrypted)
    personal_kb as personal_kb_route,
)
from . import host_guard as _host_guard


# Every console route - HTTP and WebSocket, on every host that mounts this router
# (gateway, standalone, create_app) - refuses a Host this install does not answer
# to (DNS rebinding, review SRF-1) and a WebSocket from a foreign Origin. Set on
# the router before any include_router, so every included route inherits it.
router = APIRouter(dependencies=[Depends(_host_guard.require_allowed_host)])
router.include_router(auth_routes.router, prefix="/auth", tags=["console-auth"])
router.include_router(dashboard.router, tags=["console-dashboard"])
# Phase B — read-only viewers
router.include_router(sessions.router, tags=["console-sessions"])
router.include_router(audit_tail.router, tags=["console-audit"])
router.include_router(chain_dual_track_route.router, tags=["console-audit"])
router.include_router(remote_trigger_log_route.router, tags=["console-a2a"])
router.include_router(a2a_feed_route.router, tags=["console-a2a"])
# ADR-2032, mounted 2026-10-05 (data-security audit) — was a Flask Blueprint,
# unreachable from this FastAPI app since it was written; see flow_guard.py.
router.include_router(flow_guard_route.router, tags=["flow-guard"])
router.include_router(a2a_pair_route.router, tags=["console-a2a-pair"])
router.include_router(a2a_discovery_route.router, tags=["console-a2a-discovery"])
router.include_router(runs.router, tags=["console-runs"])
router.include_router(canvas_route.router, tags=["console-canvas"])  # ADR-2371 / CONCEPT-0154
router.include_router(slides_route.router, tags=["console-slides"])  # Marketplace plugin slides
router.include_router(documents_route.router, tags=["console-documents"])  # Marketplace plugin documents
router.include_router(office_route.router, tags=["console-office"])  # shared storage of the office apps
router.include_router(sheets_route.router, tags=["console-sheets"])  # Marketplace plugin sheets
router.include_router(mail_route.router, tags=["console-mail"])  # Marketplace plugin mail
router.include_router(child_safety_route.router, tags=["console-child-safety"])  # Marketplace plugin child_safety
router.include_router(tasks_route.router, tags=["console-tasks"])
router.include_router(task_audit_route.router, tags=["console-task-audit"])
# Phase C — drilldowns
# ADR-0124 M5a/M5b: manual-skill and manual-tool routers MUST be registered
# before the generic skills/tools routers so that /skills/manual and
# /tools/manual are not captured by the wildcard /{name} routes in
# skills.py and tools.py.
router.include_router(skills_manual_route.router, tags=["console-skills-manual"])
router.include_router(tools_manual_route.router, tags=["console-tools-manual"])
router.include_router(tools.router, tags=["console-tools"])
# ADR-0892 (2026-09-19): skill_manager_routes (every handler a stub — install
# started nothing, enable/disable/delete echoed success without touching disk,
# tenant taken from a request header) and marketplace_hub_routes (a synthetic
# index of six hardcoded items, no auth) were DELETED, not consolidated. The
# real skill package routes are packages.py; the real plugin routes are
# marketplace.py (+ marketplace_install.py) and plugins.py.
# ADR-0677 — Skill Forge v2.0 Phase 3: ZIP Packaging & Distribution
router.include_router(skill_forge_distribution_route.router, tags=["console-skill-forge-distribution"])
# ADR-0902 — Autonomous Skill Forge Console Integration (canary state, approval, rollback)
router.include_router(autonomous_forge_route.router, prefix="/autonomous-forge", tags=["console-autonomous-forge"])
# ADR-0906 — Production Monitoring Dashboard (health, stats, skill performance, alerts)
router.include_router(monitoring_route.router, prefix="/monitoring", tags=["console-monitoring"])
router.include_router(skills.router, tags=["console-skills"])
# Unified Forge panel (consolidates tools, skills, os-skills, graph, audit)
router.include_router(forge_unified_route.router, prefix="/forge", tags=["console-forge-unified"])
router.include_router(forge_runs_route.router, prefix="/forge", tags=["console-forge-runs"])  # ADR-2253
# ADR-2229 Phase 3/4 — Forge Bundle export/import/quarantine. Paths are
# relative ("/forge-bundles/..."): this console router is wrapped in ANOTHER
# "/v1/console" prefix in corvin_gateway/app.py, so a router-level
# "/v1/console/..." prefix doubles it (the state until 2026-10-06).
router.include_router(forge_bundle_route.router, tags=["console-forge-bundles"])
# CONCEPT-0097 Phase 1 — Federation local-agent registry (A2A cross-peer
# discovery/delegation deliberately out of scope; see the Phase 1 ADR).
# federation_routes.router's own prefix is "/federation" (relative), same rule.
router.include_router(federation_route.router, tags=["console-federation"])
# ADR-2235 Phase 2 — peer-chat command dispatcher, its own "/peer-thread"
# prefix (relative), deliberately not nested under "/federation".
router.include_router(federation_route.peer_thread_router, tags=["console-peer-thread"])
# ADR-0681 Phase 5 — Console Skill Manager (install, list, uninstall)
router.include_router(skill_manager_route.router, prefix="/skills-manager", tags=["console-skill-manager"])
# ADR-0682 — skill catalogue, the Marketplace's "Skills" tab (read-only; lists
# installed skills). Own namespace so its {skill_id} route shadows nothing.
router.include_router(marketplace_skill_routes.router, prefix="/marketplace/skills", tags=["console-marketplace"])
# Layer 1-4: Console Plugin File Upload (ADR-2085) — upload, approve, staged list
router.include_router(plugin_upload_route.router, tags=["console-plugin-upload"])
router.include_router(skills_monitoring_route.router, tags=["console-skills-monitoring"])
router.include_router(phase3_monitor_route.router, tags=["console-phase3-monitor"])
router.include_router(learning_route.router, tags=["console-learning"])
router.include_router(learning_dashboard_route.router, tags=["console-learning-dashboard"])
router.include_router(learning_metrics_route.router, tags=["console-learning-metrics"])
router.include_router(learning_analytics_route.router, tags=["console-learning-analytics"])
router.include_router(feedback_portal_routes_route.router, tags=["console-feedback-portal"])
router.include_router(stream4_skill_feedback_route.router, tags=["console-stream4-skill-feedback"])
# TRACK I — DataHub Creator (6-phase project workspace with skill metrics + learning visualization)
router.include_router(features_phase2_route.router, tags=["console-phase2-features"])
# routes/deprecated_api_metrics.py is NOT mounted: no production emitter of `deprecated_api_call`, no console reader. Line kept: learning_systems.yaml pins app.py line numbers.
router.include_router(world_map_route.router, tags=["console-world-map"])
router.include_router(infinite_session_route.router, tags=["console-infinite-session"])
router.include_router(method_discovery_api_route.router, tags=["console-method-discovery"])
router.include_router(consent_route.router, tags=["console-consent"])
router.include_router(layer_forge_route.router, tags=["console-layer-forge"])
router.include_router(l5_metrics_route.router, tags=["console-l5-metrics"])
router.include_router(vibe_route.router, tags=["console-vibe"])
router.include_router(api_vibe_maturity_route.router, tags=["console-vibe-maturity"])
router.include_router(api_vibe_maturity_phase3_route.router, tags=["console-vibe-maturity-phase3"])
router.include_router(api_vibe_maturity_export_route.router, tags=["console-vibe-export"])
router.include_router(memory.router, tags=["console-memory"])
# Phase D — realtime SSE streams
router.include_router(streams.router, tags=["console-streams"])
# Phase E — mutations (promote endpoints; memory writes
# live inside their own routers above, gated by require_csrf +
# verify_reauth).
router.include_router(promote.router, tags=["console-promote"])
# Phase F — read-only viewers for the remaining four sections
router.include_router(workspaces.router,    tags=["console-workspaces"])
router.include_router(members.router,       tags=["console-members"])
router.include_router(compute.router,       tags=["console-compute"])
# ADR-0067: engine routers MUST be registered before settings_route.
# settings_route has PUT /settings/{label} (parameterised); Starlette matches
# routes in registration order, so PUT /settings/engine would be swallowed by
# the wildcard and validated against SettingsWriteRequest — producing
# "Field required + 5x Extra inputs are not permitted".
router.include_router(engine_route.router, tags=["console-engine"])
router.include_router(engine_pref_route.router, tags=["console-engine-pref"])
router.include_router(engine_api_route.router, tags=["console-engine-api"])
router.include_router(model_selection_analytics_route.router, tags=["console-model-selection-analytics"])
# ADR-0377 Phase 2b, renamed ADR-0696 — Learned threshold persistence and console UI
router.include_router(model_cost_optimizer_api_route.router, tags=["console-model-cost-optimizer"])
# Cost Insights Stream 3 — Daily spend, breakdown, guardrails (Stories 4-10)
router.include_router(cost_insights_route.router, tags=["console-cost-insights"])
# GitHub Cross-Device-Learning integration
router.include_router(github_route.router, tags=["console-github"])
# MUST precede settings_route: its `PUT /settings/{label}` (config-file writer)
# would otherwise swallow `PUT /settings/worker-engine` as a file label.
router.include_router(features_route.router, tags=["console-settings"])
router.include_router(feature_status_endpoints.router, tags=["console-settings"])
router.include_router(multi_instance_sync.router, tags=["console-settings"])
router.include_router(settings_route.router, tags=["console-settings"])
# ADR-0001 (local KB) — tenant backup & restore control
router.include_router(tenant_backup_route.router, tags=["console-settings"])
# Phase G — user-profile + chat-settings tab
router.include_router(profile_route.router,      tags=["console-profile"])
router.include_router(chat_settings_route.router, tags=["console-chat-settings"])
# ADR-0037 (web-next) — public landing endpoints (unauthenticated).
router.include_router(landing_route.router, prefix="/landing", tags=["console-landing"])
# ADR-0124 M7 — Generic Webhook Bridge
router.include_router(webhooks_route.router, tags=["console-webhooks"])
# ADR-0037 (web-next) — bridges settings editor (Iter 2b).
router.include_router(bridges_route.router, tags=["console-bridges"])
# ADR-0037 (web-next) — LDD layer toggles (Iter 2e).
router.include_router(ldd_route.router, tags=["console-ldd"])
# Quality Layers (ADR Gate, docs-as-definition-of-done, etc.) toggles.
router.include_router(quality_layers_route.router, tags=["console-quality-layers"])
# Quality Gates System (Phase 2.1, ADR-0688) — API endpoints for gate status, execution, history.
router.include_router(quality_gates_route.router, tags=["console-quality-gates"])
# ADR-0721/0722/0723 — Definition-of-Done Verifier Dashboard (Wave 3 sign-off verification)
router.include_router(dod_verifier_dashboard_route.router, tags=["console-dod"])
# Phase C: Real-time Health Monitoring (ADR-0231/0232) — latency, throughput, error rate, resources.
router.include_router(quality_health_monitor_route.router, tags=["console-quality-health"])
# Telemetry transparency — what this install collects and sends (compliance-baseline § Mechanisms).
router.include_router(telemetry_overview_route.router, tags=["console-telemetry"])
# Initiatives board — live status of running/finished initiative tasks (initiatives.py).
router.include_router(initiatives_route.router, tags=["console-initiatives"])
# Task-Tracking SSOT (ADR-2056) — work items the Tasks panel renders (core/task_tracking/).
router.include_router(task_tracking_route.router, tags=["console-task-tracking"])
# Skill-Creator (autonomous 6-phase skill builder) — main quality subsystem.
router.include_router(skill_creator_route.router, tags=["console-skill-creator"])
# ADR-2217 — Tool Forge + Plugin Forge on the shared Skill-Creator run pipeline.
router.include_router(forge_creator_route.router, tags=["console-forge-creator"])
router.include_router(forge_intake_route.router, tags=["console-forge-intake"])
# ADR-0695 — Video Producer Skill 2.0 (Phase 4b console UI + orchestration)
router.include_router(video_producer_route.router, tags=["console-video-producer"])
# Daily Start (marketplace plugin plugin:buildin-knowledge_management-daily_start) - 404 unless enabled for the tenant.
router.include_router(daily_start_route.router, tags=["console-daily-start"])
router.include_router(daddy_ready_route.router, tags=["console-daddy-ready"])
router.include_router(trading_agent_token_route.router, tags=["console-trading-agent"])
# ADR-0695 Phase 2 — Video Quality Metrics Dashboard & Learning Integration
router.include_router(video_learning_api_route.router, tags=["console-video-learning"])
# ADR-0037 (web-next) — web-bridge chat + voice (Iter 3a/b).
router.include_router(chat_route.router, tags=["console-chat"])
# ADR-2216 — Group chat (human/agent/a2a_peer participants).
router.include_router(chat_groups_route.router, tags=["console-chat-groups"])
router.include_router(voice_route.router, tags=["console-voice"])
router.include_router(voice_call_route.router, tags=["console-voice-call"])
# Phase 1: Voice Summary (Opt-In, Graceful Degradation)
router.include_router(voice_summary_route.router, tags=["console-voice-summary"])
# ADR-0039 — Workflow Builder (Phases 1-7, Phase 6: plugin migration).
# Load workflows router from marketplace plugin with console adapters (fallback: console routes).
try:
    workflows_router = plugins_loader.get_workflows_router(
        session_auth_module=None,  # Injected by plugin with console session auth
        audit_backend=None,         # Console audit backend (injected by plugin)
        storage_backend=None,       # Console storage backend (injected by plugin)
        license_backend=None,       # Console license backend (injected by plugin)
        prompt_guard=None,          # Console prompt guard (injected by plugin)
        scheduler_backend=None,     # Console scheduler backend (injected by plugin)
        forge_paths=None,           # Console forge paths (injected by plugin)
        spawn_gates=None,           # Console spawn gates (injected by plugin)
    )
    router.include_router(workflows_router, tags=["console-workflows"])
except Exception as _workflows_exc:
    import logging as _workflows_log
    _workflows_log.getLogger(__name__).warning(
        "Workflows router failed to load (plugin + console fallback unavailable); "
        "workflows feature will not be available: %r", _workflows_exc
    )
# CONCEPT-0115 / ADR-2270 — workflow design chat uses the main chat's composer.
router.include_router(workflow_composer_route.router, tags=["console-workflow-composer"])
# ADR-2275 — workflow readiness gate (synthetic check, acceptance case, audited override).
router.include_router(workflow_readiness_route.router, tags=["console-workflow-readiness"])
router.include_router(workflow_verify_route.router, tags=["console-workflow-verify"])
router.include_router(connectors_route.router, tags=["console-connectors"])
router.include_router(setup_route.router, tags=["console-setup"])
# Phase D extension — settings file watcher SSE stream.
router.include_router(settings_stream_route.router, tags=["console-settings-stream"])
# ADR-0047 — BYOK key management (hosted-mode + self-hosted).
router.include_router(byok_route.router, tags=["console-byok"])
# File Hub — browse, upload, download, delete tenant files.
router.include_router(files_route.router, tags=["console-files"])
# Layer 40 — CorvinSpace personal profile + public domains.
router.include_router(space_route.router, prefix="/space", tags=["console-space"])
# Layer 41 — Social Capability Grants (personal actor).
router.include_router(grants_route.router, prefix="/grants", tags=["console-grants"])
# Layer 42 — CorvinOrg organisation actors.
router.include_router(orgs_route.router, prefix="/orgs", tags=["console-orgs"])
# Token management router kept as empty stub (tokens removed — see routes/tokens.py).
# ADR-0062 — Console floating assistant (stateless claude -p wrapper).
router.include_router(assistant_route.router, tags=["console-assistant"])
# Phase 4 — RAG Integration (retrieval-augmented generation).
router.include_router(rag_route.router, tags=["console-rag"])
# Phase 7 — RAG Hub (provider marketplace).
router.include_router(rag_hub_route.router, tags=["console-rag-hub"])
router.include_router(rag_hub_analytics_route.router, tags=["console-rag-hub-analytics"])
# Phase 8 — Custom Provider Setup (Web-Integrated).
router.include_router(custom_provider_route.router, tags=["console-custom-provider"])
# ADR-0017 Phase IV — License management (upload, revoke, status, audit).
router.include_router(license_route.router, tags=["console-license"])
# ADR-0704/0769 — A2A RSA Gate (member credentials, signed task verification).
router.include_router(a2a_licensing_gate_route.router, tags=["console-a2a-licensing"])
# ADR-0700/0703 — Licensing Verification Endpoint (E2E testing + client-side checks).
router.include_router(licensing_verify_route.router, tags=["console-licensing-verify"])
router.include_router(instance_route.router, tags=["console-instance"])
# ADR-0096 M3 — MCP Plugin Manager console UI.
router.include_router(mcp_plugins_route.router, tags=["console-mcp-plugins"])
# ADR-0233 — plugin registry surface. The routes are always mounted; each one
# 404s while the `plugin_console_surface` flag is off (ships dark), so the gate
# lives in one place instead of in the mount condition.
router.include_router(plugins_route.router, tags=["console-plugins"])
# CONCEPT-0023 — Console Marketplace Panel (Phase 1-2). Discovery, search, install workflow.
router.include_router(marketplace_route.router, tags=["console-marketplace"])
router.include_router(marketplace_discovery_route.router, tags=["console-marketplace-discovery"])
router.include_router(marketplace_custom_repos_route.router,
                      tags=["console-marketplace-custom-repos"])
# ADR-0535+ — Marketplace Skills API (OS-Skills discovery, installation, rating):
# the import of routes/marketplace_skills_routes.py was removed on 2026-09-20. The
# module was referenced by 3b2df938 but never committed — it exists nowhere in the
# history — so the import raised ImportError at module scope, and the gateway's
# opt-in `try: from corvin_console import app` (ADR-0015) therefore dropped /console
# AND every /v1/console/* route from the process. One absent file took the whole
# console down. Guard: tests/test_console_app_importable.py. The module later
# landed unmounted with a simulated install; it was deleted on 2026-09-26 — do NOT
# re-add it: ADR-0892 allows ONE install route (marketplace_install.py), fenced by
# tests/e2e/test_marketplace_single_install_route.py.
# Corvin-Knowledge Marketplace Plugin API (Graph visualization, settings, sync)
router.include_router(plugins_corvin_knowledge_api_route.router, tags=["console-corvin-knowledge"])
# ADR-2315 — projects: /v1/console/projects (registry, plan/create/adopt, features, repair, open)
router.include_router(projects_route.router, tags=["console-projects"])
# ADR-2028 — Natural Language Intent Router (Phase 9a)
router.include_router(intents_route.router, tags=["console-intents"])
# ADR-2029 — User-Centric CorvinOS Control Plane (Phase 9b Streams 1-4)
router.include_router(control_plane_plugins_route.router, tags=["console-control-plane"])
router.include_router(control_plane_subsystems_route.router, tags=["console-control-plane"])
router.include_router(control_plane_overrides_route.router, tags=["console-control-plane"])
router.include_router(control_plane_snapshots_route.router, tags=["console-control-plane"])
# ADR-0268 — Skill Package System (marketplace-compatible ZIP distribution).
# packages_route.router already has prefix="/packages", so mount without additional prefix
router.include_router(packages_route.router, tags=["console-packages"])
# ADR-0239/0243 — admin control plane. UI-independent /api/admin/* routes, always
# mounted and each one 404s while the `admin_control_plane` flag is off (ships
# dark), so the gate lives in the route rather than in the mount condition.
router.include_router(admin_route.router, tags=["console-admin"])
# ADR-0106 — DSI v1 Data Source management.
router.include_router(data_sources_route.router, tags=["console-data-sources"])
# ADR-0121 — CorvinFlow FlowRun timeline viewer + checkpoint approve.
router.include_router(flows_route.router, tags=["console-flows"])
# ADR-0124 M1 — Custom Engine Registration
router.include_router(custom_engines_route.router, tags=["console-custom-engines"])
# ADR-0124 M2 — Custom Connector Registry
router.include_router(connectors_custom_route.router, tags=["console-connectors-custom"])
# ADR-0124 M3 — Compute Job Creator
router.include_router(compute_jobs_route.router, tags=["console-compute-jobs"])
# ADR-0124 M4 — DSI v2 HTTP Adapter Registry
router.include_router(datasources_http_route.router, tags=["console-datasources-http"])
# ADR-0124 M6 — Custom Audit Layers
router.include_router(audit_layers_route.router, tags=["console-audit-layers"])
# ADR-0131 — Agent Lifecycle Governance
router.include_router(agents_route.router, tags=["console-agents"])
# ADR-0142 — Layer Extension API
router.include_router(extensions_route.router, tags=["console-extensions"])
# UAH — Universal Activity Hub (Chat as Kommandozentrale)
router.include_router(activity_route.router, tags=["console-activity"])
# ADR-0163 M4 — User-Defined Learning Objectives API
router.include_router(ulo_route.router, tags=["console-ulo"])
# ADR-0174 — Autonomous Chat Observatory (ACO) — anomaly scan, diagnosis, replay
router.include_router(aco_route.router, tags=["console-aco"])
# ADR-0178 / ADR-0180 — Self-healing config (ACO L5 toggles + healing telemetry)
router.include_router(healing_config_route.router, tags=["console-healing-config"])
router.include_router(browser_route.router, tags=["console-browser"])
router.include_router(ide_route.router, tags=["console-ide"])
router.include_router(ide_surfaces_route.router, tags=["console-ide-surfaces"])
router.include_router(local_stats_route.router, tags=["console-local-stats"])
# ADR-0245 — Live Model Discovery (model registry + live fetch)
router.include_router(models_route.router, tags=["console-models"])
router.include_router(stats_features_route.router, tags=["console-stats"])
router.include_router(talent_route.router, tags=["console-talent"])
router.include_router(vibe_engineering_route.router, tags=["console-vibe-engineering"])
# ADR-0400 — Task Graph Visualization (Phase 1-2 MVP)
router.include_router(task_graph_api_route.router, tags=["console-task-graph"])
router.include_router(capabilities_route.router, tags=["console-capabilities"])
router.include_router(panels_route.router, tags=["console-panels"])
# ADR-0275/0277 — Multi-Instance Cross-Device Learning Dashboard
router.include_router(multi_instance_route.router, tags=["console-multi-instance"])
# DataHub Phase 3 — Console UI + HTTP Wiring (Artifact creation + CRUD)
router.include_router(datahub_route.router, tags=["console-datahub"])
# ADR-0411 Phase 5 — Automated Remediation (approval workflow + operator gates)
router.include_router(remediation_routes.remediation_router, tags=["console-remediation"])
router.include_router(personal_kb_route.router, tags=["console-personal-kb"])
# Media System (30087270) was never mounted: its module was committed outside this
# package (core/console/routes/media_routes.py, retired with that legacy tree by
# ADR-2282), had no require_session / tenant scoping on upload/delete/send-to-bridge,
# and its own fastapi import failed.


@router.get("/version")
def version() -> dict[str, str]:
    """Plugin version. Unauthenticated by design."""
    return {"version": __version__}


@router.get("/healthz")
def healthz() -> dict[str, Any]:
    """Liveness probe — unauthenticated (v0.10.60: expanded with installation readiness).

    Returns:
    - `ok: true` if ALL systems are ready (claude + license + adapter)
    - `ok: false` if ANY critical system is degraded
    - `checks` dict with detailed status of each component

    For a minimal liveness check (is the router mounted?), caller can treat
    `response.status_code == 200` as sufficient; the degraded `ok: false` case
    still returns 200 (not 503) because the router itself is working.

    ADR-0215 F1: the import below used to be the bare dotted form
    ``from corvin_operator.bridges.shared.engine_detection import ...``, which can
    NEVER resolve — ``corvin_operator/`` has no ``__init__.py`` and always loses to
    the stdlib ``operator`` module regardless of sys.path order — so this
    unauthenticated liveness probe raised ``ModuleNotFoundError`` on every
    single call. Fixed by using the repo's established working pattern
    (repo-relative sys.path insert + bare leaf-module import, same as
    ``nerve_builtins._ensure_bridges_on_path``) with the import itself
    guarded, not just the call.
    """
    checks: dict[str, Any] = {
        "console_alive": True,  # We got here, so yes
    }

    # Check 1: Claude credentials
    try:
        _shared_dir = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
        if _shared_dir.is_dir() and str(_shared_dir) not in sys.path:
            sys.path.insert(0, str(_shared_dir))
        from engine_detection import _find_claude_credentials  # type: ignore[import]

        creds_path = _find_claude_credentials()
        checks["claude_authenticated"] = creds_path is not None
    except Exception:  # noqa: BLE001 — liveness probe must never 500
        checks["claude_authenticated"] = False

    # Check 2: License activation (features.json)
    try:
        features_path = Path.home() / ".config" / "corvin-voice" / "features.json"
        checks["license_activated"] = features_path.exists()
    except Exception:  # noqa: BLE001
        checks["license_activated"] = False

    # Check 3: Adapter reachable (adapter must be running for real AI tasks)
    # For now, this is advisory — adapter may not be started yet on fresh installs
    # TODO v0.10.61: poll adapter health endpoint if available

    # Overall: return ok=true only if claude is authenticated
    # (license_activated can be false on free tier; adapter may be starting)
    ok = checks.get("claude_authenticated", False)

    return {
        "ok": ok,
        "version": __version__,
        "plugin": "corvin-console",
        "checks": checks,
    }


# ── Static frontend mount ─────────────────────────────────────────────
#
# The console SPA is the Vite + React + Tailwind + shadcn build under
# web-next/dist/ (ADR-0037). It must be built with `npm run build` —
# the console bootstrap and the Docker image both do this automatically.
# When the build artifact is absent the SPA is simply not mounted; the
# REST API under /v1/console stays available regardless.


_PKG_DIR = Path(__file__).resolve().parent
_NEXT_DIST_DIR = _PKG_DIR / "web-next" / "dist"

HEADLESS_FLAG_ID = "headless_api_mode"


# Per-process headless override (ADR-0352 P2.3b). None = defer to the tenant flag;
# True/False = this process was launched headless (or explicitly with UI). Set by
# the create_app_headless factory that `corvinos run` starts uvicorn with — NOT an
# env var (see headless_enabled's docstring for why that shape was rejected).
_HEADLESS_OVERRIDE: "bool | None" = None


def set_headless_override(value: "bool | None") -> None:
    """Force this PROCESS into (or out of) headless mode, ahead of the tenant flag."""
    global _HEADLESS_OVERRIDE
    _HEADLESS_OVERRIDE = value


def headless_enabled(tenant_id: str | None = None) -> bool:
    """True when this process should serve the API without a browser UI.

    ADR-0241/0243 "API-only" deployment. Reading a *deployment* mode out of a
    per-tenant setting is a deliberate compromise and worth naming: the SPA mount
    is a property of the PROCESS, not of a tenant, so this is resolved once for
    the boot tenant and then applies process-wide. A second tenant on the same
    process does not get its own UI back.

    The alternative — an env var — was rejected because CLAUDE.md requires new
    features to be toggleable from Console → Settings → Features, and an env
    kill-flag is exactly the shape this repo has ruled out elsewhere. If
    per-process configuration ever becomes a real requirement it needs its own
    mechanism, not a second meaning for this setting.

    Every failure mode resolves to False (= today's behaviour, UI mounted).

    Per-PROCESS override (ADR-0352 P2.3b — the "own mechanism" this docstring called
    for): ``corvinos run`` starts uvicorn with the ``create_app_headless`` factory,
    which calls ``set_headless_override(True)`` INSIDE the serving process before the
    app is built. That is not the rejected env-var kill-flag — it is the factory the
    operator explicitly launched — and it takes precedence over the per-tenant setting
    so a headless launch never depends on tenant config being pre-set.

    Phase 1 k=2-5 refactoring: Uses os.headless_mode Skill instead of feature flag.
    """
    if _HEADLESS_OVERRIDE is not None:
        return _HEADLESS_OVERRIDE
    try:
        from core.skills.skill_registry_phase1 import get_registry
    except Exception:  # noqa: BLE001 — no Skills registry means no headless mode
        return False
    try:
        if tenant_id is None:
            from forge.tenants import current_tenant  # type: ignore[import-not-found]

            tenant_id = current_tenant()

        registry = get_registry()
        # LoM is MANDATORY on every Skill execution (ADR-0537/0642): a call
        # without one is refused, and a refused call resolves to False here —
        # which silently made ``headless_api_mode`` dead for every tenant.
        result = registry.execute(
            "os.headless_mode",
            {"headless_enabled": False},
            lom="core/console/corvin_console/app.py:headless_enabled",
        )

        if result.status == "success":
            return bool(result.output.get("headless_enabled", False))
        return False
    except Exception:  # noqa: BLE001 — an unreadable Skill is an off Skill
        import logging

        logging.getLogger(__name__).debug(
            "os.headless_mode could not be read — serving the UI as usual"
        )
        return False


def _autobuild_forbidden() -> bool:
    """True when the import-time SPA auto-build must not run here.

    Under pytest (``PYTEST_CURRENT_TEST`` or the root conftest's session sandbox
    marker) a missing ``dist/`` is a test-environment fact, not a reason to build
    the operator's frontend from a test process; ``CORVIN_CONSOLE_NO_AUTOBUILD=1``
    is the operator's explicit off switch (CI images that ship no node).
    """
    import os as _os
    if _os.environ.get("CORVIN_CONSOLE_NO_AUTOBUILD", "").strip() == "1":
        return True
    return bool(_os.environ.get("PYTEST_CURRENT_TEST") or _os.environ.get("CORVIN_PYTEST_SESSION_SANDBOX"))


def _autobuild_into_next_and_swap(logger) -> bool:
    """Build the SPA into ``dist.next/`` and swap it in atomically, under a lock.

    Returns True when ``dist/index.html`` exists afterwards (built here or by the
    process that held the lock meanwhile). Never builds straight into ``dist/``:
    vite empties its outDir first, which took the live console down for the
    length of every build and let concurrent importers race on one directory.
    """
    import os
    import shutil
    import subprocess

    web_next_dir = _NEXT_DIST_DIR.parent
    next_dir = web_next_dir / "dist.next"
    prev_dir = web_next_dir / "dist.prev"
    lock_path = web_next_dir / ".autobuild.lock"
    try:
        lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        logger.error("Auto-build: cannot open %s (%s) — not building", lock_path, e)
        return False
    try:
        _lock_exclusive(lock_fd)
        if (_NEXT_DIST_DIR / "index.html").exists():
            return True  # another process built it while we waited
        # A bare "npm" fails with FileNotFoundError ([WinError 2]) on Windows:
        # CreateProcess does not do the PATHEXT search that resolves
        # "npm" -> "npm.CMD"; shutil.which performs it (fresh-install finding
        # 2026-09-14: the auto-build silently no-op'd on every Windows install).
        npm_cmd = shutil.which("npm")
        if npm_cmd is None:
            raise FileNotFoundError("npm not found on PATH")
        if not (web_next_dir / "node_modules").is_dir():
            _run_tree_safe([npm_cmd, "install"], cwd=web_next_dir, check=True,
                           capture_output=True, timeout=300)
        if next_dir.exists():
            shutil.rmtree(next_dir)
        _run_tree_safe([npm_cmd, "run", "build", "--", "--outDir", "dist.next", "--emptyOutDir"],
                       cwd=web_next_dir, check=True, capture_output=True, timeout=300)
        if not (next_dir / "index.html").exists():
            logger.error("Auto-build produced no %s/index.html — not swapping", next_dir)
            return False
        if prev_dir.exists():
            shutil.rmtree(prev_dir)
        if _NEXT_DIST_DIR.exists():
            os.rename(_NEXT_DIST_DIR, prev_dir)
        os.rename(next_dir, _NEXT_DIST_DIR)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            "Auto-build failed: %s. Manual rebuild needed: cd %s && npm install && npm run build",
            e, web_next_dir,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.error(
            "Auto-build error (%s): npm may not be installed or build timed out. "
            "Manual rebuild: cd %s && npm install && npm run build",
            type(e).__name__, web_next_dir,
        )
    finally:
        os.close(lock_fd)
    return False


def _lock_exclusive(fd: int) -> None:
    """Blocking exclusive lock on *fd* (fcntl on POSIX, msvcrt on Windows)."""
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
    except ImportError:  # Windows
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)


def mount_static(app: FastAPI, *, url_prefix: str = "/console") -> None:
    """Mount the web-next console SPA at ``url_prefix``.

    Requires ``npm run build`` in ``web-next/`` to have produced
    ``dist/``; when that artifact is missing, attempts auto-build.
    If auto-build fails or headless mode is on, serves a helpful error.

    In headless mode (``headless_api_mode``) the SPA is not mounted at all and
    no fallback route is registered — ``/console`` 404s. That is the point of
    the mode: an API-only deployment should not serve a browser surface.
    """
    import logging
    logger = logging.getLogger(__name__)

    if headless_enabled():
        logger.info(
            "%s is on — serving the API without the console SPA", HEADLESS_FLAG_ID
        )
        return

    # Check if SPA is already built
    if (_NEXT_DIST_DIR / "index.html").exists():
        app.mount(
            url_prefix,
            _SPAStaticFiles(directory=str(_NEXT_DIST_DIR), html=True),
            name="corvin_console_static",
        )
        logger.info("Console SPA mounted at %s", url_prefix)
        return

    # SPA not built — attempt auto-build on startup (production hardening).
    #
    # Review 2026-11-05: NEVER under pytest, and never straight into dist/.
    # This ran at import time (module level below), vite empties its outDir
    # first, and every concurrent test process that imported the console while
    # dist/index.html was missing started its own `npm run build` into the
    # SAME dist/ — three builds at once were measured, and while dist/ was
    # empty the LIVE console served from this checkout had no SPA. The build
    # now goes into dist.next/ and is swapped in atomically under a lock, the
    # way scripts/console-deploy.sh does, so /console never stops answering;
    # a second importer waits for the lock and finds the finished build.
    if _autobuild_forbidden():
        logger.warning(
            "Console SPA not found at %s and auto-build is disabled here (pytest / "
            "CORVIN_CONSOLE_NO_AUTOBUILD) — serving the build-failed page", _NEXT_DIST_DIR,
        )
    else:
        logger.warning(
            "Console SPA not found at %s. Attempting auto-build...",
            _NEXT_DIST_DIR,
        )
        if _autobuild_into_next_and_swap(logger) and (_NEXT_DIST_DIR / "index.html").exists():
            app.mount(
                url_prefix,
                _SPAStaticFiles(directory=str(_NEXT_DIST_DIR), html=True),
                name="corvin_console_static",
            )
            logger.info("Auto-build succeeded. Console SPA mounted at %s", url_prefix)
            return

    # Fallback: register helpful error route if build fails
    from fastapi.responses import HTMLResponse as _HTMLResponse

    @app.get(f"{url_prefix}", include_in_schema=False)
    @app.get(f"{url_prefix}/{{path:path}}", include_in_schema=False)
    async def _spa_build_failed(path: str = "") -> _HTMLResponse:
        return _HTMLResponse(
            content=(
                "<html><body style='font-family:sans-serif;padding:2em'>"
                "<h2>CorvinOS Console — build failed</h2>"
                "<p>The React SPA couldn't be built automatically.</p>"
                "<p>Manual fix:</p>"
                f"<pre>cd {_NEXT_DIST_DIR.parent}\n"
                "npm install\n"
                "npm run build\n"
                "corvin-install</pre>"
                "</body></html>"
            ),
            status_code=503,
        )


# ✅ PRODUCTION APP FACTORY — exported for uvicorn (all routers built above)
def create_app() -> FastAPI:
    """Create the Console FastAPI app with all routers mounted."""
    # ADR-0511: Configure marketplace index (JSON source of truth)
    try:
        from .routes.marketplace import resolve_index_path, set_marketplace_index_path
        set_marketplace_index_path(resolve_index_path())
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Failed to set marketplace index path: {e}")

    # Session lifecycle management (recovery + cleanup)
    from contextlib import asynccontextmanager
    from .session_manager import bootstrap_session_manager, get_session_manager

    @asynccontextmanager
    async def app_lifespan(app: FastAPI):
        # Startup: recover sessions from disk
        try:
            import logging
            logger = logging.getLogger(__name__)
            logger.info("🚀 CorvinOS Console starting up...")
            await bootstrap_session_manager()
            manager = get_session_manager()
            stats = manager.stats()
            logger.info(
                "✅ App ready. Sessions: total=%d active=%d expired=%d corrupted=%d",
                stats.total_sessions,
                stats.active_sessions,
                stats.expired_sessions,
                stats.corrupted_sessions,
            )
        except Exception as exc:
            import logging
            logger = logging.getLogger(__name__)
            logger.error("❌ CRITICAL: Failed to bootstrap session manager: %s", exc)
            logger.error("Cannot start console without session recovery.")
            raise  # CRITICAL FIX: Fail startup on bootstrap failure (HIGH #9)

        # Initialize A2A Licensing Gate services (ADR-0704/0769)
        try:
            from . import _bootstrap
            from .routes.a2a_licensing_gate_routes import init_service
            corvin_home = _bootstrap.forge_paths.corvin_home()
            init_service(corvin_home)
            logger.info("✅ A2A Licensing Gate services initialized")
        except Exception as exc:
            logger.warning("A2A Licensing Gate initialization failed: %s", exc)

        # Resume GitHub auto-sync for every tenant that had it enabled before
        # the last restart (routes/github_sync.py::resume_auto_sync — shared
        # with corvin_gateway.app, the host that actually serves the console).
        try:
            from . import _bootstrap
            from .routes.github_sync import resume_auto_sync

            resume_auto_sync(_bootstrap.forge_paths.corvin_home())
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("GitHub auto-sync boot resume failed: %s", exc)

        # ADR-2205 — knowledge-base projector (same call as corvin_gateway.app).
        try:
            from . import kb_projection

            kb_projection.start_process_tenant()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("kb projection not started: %s", exc)

        # Data Hub learning loop (PLAN-0948): the daemon's supervised host - persisted state, durable
        # inbox, idle back-off, audited regeneration. Same call as corvin_gateway.app.
        try:
            import os as _os

            from core.background import learning_host

            learning_host.start(_os.environ.get("CORVIN_TENANT_ID") or "_default")
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("learning host not started: %s", exc)

        # Standard plugins (corvin_console/default_plugins.yaml) — same call as corvin_gateway.app.
        try:
            from . import default_plugins

            default_plugins.start()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("default plugins not started: %s", exc)

        # Auto-update on start (commit-based; same call as corvin_gateway.app).
        try:
            from . import update_manager

            update_manager.schedule_auto_update()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("auto-update on start not scheduled: %s", exc)

        # Re-run a chat turn that the previous host shutdown cut off (turn_recovery.py).
        try:
            from . import turn_recovery

            turn_recovery.schedule_recovery()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("turn recovery not scheduled: %s", exc)

        # ADR-2066 Phase 2 — Centralized Configuration Management
        # Initialize config manager for fail-closed config validation
        # NOT create_with_audit(tenant_audit_chain(...)): that binds an
        # AuditChainWriter (a second, incompatible hash scheme) to the
        # canonical chain, and its first config event would make the boot
        # tripwire read the chain as tampered. Same sink as the gateway.
        try:
            import logging as _config_logger
            from corvin_gateway.config_audit import build_config_manager

            config_mgr = build_config_manager()
            app.state.config_manager = config_mgr
            _config_logger.getLogger("corvin.config").info(
                "Configuration manager initialized (fail-closed validation enabled)"
            )
        except Exception as exc:
            import logging as _config_err_logger
            _config_err_logger.getLogger("corvin.config").warning(
                f"Failed to initialize config manager (using DEFAULT_SAFE_CONFIG): {exc}"
            )

        # ADR-0409 Phase 4 — Real-Time Drift Detection & Alerting
        # Start background monitoring service (30s polling for all drifts)
        try:
            from core.monitoring.drift_detector import get_drift_service
            import logging as _monitoring_logger

            detector = get_drift_service()
            detector.start_monitoring()
            app.state.drift_detector = detector
            _monitoring_logger.getLogger("corvin.monitoring").info(
                "Drift detection service started (30s polling, Slack/PagerDuty routing active)"
            )
        except Exception as exc:
            import logging as _monitoring_err_logger
            _monitoring_err_logger.getLogger("corvin.monitoring").warning(
                f"Failed to start drift detection service: {exc}"
            )

        yield
        # Live chat turns first, while the loop is alive (see
        # chat_runtime.shutdown_live_turns: uvicorn re-raises the SIGTERM after
        # the lifespan returns, so a pending turn would be killed unfinalised).
        try:
            from . import chat_runtime as _cr_down

            await _cr_down.shutdown_live_turns()
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
        try:
            from . import turn_recovery

            turn_recovery.note_shutdown()
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
        # Data Hub learning loop: persist state + release the per-tenant lease (review DH-6).
        try:
            import os as _os_lhs
            from core.background import learning_host as _lhs
            _lhs.stop(_os_lhs.environ.get("CORVIN_TENANT_ID") or "_default")
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass

        # Shutdown: cleanup task (optional — can be extended for graceful cleanup)
        try:
            import logging
            logger = logging.getLogger(__name__)
            logger.info("🛑 CorvinOS Console shutting down...")
            manager = get_session_manager()
            await manager.cleanup_orphaned_tmp_files()  # MEDIUM: Clean up tmp files first
            await manager.cleanup_expired_sessions(max_age_s=86400)
            logger.info("✅ Session cleanup complete")
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Session cleanup during shutdown failed: %s", exc)

    _app = FastAPI(
        title="CorvinOS Console",
        version="0.1.0",
        lifespan=app_lifespan,
    )

    # CRITICAL FIX #3: Add routing disclosure headers middleware (EU AI Act Art. 50)
    # This middleware adds X-Routed-By, X-User-Tier, X-Routing-Confidence, etc. headers
    # to all responses, disclosing the AI routing decision to the user.
    from .middleware.routing_disclosure_headers import RoutingDisclosureHeadersMiddleware
    _app.add_middleware(RoutingDisclosureHeadersMiddleware)

    # Phase 3: OTEL Multi-Tenant Instrumentation (ADR-0232, ADR-0297)
    # Adds tenant_id context to all spans, no PII in telemetry
    try:
        from .otel_instrumentation import OTELTenantMiddleware
        _app.add_middleware(OTELTenantMiddleware)
    except ImportError:
        pass  # OTEL optional for backward compatibility

    # Phase 5.1.3: Marketplace SLO monitoring (p99 <500ms, error <0.1%, circuit breaker)
    # Tracks latency + errors for /api/v1/marketplace/* endpoints
    from starlette.middleware.base import BaseHTTPMiddleware
    from .marketplace_slo_monitoring import marketplace_slo_middleware

    class MarketplaceSLOMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await marketplace_slo_middleware(request, call_next)

    _app.add_middleware(MarketplaceSLOMiddleware)
    # Added last, runs first: a foreign Host never reaches a route or the SPA (SRF-1).
    _host_guard.install(_app, surface="console")

    _app.include_router(router)  # All API routes (includes /vibe-engineering/*)
    mount_static(_app, url_prefix="/console")  # SPA at /console/
    return _app

# Uvicorn entry point
app = create_app()
