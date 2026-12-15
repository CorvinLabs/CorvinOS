/**
 * api/memory — extracted from the former monolithic lib/api.ts.
 * Public surface is unchanged; re-exported via the ../api.ts barrel.
 */

import { ApiError, api, isCsrfError, notifyCsrfError } from "./client";
import { setCurrentCsrf } from "@/lib/csrf-fetch";

// ── Memory API ────────────────────────────────────────────────────────────
// The caller's OWN tenant memory (ADR A-10): conversation turns from the tenant
// recall store (PII-redacted), notes the owner adds here, and the tenant's
// topic / worker-harvest / session / forge memory files. Never the host's
// ~/.claude (S-1a).

export type MemorySource =
  | "conversation" | "note" | "topic" | "harvest" | "session" | "forge";

export type MemoryNoteType = "user" | "feedback" | "project" | "reference";

export interface MemoryFileSummary {
  name: string;
  source: MemorySource;
  type: MemoryNoteType | "conversation" | "index" | "other";
  title: string;
  size_bytes: number | null;
  modified: number | null;
  description: string | null;
  deletable: boolean;
  /** chat key (conversation) or session dir (session) the entry came from */
  origin?: string | null;
  channel?: string | null;
}

export interface MemoryIndex {
  tenant_id: string;
  present: boolean;
  available?: boolean;
  reason?: string | null;
  count: number;
  sources?: Partial<Record<MemorySource, number>>;
  recall?: { available: boolean; turns: number; chats: number; last_ts: number | null };
  truncated?: boolean;
  files: MemoryFileSummary[];
}

export interface MemoryEntry extends MemoryFileSummary {
  content: string;
  user_text?: string;
  assistant_text?: string;
  redacted_classes?: string[];
}

export interface MemorySearchHit extends MemoryFileSummary {
  snippet: string;
  score?: number | null;
}

export interface MemorySearchResult {
  tenant_id: string;
  query: string;
  count: number;
  results: MemorySearchHit[];
}

export function getMemoryIndex(signal?: AbortSignal): Promise<MemoryIndex> {
  return api("/memory", { signal });
}

export function getMemoryEntry(name: string, signal?: AbortSignal): Promise<MemoryEntry> {
  return api(`/memory/${encodeURIComponent(name)}`, { signal });
}

export function searchMemory(q: string, signal?: AbortSignal): Promise<MemorySearchResult> {
  return api(`/memory/search?q=${encodeURIComponent(q)}&limit=50`, { signal });
}

export function addMemoryNote(
  body: { title: string; content: string; type: MemoryNoteType },
  csrf: string,
): Promise<MemoryEntry> {
  return api("/memory", { method: "POST", body, csrf });
}

export function deleteMemoryEntry(
  name: string,
  csrf: string,
): Promise<{ deleted: string; source: MemorySource }> {
  return api(`/memory/${encodeURIComponent(name)}`, { method: "DELETE", csrf });
}

/** One segment of the FULL read-aloud (ADR-0194 Phase 3). */
export type TtsSegment = { blob: Blob; total: number; index: number };

/**
 * Fetch ONE segment of the full read-aloud. The server splits the text, so the
 * client never round-trips segment text and the split can evolve without a
 * frontend change.
 *
 * `null` = 204 = "no such segment" (past the end, or past the server's cap) or
 * "no audio" (provider down). Either way the caller stops the playlist — TTS
 * failure is an absent enhancement, never an error banner.
 */
export async function ttsSegment(text: string, lang: string, csrf: string,
                                 sid: string, index: number,
                                 signal?: AbortSignal): Promise<TtsSegment | null> {
  // `signal` lets Stop/supersede ABORT the request instead of merely ignoring
  // the response. Client-side effect only: it stops NEW work from queueing —
  // a synthesis already running in the server threadpool completes and
  // releases its slot on its own schedule (sync handlers are not cancelled
  // on client disconnect).
  const res = await fetch("/v1/console/voice/segment", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify({ text, lang, sid, index }),
    signal,
  });
  if (res.status === 204) return null;
  if (!res.ok) {
    const t = await res.text();
    if (isCsrfError(res.status, t)) notifyCsrfError();
    throw new ApiError(res.status, t);
  }
  // The server owns the real count (it applies its own cap) — trust the header,
  // not a client-side guess at how the text will split.
  const total = Number(res.headers.get("X-Corvin-Voice-Segments") || "");
  const blob = await res.blob();
  return { blob, total: Number.isFinite(total) && total > 0 ? total : index + 1, index };
}

// The reason the LAST /voice/tts returned no audio (from the server's
// X-Corvin-Voice-Reason header — e.g. "no OPENAI_API_KEY", "OpenAI TTS failed:
// 401 …"). ttsBlob returns an empty Blob on 204 to keep the automatic turn's
// silent-degradation contract, so the reason cannot ride on the return value;
// a manual Replay/read-aloud click reads it here to show WHY instead of a
// generic "unavailable". Best-effort, single-slot: only the newest call's
// reason is kept.
let _lastTtsReason: string | null = null;
export function getLastTtsReason(): string | null {
  return _lastTtsReason;
}

