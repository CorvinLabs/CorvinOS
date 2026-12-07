/**
 * Daily Start — client of /v1/console/daily-start (routes/daily_start_api.py) and the
 * pure helpers the panel renders with (tested in tests/unit/daily-start-logic.test.ts).
 *
 * The plugin (Corvin-Marketplace plugins/buildin/knowledge_management/daily_start) keeps
 * one record per tenant; every entry is mirrored into a knowledge-base task and into the
 * chat "Daily Start". The routes answer 404 while the plugin is not installed + enabled.
 */
import { api } from "@/lib/api/client";

export type EntryKind = "goal" | "shopping" | "reminder" | "note";

export interface KbMirror {
  state: "pending" | "ok" | "failed" | "unavailable" | "cancel_pending" | "cancelled" | "gone" | "detached";
  ref: string | null;
  error: string | null;
  /** The knowledge base the task was written to ("project:<id>"); status changes happen only there. */
  where?: string | null;
  uid?: string | null;
  done_state?: "pending" | "done" | "failed" | "detached";
}

export interface Entry {
  id: string;
  kind: EntryKind;
  title: string;
  due: string | null;
  done: boolean;
  example: boolean;
  /** An example seeded without the person's zone (a chat build on the server): its time is a wall-clock hour, fixed
   *  in the browser's zone by the panel's first load (POST /sync {tz}) - plugin 1.2.2+. */
  floating?: boolean;
  source: string;
  created_at: string;
  kb?: KbMirror;
  talk?: { state: string };
}

export interface DailyStartState {
  entries: Entry[];
  examples_seeded: boolean;
  examples: number;
  /** Examples whose time is not fixed in a zone yet (plugin 1.2.2+); the panel fixes them in the browser's zone. */
  floating?: number;
  talk_sid: string | null;
  video: { state: "none" | "posted" | "failed"; name: string | null; error: string | null; at: string | null } | null;
  kb: Record<string, number>;
  kb_target: string | null;
  kb_unavailable?: string;
  /** The project whose knowledge base receives entries (setting kb_project, default "daily-start"). */
  kb_project?: string;
  owed: number;
  kb_errors?: number;
  /** Tasks still to WRITE to the current project (plugin 1.2.1+). */
  owed_new?: number;
  /** Status changes (cancel / done) still to make where the task lives - possibly an earlier project (R2-B3). */
  owed_status?: number;
  owed_status_where?: string[];
  /** Finished entries whose task could not be marked done for good (its project or the task is gone). */
  status_detached?: number;
}

export interface CommandResponse {
  entries: Entry[];
  reply: string;
  understood: boolean;
  repeated: boolean;
  state: DailyStartState;
}

export const KIND_ORDER: EntryKind[] = ["goal", "reminder", "shopping", "note"];

export const KIND_LABEL: Record<EntryKind, string> = {
  goal: "Today's goals",
  reminder: "Reminders",
  shopping: "Shopping list",
  note: "Notes",
};

/** The browser's IANA zone — the server resolves "tomorrow at nine" in the person's own time. Chromium reports
 *  "Etc/Unknown" when the host has no zone name; that is no zone (the server cannot resolve it). */
export function browserTimeZone(resolved?: string): string | undefined {
  try {
    const tz = resolved ?? Intl.DateTimeFormat().resolvedOptions().timeZone;
    return tz && tz !== "Etc/Unknown" && /^[A-Za-z0-9/_+-]{1,64}$/.test(tz) ? tz : undefined;
  } catch {
    return undefined;
  }
}

/** The browser's current UTC offset as "+01:00" / "-07:00" (`Date.getTimezoneOffset` is minutes WEST of UTC). */
export function utcOffset(offsetMinutesWest: number = new Date().getTimezoneOffset()): string {
  const east = -offsetMinutesWest;
  const abs = Math.abs(east);
  const two = (n: number) => String(n).padStart(2, "0");
  return `${east < 0 ? "-" : "+"}${two(Math.floor(abs / 60))}:${two(abs % 60)}`;
}

/** The zone sent to the server: the IANA name, else (no usable name, e.g. "Etc/Unknown") the current UTC offset - the
 *  server places "tomorrow at nine" at 09:00 of that offset (a daylight-saving change before then is not known to it).
 *  Display keeps `browserTimeZone()` (undefined = the browser's own clock). Review round 5, R5-3. */
