import * as React from "react";

// Lazy load all page components to enable route-based code splitting.
// Only the page(s) on the current route load into memory.

export const LandingPage = React.lazy(() =>
  import("@/pages/landing").then((m) => ({ default: m.LandingPage }))
);

export const LoginPage = React.lazy(() =>
  import("@/pages/login").then((m) => ({ default: m.LoginPage }))
);

export const DashboardPage = React.lazy(() =>
  import("@/pages/dashboard").then((m) => ({ default: m.DashboardPage }))
);


export const SettingsPage = React.lazy(() =>
  import("@/pages/settings").then((m) => ({ default: m.SettingsPage }))
);


export const ComputePage = React.lazy(() =>
  import("@/pages/compute").then((m) => ({ default: m.ComputePage }))
);



export const BridgesPage = React.lazy(() =>
  import("@/pages/bridges").then((m) => ({ default: m.BridgesPage }))
);

export const VoicePage = React.lazy(() =>
  import("@/pages/voice").then((m) => ({ default: m.VoicePage }))
);

export const VoiceSummariesPage = React.lazy(() =>
  import("@/pages/voice-summaries").then((m) => ({ default: m.VoiceSummariesPage }))
);

export const ForgePage = React.lazy(() =>
  import("@/pages/forge").then((m) => ({ default: m.ForgePage }))
);



export const LddPage = React.lazy(() =>
  import("@/pages/ldd").then((m) => ({ default: m.LddPage }))
);

export const CompliancePage = React.lazy(() =>
  import("@/pages/compliance").then((m) => ({ default: m.CompliancePage }))
);

export const ChatPage = React.lazy(() =>
  import("@/pages/chat").then((m) => ({ default: m.ChatPage }))
);


export const WorkflowsListPage = React.lazy(() =>
  import("@/pages/workflows").then((m) => ({ default: m.WorkflowsListPage }))
);

export const WorkflowEditorPage = React.lazy(() =>
  import("@/pages/workflows").then((m) => ({ default: m.WorkflowEditorPage }))
);

export const WorkflowRunsPage = React.lazy(() =>
  import("@/pages/workflows").then((m) => ({ default: m.WorkflowRunsPage }))
);

export const WorkflowRunDetailPage = React.lazy(() =>
  import("@/pages/workflows").then((m) => ({ default: m.WorkflowRunDetailPage }))
);

export const FilesPage = React.lazy(() =>
  import("@/pages/files").then((m) => ({ default: m.FilesPage }))
);

export const SkillManagerPage = React.lazy(() =>
  import("@/pages/admin/skill-manager").then((m) => ({ default: m.SkillManager }))
);

export const ConnectorsPage = React.lazy(() =>
  import("@/pages/connectors").then((m) => ({ default: m.ConnectorsPage }))
);

export const ApiKeysPage = React.lazy(() =>
  import("@/pages/api-keys").then((m) => ({ default: m.ApiKeysPage }))
);

export const TenantBackupPage = React.lazy(() =>
  import("@/pages/tenant-backup").then((m) => ({ default: m.TenantBackupPage }))
);

export const OrgsPage = React.lazy(() =>
  import("@/pages/orgs").then((m) => ({ default: m.OrgsPage }))
);

export const PeoplePage = React.lazy(() =>
  import("@/pages/people").then((m) => ({ default: m.PeoplePage }))
);

export const NotFoundPage = React.lazy(() =>
  import("@/pages/not-found").then((m) => ({ default: m.NotFoundPage }))
);

export const LicensePage = React.lazy(() =>
  import("@/pages/license").then((m) => ({ default: m.LicensePage }))
);

export const RAGPage = React.lazy(() =>
  import("@/pages/rag").then((m) => ({ default: m.default }))
);

export const FlowsPage = React.lazy(() =>
  import("@/app/console/flows/page").then((m) => ({ default: m.default }))
);

export const RAGHubPage = React.lazy(() =>
  import("@/pages/rag-hub").then((m) => ({ default: m.default }))
);

export const CustomProviderPage = React.lazy(() =>
  import("@/pages/custom-provider").then((m) => ({ default: m.default }))
);

export const DataSourcesPage = React.lazy(() =>
  import("@/pages/data-sources").then((m) => ({ default: m.DataSourcesPage }))
);

export const MemoryPage = React.lazy(() =>
  import("@/pages/memory").then((m) => ({ default: m.MemoryPage }))
);

// REMOVED (2026-09-19): ExtensionsPage, McpPluginsPage, PluginsPage
// These three panels were consolidated into MarketplaceHubPage (ADR-0561 P2, 2026-09-16).
// The corresponding files /src/pages/{extensions,mcp-plugins,plugins}.tsx have been deleted.

