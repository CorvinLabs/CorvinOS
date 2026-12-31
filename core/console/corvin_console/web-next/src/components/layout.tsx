import * as React from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { ENGINE_SETTING_KEY } from "@/pages/models/hooks/use-pins";
import {
  Activity,
  Mail,
  AudioLines,
  BookOpen,
  Boxes,
  Brain,
  CheckCircle,
  ChevronDown,
  Cloud,
  Cpu,
  Database,
  FolderOpen,
  Gauge,
  Globe,
  Globe2,
  Hammer,
  Headphones,
  // Aliased: the bare name `History` resolves to the DOM lib's ambient
  // `declare var History: { new(): History }` global, not an unbound name —
  // a shorthand `{ History }` elsewhere in this file silently picked up
  // THAT value and failed type-checking with no "cannot find name" to flag it.
  History as HistoryIcon,
  KeyRound,
  LayoutDashboard,
  ListChecks,
  Lock,
  LogOut,
  MessagesSquare,
  Network,
  Package,
  Plug,
  Blocks,
  Palette,
  FileText,
  HardDrive,
  Table,
  FolderKanban,
  Server,
  Settings,
  ShieldCheck,
  Sparkles,
  Menu,
  TrendingUp,
  Users,
  Video,
  Workflow,
  X,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { ThemeToggle } from "@/components/theme-toggle";
import { RouteErrorBoundary } from "@/components/error-boundary";
import { useAuth } from "@/lib/auth";
import { useSettingsStream } from "@/hooks/use-settings-stream";
import { useBuildFreshness } from "@/hooks/use-build-freshness";
import { getOsEngineSetting } from "@/lib/api";
import { cn } from "@/lib/utils";
import {
  useCapabilities,
  useConsoleManifest,
  type CapabilityManifest,
  type ConsoleManifest,
} from "@/adapters/capabilities";
import { useAiPanels } from "@/adapters/ai-panels";

// ── Engine chip — shows the active tenant-default engine in the header ───

const ENGINE_LABELS: Record<string, string> = {
  claude_code: "Claude Code",
  codex_cli:   "Codex",
  opencode:    "OpenCode",
  copilot:     "Copilot",
};

function EngineChip() {
  const q = useQuery({
    queryKey: [...ENGINE_SETTING_KEY], // shared with the Models console (use-pins.ts)
    queryFn: ({ signal }) => getOsEngineSetting(signal),
    refetchInterval: 60_000,
    staleTime: 30_000,
    retry: false,
  });

  const engine = q.data?.default_engine ?? "claude_code";
  const label = ENGINE_LABELS[engine] ?? engine;

  return (
    <Link
      to="/app/models?tab=routing"
      title="Active AI engine — click to change"
      className={cn(
        "flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs transition-colors no-underline",
        "hover:bg-muted cursor-pointer",
        "border-border bg-muted/30 text-muted-foreground",
      )}
    >
      <Cloud className="h-3 w-3" />
      <span className="font-medium">{label}</span>
    </Link>
  );
}

// ── Nav data ────────────────────────────────────────────────────────────

interface NavItem {
  to: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  end?: boolean;
  /** Nav gating (ADR-0357 P3): shown only when the capability manifest reports the
   *  capability present and/or the flag on. Undefined = always shown (core item).
   *  Gating lives here in the authed shell, where the manifest loads reliably. */
  requiredCapability?: string;
  requiredFlag?: string;
  /** Session tiers that see this entry. Undefined = every session. Mirrors a
   *  backend tier check (e.g. routes/skill_manager.py's owner/admin gate) so the
   *  sidebar does not advertise a page whose actions would all answer 403; the
   *  backend check remains the real gate. Unknown tier = hidden. */
  requiredTier?: readonly string[];
  /** ADR-2368: a sensitive panel (secrets, backup/restore, audit exports, users/roles, licence, consent) is not offered as a VS Code
   *  window until the person allows it there. Read at build time into dist/panel-catalog.json (vite-panel-catalog.mjs). */
  sensitive?: boolean;
  /** ADR-2368: false keeps this panel out of the IDE entirely. */
  ide?: boolean;
}

interface NavGroup {
  id: string;
  label?: string;
  collapsible?: boolean;
  defaultOpen?: boolean;
  items: NavItem[];
}

// Icon mapping for dynamic nav generation (ADR-0353 P1)
// Matches icon names from ConsolePanel.nav.icon to lucide-react components
const _ICON_MAP: Record<string, React.ComponentType<{ className?: string }>> = {
  Brain,                  // vibe-engineering, models (ADR-0885)
  ListChecks,             // initiatives
  FolderKanban,           // projects
  CheckCircle,            // quality gates
  Settings,               // settings
  Network,                // bridges
  AudioLines,             // voice
  Headphones,             // voice-summaries (hidden from the sidebar 2026-10-04)
  Hammer,                 // forge
  BookOpen,               // skills, memory
  Boxes,                  // ldd
  ShieldCheck,            // compliance
  FolderOpen,             // files
  Globe2,                 // rag-hub
  Plug,                   // connectors, custom-provider
  KeyRound,               // api-keys
  Lock,                   // license, licensing-audit
  Database,               // rag, datahub-unified
  Server,                 // data-sources
  Gauge,                  // otel-telemetry, compute
  Workflow,               // workflows
  Blocks,                 // marketplace-hub
  Activity,               // sync-monitor
  Users,                  // chat-groups
};

// Legacy hardcoded NAV_GROUPS for now (fallback while panels are being migrated)
// TODO (2026-09-15): fully replace with generateNavGroupsFromRegistry(PANELS)
// once all panel nav metadata is complete
export const NAV_GROUPS: NavGroup[] = [
  {
    id: "primary",
    items: [
      // Chat is the install's landing route (App.tsx redirects the index to it),
      // so it leads the sidebar — operator request 2026-09-20. It is mounted
      // directly in App.tsx, not through PANELS, because chat/:sid is a param
      // route; panel-nav-wiring.test.ts only walks PANELS, so a nav entry with
      // no PANELS counterpart is fine here and was removed once (2026-09-19) on
      // the mistaken assumption that it had to be one.
      { to: "/app/chat", label: "Chat", icon: MessagesSquare },
      // ADR-2216 — group chat (human/agent/a2a_peer) + chat-native
      // friendship tokens. A real PANELS entry (registry.tsx), so
      // panel-nav-wiring.test.ts's walk covers this one normally.
      { to: "/app/dashboard", label: "Dashboard", icon: LayoutDashboard },
      // Vibe Engineering dashboard (ADR-0400): unified 3-column learnings view.
      // A panel needs BOTH registrations: panelRoutes() mounts /app/<route> from PANELS,
      // this list makes it reachable. tests/unit/panel-nav-wiring.test.ts verifies
      // the two stay in sync.
      { to: "/app/vibe-engineering", label: "Learnings", icon: Brain },
      // Audit & Compliance, moved out of "system" and placed directly under Learnings
      // (operator request 2026-12-24). Licensing Audit was folded into this panel as its
      // "Learning events" section (2026-09-20): it read the same
      // /v1/console/v1/licensing/audit-events store the Learnings panel's "Audit Events"
      // tab did, so the records had two homes and neither was the compliance page where
      // an auditor looks. Its route (/app/licensing-audit) redirects here.
      { to: "/app/compliance",     label: "Audit & Compliance", icon: ShieldCheck, sensitive: true },
    ],
  },
  // The work itself, under the same name as in VS Code (operator request 2026-12-29).
  {
    id: "workspace",
    label: "Workspace",
    items: [
      // "Tasks": the Task-Tracking SSOT (routes/task_tracking.py) + runtime activity. Sidebar label per operator request 2026-09-22; the route stays /app/initiatives for existing links.
      { to: "/app/initiatives", label: "Tasks", icon: ListChecks },
      // Projects (ADR-2315): the tenant's project folders. Also a PANELS entry (registry.tsx).
      { to: "/app/projects", label: "Projects", icon: FolderKanban },
      // The office suite's storage (core/office): documents, spreadsheets, presentations, drawings, files.
      { to: "/app/storage", label: "Storage", icon: HardDrive },
    ],
  },
  // ONE marketplace (ADR-0892): plugins (browse + install + manage), skill
  // packages and MCP tools in one panel with tabs. This group's id also merges
  // with the backend manifest's "marketplace" nav group (mergeManifestNav), so
  // installed plugins' console panels append here and leave on uninstall.
  {
    id: "marketplace",
    label: "Plugins",
    collapsible: true,
    defaultOpen: true,
    items: [
      { to: "/app/marketplace", label: "Marketplace", icon: Blocks },
    ],
  },
  // The "observability" group was dissolved on 2026-09-20 (operator request:
  // "Observability directly above Settings"). A group cannot nest inside
  // another, so its three entries moved into "system" immediately above the
  // Settings link rather than staying a separate section further up.
  {
    id: "messaging",
    label: "Messaging",
    items: [
      { to: "/app/bridges", label: "Channels", icon: Network },
      { to: "/app/voice",   label: "Voice",    icon: AudioLines },
    ],
  },
  {
    id: "intelligence",
    label: "Assistant",
    items: [
      // ADR-0885: routing, usage & cost, learning and the catalogue in ONE panel
      // (replaced Engine Config + Model Cost Optimizer + Model Selection, 2026-09-18).
      { to: "/app/models",   label: "Models",    icon: Brain },
      { to: "/app/memory",   label: "Memory",    icon: BookOpen },
      { to: "/app/files",    label: "Files",     icon: FolderOpen },
      { to: "/app/connectors", label: "Connectors", icon: Plug },
    ],
  },
  {
    id: "build",
    label: "Build",
    collapsible: true,
    defaultOpen: true,
    items: [
      // Restored 2026-09-20. d6c3f3c3 ("remove dead-code pages that have zero
      // production callers") dropped this line while its own commit message
      // listed the ten pages it meant to remove — workflows was not among them,
      // and the `Workflow, // workflows` entry it left behind in ICON_MAP is
      // what gives the collateral away. The page is alive: /v1/console/workflows
      // answers 200 with this tenant's workflows, and the editor, runs and run
      // detail routes are all mounted in App.tsx. It was reachable only by
      // typing the URL for a day.
      { to: "/app/workflows",  label: "Workflows",       icon: Workflow },
      { to: "/app/compute",    label: "Agentic Compute", icon: Gauge },
      // Forge's "Skills" tab is the one skills surface. /app/skills served the
      // SAME 643 records off /v1/console/skills that /v1/console/forge/skills
      // returns (verified against the live host, 2026-09-20), so the standalone
      // panel was a duplicate view, not a second capability. Its route now
      // redirects here; see App.tsx.
      // The Creator tab absorbed /app/skill-forge-generator the same day: that
      // page's only backend was an unmounted Flask blueprint answering 404, so
      // its fields moved into Forge's Creator as the "From template" composer.
      { to: "/app/forge",      label: "Forge",           icon: Hammer },
      // Installs signed skill ZIP packages into <corvin_home>/skills_installed —
      // a different store from Forge's SkillForge skills, and the only UI for it.
      // routes/skill_manager.py requires a session for the list and
      // owner/admin + CSRF for install/uninstall, so the entry is shown to
      // those tiers only.
      { to: "/app/skill-manager", label: "Skill Packages", icon: Package, requiredTier: ["owner", "admin"] },
    ],
  },
  // "network" group dissolved 2026-10-05 (Console navigation refactor,
  // Phase 5): Agent Hub deleted (its functions migrated — see
  // PeerManagementDialog/A2AInstanceUrlCard/A2AAuditTrail), Discovery
  // folded into the chat sidebar, Connectors moved to "intelligence".
  {
    id: "knowledge",
    label: "Data",
    collapsible: true,
    defaultOpen: true,
    items: [
      { to: "/app/data-sources",    label: "Databases",     icon: Server },
      { to: "/app/rag",             label: "Knowledge",     icon: Database },
      { to: "/app/rag-hub",         label: "Knowledge Hub", icon: Globe2 },
      { to: "/app/custom-provider", label: "Add Provider",  icon: Plug },
      { to: "/app/datahub-unified", label: "DataHub",       icon: Database },
    ],
  },
  {
    id: "system",
    label: "System",
    collapsible: true,
    defaultOpen: false,
    items: [
      { to: "/app/api-keys",       label: "API Keys",           icon: KeyRound, sensitive: true },
      { to: "/app/tenant-backup",  label: "Backup & Restore",   icon: HistoryIcon, sensitive: true },
      { to: "/app/ldd",            label: "Quality",            icon: Boxes },
      // Ex-"Observability" group, moved here so it sits directly above Settings.
      { to: "/app/quality",        label: "Quality Gates",      icon: CheckCircle },
      // Layer Forge (ADR-2222) is no longer its own nav entry (2026-10-06):
      // it's now the "Layers" tab inside Forge (/app/forge?tab=layers,
      // see pages/forge.tsx). /app/layer-forge still redirects there.
      { to: "/app/settings",       label: "Settings",           icon: Settings },
    ],
  },
];

// ── Collapse state persisted in localStorage ────────────────────────────

function useNavCollapse(groupId: string, defaultOpen: boolean) {
  const key = `corvin_nav_open_${groupId}`;
  const [open, setOpen] = React.useState<boolean>(() => {
    try {
      const stored = localStorage.getItem(key);
      return stored !== null ? stored === "true" : defaultOpen;
    } catch {
      return defaultOpen;
    }
  });
  const toggle = React.useCallback(() => {
    setOpen((prev) => {
      const next = !prev;
      try { localStorage.setItem(key, String(next)); } catch { /* ignore */ }
      return next;
    });
  }, [key]);
  return [open, toggle] as const;
}

// ── Single nav link ─────────────────────────────────────────────────────

function NavItemLink({ item, primary }: { item: NavItem; primary?: boolean }) {
  return (
    <NavLink
      to={item.to}
      end={item.end}
      className={({ isActive }) =>
        cn(
          "flex items-center gap-3 rounded-md px-3 py-2 text-sm transition-colors",
          primary
            ? "text-foreground/80 hover:bg-muted hover:text-foreground"
            : "text-muted-foreground hover:bg-muted hover:text-foreground",
          isActive && "bg-accent/15 font-medium text-foreground",
          primary && isActive && "bg-accent/20",
        )
      }
    >
      <item.icon className={cn("h-4 w-4 shrink-0", primary && "h-[1.05rem] w-[1.05rem]")} />
      {item.label}
    </NavLink>
  );
}

// ── Group section with optional collapse ────────────────────────────────

function NavGroupSection({ group }: { group: NavGroup }) {
  const [open, toggle] = useNavCollapse(group.id, group.defaultOpen ?? true);
  const isPrimary = !group.label;

  if (isPrimary) {
    return (
      <div className="flex flex-col gap-0.5">
        {group.items.map((item) => (
          <NavItemLink key={item.to} item={item} primary />
        ))}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-0.5">
      {group.collapsible ? (
        <button
          onClick={toggle}
          className={cn(
            "flex w-full items-center justify-between px-3 py-1.5",
            "text-[10.5px] font-semibold uppercase tracking-[0.12em] text-muted-foreground/60",
            "hover:text-muted-foreground transition-colors",
          )}
        >
          {group.label}
          <ChevronDown
            className={cn(
              "h-3 w-3 transition-transform duration-200",
              !open && "-rotate-90",
            )}
          />
        </button>
      ) : (
        <div className="px-3 py-1.5 text-[10.5px] font-semibold uppercase tracking-[0.12em] text-muted-foreground/60">
          {group.label}
        </div>
      )}
      {(!group.collapsible || open) && (
        <div className="flex flex-col gap-0.5">
          {group.items.map((item) => (
            <NavItemLink key={item.to} item={item} />
          ))}
        </div>
      )}
    </div>
  );
}

// ── AppLayout ───────────────────────────────────────────────────────────

/** Filter the nav against the capability manifest (ADR-0357 P3). An item with no
 *  gate always shows (core nav). With no manifest yet (still loading), gated items
 *  hide — the authed shell resolves the manifest fast, and hiding an opt-in feature
 *  briefly beats flashing one that is off. Empty groups are dropped. */
export function gateNavGroups(
  groups: NavGroup[],
  manifest: CapabilityManifest | undefined,
  tier?: string | null,
): NavGroup[] {
  const caps = manifest ? new Set(manifest.capabilities) : null;
  const flags = manifest?.flags ?? {};
  const visible = (it: NavItem): boolean => {
    // Tier gate first, and it does NOT share the missing-manifest fail-safe
    // below: the session is known in the authed shell, and a tier we cannot
    // read is not one of the tiers the entry requires.
    if (it.requiredTier && !(tier && it.requiredTier.includes(tier))) return false;
    if (!it.requiredCapability && !it.requiredFlag) return true;
    // FAIL-SAFE: no manifest yet (loading / query not ready) → show the item.
    // Hiding on a missing manifest risks a feature never appearing if the query is
    // slow or blocked; the backend flag is the real gate, this is only a UX hint.
    if (!manifest) return true;
    if (it.requiredCapability && !caps!.has(it.requiredCapability)) return false;
    if (it.requiredFlag && !flags[it.requiredFlag]) return false;
    return true;
  };
  return groups
    .map((g) => ({ ...g, items: g.items.filter(visible) }))
    .filter((g) => g.items.length > 0);
}

/** ADR-0561 (manifest-driven console) — ADDITIVE, never subtractive.
 *
 *  NAV_GROUPS above is the complete, hand-maintained sidebar for every core panel
 *  in PANELS (tests/unit/panel-nav-wiring.test.ts keeps the two in sync). The
 *  backend console manifest enumerates only what the backend knows about — today
 *  seven builtin panels plus whatever plugins / skills / AI-generated panels are
 *  registered at runtime. Rendering the sidebar FROM the manifest therefore hid
 *  ~30 core panels (2026-09-03, the "panels are not visible" report). So the
 *  manifest may only ADD entries the static list lacks; a panel already linked
 *  from NAV_GROUPS (matched by route) is left exactly as it is, and a manifest
 *  panel whose flag / capability gate fails is not added. A manifest that is
 *  missing, slow, or of an unknown shape changes nothing. Exported for the unit test. */
/** Routes that stay mounted but are deliberately not drawn in the sidebar; the
 *  licence page is reached from a button at the bottom of Settings. */
const HIDDEN_NAV_ROUTES = new Set<string>(["/app/license", "/app/otel-telemetry"]);

export function mergeManifestNav(groups: NavGroup[], manifest: ConsoleManifest | null | undefined): NavGroup[] {
  if (!manifest || !Array.isArray(manifest.nav_groups) || !Array.isArray(manifest.panels)) return groups;
  const caps = new Set(manifest.capabilities ?? []);
  const flags = manifest.flags ?? {};
  const panelsById = new Map(manifest.panels.map((p) => [p.id, p]));
  const linked = new Set(groups.flatMap((g) => g.items.map((it) => it.to)));
  const out = groups.map((g) => ({ ...g, items: [...g.items] }));
  for (const mg of manifest.nav_groups) {
    for (const item of mg.items) {
      const panel = panelsById.get(item.panel_id);
      if (!panel || !panel.route) continue;
      const to = `/app/${panel.route}`;
      if (linked.has(to) || HIDDEN_NAV_ROUTES.has(to)) continue;
      if (panel.requiredCapability && !caps.has(panel.requiredCapability)) continue;
      if (panel.requiredFlag && !flags[panel.requiredFlag]) continue;
      const navItem: NavItem = { to, label: panel.title, icon: MANIFEST_ICONS[panel.icon] ?? Blocks };
      let target = out.find((g) => g.id === mg.id);
      if (!target) {
        target = {
          id: mg.id,
          label: mg.label ?? undefined,
          collapsible: mg.collapsible,
          defaultOpen: mg.defaultOpen,
          items: [],
        };
        out.push(target);
      }
      target.items.push(navItem);
      linked.add(to);
    }
  }
  return out.filter((g) => g.items.length > 0);
}

/** Generated panels (ADR-2123, `GET /v1/console/panels`) are sidebar entries of the Marketplace group, next to the
 *  plugin panels, not in a group of their own: the sidebar keeps one place for everything the operator added.
 *  A generated panel whose route a static or manifest entry already links is left out (no duplicate). The group
 *  is created when it is missing, so the entries always have a home. Exported for the unit test. */
export function attachGeneratedPanels(
  groups: NavGroup[],
  panels: ReadonlyArray<{ id: string; title: string }> | null | undefined,
): NavGroup[] {
  const out = groups.map((g) => ({ ...g, items: [...g.items] }));
  if (!panels || panels.length === 0) return out;
  const linked = new Set(out.flatMap((g) => g.items.map((it) => it.to)));
  const items: NavItem[] = panels
    .filter((p) => !linked.has(`/app/${p.id}`))
    .map((p) => ({ to: `/app/${p.id}`, label: p.title, icon: Sparkles }));
  if (items.length === 0) return out;
  let target = out.find((g) => g.id === "marketplace");
  if (!target) {
    target = { id: "marketplace", label: "Plugins", collapsible: true, defaultOpen: true, items: [] };
    out.push(target);
  }
  target.items.push(...items);
  return out;
}

/** Icon names a backend manifest may carry → the lucide icons this bundle already ships. */
const MANIFEST_ICONS: Record<string, React.ComponentType<{ className?: string }>> = {
  MessagesSquare,
  LayoutDashboard,
  Layers: Boxes,
  Cpu,
  BookOpen,
  Blocks,
  Palette, // Paint
  FileText, // Documents
  Table, // Sheets
  Mail, // Mail & Calendar
  Settings,
  Zap: Sparkles,
  Shield: ShieldCheck,
  ShieldCheck,
  Sparkles,
  Plug,
  Package,
  Globe,
  Network,
  Workflow,
  TrendingUp,
  Video,
};

/** ADR-2368: is this tab an embedded console page (`?embed=1` once, remembered for the tab in sessionStorage)? */
export function isEmbedded(): boolean {
  try {
    if (new URLSearchParams(window.location.search).get("embed") === "1") sessionStorage.setItem("corvin.embed", "1");
    return sessionStorage.getItem("corvin.embed") === "1";
  } catch {
    return false;
  }
}

export function AppLayout() {
  const { session, logout } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  // Nav is gated against the backend capability manifest (ADR-0357 P3): the plugin
  // system's visibility is backend-driven, so a disabled flag / absent capability
  // hides its nav entry without an SPA rebuild. Fires in the authed shell, so the
  // manifest loads reliably (unlike App pre-auth).
  const { data: capabilityManifest } = useCapabilities();
  // ADR-0561: the console manifest ADDS runtime panels (plugin / skill / installed)
  // to the static sidebar — see mergeManifestNav. It never removes a core entry.
  const { data: consoleManifest } = useConsoleManifest();
  const { data: aiPanels } = useAiPanels();
  const navGroups = React.useMemo(
    () => attachGeneratedPanels(
      mergeManifestNav(gateNavGroups(NAV_GROUPS, capabilityManifest, session?.tier), consoleManifest),
      aiPanels,
    ),
    [capabilityManifest, consoleManifest, aiPanels, session?.tier],
  );
  const [mobileNavOpen, setMobileNavOpen] = React.useState(false);
  useSettingsStream();
  // Closes the third cache layer: an open tab keeps running the bundle it booted
  // with until someone hard-refreshes. Off unless the operator opts in.
  const build = useBuildFreshness(
    Boolean(capabilityManifest?.flags?.console_auto_reload || consoleManifest?.flags?.console_auto_reload),
  );

  // Close mobile nav on route change
  React.useEffect(() => { setMobileNavOpen(false); }, [location.pathname]);

  // ADR-2368 (T-0667): embedded in another surface (a VS Code window) - the page alone, without the sidebar and the header. Same route,
  // same session, same gates: only the chrome is left out. Kept for the tab's lifetime, so a link inside the page stays embedded.
  if (isEmbedded()) {
    return (
      <main className="min-h-screen bg-background px-4 py-4" data-embed="1">
        <RouteErrorBoundary key={location.pathname} label={location.pathname}>
          <Outlet />
        </RouteErrorBoundary>
      </main>
    );
  }

  const sidebarContent = (
    <>
      <Link to="/" className="mb-6 flex items-center gap-2.5 px-3">
        <CorvinMark />
        <div className="flex flex-col leading-tight">
          <span className="font-serif text-[1.05rem] font-semibold">Corvin</span>
          <span className="text-[10px] uppercase tracking-[0.18em] text-muted-foreground">
            Operator Console
          </span>
        </div>
      </Link>
      <nav className="flex flex-1 flex-col gap-4 overflow-y-auto">
        {navGroups.map((group, i) => (
          <React.Fragment key={group.id}>
            {i > 0 && <div className="mx-3 border-t border-border/60" />}
            <NavGroupSection group={group} />
          </React.Fragment>
        ))}
      </nav>
      <div className="mt-2 flex items-center justify-between rounded-lg bg-muted/50 px-3 py-2 text-xs">
        <div className="flex flex-col leading-snug">
          <span className="font-medium text-foreground">{session?.tenant_id ?? "—"}</span>
          <span className="text-muted-foreground">{session?.tier ?? "—"}</span>
        </div>
        <Button
          variant="ghost"
          size="icon"
          aria-label="Log out"
          title="Log out"
          className="h-7 w-7 text-muted-foreground hover:text-foreground"
          onClick={async () => { await logout(); navigate("/login", { replace: true }); }}
        >
          <LogOut className="h-3.5 w-3.5" />
        </Button>
      </div>
    </>
  );

  // A generated panel (ADR-0366) is shown on its own: no sidebar, no header. Its route is /app/<id>.
  const panelOnly = (aiPanels ?? []).some((p) => location.pathname === `/app/${p.id}`);
  if (panelOnly) {
    return (
      <main className="min-h-screen bg-background">
        <RouteErrorBoundary key={location.pathname} label={location.pathname}>
          <Outlet />
        </RouteErrorBoundary>
      </main>
    );
  }

  return (
    <>
    {/* A new bundle is deployed but the operator is mid-input — never reload out
        from under their typing; offer it instead. */}
    {build.stale && (
      <div className="fixed inset-x-0 top-0 z-[60] flex items-center justify-center gap-3 bg-primary px-4 py-2 text-sm text-primary-foreground shadow-lg">
        <span>A new console build is live.</span>
        <button
          type="button"
          onClick={build.reload}
          className="rounded-md bg-primary-foreground/15 px-3 py-1 font-medium underline-offset-2 hover:bg-primary-foreground/25"
        >
          Reload now
        </button>
      </div>
    )}
    {/* Mobile nav overlay */}
    {mobileNavOpen && (
      <div
        className="fixed inset-0 z-40 bg-black/50 md:hidden"
        onClick={() => setMobileNavOpen(false)}
        aria-hidden="true"
      />
    )}
    {/* Mobile slide-in sidebar */}
    <aside
      className={cn(
        "fixed inset-y-0 left-0 z-50 flex w-72 flex-col overflow-hidden border-r border-border bg-card/95 px-3 py-5 backdrop-blur transition-transform duration-200 md:hidden",
        mobileNavOpen ? "translate-x-0" : "-translate-x-full",
      )}
      aria-label="Mobile navigation"
    >
      <button
        className="mb-2 ml-auto flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:text-foreground"
        onClick={() => setMobileNavOpen(false)}
        aria-label="Close menu"
      >
        <X className="h-4 w-4" />
      </button>
      {sidebarContent}
    </aside>

    <div className="grid grid-cols-1 min-h-screen md:grid-cols-[17rem_1fr] bg-background">
      <aside className="sticky top-0 hidden h-screen md:flex flex-col overflow-hidden border-r border-border bg-card/40 px-3 py-5">
        {sidebarContent}
      </aside>

      {/* Content area */}
      <div className="flex min-w-0 flex-col">
        <header className="sticky top-0 z-20 flex h-13 items-center justify-between gap-4 border-b border-border bg-background/80 px-4 backdrop-blur">
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <button
              className="flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:text-foreground md:hidden"
              onClick={() => setMobileNavOpen(true)}
              aria-label="Open menu"
            >
              <Menu className="h-4 w-4" />
            </button>
            {/* Tenant badge — the only honest real-time signal here. A
                hardcoded "Connected" status indicator was removed (it always
                showed green regardless of actual gateway/SSE connectivity);
                no readily-available connectivity hook exists to wire it to. */}
            <Badge variant="outline" className="hidden sm:inline-flex text-[11px]">
              {session?.tenant_id ?? "—"}
            </Badge>
          </div>
          <div className="flex items-center gap-2">
            <EngineChip />
            <ThemeToggle />
          </div>
        </header>
        <main className="flex-1 animate-fade-in px-6 py-8">
          <RouteErrorBoundary key={location.pathname} label={location.pathname}>
            <Outlet />
          </RouteErrorBoundary>
        </main>
      </div>
    </div>
    </>
  );
}

// ── PublicLayout ────────────────────────────────────────────────────────

export function PublicLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col bg-background">
      <header className="flex items-center justify-between px-8 py-5">
        <Link to="/" className="flex items-center gap-2">
          <CorvinMark />
          <span className="font-serif text-lg font-semibold tracking-tight">Corvin</span>
        </Link>
        <div className="flex items-center gap-2">
          <ThemeToggle />
        </div>
      </header>
      <div className="flex-1">{children}</div>
      <footer className="border-t border-border/60 px-8 py-6 text-xs text-muted-foreground">
        <div className="mx-auto flex max-w-5xl items-center justify-between">
          <span>Apache-2.0 · EU AI Act 2026 · GDPR-aligned</span>
          <span className="font-mono">v0.1 · console:next</span>
        </div>
      </footer>
    </div>
  );
}