export function serverTimeZone(resolved?: string, offsetMinutesWest?: number): string {
  return browserTimeZone(resolved) ?? utcOffset(offsetMinutesWest);
}

/** Daily Start answers in English whatever the browser language: replies, the read-aloud overview and the panel. */
// eslint-disable-next-line @typescript-eslint/no-unused-vars
export function replyLang(_navLang?: string | undefined): "de" | "en" {
  return "en";
}

export function groupEntries(entries: Entry[]): Record<EntryKind, Entry[]> {
  const out: Record<EntryKind, Entry[]> = { goal: [], reminder: [], shopping: [], note: [] };
  for (const e of entries) {
    if (out[e.kind]) out[e.kind].push(e);
  }
  out.reminder.sort((a, b) => (a.due ?? "9999").localeCompare(b.due ?? "9999"));
  return out;
}

/** A reminder's time for the list: "Today 15:00", "Tomorrow 09:00", else "Sat, Dec 6 09:00". */
export function formatDue(due: string | null, now: Date = new Date(), timeZone?: string): string {
  if (!due) return "";
  const d = new Date(due);
  if (Number.isNaN(d.getTime())) return "";
  const dayKey = (x: Date) => new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(x);
  const hm = new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", minute: "2-digit" }).format(d);
  const today = dayKey(now);
  const tomorrow = dayKey(new Date(now.getTime() + 86_400_000));
  const k = dayKey(d);
  if (k === today) return `Today ${hm}`;
  if (k === tomorrow) return `Tomorrow ${hm}`;
  const day = new Intl.DateTimeFormat("en-US", { timeZone, weekday: "short", month: "short", day: "numeric" }).format(d);
  return `${day} ${hm}`;
}

/** A reminder's time for the list. A floating example (no zone yet) shows its wall-clock hour as it is meant - "15:00,
 *  your time" - never that hour converted from the server's zone (R3-B5: "Tomorrow 16:00" for a 15:00 example). */
export function entryDue(e: Pick<Entry, "due" | "floating">, now: Date = new Date(), timeZone?: string): string {
  if (e.floating && e.due) {
    const m = /T(\d{2}):(\d{2})/.exec(e.due);
    return m ? `${m[1]}:${m[2]}, your time` : "";
  }
  return formatDue(e.due, now, timeZone);
}

/** The panel sends the browser's zone once when examples are still floating, so the host fixes them there (R3-B5). */
export function needsZoneFix(st: Pick<DailyStartState, "floating">, timeZone?: string): boolean {
  return (st.floating ?? 0) > 0 && !!timeZone;
}

type MirrorFields = Pick<DailyStartState, "kb_target" | "kb_unavailable" | "kb" | "talk_sid" | "owed" | "kb_project"
  | "owed_new" | "owed_status" | "owed_status_where" | "status_detached">;

const entries = (n: number) => `${n} entr${n === 1 ? "y" : "ies"}`;
const scopeName = (scope: string) => (scope.startsWith("project:") ? `project “${scope.slice(8)}”` : "your knowledge base");

/** The status-change parts of the line: changes still to make where the task lives (maybe an earlier project), and
 *  finished entries whose task can no longer be marked done (R2-B3). */
function statusParts(st: MirrorFields): string[] {
  const out: string[] = [];
  const n = st.owed_status ?? 0;
  if (n > 0) {
    const where = st.owed_status_where ?? [];
    const place = where.length === 1 ? scopeName(where[0]) : where.length > 1 ? "earlier projects" : "their project";
    out.push(`${n} status change${n === 1 ? "" : "s"} still to be made in ${place}`);
  }
  const gone = st.status_detached ?? 0;
  if (gone > 0) {
    out.push(`${entries(gone)} marked done here could not be marked done on the Tasks board (the task or its project no longer exists)`);
  }
  return out;
}

/** One line about where the entries are mirrored — never claims a mirror that is not there. Without the project
 *  "daily-start" nothing goes to any knowledge base (entries stay in Daily Start); the line says how to get it. Entries
 *  still to be WRITTEN and status changes still to be MADE (possibly in an earlier project) are named apart. */