// ONE marketplace (ADR-0892): plugin index + install, installed plugins,
// skill packages, MCP tools. Replaced pages/marketplace-hub.tsx (a synthetic
// index fetching a 404) and pages/packages.tsx on 2026-09-19. Resolves to
// src/pages/marketplace/index.tsx — never add a sibling pages/marketplace.tsx
// (file beats directory; tests/unit/page-dir-shadow.test.ts).
export const MarketplacePage = React.lazy(() =>
  import("@/pages/marketplace").then((m) => ({ default: m.default }))
);


// Resolves to src/pages/vibe-engineering/index.tsx (VibeDashboard, ADR-0400/0728).
// A sibling FILE pages/vibe-engineering.tsx wins over the directory silently —
// it shadowed this dashboard twice (2026-08-27 ADR-0431, 2026-09-17 95ecc2b6);
// tests/unit/page-dir-shadow.test.ts fails on the next one.
export const VibeEngineeringPage = React.lazy(() =>
  import("@/pages/vibe-engineering").then((m) => ({ default: m.default }))
);

// Tasks — the Task-Tracking SSOT (routes/task_tracking.py): tree, board, timeline,
// table + runtime activity. Route id stays "initiatives" (/app/initiatives) for existing links.
export const InitiativesPage = React.lazy(() =>
  import("@/pages/tasks").then((m) => ({ default: m.default }))
);

// Projects - the tenant's projects (folders the user owns, indexed in the registry; routes/projects.py).
// A page DIRECTORY: no sibling pages/projects.tsx may exist (file beats directory silently).
export const ProjectsPage = React.lazy(() =>
  import("@/pages/projects").then((m) => ({ default: m.default }))
);
// One project (the inspector). A detail route, so it is mounted in App.tsx, not in PANELS.
export const ProjectInspectorPage = React.lazy(() =>
  import("@/pages/projects/inspector").then((m) => ({ default: m.default }))
);




// Cross-Device-Learning GitHub Integration
export const GitHubPage = React.lazy(() =>
  import("@/pages/github").then((m) => ({ default: m.default }))
);

export const SyncMonitorPage = React.lazy(() =>
  import("@/pages/sync-monitor").then((m) => ({ default: m.default }))
);

// REMOVED: WebhooksPage, AuditPage, ReleasesPage — backend routes return 404
// These are not implemented and should not be referenced


export const QualityGatesPage = React.lazy(() =>
  import("@/pages/quality").then((m) => ({ default: m.default }))
);

// Knowledge Graph — the console panel of the contributor plugin
// plugins/contributor/knowledge_management/corvin_knowledge (ADR-0892). Not a
// static panel: it mounts only while the plugin is installed AND enabled
// (capability manifest → manifestPanelRoutes), like VideoProducerPage.
export const CorvinKnowledgePage = React.lazy(() =>
  import("@/pages/corvin-knowledge").then((m) => ({ default: m.CorvinKnowledgePage }))
);

// Video Producer — the console panel of the contributor plugin
// plugins/buildin/media/corvintv (ADR-0892). Not a
// static panel: it mounts only while the plugin is installed AND enabled
// (capability manifest → manifestPanelRoutes), like CorvinKnowledgePage.
export const VideoProducerPage = React.lazy(() =>
  import("@/pages/video-producer").then((m) => ({ default: m.VideoProducerPage }))
);

// Trading Agent — the console panel of the PRIVATE plugin
// CorvinOS-Apps/plugins/contributor/data_processing/trading_agent (operator-owned,
// origin=community, distribution=private — never in Corvin-Marketplace). Not a
// static panel: it mounts only while the plugin is installed AND enabled
// (capability manifest → manifestPanelRoutes), like VideoProducerPage. The page
// itself is a sandboxed iframe onto the plugin's own server (PanelHost).
export const TradingAgentPage = React.lazy(() =>
  import("@/pages/trading-agent").then((m) => ({ default: m.TradingAgentPage }))
);

// Daily Start — the console panel of the marketplace plugin
// plugins/buildin/knowledge_management/daily_start. Not a static panel: it mounts
// only while the plugin is installed AND enabled (capability manifest →
// manifestPanelRoutes), like VideoProducerPage.
export const DailyStartPage = React.lazy(() =>
  import("@/pages/daily-start").then((m) => ({ default: m.DailyStartPage }))
);

