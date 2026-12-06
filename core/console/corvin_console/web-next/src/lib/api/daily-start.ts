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
  source: string;
  created_at: string;
  kb?: KbMirror;
  talk?: { state: string };
}

export interface DailyStartState {
  entries: Entry[];
  examples_seeded: boolean;
  examples: number;
  talk_sid: string | null;
  video: { state: "none" | "posted" | "failed"; name: string | null; error: string | null; at: string | null } | null;
  kb: Record<string, number>;
  kb_target: string | null;
  kb_unavailable?: string;
  /** The project whose knowledge base receives entries (setting kb_project, default "daily-start"). */
  kb_project?: string;
  owed: number;
  kb_errors?: number;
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

/** The browser's IANA zone — the server resolves "tomorrow at nine" in the person's own time. */
export function browserTimeZone(): string | undefined {
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return tz && /^[A-Za-z0-9/_+-]{1,64}$/.test(tz) ? tz : undefined;
  } catch {
    return undefined;
  }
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

type MirrorFields = Pick<DailyStartState, "kb_target" | "kb_unavailable" | "kb" | "talk_sid" | "owed" | "kb_project">;

const entries = (n: number) => `${n} entr${n === 1 ? "y" : "ies"}`;

/** One line about where the entries are mirrored — never claims a mirror that is not there. Without the project
 *  "daily-start" nothing goes to any knowledge base (entries stay in Daily Start); the line says how to get it. */
export function mirrorNote(st: MirrorFields): string {
  const parts: string[] = [];
  const project = st.kb_project || "daily-start";
  const kept = st.kb.unavailable ?? 0;
  if (st.kb_target === null) {
    const what = kept > 0 ? `${entries(kept)} ${kept === 1 ? "is" : "are"} kept in Daily Start only` : "entries stay in Daily Start only";
    parts.push(`Tasks board: no Daily Start project yet — ${what}. To put them on the Tasks board, ask in the chat “Set up Daily Start for me”, or create the project “${project}” from the “Plugin and panel” template`);
  } else {
    const where = st.kb_target.startsWith("project:") ? `project “${st.kb_target.slice(8)}”` : "your knowledge base";
    const waiting = (st.kb.failed ?? 0) + (st.kb.pending ?? 0) + kept;
    const owed = Math.max(waiting, st.owed ?? 0);
    parts.push(owed > 0 ? `Tasks board: ${entries(owed)} still to be written to ${where}` : `Tasks board: mirrored to ${where}`);
  }
  parts.push(st.talk_sid ? "Chats: conversation “Daily Start”" : "Chats: appears with the first entry");
  return parts.join(" · ");
}

/** "Retry now" is offered when something is owed AND there is a knowledge base to write it to. */
export function showRetry(st: Pick<DailyStartState, "owed" | "kb_target">): boolean {
  return (st.owed ?? 0) > 0 && st.kb_target !== null;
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
export const seedExamples = (csrf: string) =>
  api<{ created: number; state: DailyStartState }>(`${P}/examples`, { method: "POST", csrf, timeoutMs: 120_000 });
export const removeExamples = (csrf: string) =>
  api<{ removed: number; state: DailyStartState }>(`${P}/examples`, { method: "DELETE", csrf, timeoutMs: 120_000 });
/** Write what is still owed (the panel's "Retry now"). One call does a bounded amount of work; more_owed says there is more. */
export const syncMirrors = (csrf: string) =>
  api<{ state: DailyStartState; more_owed?: boolean; busy?: boolean }>(`${P}/sync`, { method: "POST", csrf, timeoutMs: 120_000 });
