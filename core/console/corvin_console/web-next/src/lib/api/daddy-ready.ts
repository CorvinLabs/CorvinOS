/**
 * DaddyReady — client of /v1/console/daddy-ready (routes/daddy_ready_api.py).
 *
 * Every GET op is a read of the plugin's own JSON interface (`python -m daddy_ready api
 * <op>`, run as a subprocess by the console, never imported). The routes answer 404 while
 * the plugin is not installed + enabled for this tenant.
 */
import { api } from "@/lib/api/client";

const P = "/daddy-ready";

export interface DaddyReadySource {
  key: string;
  type: string;
  enabled: boolean;
  destinations: string[];
}

export interface DaddyReadyOverview {
  child_name: string | null;
  birth_date: string | null;
  age_months: number | null;
  user: string;
  counts: Record<string, number>;
  paused: boolean;
  length_minutes: number;
  language: string;
  episodes: number;
  sources: DaddyReadySource[];
  video_enabled: boolean;
  delivery_enabled: boolean;
  approvals: Record<string, unknown>;
  rejected: number;
}

export interface KbRow {
  id: string;
  type: string;
  captured_at: string | null;
  age_days: number | null;
  source_key: string | null;
  author: string | null;
  snippet: string;
}

export interface KbListResponse {
  total: number;
  offset: number;
  limit: number;
  items: KbRow[];
}

export interface EpisodeRow {
  day: string;
  has_brief: boolean;
  has_video: boolean;
  rendering: boolean;
  video_bytes: number | null;
  duration_s: number | null;
  method: string | null;
  steps: Record<string, string>;
}

export interface EpisodesResponse {
  episodes: EpisodeRow[];
  autoplay: boolean;
  engine: string;
  voice: string | null;
}

export interface SettingsResponse {
  config: Record<string, unknown>;
  blocks: Record<string, unknown>;
  destinations: string[];
  source_types: Record<string, unknown>;
  locked: string[];
  defaults: Record<string, unknown>;
  effective_data_dir: string;
}

export const getOverview = () => api<DaddyReadyOverview>(`${P}/api/overview`);

export const getEpisodes = () => api<EpisodesResponse>(`${P}/api/episodes`);

export const getKb = (opts: { type?: string; q?: string; limit?: number; offset?: number } = {}) => {
  const params = new URLSearchParams();
  if (opts.type) params.set("type", opts.type);
  if (opts.q) params.set("q", opts.q);
  if (opts.limit) params.set("limit", String(opts.limit));
  if (opts.offset) params.set("offset", String(opts.offset));
  const qs = params.toString();
  return api<KbListResponse>(`${P}/api/kb${qs ? `?${qs}` : ""}`);
};

export const getSettings = () => api<SettingsResponse>(`${P}/api/settings`);

export const saveSettings = (csrf: string, config: Record<string, unknown>) =>
  api<{ ok: boolean; backup: string }>(`${P}/api/settings-save`, { method: "POST", csrf, body: config });