/** Names the turn a spoken summary belongs to (`result.turn_id`) so the console lets ONE client speak it. */
export interface VoiceClaim {
  turnId: string;
  /** This client sent the turn (it saw `turn_started`), not merely watches the chat. */
  origin: boolean;
}

export async function ttsBlob(text: string, lang: string, csrf: string,
                              sid?: string, signal?: AbortSignal,
                              systemGenerated?: boolean,
                              msgId?: string,
                              claim?: VoiceClaim): Promise<Blob> {
  // `signal`: see ttsSegment — client-side abort on Stop/supersede; an
  // already-running server synthesis finishes on its own schedule.
  // `systemGenerated`: explicit trust flag (e.g. the first-boot welcome
  // greeting) — skips server-side summarization for trusted, pre-composed
  // system text. Must be set EXPLICITLY by a caller that means it; the
  // server no longer infers this from sid being absent (2026-07-29 — that
  // inference skipped summarization for ANY sid-less request, including a
  // real answer that simply didn't pass a session id).
  // ADR-0194 Phase 1: naming the session archives this audio into the session's
  // voice/ dir, so the turn keeps a replayable player. Callers without a chat
  // session (e.g. the first-boot greeting) omit it and get the old behaviour.
  const body = JSON.stringify({
    text, lang,
    ...(sid ? { sid } : {}),
    ...(systemGenerated ? { system_generated: true } : {}),
    // The chat message this audio belongs to (per-message "Voice summary"): the
    // server echoes it in the live "voice" event so the player lands on THAT
    // message, not on the newest turn.
    ...(sid && msgId ? { msg_id: msgId } : {}),
    // One owner per spoken turn summary: the turn this audio is for and whether THIS
    // client sent it. A refused client gets 204 and nothing is synthesised.
    ...(sid && claim ? { turn_id: claim.turnId, origin: claim.origin } : {}),
  });
  const post = (token: string) => fetch("/v1/console/voice/tts", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
    body,
    signal,
  });
  let res = await post(csrf);
  if (res.status === 403) {
    const errText = await res.clone().text();
    if (isCsrfError(res.status, errText)) {
      // The token this caller holds went stale (the session rotated it). Fetch
      // the current one ONCE and retry: without this every TTS call 403'd until
      // a page reload. One retry only - a server that refuses the fresh token
      // too is answered with that refusal, never a bypass.
      const fresh = await freshCsrfToken(signal);
      if (fresh && fresh !== csrf) res = await post(fresh);
    }
  }
  if (res.status === 204) {
    _lastTtsReason = res.headers.get("X-Corvin-Voice-Reason");
    return new Blob();
  }
  if (!res.ok) {
    const errText = await res.text();
    // Still refused: refresh the session so the next turn's TTS succeeds without
    // a manual page reload.
    if (isCsrfError(res.status, errText)) notifyCsrfError();
    throw new ApiError(res.status, errText);
  }
  _lastTtsReason = null;
  return res.blob();
}

/** The session's current CSRF token from /auth/whoami, or null. Also handed to the
 *  global fetch wrapper so the other raw-fetch callers stop sending the stale one. */
async function freshCsrfToken(signal?: AbortSignal): Promise<string | null> {
  try {
    const r = await fetch("/v1/console/auth/whoami", { credentials: "include", signal });
    if (!r.ok) return null;
    const j = (await r.json()) as { csrf_token?: unknown };
    const tok = typeof j.csrf_token === "string" && j.csrf_token ? j.csrf_token : null;
    if (tok) setCurrentCsrf(tok);
    return tok;
  } catch {
    return null;
  }
}

/**
 * Spoken recap of the WHOLE session (goal / method / current state) — not
 * one turn. Deliberately not idempotent: the server picks a fresh framing
 * angle and re-runs the summarizer on every call, so pressing this again
 * comes back worded differently, on purpose (user-requested: "immer
 * irgendein anderer Content").
 *
 * `null` = 204 = no audio (nothing to summarize yet, or TTS unavailable) —
 * same silent-degradation contract as every other voice endpoint.
 */
export async function sessionSummaryBlob(sid: string, lang: string,
                                         csrf: string,
                                         signal?: AbortSignal): Promise<Blob | null> {
  // `signal`: see ttsSegment — a recap runs summarizer + TTS server-side, the
  // single longest-held voice slot, so cancelling really must abort it.
  const res = await fetch("/v1/console/voice/session-summary", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify({ sid, lang }),
    signal,
  });
  if (res.status === 204) return null;
  if (!res.ok) {
    const t = await res.text();
    if (isCsrfError(res.status, t)) notifyCsrfError();
    throw new ApiError(res.status, t);
  }
  return res.blob();
}