// DaddyReady — the console panel of the PRIVATE plugin
// CorvinOS-Apps/plugins/contributor/orchestration/daddy_ready (operator-owned,
// origin=community, pii_risk=high — never in Corvin-Marketplace). Not a static panel:
// it mounts only while the plugin is installed AND enabled (capability manifest →
// manifestPanelRoutes), like TradingAgentPage. Unlike TradingAgentPage this page is NOT
// an iframe onto the plugin's own server — the plugin has none; it talks to
// routes/daddy_ready_api.py, which runs `python -m daddy_ready api ...` as a subprocess.
export const DaddyReadyPage = React.lazy(() =>
  import("@/pages/daddy-ready").then((m) => ({ default: m.DaddyReadyPage }))
);

// Daily Start (my_daily_start) — the console panel of the PRIVATE plugin
// CorvinOS-Apps/plugins/contributor/productivity/my_daily_start (operator-owned,
// origin=community — never in Corvin-Marketplace). NOT the same plugin as DailyStartPage
// above (different plugin_id, different route /app/my-daily-start). Not a static panel:
// mounts only while installed AND enabled (capability manifest → manifestPanelRoutes).
// Pure data — no backend route of its own, reads/writes through the generic installed-
// plugin settings API every plugin already has.
export const MyDailyStartPage = React.lazy(() =>
  import("@/pages/my-daily-start").then((m) => ({ default: m.MyDailyStartPage }))
);

export const DataHubUnifiedPage = React.lazy(() =>
  import("@/pages/datahub-unified").then((m) => ({ default: m.default }))
);


export const OTELTelemetryPage = React.lazy(() =>
  import("@/pages/otel-telemetry").then((m) => ({ default: m.OTELTelemetryPage }))
);

/** ADR-0885 — the Models console (routing · usage & cost · learning · catalog). */
export const ModelsPage = React.lazy(() =>
  import("@/pages/models").then((m) => ({ default: m.ModelsPage }))
);

// Control Plane UI Panels (ADR-2029 Phase 9b)
export const ControlIntentRouterPage = React.lazy(() =>
  import("@/pages/control-intent-router").then((m) => ({ default: m.default }))
);

export const ControlPlanePluginsPage = React.lazy(() =>
  import("@/pages/control-plane-plugins").then((m) => ({ default: m.default }))
);

export const ControlSubsystemsPage = React.lazy(() =>
  import("@/pages/control-plane-subsystems").then((m) => ({ default: m.default }))
);

export const ControlOverridesPage = React.lazy(() =>
  import("@/pages/control-plane-overrides").then((m) => ({ default: m.default }))
);

export const ControlSnapshotsPage = React.lazy(() =>
  import("@/pages/control-plane-snapshots").then((m) => ({ default: m.default }))
);

// Layer Forge (ADR-2222 Layer Forge + ADR-2224 enforcement phases) was its
// own page/panel/nav entry here until 2026-10-06, when it was folded into
// Forge as the "Layers" tab (components/forge/LayersTab.tsx, imported
// directly by pages/forge.tsx — not lazy-loaded separately, since it now
// shares Forge's single lazy chunk). /app/layer-forge redirects to
// /app/forge?tab=layers (see App.tsx).

// Layer Forge Analytics Dashboard (Phase 3B) — stayed a standalone page;
// see components/forge/LayersTab.tsx for why.
export const LayerForgeAnalyticsPage = React.lazy(() =>
  import("@/pages/layer-forge-analytics").then((m) => ({ default: m.LayerForgeAnalyticsPage }))
);

// Vibe Engineering panels (ADR-0400 dashboard + secondary views)



// Sidebar page of the Marketplace plugin `paint` - mounted from the capability manifest while installed and enabled.
export const PaintPage = React.lazy(() =>
  import("@/pages/paint").then((m) => ({ default: m.PaintPage }))
);

// The office suite's shared storage, and the sidebar page of the Marketplace plugin `sheets`.
export const StoragePage = React.lazy(() =>
  import("@/pages/storage").then((m) => ({ default: m.StoragePage }))
);
export const MailPage = React.lazy(() =>
  import("@/pages/mail").then((m) => ({ default: m.MailPage }))
);
export const SheetsPage = React.lazy(() =>
  import("@/pages/sheets").then((m) => ({ default: m.SheetsPage }))
);

// Sidebar page of the Marketplace plugin `documents`.
export const DocumentsPage = React.lazy(() =>
  import("@/pages/documents").then((m) => ({ default: m.DocumentsPage }))
);

// Sidebar page of the Marketplace plugin `child_safety`.
export const ChildSafetyPage = React.lazy(() =>
  import("@/pages/child-safety").then((m) => ({ default: m.ChildSafetyPage })),
);
// Sidebar page of the Marketplace plugin `slides`.
export const SlidesPage = React.lazy(() =>
  import("@/pages/slides").then((m) => ({ default: m.SlidesPage }))
);
