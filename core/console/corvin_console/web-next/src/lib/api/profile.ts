/**
 * api/profile — extracted from the former monolithic lib/api.ts.
 * Public surface is unchanged; re-exported via the ../api.ts barrel.
 */

import { getReauthToken } from "@/lib/reauth";
import { api } from "./client";

// ── Profile (Identity + Voice Audience) ────────────────────────────

export type AudienceLevel = "novice" | "intermediate" | "expert";
export type AudienceStyle = "concise" | "verbose" | "example-driven";
export type AudienceToggle = "on" | "off";

export interface IdentityFields {
  name?: string | null;
  display_language?: string | null;
  tone?: string | null;
  timezone?: string | null;
  default_persona?: string | null;
  voice_note_max_sentences?: number | null;
  custom_instructions?: string | null;
}

export interface AudienceFields {
  voice_audience_level?: AudienceLevel | null;
  voice_audience_jargon?: number | null;
  voice_audience_style?: AudienceStyle | null;
  voice_audience_background?: string | null;
  voice_audience_metaphors?: AudienceToggle | null;
  voice_audience_domains?: string[] | null;
  voice_audience_learning?: number | null;
  voice_audience_chat_render?: AudienceToggle | null;
  tts_voice?: string | null;
  tts_voice_de?: string | null;
  tts_voice_en?: string | null;
  /** TTS provider selection: "auto" | "openai" | "edge" | "piper" */
  tts_provider?: string | null;
}

/** Who set `identity.display_language` — `routes/profile.py::_project_current`.
 *  "operator": a pin (Settings → Profile, `/lang set`) — reply AND spoken language.
 *  "installer": the locale seed of the installer — a DEFAULT the user's own
 *  language overrides. "" when unset. Absent on a backend older than 2026-10-21,
 *  which treated every value as a pin. */
export type DisplayLanguageSource = "operator" | "installer" | "";

export interface ProfileSnapshot {
  identity: IdentityFields;
  audience: AudienceFields;
  extra: Record<string, unknown>;
  display_language_source?: DisplayLanguageSource;
}

export interface ProfileResponse {
  tenant_id: string;
  profile: ProfileSnapshot;
  preview_de: string;
  preview_en: string;
  system_block: string;
  schema: Record<string, unknown>;
}

export async function getProfile(signal?: AbortSignal): Promise<ProfileResponse> {
  return api<ProfileResponse>("/profile", { signal });
}

export async function putProfile(
  body: {
    identity?: IdentityFields | null;
    audience?: AudienceFields | null;
  },
  csrf: string,
): Promise<ProfileResponse> {
  return api<ProfileResponse>("/profile", {
    method: "PUT",
    csrf,
    body: { ...body, re_auth_token: getReauthToken() },
  });
}

export async function previewProfile(
  audience: AudienceFields,
  lang: string,
  csrf: string,
): Promise<{ ok: true; lang: string; block: string; empty: boolean }> {
  return api("/profile/preview", {
    method: "POST",
    csrf,
    body: { audience, lang },
  });
}

export async function resetProfile(
  csrf: string,
): Promise<{ ok: true; profile: ProfileSnapshot }> {
  return api("/profile/reset", {
    method: "POST",
    csrf,
    body: { re_auth_token: getReauthToken() },
  });
}

export async function testVoice(
  voice: string,
  lang: string,
  csrf: string,
): Promise<{ ok: true; voice: string; lang: string; audio_base64: string; mime_type: string }> {
  return api("/voice-test", {
    method: "POST",
    csrf,
    body: { voice, lang },
  });
}

// ── Voice provider status (ADR-0185 M4) ──────────────────────────────

export interface VoiceProviderStatus {
  ready: boolean;
  package_installed: boolean;
  model_present: boolean | null;
  key_configured: boolean | null;
  detail: string;
}

/** One provider's voice for the plan's language (server: tts_voice_table.py). */
export interface VoicePlanStep {
  provider: string;
  voice: string;
  model: string;
  accent_hint: boolean;
  /** true: a voice of this language; false: the provider has none (skipped); null: unknown. */
  native: boolean | null;
  ready: boolean;
}

/** Which voice speaks a language on this install, in chain order. */
export interface VoicePlan {
  lang: string;
  language: string;
  /** query · operator_pin · configured_default · last_resort */
  source: string;
  /** The provider expected to speak it; "" = none ready (the last resort applies). */
  speaks_with: string;
  steps: VoicePlanStep[];
  last_resort: string;
}

export interface VoiceStatusResponse {
  stt: Record<string, VoiceProviderStatus>;
  tts: Record<string, VoiceProviderStatus>;
  offline_voice?: OfflineVoiceStatus | null;
  /** Absent on a backend older than 2026-12-16. */
  voice_plan?: VoicePlan | null;
}

export async function getVoiceStatus(signal?: AbortSignal): Promise<VoiceStatusResponse> {
  return api<VoiceStatusResponse>("/voice/status", { signal });
}

// ── Offline voice (Piper) for the display language ───────────────────
// Changing the display language starts the download on the server; the
// Voice page polls this while it runs and offers a retry when it failed.

export type OfflineVoiceState =
  | "ready"
  | "queued"
  | "downloading"
  | "missing"
  | "failed"
  | "engine_missing"
  | "online_only"
  | "unavailable";

export interface OfflineVoiceStatus {
  lang: string;
  state: OfflineVoiceState;
  model?: string | null;
  done?: number | null;
  total?: number | null;
  error?: string | null;
}

export async function provisionVoice(
  lang: string | null,
  csrf: string,
): Promise<OfflineVoiceStatus> {
  return api("/voice/provision", { method: "POST", csrf, body: lang ? { lang } : {} });
}
