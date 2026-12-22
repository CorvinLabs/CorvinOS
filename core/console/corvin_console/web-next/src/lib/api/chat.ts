/**
 * api/chat — extracted from the former monolithic lib/api.ts.
 * Public surface is unchanged; re-exported via the ../api.ts barrel.
 */

import { getReauthToken } from "@/lib/reauth";
import { ApiError, BASE, api } from "./client";
import { ChatSessionSummary } from "./sessions";

export async function createChatSession(
  csrf: string,
  title = "",
): Promise<{ ok: true; session: ChatSessionSummary }> {
  return api("/chat/sessions", {
    method: "POST",
    csrf,
    body: { title },
  });
}

/** ADR-2363: the one side chat ("idea board") of a main chat — created on first use. */
export async function createSideChatSession(
  parentSid: string,
  csrf: string,
): Promise<{ ok: true; session: ChatSessionSummary; existing?: boolean }> {
  return api("/chat/sessions", {
    method: "POST",
    csrf,
    body: { kind: "side", parent_sid: parentSid },
  });
}

export async function deleteChatSession(
  sid: string,
  csrf: string,
): Promise<{ ok: true; sid: string }> {
  return api(`/chat/sessions/${encodeURIComponent(sid)}`, {
    method: "DELETE",
    csrf,
  });
}

export async function updateChatSessionTitle(
  sid: string,
  title: string,
  csrf: string,
): Promise<{ ok: true; session: ChatSessionSummary }> {
  return api(`/chat/sessions/${encodeURIComponent(sid)}`, {
    method: "PATCH",
    csrf,
    body: { title },
  });
}

export interface ChatTurnPart {
  kind: "text" | "tool" | "artifact";
  text?: string;
  name?: string;
  input?: Record<string, unknown>;
  /** `kind: "tool"` only (ADR-2241): tool-use id and the executed file tool's
   *  bounded diff, or why it was withheld. */
  id?: string;
  diff?: string;
  diff_truncated?: boolean;
  diff_withheld?: string;
  path?: string;
  mime?: string;
  size?: number;
  label?: string;  // M5 (ADR-0170): provenance badge
}

export interface ChatTurn {
  role: "user" | "assistant" | "system";
  ts: number;
  parts: ChatTurnPart[];
  /** ADR-0214 k=8: TDE delegation metrics persisted by the backend
   *  (chat_runtime.py::_append_turn, snake_case wrapper key). Present only
   *  on assistant turns that ran through the Tiered Delegation Engine.
   *  Inner field names match chat-registry's TdeProgress 1:1, including the
   *  ADR-0216 badge fields quota_used_today/quota_limit (limit `null` =
   *  unlimited tier) and the classification fields task_type/complexity. */
  tde_progress?: Record<string, unknown> | null;
  /** CONCEPT-0107: a /btw steering note (user role) — what happened to it,
   *  how it was given and the client's id for it. Legacy notes carry only
   *  `btw` (+ `gate_refused` when a gate stopped them). */
  btw?: boolean;
  btw_status?: "injected" | "refused" | "undelivered";
  via?: "text" | "voice";
  client_id?: string;
  /** Why a note was not delivered (rate_limited, no_active_stream, …). */
  btw_reason?: string;
  /** The note passed the pre-spawn gates (only those are ever re-supplied). */
  btw_gated?: boolean;
  gate_refused?: string;
  /** ADR-2263: the confirmed model, the routed model and the raw usage of an
   *  OS-engine assistant turn (chat_runtime.py::_append_turn). A field the
   *  engine did not report is null, never 0. */
  turn_usage?: {
    model: string | null;
    routed_model: string | null;
    usage: Record<string, number | null> | null;
  } | null;
}

export interface ChatTurnsResponse {
  sid: string;
  count: number;
  turns: ChatTurn[];
}

export async function getChatTurns(
  sid: string,
  limit = 5000,
  signal?: AbortSignal,
): Promise<ChatTurnsResponse> {
  return api<ChatTurnsResponse>(
    `/chat/sessions/${encodeURIComponent(sid)}/turns?limit=${limit}`,
    { signal },
  );
}


// ── Cost / token efficiency (ADR-2324) ────────────────────────────

/** A figure the server could not compute is `null` - never 0. */
export interface ChatEfficiencyRow {
  ts: number | null;
  model: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_input_tokens: number | null;
  cache_creation_input_tokens: number | null;
  cost_usd: number | null;
  lines_added: number | null;
  lines_removed: number | null;
  lines_lower_bound: boolean;
}

