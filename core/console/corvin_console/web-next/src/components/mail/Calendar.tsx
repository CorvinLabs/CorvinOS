/** Month view with the day's agenda, proposals from the agent, subscriptions and invitations. */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, ChevronLeft, ChevronRight, Mail, Plus, Rss, Sparkles, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import * as mail from "@/lib/api/mail";
import { askConfirm, askText } from "@/lib/dialogs";
import { cn } from "@/lib/utils";

const field = "w-full rounded-md border border-border bg-card px-2 py-1 text-xs";
const pad = (n: number) => String(n).padStart(2, "0");
export const dayKey = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const addDays = (d: Date, n: number) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
const clock = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
const localInput = (iso: string) => { const d = new Date(iso); return `${dayKey(d)}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };

interface Form { id?: string; title: string; start: string; end: string; all_day: boolean; location: string; notes: string; attendees: string; rrule: string; status?: string; rev?: number; tz?: string }
/** All-day events end on the day after their last one (iCalendar); the form shows the last day. */
const shift = (date: string, days: number) => dayKey(addDays(new Date(`${date.slice(0, 10)}T00:00`), days));
const lastDay = (e: { start: string; end: string }) => (e.end.slice(0, 10) > e.start.slice(0, 10) ? shift(e.end, -1) : e.start.slice(0, 10));
const zone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

/** The days an event covers, as keys. */
function daysOf(e: mail.CalendarEvent): string[] {
  const first = e.all_day ? new Date(`${e.start.slice(0, 10)}T00:00`) : new Date(e.start);
  let last = e.all_day ? addDays(new Date(`${e.end.slice(0, 10)}T00:00`), e.end.slice(0, 10) > e.start.slice(0, 10) ? -1 : 0) : new Date(new Date(e.end).getTime() - 1);
  if (last < first) last = first;
  const out = [];
  for (let d = first; dayKey(d) <= dayKey(last) && out.length < 62; d = addDays(d, 1)) out.push(dayKey(d));
  return out;
}

export function Calendar({ csrf, accountId, onDraft, onSelectDay }: {
  csrf: string;
  accountId: string | null;
  onDraft: (draftId: string) => void;
  onSelectDay: (day: string) => void;
}) {
  const qc = useQueryClient();
  const [month, setMonth] = React.useState(() => { const d = new Date(); return new Date(d.getFullYear(), d.getMonth(), 1); });
  const [day, setDay] = React.useState(() => dayKey(new Date()));
  const [form, setForm] = React.useState<Form | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  const start = addDays(month, -((month.getDay() + 6) % 7));
  const cells = Array.from({ length: 42 }, (_, i) => addDays(start, i));
  const query = useQuery({
    queryKey: ["mail", "calendar", dayKey(start)], refetchInterval: 4000,
    queryFn: () => mail.calendar(dayKey(start), dayKey(addDays(start, 42))),
  });
  const data = query.data;
  React.useEffect(() => onSelectDay(day), [day, onSelectDay]);

  const byDay = React.useMemo(() => {
    const map = new Map<string, mail.CalendarEvent[]>();
    for (const e of data?.events ?? []) for (const k of daysOf(e)) map.set(k, [...(map.get(k) ?? []), e]);
    return map;
  }, [data]);
  const proposals = data?.proposals ?? []; // every open one, also outside the month shown
  const colour = (e: mail.CalendarEvent) =>
    data?.subscriptions.find((s) => s.id === e.calendar_id)?.color ?? data?.calendars.find((c) => c.id === e.calendar_id)?.color ?? "#4f8cff";

  const refresh = () => void qc.invalidateQueries({ queryKey: ["mail", "calendar"] });
  const act = async (fn: () => Promise<unknown>) => {
    try { await fn(); setError(null); refresh(); return true; } catch (e) { setError(mail.errorText(e)); return false; }
  };
  const blank = (): Form => ({ title: "", start: `${day}T10:00`, end: `${day}T11:00`, all_day: false, location: "", notes: "", attendees: "", rrule: "" });
  const edit = (seen: mail.CalendarEvent) => {
    const e = { ...seen, start: seen.series_start ?? seen.start, end: seen.series_end ?? seen.end };
    setForm({
    id: e.event_id, title: e.title, all_day: e.all_day, location: e.location ?? "", notes: e.notes ?? "", rrule: e.rrule ?? "",
    start: e.all_day ? `${e.start.slice(0, 10)}T00:00` : localInput(e.start),
    end: e.all_day ? `${lastDay(e)}T00:00` : localInput(e.end),
    attendees: (e.attendees ?? []).map((a) => a.email).join(", "), status: e.status, rev: e.rev, tz: e.tz,
    });
  };
  const body = (f: Form) => ({
    title: f.title, all_day: f.all_day, location: f.location, notes: f.notes, rrule: f.rrule,
    start: f.all_day ? f.start.slice(0, 10) : new Date(f.start).toISOString(),
    end: f.all_day ? shift(f.end < f.start ? f.start : f.end, 1) : new Date(f.end).toISOString(),
    tz: f.tz ?? zone(), rev: f.rev,
    attendees: f.attendees.split(/[,;]/).map((s) => s.trim()).filter(Boolean),
  });
  /** Saves once; the form keeps the id, so a failure afterwards never creates a second copy. */
  const persist = async (f: Form) => {
    if (!f.start || !f.end) throw new Error("Give a start and an end.");
    const saved = await mail.saveEvent(body(f), csrf, f.id);
    setForm((now) => (now ? { ...now, id: saved.event_id, rev: saved.rev } : now));
    return saved;
  };
  const guarded = async (fn: () => Promise<void>) => {
    if (busy) return;
    setBusy(true);
    try { await fn(); setError(null); refresh(); } catch (e) { setError(mail.errorText(e)); } finally { setBusy(false); }
  };
  const save = (f: Form) => guarded(async () => { await persist(f); setForm(null); });
  const inviteNow = (f: Form) => guarded(async () => {
    const saved = await persist(f);
    const draft = await mail.invite(saved.event_id, accountId, csrf);
    setForm(null);
    onDraft(draft.draft_id);
  });
  const remove = (id: string, title: string, series: boolean) => {
    void askConfirm(series ? `Delete the whole series "${title}"?` : `Delete "${title}"?`, { ok: "Delete" })
      .then((yes) => { if (yes) void act(() => mail.deleteEvent(id, csrf)).then((ok) => ok && setForm(null)); });
  };

  const subscribe = async () => {
    const url = await askText("Subscribe to a calendar", "", { detail: "The .ics address of the calendar (Google: “Secret address in iCal format”). Read-only.", ok: "Next", maxLength: 2000 });
    if (!url) return;
    const name = await askText("Name of this calendar", "", { ok: "Subscribe", maxLength: 120 });
    if (name !== null) await act(() => mail.subscribe(name, url, csrf));
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-auto xl:flex-row xl:overflow-hidden" data-testid="calendar">
      <div className="flex min-h-[26rem] min-w-0 flex-1 flex-col p-3 xl:min-h-0">
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <Button size="sm" variant="accent" className="h-8 gap-1 px-3" onClick={() => setForm(blank())}><Plus className="h-3.5 w-3.5" /> New event</Button>
          <button aria-label="Previous month" className="rounded border border-border p-1" onClick={() => setMonth(new Date(month.getFullYear(), month.getMonth() - 1, 1))}><ChevronLeft className="h-4 w-4" /></button>
          <button aria-label="Next month" className="rounded border border-border p-1" onClick={() => setMonth(new Date(month.getFullYear(), month.getMonth() + 1, 1))}><ChevronRight className="h-4 w-4" /></button>
          <button className="rounded border border-border px-2 py-1 text-xs" onClick={() => { const d = new Date(); setMonth(new Date(d.getFullYear(), d.getMonth(), 1)); setDay(dayKey(d)); }}>Today</button>
          <h2 className="text-sm font-semibold">{month.toLocaleDateString("en-GB", { month: "long", year: "numeric" })}</h2>
          <span className="flex-1" />
          <Button size="sm" variant="ghost" className="h-8 gap-1 px-2 text-xs" onClick={() => void subscribe()}><Rss className="h-3.5 w-3.5" /> Subscribe…</Button>
        </div>
        {error && <p role="alert" className="mb-2 rounded-md border border-red-500/50 bg-red-500/10 px-3 py-1.5 text-xs">{error}</p>}
        {query.isError && (
          <p role="alert" className="mb-2 flex items-center gap-2 rounded-md border border-red-500/50 bg-red-500/10 px-3 py-1.5 text-xs">
            <span className="flex-1">{mail.errorText(query.error)}</span><button onClick={() => void query.refetch()}>Retry</button>
          </p>
        )}
        {data?.problems.map((p) => <p key={p} className="mb-1 text-xs text-amber-600">{p}</p>)}
        <div className="grid grid-cols-7 text-[11px] text-muted-foreground">{["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((d) => <div key={d} className="px-1">{d}</div>)}</div>
        <div className="grid min-h-0 flex-1 grid-cols-7 grid-rows-6 gap-px overflow-hidden rounded-md border border-border bg-border">
          {cells.map((d) => {
            const k = dayKey(d);
            const list = byDay.get(k) ?? [];
            return (
              <button key={k} aria-label={`Day ${k}`} aria-pressed={k === day} onClick={() => setDay(k)} onDoubleClick={() => { setDay(k); setForm({ ...blank(), start: `${k}T10:00`, end: `${k}T11:00` }); }}
                className={cn("flex min-h-0 flex-col items-stretch gap-0.5 overflow-hidden bg-background p-1 text-left", d.getMonth() !== month.getMonth() && "opacity-45", k === day && "ring-2 ring-inset ring-accent")}>
                <span className={cn("self-start rounded-full px-1 text-[11px]", k === dayKey(new Date()) && "bg-accent text-accent-foreground")}>{d.getDate()}</span>
                {list.slice(0, 3).map((e, i) => (
                  <span key={`${e.event_id}-${i}`} className={cn("truncate rounded px-1 text-[11px]", e.status === "proposed" && "border border-dashed border-accent opacity-80")}
                    style={e.status === "proposed" ? undefined : { background: `${colour(e)}2e`, borderLeft: `3px solid ${colour(e)}` }}>
                    {!e.all_day && `${clock(e.start)} `}{e.title}
                  </span>
                ))}
                {list.length > 3 && <span className="text-[10px] text-muted-foreground">+{list.length - 3} more</span>}
              </button>
            );
          })}
        </div>
      </div>
      <aside className="flex w-full shrink-0 flex-col gap-3 border-t border-border p-3 xl:w-72 xl:overflow-auto xl:border-l xl:border-t-0">
        {!!proposals.length && !form && (
          <section className="rounded-md border border-dashed border-accent p-2">
            <h3 className="mb-1 flex items-center gap-1 text-xs font-semibold"><Sparkles className="h-3.5 w-3.5 text-accent" /> Proposed by the agent</h3>
            {proposals.map((e) => (
              <div key={e.event_id} className="mb-1 flex items-start gap-1 text-xs">
                <span className="min-w-0 flex-1"><span className="block truncate">{e.title}</span><span className="text-muted-foreground">{e.start.slice(0, 10)}{e.all_day ? "" : ` ${clock(e.start)}`}{e.rrule ? " · repeats" : ""}</span>
                  {[e.location, (e.attendees ?? []).map((a) => a.email).join(", "), e.notes].filter(Boolean).map((line, n) => <span key={n} className="block break-words text-muted-foreground">{line}</span>)}
                </span>
                <button aria-label={`Accept ${e.title}`} className="rounded border border-border p-1" onClick={() => void act(() => mail.saveEvent({ rev: e.rev }, csrf, e.event_id))}><Check className="h-3 w-3" /></button>
                <button aria-label={`Reject ${e.title}`} className="rounded border border-border p-1" onClick={() => void act(() => mail.deleteEvent(e.event_id, csrf))}><X className="h-3 w-3" /></button>
              </div>
            ))}
          </section>
        )}
        {form ? (
          <form className="flex flex-col gap-2" onSubmit={(ev) => { ev.preventDefault(); void save(form); }}>
            {form.id && form.rrule && <p className="text-xs text-amber-600">Changes apply to the whole series.</p>}
            <input autoFocus aria-label="Title" placeholder="Title" className={field} value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
            <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={form.all_day} onChange={(e) => setForm({ ...form, all_day: e.target.checked })} /> All day</label>
            {(["start", "end"] as const).map((k) => (
              <input key={k} aria-label={k === "start" ? "Start" : "End"} type={form.all_day ? "date" : "datetime-local"} className={field}
                value={form.all_day ? form[k].slice(0, 10) : form[k]} onChange={(e) => setForm({ ...form, [k]: form.all_day ? `${e.target.value}T00:00` : e.target.value })} />
            ))}
            <select aria-label="Repeat" className={field} value={form.rrule} onChange={(e) => setForm({ ...form, rrule: e.target.value })}>
              <option value="">Does not repeat</option><option value="FREQ=DAILY">Daily</option><option value="FREQ=WEEKLY">Weekly</option>
              <option value="FREQ=MONTHLY">Monthly</option><option value="FREQ=YEARLY">Yearly</option>
              {form.rrule && !/^FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)$/.test(form.rrule) && <option value={form.rrule}>Custom rule</option>}
            </select>
            <input aria-label="Location" placeholder="Location" className={field} value={form.location} onChange={(e) => setForm({ ...form, location: e.target.value })} />
            <input aria-label="Attendees" placeholder="Attendees (e-mail, comma separated)" className={field} value={form.attendees} onChange={(e) => setForm({ ...form, attendees: e.target.value })} />
            <textarea aria-label="Notes" placeholder="Notes" rows={3} className={field} value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} />
            <div className="flex flex-wrap gap-2">
              <Button type="submit" size="sm" variant="accent" className="h-7 px-3 text-xs" disabled={busy}>{form.status === "proposed" ? "Accept" : "Save"}</Button>
              <Button type="button" size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" disabled={busy || !accountId || !form.attendees.trim()} onClick={() => void inviteNow(form)}><Mail className="h-3 w-3" /> Invite…</Button>
              <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => setForm(null)}>Cancel</Button>
              {form.id && (
                <Button type="button" size="sm" variant="ghost" aria-label="Delete event" className="h-7 px-2" onClick={() => remove(form.id!, form.title, !!form.rrule)}><Trash2 className="h-3 w-3" /></Button>
              )}
            </div>
          </form>
        ) : (
          <section>
            <h3 className="mb-1 text-xs font-semibold">{new Date(`${day}T12:00`).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" })}</h3>
            {!(byDay.get(day) ?? []).length && <p className="text-xs text-muted-foreground">Nothing planned.</p>}
            {(byDay.get(day) ?? []).map((e, i) => (
              <button key={`${e.event_id}-${i}`} disabled={e.status === "subscribed"} onClick={() => edit(data!.events.find((x) => x.event_id === e.event_id) ?? e)}
                className={cn("mb-1 block w-full rounded-md border border-border p-2 text-left text-xs", e.status === "proposed" && "border-dashed border-accent")} style={{ borderLeft: `3px solid ${colour(e)}` }}>
                <span className="block font-medium">{e.title}</span>
                <span className="text-muted-foreground">{e.all_day ? "All day" : `${clock(e.start)} – ${clock(e.end)}`}{e.location ? ` · ${e.location}` : ""}</span>
              </button>
            ))}
          </section>
        )}
        {!!data?.subscriptions.length && (
          <section>
            <h3 className="mb-1 text-xs font-semibold">Subscribed (read-only)</h3>
            {data.subscriptions.map((s) => (
              <div key={s.id} className="flex items-center gap-2 text-xs">
                <span className="h-2 w-2 rounded-full" style={{ background: s.color }} />
                <span className="min-w-0 flex-1 truncate">{s.name}</span>
                <button aria-label={`Remove ${s.name}`} onClick={() => void act(() => mail.unsubscribe(s.id, csrf))}><X className="h-3 w-3" /></button>
              </div>
            ))}
          </section>
        )}
      </aside>
    </div>
  );
}