export function mirrorNote(st: MirrorFields): string {
  const parts: string[] = [];
  const project = st.kb_project || "daily-start";
  const kept = st.kb.unavailable ?? 0;
  if (st.kb_target === null) {
    const what = kept > 0 ? `${entries(kept)} ${kept === 1 ? "is" : "are"} kept in Daily Start only` : "entries stay in Daily Start only";
    parts.push(`Tasks board: no Daily Start project yet — ${what}. To put them on the Tasks board, ask in the chat “Set up Daily Start for me”, or create the project “${project}” from the “Plugin and panel” template`);
    parts.push(...statusParts(st));
  } else {
    const where = scopeName(st.kb_target);
    // a 1.2.1 plugin says how many are still to WRITE; an older one only gives the total
    const toWrite = st.owed_new ?? Math.max((st.kb.failed ?? 0) + (st.kb.pending ?? 0) + kept, st.owed ?? 0);
    const status = statusParts(st);
    if (toWrite > 0) parts.push(`Tasks board: ${entries(toWrite)} still to be written to ${where}`);
    if (status.length) parts.push(`${toWrite > 0 ? "" : "Tasks board: "}${status.join(" · ")}`);
    if (toWrite === 0 && !status.length) parts.push(`Tasks board: mirrored to ${where}`);
  }
  parts.push(st.talk_sid ? "Chats: conversation “Daily Start”" : "Chats: appears with the first entry");
  return parts.join(" · ");
}

/** What a "Retry now" did, when that is not simply "done": another sync held the mirrors (busy), or this one ran out of
 *  its budget and more is owed. ``null`` when there is nothing to add (the line above shows the state). */
export function retryOutcome(r: { busy?: boolean; more_owed?: boolean }): string | null {
  if (r.busy) return "Another update of the Tasks board is still running (busy, try again in a moment).";
  if (r.more_owed) return "Part of it is written; more is still to be written — press “Retry now” again or wait a moment.";
  return null;
}

/** "Retry now" is offered when something is owed AND there is a knowledge base to write it to - the current project,
 *  or the earlier project a pending status change belongs to (R2-B3). */
export function showRetry(st: Pick<DailyStartState, "owed" | "kb_target" | "owed_status">): boolean {
  return (st.owed ?? 0) > 0 && (st.kb_target !== null || (st.owed_status ?? 0) > 0);
}

const P = "/daily-start";

export const getState = () => api<DailyStartState>(`${P}/state`);
export const getOverview = (lang: "de" | "en", tz?: string) =>
  api<{ text: string; lang: string }>(`${P}/overview?lang=${lang}${tz ? `&tz=${encodeURIComponent(tz)}` : ""}`);
export const sendCommand = (csrf: string, text: string, source: "panel" | "voice", lang: "de" | "en", tz?: string) =>
  api<CommandResponse>(`${P}/command`, { method: "POST", csrf, body: { text, source, lang, ...(tz ? { tz } : {}) } });
export const setDone = (csrf: string, id: string, done: boolean) =>
  api<{ entry: Entry; state: DailyStartState }>(`${P}/entries/${encodeURIComponent(id)}`, { method: "PATCH", csrf, body: { done } });
export const deleteEntry = (csrf: string, id: string) =>
  api<{ deleted: boolean; state: DailyStartState }>(`${P}/entries/${encodeURIComponent(id)}`, { method: "DELETE", csrf });
/** Seed the starter examples in the browser's zone: the example reminder is at 15:00 where the person is (R2-B10). */
export const seedExamples = (csrf: string, tz?: string) =>
  api<{ created: number; state: DailyStartState }>(`${P}/examples`, { method: "POST", csrf, timeoutMs: 120_000, body: tz ? { tz } : {} });
export const removeExamples = (csrf: string) =>
  api<{ removed: number; state: DailyStartState }>(`${P}/examples`, { method: "DELETE", csrf, timeoutMs: 120_000 });
/** Write what is still owed (the panel's "Retry now"). One call does a bounded amount of work; more_owed says there is more. */
export const syncMirrors = (csrf: string, tz?: string) =>
  api<{ state: DailyStartState; more_owed?: boolean; busy?: boolean; pinned?: number }>(`${P}/sync`,
    { method: "POST", csrf, timeoutMs: 120_000, ...(tz ? { body: { tz } } : {}) });