export interface ChatEfficiency {
  sid: string;
  schema: number;
  window: { scope: string; first_ts: number | null; last_ts: number | null; history_truncated: boolean };
  coverage: {
    turns: number; measured: number; priced: number; unpriced: number;
    without_usage: number; incomplete_usage: number; diff_withheld: number;
    diff_truncated: number; line_turns: number; code_turns: number;
  };
  tokens: { input: number; output: number; cache_read: number; cache_write: number };
  cost: {
    total_usd: number | null; per_turn_usd: number | null;
    per_1k_output_tokens_usd: number | null; cache_saving_usd: number | null;
    /** The complete figure: the CLI's list-price total (subagents included) where the turn has one, else the rate-card main loop. Absent on an older console. */
    total_all_usd?: number | null;
    basis?: { cli_reported: number; rate_card: number; unpriced: number };
    subagents?: { turns: number; output_tokens: number; input_side_tokens: number };
  };
  includes?: { main_loop: boolean; subagents: boolean; delegated_workers: boolean; side_calls: boolean };
  cache: { hit_rate: number | null };
  code: {
    lines_added: number; lines_removed: number; lines_changed: number;
    lines_lower_bound: boolean;
    output_tokens_per_changed_line: number | null;
    changed_lines_per_1k_output_tokens: number | null;
    cost_per_changed_line_usd: number | null;
  };
  models: { model: string; turns: number; priced_turns: number; cost_usd: number | null; output_tokens: number }[];
  model_share?: { model: string; answers: number; share: number | null; cost_usd: number | null }[];
  unpriced_models: string[];
  includes_delegated_workers: boolean;
  price_basis: string;
  rows: ChatEfficiencyRow[];
}

export async function getChatEfficiency(sid: string, signal?: AbortSignal): Promise<ChatEfficiency> {
  return api<ChatEfficiency>(`/chat/sessions/${encodeURIComponent(sid)}/efficiency`, { signal });
}

// ── Voice (Iter 3b) ────────────────────────────────────────────────

export interface TranscribeResponse {
  ok: true;
  text: string;
  lang: string | null;
  provider: string;
  elapsed_ms: number;
  bytes: number;
}

export async function transcribeAudio(
  blob: Blob,
  csrf: string,
  lang?: string,
): Promise<TranscribeResponse> {
  const form = new FormData();
  form.append("audio", blob, "recording.webm");
  if (lang) form.append("lang", lang);
  const res = await fetch("/v1/console/voice/transcribe", {
    method: "POST",
    credentials: "include",
    headers: { "X-CSRF-Token": csrf },
    body: form,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new ApiError(res.status, text);
  }
  return res.json();
}


// ── Chat settings (cowork per-chat persona pinning) ─────────────────

export interface ChatSettingsSummary {
  channel: string;
  chat_key: string;
  persona: string | null;
  ldd_enabled: boolean | null;
  dialectic_enabled: boolean | null;
}

export interface ChatSettingsListResponse {
  tenant_id: string;
  count: number;
  chats: ChatSettingsSummary[];
  known_channels: string[];
}

export async function listChatSettings(
  signal?: AbortSignal,
): Promise<ChatSettingsListResponse> {
  return api<ChatSettingsListResponse>("/chat-settings", { signal });
}

export async function patchChatSettings(
  channel: string,
  chatKey: string,
  patch: { persona?: string | null; ldd_enabled?: boolean; dialectic_enabled?: boolean },
  csrf: string,
): Promise<{ ok: true }> {
  return api(`/chat-settings/${encodeURIComponent(channel)}/${encodeURIComponent(chatKey)}`, {
    method: "PATCH",
    csrf,
    body: { ...patch, re_auth_token: getReauthToken() },
  });
}


// ── Chat Attachments ───────────────────────────────────────────────

export interface AttachmentMeta {
  name: string;
  size: number;
  mime: string;
  path: string; // relative to workdir, e.g. "attachments/report.csv"
}

// Mirrors attachments_common.py::ATTACH_MAX_FILES — the server rejects a
// request carrying more files than this with a 400 before storing any of
// them. A folder drop (up to MAX_DROPPED_FILES=200, see use-file-drop.ts)
// routinely exceeds it, so this batches into server-sized chunks instead of
// raising the server cap (which exists as a request-size guard, not a UX
// one — see that module's docstring).
const UPLOAD_BATCH_SIZE = 10;

async function uploadAttachmentBatch(
  sid: string,
  files: File[],
  csrf: string,
): Promise<AttachmentMeta[]> {
  const form = new FormData();
  for (const f of files) {
    form.append("files", f, f.name);
  }
  const res = await fetch(`${BASE}/chat/sessions/${encodeURIComponent(sid)}/attachments`, {
    method: "POST",
    headers: { "X-CSRF-Token": csrf },
    credentials: "include",
    body: form,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => `HTTP ${res.status}`);
    let detail = text;
    try {
      const json = JSON.parse(text);
      if (json?.detail) detail = String(json.detail);
    } catch { /* keep text */ }
    throw new ApiError(res.status, detail);
  }
  const data = await res.json() as { attachments: AttachmentMeta[] };
  return data.attachments;
}

export async function uploadAttachments(
  sid: string,
  files: File[],
  csrf: string,
): Promise<AttachmentMeta[]> {
  const out: AttachmentMeta[] = [];
  for (let i = 0; i < files.length; i += UPLOAD_BATCH_SIZE) {
    // Sequential, not parallel: a folder drop can carry hundreds of files,
    // and firing 20 concurrent multipart requests at a single-operator
    // console would be a self-inflicted thundering herd for no benefit.
    const batch = files.slice(i, i + UPLOAD_BATCH_SIZE);
    out.push(...await uploadAttachmentBatch(sid, batch, csrf));
  }
  return out;
}

export async function openSessionWorkdir(
  sid: string,
  csrf: string,
  reveal = true,
): Promise<{ ok: boolean; path: string; opened: boolean }> {
  const params = new URLSearchParams({ reveal: reveal ? "true" : "false" });
  const res = await fetch(
    `${BASE}/chat/sessions/${encodeURIComponent(sid)}/workdir-path?${params}`,
    { headers: { "X-CSRF-Token": csrf }, credentials: "include" },
  );
  if (!res.ok) {
    const text = await res.text().catch(() => `HTTP ${res.status}`);
    throw new ApiError(res.status, text);
  }
  return res.json() as Promise<{ ok: boolean; path: string; opened: boolean }>;
}


// ── ULO (ADR-0163 M4) — User-Defined Learning Objectives ─────────────────

export interface UloObjective {
  id:                      string;
  text:                    string;
  priority:                "low" | "medium" | "high";
  scope:                   "session" | "chat" | "all";
  active:                  boolean;
  created_at:              number;
  updated_at:              number;
  compliance_window:       number;
  compliance_rate:         number | null;
  reinforcement_threshold: number;
  turns_checked:           number;
  consecutive_failures:    number;
  check_trigger:           "always" | "code" | "review" | "commit";
}

export interface UloListResponse {
  objectives:   UloObjective[];
  count:        number;
  active_count: number;
}

export function getUloObjectives(
  channel: string,
  chat: string,
  signal?: AbortSignal,
): Promise<UloListResponse> {
  return api(`/ulo/objectives?channel=${encodeURIComponent(channel)}&chat=${encodeURIComponent(chat)}`, { signal });
}

export function addUloObjective(
  channel: string,
  chat_key: string,
  text: string,
  priority: "low" | "medium" | "high",
  csrf: string,
): Promise<{ objective: UloObjective }> {
  return api("/ulo/objectives", {
    method: "POST",
    body: { channel, chat_key, text, priority },
    csrf,
  });
}

export function pauseUloObjective(
  id: string,
  channel: string,
  chat_key: string,
  csrf: string,
): Promise<{ id: string; active: boolean }> {
  return api(`/ulo/objectives/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: { action: "pause", channel, chat_key },
    csrf,
  });
}

export function resumeUloObjective(
  id: string,
  channel: string,
  chat_key: string,
  csrf: string,
): Promise<{ id: string; active: boolean }> {
  return api(`/ulo/objectives/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: { action: "resume", channel, chat_key },
    csrf,
  });
}

