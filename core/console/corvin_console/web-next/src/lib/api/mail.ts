/** Client of `/v1/console/mail` (Marketplace plugin `mail`). */
import { api, BASE } from "./client";

export interface Preset { label: string; imap_host: string; smtp_host: string; smtp_port: number; smtp_security: string; help: string }
export interface Account { account_id: string; email: string; name: string; provider: string; signature: string }
export interface Folder { id: string; name: string; role: string }
export interface Person { name: string; email: string }
export interface Summary {
  uid: number; subject: string; from: Person[]; to: Person[]; date: string | null;
  seen: boolean; answered: boolean; flagged: boolean; has_attachment: boolean;
}
export interface CalendarEvent {
  event_id: string; uid: string; calendar_id: string; title: string; start: string; end: string; all_day: boolean;
  location: string; notes: string; rrule: string; attendees: { email: string; name: string }[];
  status: "confirmed" | "proposed" | "subscribed";
  series_start?: string; series_end?: string; rev?: number; tz?: string;
}
export interface Message {
  uid: number; folder: string; account_id: string; subject: string; from: Person[]; to: Person[]; cc: Person[];
  date: string | null; text: string; attachments: { index: number; name: string; type: string; size: number }[];
  invite: { method: string; events: CalendarEvent[] } | null;
}
export interface Attachment { id: string; name: string; type: string; size: number; inline: boolean; added_by?: string; origin?: string }
export interface Draft {
  draft_id: string; version: number; account_id: string; to: string[]; cc: string[]; bcc: string[]; subject: string;
  body: string; attachments: Attachment[]; agent_touched: boolean; status: "draft" | "ready" | "sending";
  updated_at: number; interrupted?: boolean; damaged?: boolean; invite?: unknown;
}
export interface ReleaseCard {
  draft_id: string; version: number; digest: string; from: string; subject: string; body: string; reply_elsewhere: string[]; agent_touched: boolean; invisible: number;
  invite: { method: string; events: { title: string; all_day: boolean; start: string; end: string; location: string; notes: string; attendees: string[]; repeats: string; extra_days: number }[] } | null;
  recipients: { email: string; field: "to" | "cc" | "bcc"; new: boolean }[]; attachments: Attachment[];
}
export interface CalendarData {
  events: CalendarEvent[];
  calendars: { id: string; name: string; color: string }[];
  subscriptions: { id: string; name: string; color: string; host: string }[];
  problems: string[];
  proposals: CalendarEvent[];
}

const enc = encodeURIComponent;
const slow = 90_000; // a mail server can take a while
const get = <T,>(path: string) => api<T>(path, { timeoutMs: slow });
const send = <T = unknown,>(path: string, csrf: string, body?: unknown, method = "POST") =>
  api<T>(path, { method: method as "POST", csrf, body, timeoutMs: slow });
const acc = (id: string) => `/mail/accounts/${enc(id)}`;

export const accounts = () => get<{ accounts: Account[]; presets: Record<string, Preset> }>("/mail/accounts");
export const addAccount = (body: Record<string, unknown>, csrf: string) => send<Account>("/mail/accounts", csrf, body);
export const removeAccount = (id: string, csrf: string) => send(acc(id), csrf, undefined, "DELETE");
export const folders = (id: string) => get<{ folders: Folder[] }>(`${acc(id)}/folders`);
export const messages = (id: string, folder: string, q: string, limit: number) =>
  get<{ total: number; validity?: number; items: Summary[] }>(`${acc(id)}/messages?folder=${enc(folder)}&q=${enc(q)}&limit=${limit}`);
/** `validity`: the numbering the list was read with; a server may renumber a folder. */
export const message = (id: string, folder: string, uid: number, validity = 0) =>
  get<Message>(`${acc(id)}/message?folder=${enc(folder)}&uid=${uid}&validity=${validity}`);
export const attachmentUrl = (id: string, folder: string, uid: number, n: number, validity: number) =>
  `${BASE}${acc(id)}/attachment?folder=${enc(folder)}&uid=${uid}&number=${n}&validity=${validity}`;
