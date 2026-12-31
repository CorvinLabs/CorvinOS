/** Client of `/v1/console/child-safety` (Marketplace plugin `child_safety`). */
import { api } from "./client";

export type Profile = "novice" | "teen_10_15" | "child_6_9";
export type Day = "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun";
export type Schedule = Record<Day, [string, string][]>;

export interface Access {
  allowed: boolean;
  reason: "protection_off" | "parent_unlocked" | "parent_locked" | "in_window" | "outside_window" | "no_schedule";
  until?: number | null;
}
export interface Status {
  configured: boolean;
  enabled: boolean;
  profile: Profile;
  timezone: string;
  schedule: Schedule;
  lock: { mode: "none" | "locked" | "unlocked"; until: number | null };
  access: Access;
  login_locked_s: number;
  profiles: Profile[];
  days: Day[];
  has_children?: boolean;
  pin_locked_s?: number;
  active_child?: { name: string; profile: Profile; until: number } | null;
}
export interface BlockedRequest { id: string; ts: number; kind: "tool_class" | "category" | "access"; target: string; rule_id: string; profile: string; hits_24h?: number; child_name?: string }
export interface Grant { id: string; kind: string; target: string; until: number }
export interface Requests { requests: BlockedRequest[]; grants: Grant[] }

const P = "/child-safety";
const ph = (token: string) => ({ "X-Parent-Token": token });

export const getStatus = () => api<Status>(`${P}/status`);
export const setup = (password: string, profile: Profile, csrf: string) =>
  api<{ recovery_code: string; parent_token: string; status: Status }>(`${P}/setup`, {
    method: "POST", csrf, body: { password, profile },
  });
export const login = (password: string, csrf: string) =>
  api<{ parent_token: string }>(`${P}/login`, { method: "POST", csrf, body: { password } });
export const logout = (token: string, csrf: string) =>
  api<{ ok: boolean }>(`${P}/logout`, { method: "POST", csrf, headers: ph(token) });
export const recover = (recovery_code: string, new_password: string, csrf: string) =>
  api<{ recovery_code: string; parent_token: string }>(`${P}/recover`, {
    method: "POST", csrf, body: { recovery_code, new_password },
  });
export const putConfig = (
  cfg: Partial<{ profile: Profile; schedule: Schedule; timezone: string; enabled: boolean }>, token: string, csrf: string,
) => api<Status>(`${P}/config`, { method: "PUT", csrf, headers: ph(token), body: cfg });
export const setAccess = (action: "lock" | "unlock" | "clear", minutes: number | null, token: string, csrf: string) =>
  api<Status>(`${P}/access`, { method: "POST", csrf, headers: ph(token), body: { action, minutes } });
export const getRequests = (token: string) => api<Requests>(`${P}/requests`, { headers: ph(token) });
export const approve = (id: string, minutes: number, token: string, csrf: string) =>
  api<Requests>(`${P}/requests/${encodeURIComponent(id)}/approve`, {
    method: "POST", csrf, headers: ph(token), body: { minutes },
  });
export const deny = (id: string, token: string, csrf: string) =>
  api<Requests>(`${P}/requests/${encodeURIComponent(id)}/deny`, { method: "POST", csrf, headers: ph(token) });
export const revokeGrant = (id: string, token: string, csrf: string) =>
  api<Requests>(`${P}/grants/${encodeURIComponent(id)}`, { method: "DELETE", csrf, headers: ph(token) });
export const changePassword = (old_password: string, new_password: string, token: string, csrf: string) =>
  api<{ ok: boolean }>(`${P}/password`, {
    method: "POST", csrf, headers: ph(token), body: { old_password, new_password },
  });

export type NotifyChannel = "in_app" | "email" | "telegram" | "discord" | "whatsapp" | "slack" | "signal" | "teams";
export interface Notify {
  enabled: boolean;
  contact_name: string;
  channel: NotifyChannel;
  address: string;
  detail: "type" | "details";
  triggers: { self_harm: boolean; grooming: boolean; repeated: boolean };
  repeat_threshold: number;
  language: "en" | "de";
  /** `bridge`: this install has that bridge connected; `not_connected`: the choice is stored but nothing can send. */
  delivery: "in_app" | "bridge" | "not_connected";
}
export interface Incident {
  id: string; ts: number; target: string; reason: "self_harm" | "grooming" | "repeated";
  kind?: string; rule_id?: string; profile?: string; child_name?: string;
}
export interface Incidents { enabled: boolean; detail?: string; contact_name?: string; channel?: string; incidents: Incident[] }
export const getNotify = (token: string) => api<Notify>(`${P}/notify`, { headers: ph(token) });
export const putNotify = (n: Partial<Notify>, token: string, csrf: string) =>
  api<Notify>(`${P}/notify`, { method: "PUT", csrf, headers: ph(token), body: n });
export const getChannels = (token: string) =>
  api<{ channels: { channel: NotifyChannel; connected: boolean }[] }>(`${P}/channels`, { headers: ph(token) });
export const getIncidents = (token: string) => api<Incidents>(`${P}/incidents`, { headers: ph(token) });

export interface Child { id: string; name: string; profile: Profile; schedule: Schedule; timezone: string; active: boolean }
export interface ChildList { children: Child[]; max: number }
export const enterChild = (pin: string, csrf: string) => api<Status>(`${P}/child/enter`, { method: "POST", csrf, body: { pin } });
export const leaveChild = (csrf: string) => api<Status>(`${P}/child/leave`, { method: "POST", csrf });
export const getChildren = (token: string) => api<ChildList>(`${P}/children`, { headers: ph(token) });
export const addChild = (name: string, profile: Profile, token: string, csrf: string) =>
  api<{ id: string; name: string; pin: string }>(`${P}/children`, { method: "POST", csrf, headers: ph(token), body: { name, profile } });
export const updateChild = (
  id: string, body: Partial<{ name: string; profile: Profile; schedule: Schedule; timezone: string }>, token: string, csrf: string,
) => api<ChildList>(`${P}/children/${encodeURIComponent(id)}`, { method: "PUT", csrf, headers: ph(token), body });
export const removeChild = (id: string, token: string, csrf: string) =>
  api<ChildList>(`${P}/children/${encodeURIComponent(id)}`, { method: "DELETE", csrf, headers: ph(token) });
export const revealPin = (id: string, token: string, csrf: string) =>
  api<{ pin: string }>(`${P}/children/${encodeURIComponent(id)}/pin/reveal`, { method: "POST", csrf, headers: ph(token) });
export const setPin = (id: string, pin: string | null, token: string, csrf: string) =>
  api<{ pin: string }>(`${P}/children/${encodeURIComponent(id)}/pin`, { method: "PUT", csrf, headers: ph(token), body: pin ? { pin } : {} });
