/**
 * Panel registry (ADR-0353 P1) — the single list the shell renders routes from.
 * The ~35 simple top-level feature panels reuse the existing (proven) @/lazy-pages
 * lazy components via the `react-component` kind; vibe-engineering uses the `react`
 * load kind as the reference. Complex/param/redirect routes (personas/:name,
 * chat/:sid, workflows/:wid, engine-control redirect, index) stay hardcoded in
 * App.tsx — they are not simple panels. Nav metadata (label/icon/group) is minimal
 * for now; P3 matches requiredCapability/Flag against the backend capability
 * manifest and renders the nav from here.
 */
import { lazy, Suspense } from "react";
import { Loader2 } from "lucide-react";
import { Route } from "react-router-dom";
import type { ConsolePanel } from "./types";
import PanelHost, { PANEL_SANDBOX } from "./PanelHost";
import { safePanelSrc } from "@/lib/safe-url";
import {
  DashboardPage, SettingsPage,
  ComputePage, BridgesPage, VoicePage, VoiceSummariesPage, ForgePage,
  LddPage, CompliancePage, FilesPage, MemoryPage,
  SkillManagerPage, ConnectorsPage, ApiKeysPage, TenantBackupPage, OrgsPage, PeoplePage, LicensePage,
  RAGPage, RAGHubPage, CustomProviderPage, DataSourcesPage, FlowsPage,
  MarketplacePage,
  GitHubPage, SyncMonitorPage,
  QualityGatesPage, CorvinKnowledgePage, VideoProducerPage, TradingAgentPage, DailyStartPage,
  DaddyReadyPage, MyDailyStartPage, PaintPage, SlidesPage, DocumentsPage, SheetsPage, StoragePage, MailPage,
  ChildSafetyPage,
  DataHubUnifiedPage,
  OTELTelemetryPage, VibeEngineeringPage, InitiativesPage, ProjectsPage, ModelsPage,
  ControlIntentRouterPage, ControlPlanePluginsPage, ControlSubsystemsPage, ControlOverridesPage, ControlSnapshotsPage,
  LayerForgeAnalyticsPage,
} from "@/lazy-pages";
import type { ComponentType } from "react";
import type { PanelDescriptor } from "@/adapters/capabilities";
import { GenericPluginInspector } from "@/components/GenericPluginInspector";
import { ManifestPluginPanel } from "@/components/ManifestPluginPanel";
import { SkillInspector } from "@/components/SkillInspector";

// ─ Manifest rendering support (ADR-0561) ────────────────────────────────────

/** Map of component names (from manifest) to actual React components (lazy-loaded).
 *  Used by manifestPanelRoutes() to resolve "component": "DashboardPage" strings
 *  to actual components. Add new pages here + to lazy-pages.ts when adding panels.
 */
const COMPONENTS_BY_NAME: Record<string, ComponentType> = {
  DashboardPage,
  SettingsPage,
  ComputePage,
  BridgesPage,
  VoicePage,
  VoiceSummariesPage,
  ForgePage,
  LddPage,
  CompliancePage,
  FilesPage,
  MemoryPage,
  SkillManagerPage,
  ConnectorsPage,
  ApiKeysPage,
  OrgsPage,
  PeoplePage,
  LicensePage,
  RAGPage,
  RAGHubPage,
  CustomProviderPage,
  DataSourcesPage,
  FlowsPage,
  MarketplacePage,
  GitHubPage,
  SyncMonitorPage,
  QualityGatesPage,
  CorvinKnowledgePage,
  VideoProducerPage,
  TradingAgentPage,
  DailyStartPage,
  DaddyReadyPage,
  MyDailyStartPage,
  PaintPage, // Marketplace plugin paint
  SlidesPage, // Marketplace plugin slides
  DocumentsPage, // Marketplace plugin documents
  SheetsPage, // Marketplace plugin sheets
  MailPage, // Marketplace plugin mail
  ChildSafetyPage, // Marketplace plugin child_safety
  DataHubUnifiedPage,
  OTELTelemetryPage,
  ModelsPage,
  ControlIntentRouterPage,
  ControlPlanePluginsPage,
  ControlSubsystemsPage,
  ControlOverridesPage,
  ControlSnapshotsPage,
  LayerForgeAnalyticsPage,
  // The backend manifest names the Learning dashboard after its component
  // (routes/capabilities.py); it is the same page the registry mounts.
  VibeDashboard: VibeEngineeringPage as unknown as ComponentType,
};

