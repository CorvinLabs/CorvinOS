/**
 * Daily Start (my_daily_start) — console panel for the private marketplace plugin
 * plugin:contributor-productivity-my_daily_start (CorvinOS-Apps, operator's own repo).
 *
 * Not to be confused with the BUILDIN plugin "Daily Start" (daily_start,
 * plugins/buildin/knowledge_management/daily_start, DailyStartPage/daily-start.tsx) — a
 * different plugin_id, a different route (/app/my-daily-start), a different panel.
 *
 * This plugin is pure data: four free-text fields ("Ziele für heute", "Einkaufsliste",
 * "Erinnerungen", "Notizen"), no own source, no backend route of its own. The plugin's
 * `settings_schema` is read/written entirely through the generic installed-plugin
 * settings API every other plugin already uses (GET /plugins/{id}, POST
 * /plugins/{id}/settings — lib/api/plugins.ts) — no new backend surface was built for it.
 *
 * Mounted only while the plugin is installed AND enabled (capability manifest →
 * manifestPanelRoutes, component "MyDailyStartPage").
 */
import { useEffect, useState } from "react";
import { AlertCircle, Check, Loader2, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api/client";
import { useAuth } from "@/lib/auth";
import { getPlugin, updatePluginSettings } from "@/lib/api/plugins";

const PLUGIN_ID = "my_daily_start";

/** Field order + label as declared in the plugin's own settings_schema (plugin.yaml). */
const FIELDS: { key: string; label: string }[] = [
  { key: "Ziele für heute", label: "Ziele für heute" },
  { key: "Einkaufsliste", label: "Einkaufsliste" },
  { key: "Erinnerungen", label: "Erinnerungen" },
  { key: "Notizen", label: "Notizen" },
];

function errText(e: unknown): string {
  if (e instanceof ApiError) return e.message || `HTTP ${e.status}`;
  return e instanceof Error ? e.message : String(e);
}

export function MyDailyStartPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const [values, setValues] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const load = () => {
    setLoading(true);
    setError(null);
    getPlugin(PLUGIN_ID)
      .then((p) => {
        const next: Record<string, string> = {};
        for (const f of FIELDS) next[f.key] = String(p.settings?.[f.key] ?? "noch leer");
        setValues(next);
      })
      .catch((e) => setError(errText(e)))
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  const save = () => {
    setSaving(true);
    setSaved(false);
    setError(null);
    updatePluginSettings(PLUGIN_ID, values, csrf)
      .then((p) => {
        const next: Record<string, string> = {};
        for (const f of FIELDS) next[f.key] = String(p.settings?.[f.key] ?? "noch leer");
        setValues(next);
        setSaved(true);
      })
      .catch((e) => setError(errText(e)))
      .finally(() => setSaving(false));
  };

  return (
    <div className="flex h-full flex-col gap-4 overflow-y-auto p-4">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold">Daily Start</h1>
        <Button variant="outline" size="sm" onClick={load} disabled={loading}>
          {loading ? <Loader2 className="mr-2 size-4 animate-spin" /> : <RefreshCw className="mr-2 size-4" />}
          Reload
        </Button>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <AlertCircle className="size-4 shrink-0" />
          {error}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Today's goals, shopping list, reminders and notes</CardTitle>
          <CardDescription>
            Plain text, nothing structured — this plugin stores exactly what you type, with no code of its own
            (network_egress: none). Saved to this tenant's plugin settings.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {FIELDS.map((f) => (
            <div key={f.key} className="space-y-1">
              <label className="text-sm font-medium">{f.label}</label>
              <Textarea
                rows={3}
                value={values[f.key] ?? ""}
                disabled={loading}
                onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))}
                placeholder="noch leer"
              />
            </div>
          ))}
          <div className="flex items-center gap-2">
            <Button onClick={save} disabled={saving || loading}>
              {saving ? <Loader2 className="mr-2 size-4 animate-spin" /> : null}
              Save
            </Button>
            {saved && (
              <span className="flex items-center gap-1 text-sm text-muted-foreground">
                <Check className="size-4" /> saved
              </span>
            )}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

export default MyDailyStartPage;
