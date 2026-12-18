/**
 * DaddyReady — console panel for the private marketplace plugin
 * plugin:contributor-orchestration-daddy_ready (CorvinOS-Apps, operator's own repo).
 *
 * pii_risk: HIGH (photos and notes about a child). This page is a thin console-native
 * view over the plugin's own read-only JSON interface (routes/daddy_ready_api.py runs
 * `python -m daddy_ready api <op>` as a subprocess — the console never imports the
 * plugin's package). Everything here is read-only except the Settings tab's Save, which
 * goes through the plugin's own `settings_save` validation (api.py: fields that run code,
 * `plugin_dirs` / `interpreter.claude_bin`, are refused there, not re-implemented here).
 *
 * Mounted only while the plugin is installed AND enabled (capability manifest →
 * manifestPanelRoutes, component "DaddyReadyPage").
 */
import { useEffect, useState } from "react";
import { AlertCircle, Loader2, RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api/client";
import { useAuth } from "@/lib/auth";
import {
  type DaddyReadyOverview, type EpisodesResponse, type KbListResponse, type SettingsResponse,
  getEpisodes, getKb, getOverview, getSettings, saveSettings,
} from "@/lib/api/daddy-ready";

function errText(e: unknown): string {
  if (e instanceof ApiError) return e.message || `HTTP ${e.status}`;
  return e instanceof Error ? e.message : String(e);
}

function ErrorBanner({ error }: { error: string | null }) {
  if (!error) return null;
  return (
    <div className="flex items-center gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
      <AlertCircle className="size-4 shrink-0" />
      {error}
    </div>
  );
}

function OverviewTab() {
  const [data, setData] = useState<DaddyReadyOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const load = () => {
    setLoading(true);
    setError(null);
    getOverview().then(setData).catch((e) => setError(errText(e))).finally(() => setLoading(false));
  };
  useEffect(load, []);

  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Button variant="outline" size="sm" onClick={load} disabled={loading}>
          {loading ? <Loader2 className="mr-2 size-4 animate-spin" /> : <RefreshCw className="mr-2 size-4" />}
          Reload
        </Button>
      </div>
      <ErrorBanner error={error} />
      {data && (
        <div className="grid gap-4 md:grid-cols-2">
          <Card>
            <CardHeader><CardTitle>Episode pipeline</CardTitle></CardHeader>
            <CardContent className="space-y-2 text-sm">
              <div>Age: {data.age_months != null ? `${data.age_months} months` : "not set"}</div>
              <div>Language: {data.language}</div>
              <div>Target length: {data.length_minutes} min</div>
              <div>Episodes made: {data.episodes}</div>
              <div className="flex gap-2 pt-1">
                <Badge variant={data.paused ? "danger" : "secondary"}>{data.paused ? "paused" : "active"}</Badge>
                <Badge variant={data.video_enabled ? "secondary" : "outline"}>video {data.video_enabled ? "on" : "off"}</Badge>
                <Badge variant={data.delivery_enabled ? "secondary" : "outline"}>delivery {data.delivery_enabled ? "on" : "off"}</Badge>
              </div>
            </CardContent>
          </Card>
          <Card>
            <CardHeader><CardTitle>Knowledge store</CardTitle></CardHeader>
            <CardContent className="space-y-1 text-sm">
              {Object.entries(data.counts).map(([k, v]) => (
                <div key={k} className="flex justify-between"><span>{k}</span><span>{v}</span></div>
              ))}
              <div className="flex justify-between text-muted-foreground"><span>rejected</span><span>{data.rejected}</span></div>
            </CardContent>
          </Card>
          <Card className="md:col-span-2">
            <CardHeader><CardTitle>Sources</CardTitle></CardHeader>
            <CardContent>
              <div className="flex flex-wrap gap-2">
                {data.sources.map((s) => (
                  <Badge key={s.key} variant={s.enabled ? "secondary" : "outline"}>
                    {s.key} ({s.type}) → {s.destinations.join(", ") || "no destination"}
                  </Badge>
                ))}
                {data.sources.length === 0 && <span className="text-sm text-muted-foreground">no sources configured</span>}
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}

function EpisodesTab() {
  const [data, setData] = useState<EpisodesResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    setLoading(true);
    getEpisodes().then(setData).catch((e) => setError(errText(e))).finally(() => setLoading(false));
  }, []);
  return (
    <div className="space-y-4">
      <ErrorBanner error={error} />
      {loading && <Loader2 className="size-5 animate-spin" />}
      {data && data.episodes.length === 0 && <p className="text-sm text-muted-foreground">No episodes rendered yet.</p>}
      <div className="space-y-2">
        {data?.episodes.map((ep) => (
          <Card key={ep.day}>
            <CardContent className="flex items-center justify-between py-3 text-sm">
              <div className="space-y-0.5">
                <div className="font-medium">{ep.day}{ep.method ? ` — ${ep.method}` : ""}</div>
                <div className="text-muted-foreground">
                  {ep.duration_s ? `${Math.round(ep.duration_s)}s` : "no video"}
                  {ep.video_bytes ? ` · ${(ep.video_bytes / 1_000_000).toFixed(1)} MB` : ""}
                </div>
              </div>
              <div className="flex gap-2">
                {ep.rendering && <Badge variant="secondary">rendering</Badge>}
                <Badge variant={ep.has_brief ? "secondary" : "outline"}>brief</Badge>
                <Badge variant={ep.has_video ? "secondary" : "outline"}>video</Badge>
              </div>
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  );
}

function KnowledgeTab() {
  const [data, setData] = useState<KbListResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [q, setQ] = useState("");

  const load = (query: string) => {
    setLoading(true);
    setError(null);
    getKb({ q: query || undefined, limit: 50 }).then(setData).catch((e) => setError(errText(e))).finally(() => setLoading(false));
  };
  useEffect(() => load(""), []);

  return (
    <div className="space-y-4">
      <div className="flex gap-2">
        <Input placeholder="Search entries…" value={q} onChange={(e) => setQ(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && load(q)} />
        <Button onClick={() => load(q)} disabled={loading}>
          {loading ? <Loader2 className="mr-2 size-4 animate-spin" /> : null}
          Search
        </Button>
      </div>
      <ErrorBanner error={error} />
      <div className="text-sm text-muted-foreground">{data ? `${data.total} entries` : null}</div>
      <div className="space-y-2">
        {data?.items.map((row) => (
          <Card key={row.id}>
            <CardContent className="py-3 text-sm">
              <div className="flex items-center justify-between">
                <Badge variant="outline">{row.type}</Badge>
                <span className="text-xs text-muted-foreground">{row.captured_at ?? "—"}</span>
              </div>
              <p className="mt-1">{row.snippet}</p>
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  );
}

function SettingsTab({ csrf }: { csrf: string }) {
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [raw, setRaw] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);

  const load = () => {
    setError(null);
    getSettings()
      .then((s) => { setData(s); setRaw(JSON.stringify(s.config, null, 2)); })
      .catch((e) => setError(errText(e)));
  };
  useEffect(load, []);

  const save = () => {
    setSaving(true);
    setSaved(null);
    setError(null);
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(raw);
    } catch {
      setError("Not valid JSON — the config was not sent.");
      setSaving(false);
      return;
    }
    saveSettings(csrf, parsed)
      .then((r) => setSaved(`saved (backup: ${r.backup})`))
      .catch((e) => setError(errText(e)))
      .finally(() => setSaving(false));
  };

  return (
    <div className="space-y-4">
      <ErrorBanner error={error} />
      {data && (
        <p className="text-sm text-muted-foreground">
          Data dir: {data.effective_data_dir}. Locked (cannot be changed here — edit the config file):{" "}
          {data.locked.join(", ")}.
        </p>
      )}
      <Textarea rows={20} className="font-mono text-xs" value={raw} onChange={(e) => setRaw(e.target.value)} />
      <div className="flex items-center gap-2">
        <Button onClick={save} disabled={saving || !data}>
          {saving ? <Loader2 className="mr-2 size-4 animate-spin" /> : null}
          Save
        </Button>
        <Button variant="outline" onClick={load} disabled={saving}>Reload</Button>
        {saved && <span className="text-sm text-muted-foreground">{saved}</span>}
      </div>
    </div>
  );
}

export function DaddyReadyPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  return (
    <div className="flex h-full flex-col gap-4 overflow-y-auto p-4">
      <h1 className="text-xl font-semibold">DaddyReady</h1>
      <Tabs defaultValue="overview">
        <TabsList>
          <TabsTrigger value="overview">Overview</TabsTrigger>
          <TabsTrigger value="episodes">Episodes</TabsTrigger>
          <TabsTrigger value="knowledge">Knowledge</TabsTrigger>
          <TabsTrigger value="settings">Settings</TabsTrigger>
        </TabsList>
        <TabsContent value="overview"><OverviewTab /></TabsContent>
        <TabsContent value="episodes"><EpisodesTab /></TabsContent>
        <TabsContent value="knowledge"><KnowledgeTab /></TabsContent>
        <TabsContent value="settings"><SettingsTab csrf={csrf} /></TabsContent>
      </Tabs>
    </div>
  );
}

export default DaddyReadyPage;
