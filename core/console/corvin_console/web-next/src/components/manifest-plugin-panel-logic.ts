/**
 * What the sidebar panel of a plugin without a custom page shows: only facts the registry really holds, in plain words.
 * Pure, so a wrong sentence is caught by a unit test and not by a user.
 */
import type { PluginSummary } from "@/lib/api/plugins";

const ORIGIN: Record<string, string> = {
  builtin: "Built in",
  vetted: "First-party, vetted",
  community: "Community - enabled only with your consent",
};

const CONTAINED: Record<string, string> = {
  not_loaded: "it is not loaded in this process (restart the console or enable it again)",
  no_code: "it is a data-only plugin - it has no program code, so there is nothing to run",
  not_installed: "it runs in this process but is not installed for this workspace - install it in the Marketplace",
  healing_unloaded: "self-healing unloaded it",
  breaker_open: "its circuit breaker is open after repeated failures",
};

/** The plugin id a manifest panel belongs to: the panel id is `plugin-<registry id>`. */
export function pluginIdOfPanel(panelId: string): string {
  return panelId.startsWith("plugin-") ? panelId.slice("plugin-".length) : panelId;
}

export function pluginDetails(p: PluginSummary): { label: string; value: string }[] {
  const net = p.network_egress === "none" || !p.network_egress ? "No network access"
    : p.egress_hosts.length ? `${p.network_egress}: ${p.egress_hosts.join(", ")}` : p.network_egress;
  const rows = [
    { label: "State", value: !p.enabled ? "Installed, not enabled" : p.runtime_loaded ? "Enabled and running" : "Enabled, not running right now" },
    { label: "Version", value: p.version },
    { label: "Origin", value: ORIGIN[p.origin] ?? p.origin },
    { label: "Type", value: p.plugin_type },
    { label: "Runs", value: p.locality || "unknown" },
    { label: "Network", value: net },
    { label: "Personal data", value: p.pii_risk || "unknown" },
  ];
  if (p.dependencies.length) rows.push({ label: "Needs", value: p.dependencies.join(", ") });
  if (p.contained_by) rows.push({ label: "Not running because", value: CONTAINED[p.contained_by] ?? p.contained_by.replace(/_/g, " ") });
  if (p.last_error_type) rows.push({ label: "Last error", value: p.last_error_type });
  if (p.installed_at) rows.push({ label: "Installed", value: p.installed_at });
  return rows;
}

/** Whether the panel may offer Enable/Disable, and if not, the sentence that says why. */
export function toggleVerdict(p: PluginSummary | undefined, lifecycleEnabled: boolean): { allowed: boolean; why?: string } {
  if (!p) return { allowed: false, why: "This plugin is not in the registry of this workspace." };
  if (!lifecycleEnabled) return { allowed: false, why: "Changing plugins at runtime is switched off in Settings - Features. The Marketplace shows the real state." };
  if (p.requires_consent && !p.enabled) return { allowed: false, why: "Enabling this plugin needs your consent - do it in the Marketplace, where its declarations are shown first." };
  return { allowed: true };
}