/** Manifest components whose routes App.tsx mounts itself (chat + chat/:sid):
 *  a manifest route here would duplicate them, so they are skipped silently. */
const MOUNTED_IN_APP = new Set(["ChatPage"]);

/** Names already warned about. manifestPanelRoutes() runs on every render of
 *  the route tree, so an unconditional warn flooded the console hundreds of
 *  times per session with the same two lines. */
const warnedUnknown = new Set<string>();

const rc = (route: string, label: string, component: ComponentType,
            extra?: Partial<ConsolePanel>): ConsolePanel => ({
  id: route, route, nav: { label, icon: "" },
  element: { kind: "react-component", component }, contractVersion: "1", ...extra,
});

export const PANELS: ConsolePanel[] = [
  // The Vibe Engineering group's primary view (ADR-0400): the unified 3-column
  // Dashboard in src/pages/vibe-engineering/. Until 2026-08-27 a sibling FILE,
  // pages/vibe-engineering.tsx (the retired Context Pipeline page), shadowed the
  // directory — file beats directory in module resolution — so this import
  // silently loaded the old page and the Dashboard was unreachable.
  rc("vibe-engineering", "Learnings", VibeEngineeringPage as unknown as typeof DashboardPage, { nav: { label: "Learnings", icon: "Brain", group: "primary" } }),
  // Initiatives board: live status of running/finished initiative tasks, directly
  // below Learnings in the sidebar (operator request 2026-09-22).
  rc("initiatives", "Tasks", InitiativesPage, { nav: { label: "Tasks", icon: "ListChecks", group: "workspace" } }),
  // Projects: folders the user owns, indexed per tenant (routes/projects.py). Registered here AND in
  // NAV_GROUPS (layout.tsx) - tests/unit/panel-nav-wiring.test.ts fails on only one of the two.
  rc("projects", "Projects", ProjectsPage, { nav: { label: "Projects", icon: "FolderKanban", group: "workspace" } }),
  // The shared storage of the office suite (core/office). Registered here AND in NAV_GROUPS.
  rc("storage", "Storage", StoragePage, { nav: { label: "Storage", icon: "HardDrive", group: "workspace" } }),
  rc("dashboard", "Dashboard", DashboardPage, { nav: { label: "Dashboard", icon: "LayoutDashboard", group: "primary" } }),
  rc("settings", "Settings", SettingsPage, { nav: { label: "Settings", icon: "Settings", group: "system" } }),
  rc("compute", "Compute", ComputePage, { nav: { label: "Compute", icon: "Gauge", group: "build" } }),
  rc("bridges", "Bridges", BridgesPage, { nav: { label: "Channels", icon: "Network", group: "messaging" } }),
  // Discovery page retired 2026-10-05 (its backend lists only paired origins,
  // already shown in the chat's Peers tab); /app/discovery redirects, see App.tsx.
  rc("voice", "Voice", VoicePage, { nav: { label: "Voice", icon: "AudioLines", group: "messaging" } }),
  rc("voice-summaries", "Voice Summaries", VoiceSummariesPage, { nav: { label: "Voice Summaries", icon: "Headphones", group: "messaging" } }),
  rc("forge", "Forge", ForgePage, { nav: { label: "Forge", icon: "Hammer", group: "build" } }),
  // "skills" is no longer a panel (2026-09-20). /v1/console/skills and
  // /v1/console/forge/skills return the SAME 643 records (verified against
  // the live host), so the standalone page duplicated Forge's Skills tab.
  // App.tsx redirects /app/skills to /app/forge.
  rc("ldd", "LDD", LddPage, { nav: { label: "Quality", icon: "Boxes", group: "system" } }),
  rc("compliance", "Compliance", CompliancePage, { nav: { label: "Audit & Compliance", icon: "ShieldCheck", group: "system" } }),
  rc("quality", "Quality Gates", QualityGatesPage, { nav: { label: "Quality Gates", icon: "CheckCircle", group: "system" } }),
  // Video Producer panel migrated to Marketplace Plugin (ADR-0892: One-Marketplace).
  // The plugin's VideoProducerPanel is now loaded dynamically via manifest.console_panels.
  // Console-native pages removed 2026-09-27 in favor of plugin-based UI.
  rc("files", "Files", FilesPage, { nav: { label: "Files", icon: "FolderOpen", group: "intelligence" } }),
  // REMOVED 2026-09-15: "space" panel (superseded by modern UI, no nav entry)
  // agent-conversations: no panel. The standalone page was removed 2026-10-13 (operator decision); "Your agents"
  // moved into the peer chat header, conversations live in the peer thread. /app/agent-conversations redirects (App.tsx).
  // (was a core panel again 2026-10-13, before that a Marketplace plugin panel)
  rc("memory", "Memory", MemoryPage, { nav: { label: "Memory", icon: "BookOpen", group: "intelligence" } }),
  // Agent Hub removed 2026-10-05 (Console navigation refactor, Phase 4) —
  // its 7 functions migrated to the chat sidebar (PeerManagementDialog),
  // Settings (A2AInstanceUrlCard) and Compliance (A2AAuditTrail).
  // /app/agent-hub now redirects to /app/chat, see App.tsx.
  // ADR-2216 — group chat with human/agent/a2a_peer participants + chat-
  // native friendship tokens. NAV_GROUPS entry in layout.tsx "primary"
  // group, right after Chat (both registrations required, CLAUDE.md
  // Console Frontend rule).
  rc("skill-manager", "Skills", SkillManagerPage, { nav: { label: "Skills", icon: "Zap", group: "build" } }),
  rc("connectors", "Connectors", ConnectorsPage, { nav: { label: "Connectors", icon: "Plug", group: "intelligence" } }),
  rc("api-keys", "API Keys", ApiKeysPage, { nav: { label: "API Keys", icon: "KeyRound", group: "system" } }),
  rc("tenant-backup", "Tenant Backup & Restore", TenantBackupPage, { nav: { label: "Backup & Restore", icon: "History", group: "system" } }),
  rc("orgs", "Orgs", OrgsPage, { nav: { label: "Orgs", icon: "" } }), // hidden from nav (for future)
  rc("people", "People", PeoplePage, { nav: { label: "People", icon: "" } }), // hidden from nav (for future)
  rc("license", "License", LicensePage),
  rc("rag", "RAG", RAGPage, { nav: { label: "RAG", icon: "Database", group: "knowledge" } }),
  rc("rag-hub", "RAG Hub", RAGHubPage, { nav: { label: "RAG Hub", icon: "Globe2", group: "knowledge" } }),
  rc("custom-provider", "Custom Provider", CustomProviderPage, { nav: { label: "Custom Provider", icon: "Plug", group: "knowledge" } }),
  rc("data-sources", "Data Sources", DataSourcesPage, { nav: { label: "Data Sources", icon: "Server", group: "knowledge" } }),
  rc("flows", "Flows", FlowsPage, { nav: { label: "Flows", icon: "Workflow", group: "knowledge" } }),
  // REMOVED 2026-09-15: "agents" panel (superseded by agent-hub, duplication)
  // ONE marketplace (ADR-0892, 2026-09-19): browse the plugin index and install,
  // manage installed plugins, skill packages and MCP tools — every action on a
  // real route. Replaced marketplace-hub (synthetic index, 404 fetches), the
  // manifest's plugin-center (deleted component → 404 page) and packages.
  // The backend manifest declares the same route/component, so the sidebar
  // dedupes to ONE entry (mergeManifestNav keys on the path).
  rc("marketplace", "Marketplace", MarketplacePage, { nav: { label: "Marketplace", icon: "Blocks", group: "marketplace" } }),
  // corvin-knowledge (Knowledge Graph) is deliberately NOT a static panel: it is the console panel of
  // the Marketplace plugin `corvin_knowledge`, so its route AND its sidebar entry come from the
  // capability manifest while that plugin is installed and enabled (COMPONENTS_BY_NAME above,
  // mergeManifestNav in layout.tsx) and leave with it. Same pattern as video-producer.
  // Cross-Device-Learning GitHub Integration (Iteration 1-5)
  rc("settings/github", "GitHub", GitHubPage,
     { nav: { label: "GitHub", icon: "Github", group: "system" } }),
  rc("sync-monitor", "Sync Monitor", SyncMonitorPage,
     { nav: { label: "Sync Monitor", icon: "Activity", group: "system" } }),
  // REMOVED: webhooks, audit, releases — backend routes 404 (not implemented)
  // Use compliance.tsx for audit needs; GitHub integration works via settings/github
  // REMOVED 2026-09-15 (operator request): learning-dashboard panel.
  rc("datahub-unified", "DataHub", DataHubUnifiedPage,
     { nav: { label: "DataHub", icon: "Database", group: "knowledge" } }),
  // "skill-forge-generator" is no longer a panel (2026-09-20). Its form POSTed
  // to /v1/skill-forge/generate — a Flask blueprint (routes/skill_forge_api.py)
  // that no FastAPI app ever mounted and nothing ever imported, so the endpoint
  // answered 404 on the live host and every "Generate Skill" click failed. The
  // fields were rehomed into Forge's Creator tab as its "From template"
  // composer, wired to POST /skills/manual, which actually writes to the
  // registry. App.tsx redirects /app/skill-forge-generator there.
  // "licensing-audit" is no longer a panel (2026-09-20): its content is the
  // "Learning events" section of /app/compliance, where an auditor actually
  // looks. The same store also fed the Learnings panel's "Audit Events" tab,
  // so the records had two homes and neither was the compliance page.
  // App.tsx redirects /app/licensing-audit to /app/compliance.
  rc("otel-telemetry", "OTEL Telemetry", OTELTelemetryPage),
  // ADR-0885 — ONE panel for routing, usage & cost, learning and the catalogue.
  // Replaced engine-config, model-cost-optimizer and model-selection on
  // 2026-09-18; App.tsx redirects the three old paths to its tabs.
  rc("models", "Models", ModelsPage, { nav: { label: "Models", icon: "Brain", group: "intelligence" } }),
  // Learning Loops is NOT a panel: it is the Learnings dashboard's "Learning
  // Loops" tab (ADR-0908). The standalone panel was retired on 2026-09-21 —
  // it mounted the same LearningLoopsView the tab does. /app/learning-loops
  // redirects to /app/vibe-engineering?tab=loops; see App.tsx.
  // Vibe Engineering is ONE panel: the tabbed dashboard registered above.
  // Brain Monitor · Context Intelligence · Learning Hub · Session Explorer were
  // retired on 2026-09-05 (their content is reachable as dashboard tabs);
  // Brain Status and Debug Panel had already been folded in before that.
  // Control Plane UI Panels (ADR-2029 Phase 9b) — Operator Control Plane
  rc("control-intent-router", "Intent Router", ControlIntentRouterPage, { nav: { label: "Intent Router", icon: "Zap", group: "system" } }),
  rc("control-plane-plugins", "Plugins", ControlPlanePluginsPage, { nav: { label: "Plugins", icon: "Puzzle", group: "system" } }),
  rc("control-plane-subsystems", "Subsystems", ControlSubsystemsPage, { nav: { label: "Subsystems", icon: "Layers", group: "system" } }),
  rc("control-plane-overrides", "Overrides", ControlOverridesPage, { nav: { label: "Overrides", icon: "Lock", group: "system" } }),
  rc("control-plane-snapshots", "Snapshots", ControlSnapshotsPage, { nav: { label: "Snapshots", icon: "Archive", group: "system" } }),
  // Layer Forge (ADR-2222 Phase 2–3) is no longer a panel of its own
  // (2026-10-06, consolidated into Forge as the "Layers" tab — see
  // pages/forge.tsx and components/forge/LayersTab.tsx). App.tsx redirects
  // /app/layer-forge to /app/forge?tab=layers.
  // Layer Forge Analytics Dashboard (Phase 3B) — operator dashboard with four charts
  // (decisions over time, confidence trends, review flags, learning convergence).
  // Stayed a standalone panel through the Layers-tab consolidation — see
  // components/forge/LayersTab.tsx for why.
  rc("layer-forge-analytics", "Layer Forge Analytics", LayerForgeAnalyticsPage, { nav: { label: "Analytics", icon: "BarChart3", group: "system" } }),
];

