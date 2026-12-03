/**
 * The sidebar panel of an installed plugin that has no page of its own in this bundle: the registry's real facts, a real
 * Enable/Disable where the host allows it, the plugin's real settings. Nothing is invented - a missing piece says so.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/lib/auth";
import { disablePlugin, enablePlugin, listPlugins } from "@/lib/api/plugins";
import { GenericPluginInspector } from "./GenericPluginInspector";
import { pluginDetails, pluginIdOfPanel, toggleVerdict } from "./manifest-plugin-panel-logic";

export const PLUGIN_REGISTRY_KEY = ["plugins", "registry"] as const;

export function ManifestPluginPanel({ panelId, title, version }: { panelId: string; title: string; version: string }) {
  const pluginId = pluginIdOfPanel(panelId);
  const { session } = useAuth();
  const qc = useQueryClient();
  const q = useQuery({ queryKey: PLUGIN_REGISTRY_KEY, queryFn: ({ signal }) => listPlugins(signal), staleTime: 10_000, retry: false });
  const toggle = useMutation({
    mutationFn: (enable: boolean) => (enable ? enablePlugin(pluginId, session?.csrf_token ?? "") : disablePlugin(pluginId, session?.csrf_token ?? "")),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: [...PLUGIN_REGISTRY_KEY] });
      qc.invalidateQueries({ queryKey: ["console-manifest"] });     // a disabled plugin leaves the sidebar
    },
  });
  if (q.isLoading) return <p className="p-4 text-sm text-muted-foreground">Loading...</p>;
  if (q.isError) {
    return <p role="alert" className="p-4 text-sm text-destructive" data-testid="plugin-panel-error">
      The plugin registry could not be read: {q.error instanceof Error ? q.error.message : "request failed"}</p>;
  }
  const rec = q.data?.plugins.find((p) => p.plugin_id === pluginId);
  const verdict = toggleVerdict(rec, q.data?.lifecycle_enabled ?? false);
  return (
    <>
      <GenericPluginInspector pluginId={pluginId} title={rec?.display_name || title} version={rec?.version ?? version}
        enabled={verdict.allowed ? rec!.enabled : undefined}
        onToggleEnabled={verdict.allowed && !toggle.isPending ? (on) => toggle.mutate(on) : undefined}
        config={rec?.settings}
        details={rec ? pluginDetails(rec) : undefined}
        note={verdict.why} />
      {toggle.isError && (
        <p role="alert" className="px-4 text-sm text-destructive" data-testid="plugin-toggle-error">
          {toggle.error instanceof Error ? toggle.error.message : "The change was refused."}</p>
      )}
    </>
  );
}