export const saveAttachment = (id: string, folder: string, uid: number, number: number, validity: number, csrf: string) =>
  send<{ id: string; name: string }>(`${acc(id)}/save-attachment`, csrf, { folder, uid, number, validity });
export const move = (id: string, folder: string, uid: number, to: string, validity: number, csrf: string) =>
  send(`${acc(id)}/move`, csrf, { folder, uid, to, validity });
export const reply = (id: string, folder: string, uid: number, mode: string, validity: number, csrf: string) =>
  send<Draft>(`${acc(id)}/reply`, csrf, { folder, uid, mode, validity });
export const answerInvite = (id: string, folder: string, uid: number, answer: string, validity: number, csrf: string) =>
  send<{ draft: Draft }>(`${acc(id)}/invite-answer`, csrf, { folder, uid, answer, validity });

export const drafts = () => get<{ drafts: Draft[] }>("/mail/drafts");
export const getDraft = (id: string) => get<Draft>(`/mail/drafts/${enc(id)}`);
export const createDraft = (body: Partial<Draft>, csrf: string) => send<Draft>("/mail/drafts", csrf, body);
export const changeDraft = (id: string, body: Record<string, unknown>, csrf: string) =>
  send<Draft>(`/mail/drafts/${enc(id)}`, csrf, body, "PUT");
export const deleteDraft = (id: string, csrf: string) => send(`/mail/drafts/${enc(id)}`, csrf, undefined, "DELETE");
export const attachItem = (id: string, item_id: string, inline: boolean, csrf: string) =>
  send<Draft>(`/mail/drafts/${enc(id)}/attach`, csrf, { item_id, inline });
export const draftFileUrl = (id: string, attachment: string) => `${BASE}/mail/drafts/${enc(id)}/attachments/${enc(attachment)}`;
export const detach = (id: string, attachment: string, csrf: string) =>
  send<Draft>(`/mail/drafts/${enc(id)}/attachments/${enc(attachment)}`, csrf, undefined, "DELETE");
export const releaseCard = (id: string) => get<ReleaseCard>(`/mail/drafts/${enc(id)}/release`);
export const sendDraft = (id: string, version: number, digest: string, csrf: string) =>
  api<{ recipients: number; warning: string }>(`/mail/drafts/${enc(id)}/send`, { method: "POST", csrf, body: { version, digest }, timeoutMs: 600_000 });

export async function upload(id: string, file: File, inline: boolean, csrf: string): Promise<Draft> {
  const form = new FormData();
  form.set("file", file, file.name);
  const res = await fetch(`${BASE}/mail/drafts/${enc(id)}/upload?inline=${inline}`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  if (res.ok) return (await res.json()) as Draft;
  const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
  throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`);
}

export const calendar = (start: string, end: string) => get<CalendarData>(`/mail/calendar?start=${start}&end=${end}`);
export const saveEvent = (body: Record<string, unknown>, csrf: string, id?: string) =>
  send<CalendarEvent>(id ? `/mail/calendar/events/${enc(id)}` : "/mail/calendar/events", csrf, body, id ? "PUT" : "POST");
export const deleteEvent = (id: string, csrf: string) => send(`/mail/calendar/events/${enc(id)}`, csrf, undefined, "DELETE");
export const invite = (id: string, account_id: string | null, csrf: string) =>
  send<Draft>(`/mail/calendar/events/${enc(id)}/invite`, csrf, { account_id });
export const subscribe = (name: string, url: string, csrf: string) => send("/mail/calendar/subscriptions", csrf, { name, url });
export const unsubscribe = (id: string, csrf: string) => send(`/mail/calendar/subscriptions/${enc(id)}`, csrf, undefined, "DELETE");

export const errorText = (e: unknown): string => {
  const detail = (e as { body?: { detail?: unknown }; payload?: { detail?: unknown } } | null);
  const found = detail?.payload?.detail ?? detail?.body?.detail;
  return typeof found === "string" ? found : e instanceof Error ? e.message : String(e);
};