export function getPanel(id: string): ConsolePanel | undefined {
  return PANELS.find((p) => p.id === id);
}

/** Generate navigation groups from panel registry (ADR-0353 P1 dynamic nav).
 *  Each panel's nav.group field determines its sidebar section. Panels without
 *  a group are hidden from the sidebar (they're still mounted as routes, but
 *  reachable only via deep-link or programmatic navigation).
 *  @param panels — list of ConsolePanel to generate nav from
 *  @returns NavGroup[] ready to render in layout.tsx
 */
export interface NavGroup {
  id: string;
  label?: string;
  collapsible?: boolean;
  defaultOpen?: boolean;
  // `icon` is a lucide icon NAME (string), resolved by the sidebar renderer —
  // it was typed `any`, which hid that from every consumer.
  items: Array<{ to: string; label: string; icon?: string; end?: boolean }>;
}

export function generateNavGroupsFromRegistry(panels: readonly ConsolePanel[]): NavGroup[] {
  // Map panels by their nav.group (or "hidden" if no group)
  const grouped = new Map<string, ConsolePanel[]>();
  for (const p of panels) {
    const group = p.nav.group || "hidden";
    if (!grouped.has(group)) grouped.set(group, []);
    grouped.get(group)!.push(p);
  }

  // Define group metadata (order, label, collapsible, defaultOpen)
  const groupMeta: Record<string, { label?: string; order: number; collapsible?: boolean; defaultOpen?: boolean }> = {
    primary: { order: 0 },
    marketplace: { label: "Plugins", order: 1, collapsible: true, defaultOpen: true },
    messaging: { label: "Messaging", order: 3 },
    intelligence: { label: "Assistant", order: 4 },
    build: { label: "Build", order: 5, collapsible: true, defaultOpen: true },
    network: { label: "Network", order: 6, collapsible: true, defaultOpen: true },
    knowledge: { label: "Data", order: 7, collapsible: true, defaultOpen: true },
    system: { label: "System", order: 8, collapsible: true, defaultOpen: false },
  };

  // Build NavGroup[] in order
  return Array.from(grouped.entries())
    .filter(([groupId]) => groupId !== "hidden") // skip hidden group
    .map(([groupId, groupPanels]) => {
      const meta = groupMeta[groupId] || { order: 99 };
      return {
        id: groupId,
        label: meta.label,
        collapsible: meta.collapsible,
        defaultOpen: meta.defaultOpen,
        items: groupPanels
          .sort((a, b) => (a.nav.order || 0) - (b.nav.order || 0))
          .map((p) => ({
            to: `/app/${p.route}`,
            label: p.nav.label,
            icon: p.nav.icon,
          })),
      };
    })
    .sort((a, b) => (groupMeta[a.id]?.order || 99) - (groupMeta[b.id]?.order || 99));
}

