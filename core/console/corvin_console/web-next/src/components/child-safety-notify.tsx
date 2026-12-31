/** Parent-area pieces for T-0005: the "tell a trusted person" settings and the list of reported incidents. */
import * as React from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import * as cs from "@/lib/api/child-safety";
import { NOTIFY_TEXT } from "@/lib/child-safety-notify-text";
import { TEXT, type Lang } from "@/lib/child-safety-text";
import { targetLabel } from "@/lib/child-safety";

interface Props { token: string; csrf: string; lang: Lang; guard: (e: unknown) => void }
const field = "rounded-md border border-border bg-card px-2 py-1 text-sm";
const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function NotifyCard({ token, csrf, lang, guard }: Props) {
  const n = NOTIFY_TEXT[lang];
  const q = useQuery({ queryKey: ["cs-notify"], queryFn: () => cs.getNotify(token) });
  const ch = useQuery({ queryKey: ["cs-channels"], queryFn: () => cs.getChannels(token), refetchInterval: 20000 });
  const up = new Map((ch.data?.channels ?? []).map((c) => [c.channel, c.connected]));
  const [draft, setDraft] = React.useState<cs.Notify | null>(null);
  const [done, setDone] = React.useState(false);
  const [help, setHelp] = React.useState(false);
  React.useEffect(() => { if (q.data && !draft) setDraft(q.data); }, [q.data, draft]);
  const save = useMutation({
    mutationFn: (d: cs.Notify) => cs.putNotify({
      enabled: d.enabled, contact_name: d.contact_name, channel: d.channel, address: d.address,
      detail: d.detail, triggers: d.triggers, repeat_threshold: d.repeat_threshold, language: d.language,
    }, token, csrf),
    onSuccess: (r) => { setDraft(r); setDone(true); void q.refetch(); },
    onError: (e) => { setDone(false); guard(e); },
  });
  if (!draft) return <Card className="p-4 text-sm text-muted-foreground">{q.isError ? msg(q.error) : "…"}</Card>;
  const set = (p: Partial<cs.Notify>) => { setDone(false); setDraft({ ...draft, ...p }); };
  const external = draft.channel !== "in_app";
  const live = external && up.get(draft.channel) === true;
  return (
    <Card className="flex flex-col gap-2 p-4" data-testid="notify-card">
      <h3 className="font-medium">{n.title}</h3>
      <p className="text-sm text-muted-foreground">{n.intro}</p>
      <label className="flex items-center justify-between text-sm">{n.enable}
        <Switch checked={draft.enabled} onCheckedChange={(v) => set({ enabled: v })} aria-label={n.enable} />
      </label>
      {draft.enabled && (<>
        <label className="flex flex-col gap-1 text-sm">{n.contactName}
          <Input value={draft.contact_name} maxLength={60} onChange={(e) => set({ contact_name: e.target.value })} aria-label={n.contactName} />
        </label>
        <label className="flex flex-col gap-1 text-sm">{n.channel}
          <select className={field} value={draft.channel} aria-label={n.channel}
            onChange={(e) => set({ channel: e.target.value as cs.NotifyChannel })}>
            {Object.entries(n.channels).map(([k, v]) => (
              <option key={k} value={k}>{k === "in_app" ? v : `${v} (${up.get(k as cs.NotifyChannel) ? n.yes : n.no})`}</option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">{n.language}
          <select className={field} value={draft.language} aria-label={n.language}
            onChange={(e) => set({ language: e.target.value as "en" | "de" })}>
            {Object.entries(n.langs).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
        </label>
        {external && (
          <label className="flex flex-col gap-1 text-sm">{n.address}
            <Input value={draft.address} maxLength={200} autoComplete="off" onChange={(e) => set({ address: e.target.value })} aria-label={n.address} />
          </label>
        )}
        {external && (
          <div className="flex flex-col gap-1">
            <div><Button type="button" size="sm" variant="ghost" aria-expanded={help} onClick={() => setHelp((v) => !v)}>
              {help ? n.helpHide : n.helpButton}
            </Button></div>
            {help && (
              <div role="note" data-testid="notify-help" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
                <div className="mb-1 font-medium">{n.helpTitle}: {n.channels[draft.channel]}</div>
                <ol className="ml-4 list-decimal space-y-1">{(n.help[draft.channel] ?? []).map((s, i) => <li key={i}>{s}</li>)}</ol>
              </div>
            )}
          </div>
        )}
        {external && !live && (
          <div role="status" data-testid="notify-not-connected" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
            {n.notConnected} {n.connectHint}
          </div>
        )}
        {live && <div role="status" data-testid="notify-connected" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">{n.connected(n.channels[draft.channel])}</div>}
        <label className="flex flex-col gap-1 text-sm">{n.detail}
          <select className={field} value={draft.detail} aria-label={n.detail}
            onChange={(e) => set({ detail: e.target.value as cs.Notify["detail"] })}>
            {Object.entries(n.details).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <span className="text-xs text-muted-foreground">{n.detailNote}</span>
        </label>
        {(["self_harm", "grooming", "repeated"] as const).map((k) => (
          <label key={k} className="flex items-center justify-between text-sm">{n.triggers[k]}
            <Switch checked={draft.triggers[k]} aria-label={n.triggers[k]}
              onCheckedChange={(v) => set({ triggers: { ...draft.triggers, [k]: v } })} />
          </label>
        ))}
        {draft.triggers.repeated && (
          <label className="flex items-center gap-2 text-sm">{n.repeatAfter}
            <Input type="number" min={2} max={50} className="w-20" value={draft.repeat_threshold} aria-label={n.repeatAfter}
              onChange={(e) => set({ repeat_threshold: Number(e.target.value) })} />
          </label>
        )}
      </>)}
      {save.isError && <div role="alert" className="text-sm text-destructive">{msg(save.error)}</div>}
      {done && <div role="status" className="text-sm">{n.saved}</div>}
      <div><Button size="sm" disabled={save.isPending} onClick={() => save.mutate(draft)}>{n.save}</Button></div>
    </Card>
  );
}

export function IncidentList({ token, lang }: { token: string; lang: Lang }) {
  const n = NOTIFY_TEXT[lang];
  const q = useQuery({ queryKey: ["cs-incidents"], queryFn: () => cs.getIncidents(token), refetchInterval: 15000 });
  const rows = q.data?.incidents ?? [];
  return (
    <div data-testid="incident-list">
      <h3 className="mb-1 font-medium">{n.incidents}</h3>
      {q.data && !q.data.enabled && <p className="text-sm text-muted-foreground">{n.off}</p>}
      {q.data?.enabled && rows.length === 0 && <p className="text-sm text-muted-foreground">{n.noIncidents}</p>}
      <ul className="flex flex-col gap-1">
        {rows.map((i) => (
          <li key={i.id} className="rounded-md border border-border p-2 text-sm" data-testid="incident-row">
            <span className="font-medium">{n.reason[i.reason]}</span>{i.child_name ? ` - ${i.child_name}` : ""}
            {i.reason === "repeated" && <> - {targetLabel(i.kind ?? "category", i.target, lang)}</>}
            {i.kind && <> {n.kind[i.kind] ?? i.kind}</>}
            <div className="text-xs text-muted-foreground">
              {new Date(i.ts * 1000).toLocaleString()}{i.rule_id ? ` - ${i.rule_id}` : ""}{i.profile ? ` - ${TEXT[lang].profile[i.profile as cs.Profile]?.name ?? i.profile}` : ""}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}

export const hitsLabel = (lang: Lang, n: number) => NOTIFY_TEXT[lang].hits24(n);