export function deleteUloObjective(
  id: string,
  channel: string,
  chat_key: string,
  csrf: string,
): Promise<{ id: string; deleted: boolean }> {
  const params = new URLSearchParams({ channel, chat: chat_key });
  return api(`/ulo/objectives/${encodeURIComponent(id)}?${params}`, {
    method: "DELETE",
    csrf,
  });
}


// ── /btw mid-stream injection (ADR-2220) ────────────────────────────────
// Writes straight into the live `claude` subprocess stdin for this chat's
// currently-streaming turn — NOT the old `/v1/console/btw` gateway stub
// (ADR-0846), which accepted the request and did nothing with the running
// turn. The handler lives in corvin_console (routes/chat.py), where the
// per-turn subprocess state actually is.

export interface BtwResponse {
  ok: true;
  /** `queued`: the turn is open but its subprocess has not started reading
   *  yet — delivered right after the turn's own first message, or reported
   *  as `btw_undelivered` on the stream (CONCEPT-0107). */
  status: "injected" | "queued" | "no_active_stream" | "refused";
  /** `refused` only: empty, rate_limited, queue_full, gate, guard_unavailable. */
  reason?: string;
  client_id?: string;
}

export async function sendBtwNote(
  sid: string,
  instruction: string,
  csrf: string,
  opts: { via?: "text" | "voice"; clientId?: string } = {},
): Promise<BtwResponse> {
  return api<BtwResponse>(`/chat/sessions/${encodeURIComponent(sid)}/btw`, {
    method: "POST",
    csrf,
    // The note passes the same pre-spawn gates as a turn (L44 is a model
    // call): seconds, not milliseconds. 30 s (the default) cut it off live.
    timeoutMs: 90_000,
    body: {
      instruction,
      ...(opts.via ? { via: opts.via } : {}),
      ...(opts.clientId ? { client_id: opts.clientId } : {}),
    },
  });
}