/** Render every react-kind panel as a <Route> under /app.
 *  Pass a gated subset (ADR-0357 P3: gatePanels(PANELS, manifest)) to render only
 *  the panels the backend capability manifest permits; defaults to all PANELS. */
export function panelRoutes(panels: readonly ConsolePanel[] = PANELS) {
  return panels.map((p) => {
    if (p.element.kind === "react") {
      const Lazy = lazy(p.element.load);
      return (
        <Route key={p.id} path={p.route} element={
          <Suspense fallback={<div className="flex justify-center py-12"><Loader2 className="h-6 w-6 animate-spin" /></div>}>
            <Lazy />
          </Suspense>
        } />
      );
    }
    if (p.element.kind === "react-component") {
      const C = p.element.component;
      return <Route key={p.id} path={p.route} element={<C />} />;
    }
    if (p.element.kind === "iframe") {
      // ADR-0362 P4: external panel, sandboxed, bridged via the postMessage
      // protocol. This is the safe path for community / FrontendForge panels.
      const el = p.element;
      return (
        <Route key={p.id} path={p.route}
          element={<PanelHost src={el.src} sandbox={el.sandbox} />} />
      );
    }
    return null; // web-component kind is vetted-only, lands with P7
  });
}

/** Shown in place of a manifest iframe whose src is not on the allowlist. */
export function PanelNotAvailable({ title }: { title: string }) {
  return (
    <div className="p-6" role="status">
      <h1 className="text-xl font-semibold">{title}</h1>
      <p className="mt-2 text-sm text-muted-foreground">
        This panel is not available on this build: its address is not one the console can embed.
      </p>
    </div>
  );
}