// ── CorvinMark SVG ─────────────────────────────────────────────────────

function _CorvinMarkSmall({ className }: { className?: string }) {
  return (
    <svg viewBox="12 12 96 96" aria-hidden="true" className={cn("shrink-0", className)}>
      <path fill="none" stroke="currentColor" strokeWidth="8" strokeLinecap="round" strokeLinejoin="round" d="M28 40 L56 60 L28 80"/>
      <rect fill="currentColor" x="66" y="72" width="30" height="9" rx="2"/>
      <circle cx="80" cy="50" r="10" fill="#C9A227"/>
      <circle cx="80" cy="50" r="10" fill="none" stroke="currentColor" strokeWidth="2"/>
    </svg>
  );
}

function CorvinMark({ className }: { className?: string }) {
  return (
    <svg viewBox="12 12 96 96" aria-hidden="true" className={cn("h-7 w-7 text-foreground shrink-0", className)}>
      <path fill="none" stroke="currentColor" strokeWidth="8" strokeLinecap="round" strokeLinejoin="round" d="M28 40 L56 60 L28 80"/>
      <rect fill="currentColor" x="66" y="72" width="30" height="9" rx="2"/>
      <circle cx="80" cy="50" r="10" fill="#C9A227"/>
      <circle cx="80" cy="50" r="10" fill="none" stroke="currentColor" strokeWidth="2"/>
    </svg>
  );
}

export { CorvinMark };