/**
 * Render manifest-driven panels as <Route> elements (ADR-0561, Phase 2-3).
 *
 * Converts PanelDescriptor[] (from backend manifest) to React Routes.
 * Resolves component names to actual components via COMPONENTS_BY_NAME registry.
 *
 * Supports:
 * - "react-component": lookup from COMPONENTS_BY_NAME
 * - "react": async import (deferred; TODO P3)
 * - "iframe": sandboxed PanelHost
 * - "plugin-inspector": GenericPluginInspector (ADR-0561 P3)
 * - "skill-inspector": SkillInspector (ADR-0561 P3)
 */
export function manifestPanelRoutes(panels: readonly PanelDescriptor[]) {
  return panels.map((p) => {
    if (p.element.kind === "react-component") {
      // Resolve component name from manifest to actual React component
      const componentName = p.element.component;
      const C = COMPONENTS_BY_NAME[componentName];
      if (!C && p.kind === "plugin") {
        // An installed plugin whose page this bundle does not ship (the backend names `<Id>Page` for every plugin that
        // declares a console_panel): the sidebar shows its entry, so the route must lead somewhere usable - the plugin's
        // real state and its Enable/Disable - instead of "Page not found".
        return <Route key={p.id} path={p.route} element={<ManifestPluginPanel panelId={p.id} title={p.title} version={p.version} />} />;
      }
      if (!C) {
        if (!MOUNTED_IN_APP.has(componentName) && !warnedUnknown.has(componentName)) {
          warnedUnknown.add(componentName);
          console.warn(`manifestPanelRoutes: unknown component "${componentName}" for panel "${p.id}"`);
        }
        return null;
      }
      return <Route key={p.id} path={p.route} element={<C />} />;
    }
    if (p.element.kind === "react") {
      // Async import path from manifest — deferred for P3 (dynamic import resolution)
      console.warn(`manifestPanelRoutes: "react" kind not yet supported for panel "${p.id}"`);
      return null;
    }
    if (p.element.kind === "iframe") {
      // The src comes from the backend manifest, not from this bundle: frame it only
      // when it is a generated-panel path or an https URL, and never with
      // allow-same-origin (that would hand the frame the operator's session).
      const src = safePanelSrc(p.element.src);
      return (
        <Route key={p.id} path={p.route}
          element={
            src === null
              ? <PanelNotAvailable title={p.title} />
              : <PanelHost src={src} sandbox={PANEL_SANDBOX} />
          } />
      );
    }
    if (p.element.kind === "plugin-inspector") {
      // ADR-0561 P3: Generic plugin panel (config + audit + enable/disable)
      const pluginElement = p.element as { kind: "plugin-inspector"; plugin_id: string };
      return (
        <Route key={p.id} path={p.route}
          element={
            // No state is loaded for this panel yet (no enabled flag, config or
            // audit feed), so none is passed: the inspector says so instead of
            // showing an invented "enabled" plugin with a no-op button.
            <GenericPluginInspector
              pluginId={pluginElement.plugin_id}
              title={p.title}
              version={p.version}
            />
          } />
      );
    }
    if (p.element.kind === "skill-inspector") {
      // ADR-0561 P3: Generic skill panel (learning + audit + config)
      const skillElement = p.element as { kind: "skill-inspector"; skill_id: string };
      return (
        <Route key={p.id} path={p.route}
          element={
            <SkillInspector
              skillId={skillElement.skill_id}
              title={p.title}
              version={p.version}
            />
          } />
      );
    }
    return null;
  });
}

/**
 * ADR-0561 Phase 2 — the route set the console actually mounts: manifest routes
 * first, then every registry panel the manifest did NOT produce a route for.
 *
 * Dedupe is by ROUTE PATH of the routes actually PRODUCED, never by manifest panel
 * id. The manifest may list a panel this bundle cannot render yet (`react` kind is
 * unsupported, a `component` name may be unknown) — manifestPanelRoutes() then
 * returns null for it, and the registry route MUST take over. Keying the dedupe on
 * the manifest's ids instead dropped `/app/vibe-engineering` the moment the
 * manifest loaded (2026-09-03: "The address /app/vibe-engineering doesn't exist").
 * Pure; unit-tested in tests/unit/merge-panel-routes.test.tsx.
 */
export function mergePanelRoutes(
  manifestPanels: readonly PanelDescriptor[] | undefined,
  registryPanels: readonly ConsolePanel[] = PANELS,
) {
  const manifestRoutes = manifestPanels ? manifestPanelRoutes(manifestPanels) : [];
  const produced = new Set(
    manifestRoutes.filter((r) => r != null).map((r) => String(r!.props.path)),
  );
  const fallbackRoutes = panelRoutes(registryPanels).filter(
    (r) => r != null && !produced.has(String(r.props.path)),
  );
  return [...manifestRoutes, ...fallbackRoutes];
}
