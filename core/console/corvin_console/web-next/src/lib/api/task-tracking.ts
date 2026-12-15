/**
 * Task-Tracking SSOT API — routes/task_tracking.py (core/task_tracking/).
 *
 * Rollups (progress, counts, overdue) and evidence are derived server-side on
 * every read; the client only groups, filters and lays them out.
 */
import { api } from "./client";

export type ItemKind = "initiative" | "epic" | "story" | "task" | "subtask" | "issue" | "proposal";
export type ItemStatus = "open" | "in_progress" | "blocked" | "complete" | "archived";
export type Priority = "critical" | "high" | "medium" | "low";
export type ApprovalState = "none" | "suggested" | "pending" | "approved" | "rejected";

export interface Evidence {
  state: "ok" | "partial" | "failing" | "unverified";
  at: string | null;
  age_s: number | null;
  stale: boolean;
  passed: number;
  failed: number;
  errors: number;
  skipped: number;
  paths_present: number;
  paths_total: number;
  missing_paths: string[];
  summary: string;
  score_pct: number | null;
}

export interface Rollup {
  progress: number | null;
  descendants: number;
  counts: Partial<Record<ItemStatus, number>>;
  overdue: number;
}

export interface Item {
  id: string;
  kind: ItemKind;
  parent_id: string | null;
  title: string;
  description: string | null;
  status: ItemStatus;
  status_reason: string | null;
  status_changed_at: string | null;
  priority: Priority;
  owner: string | null;
  assignee: string | null;
  start_at: string | null;
  deadline: string | null;
  progress: number | null;
  work_estimate: number | null;
  work_actual: number | null;
  target_milestone: string | null;
  category: string | null;
  labels: string[];
  approval_state: ApprovalState;
  external_ref: string | null;
  sort_key: number;
  created_at: string;
  created_by: string;
  updated_at: string;
  completed_at: string | null;
  deleted_at: string | null;
  version: number;
  // derived
  overdue: boolean;
  depends_on: string[];
  waiting_on: string[];
  child_ids: string[];
  run_count: number;
  /** Linked runs still active (running / paused / queued / scheduled) — derived per read. */
  live_runs?: number;
  /** Of those, running right now. */
  running_runs?: number;
  /** Up to three "Agent session: <title>" labels of the active linked runs. */
  live_run_titles?: string[];
  rollup: Rollup | null;
  evidence: Evidence | null;
  claim_conflict: boolean;
}

export interface Summary {
  open: number;
  in_progress: number;
  blocked: number;
  complete: number;
  archived: number;
  total: number;
  overdue: number;
  approvals_pending: number;
  done_7d: number;
  initiatives_active: number;
}

export interface ItemList {
  server_time: string;
  items: Item[];
  summary: Summary;
  import_available: boolean;
}

export type ItemBrief = Pick<Item, "id" | "kind" | "title" | "status" | "priority" | "deadline" | "overdue"
  | "deleted_at" | "category" | "approval_state">;

export interface LinkedRun {
  run_type: string;
  run_ref: string;
  linked_at: string;
  linked_by: string;
  found?: boolean;
  title?: string | null;
  status?: string | null;
  type_label?: string;
  started_at?: string | null;
  ended_at?: string | null;
}

export interface HistoryEntry {
  event_id: string;
  event_type: string;
  ts: string;
  actor: string;
  delta: Record<string, unknown>;
  chain_hash: string | null;
}

export interface ItemDetail {
  server_time: string;
  item: Item;
  ancestors: ItemBrief[];
  children: (ItemBrief & { rollup: Rollup | null })[];
  depends_on: (ItemBrief & { dep_type: string })[];
  required_by: (ItemBrief & { dep_type: string })[];
  runs: LinkedRun[];
  history: HistoryEntry[];
}

export interface ItemCreateBody {
  kind: ItemKind;
  title: string;
  parent_id?: string | null;
  status?: ItemStatus;
  priority?: Priority;
  assignee?: string | null;
  deadline?: string | null;
  start_at?: string | null;
  description?: string | null;
  category?: string | null;
  approval_state?: ApprovalState;
}

export type ItemPatchBody = Partial<Omit<ItemCreateBody, "kind" | "title">> & {
  version: number;
  kind?: ItemKind;
  title?: string;
  progress?: number | null;
  status_reason?: string | null;
  work_estimate?: number | null;
  work_actual?: number | null;
};

const BASE = "/task-tracking";
const POLL_TIMEOUT_MS = 8_000;

/** `scope`: "bound" (the tenant's own items only) or "project:<id>"; omitted = every item (ADR-2316). */
export function getTaskItems(signal?: AbortSignal, includeDeleted = false, scope?: string): Promise<ItemList> {
  const q = new URLSearchParams();
  if (includeDeleted) q.set("include_deleted", "true");
  if (scope) q.set("scope", scope);
  const qs = q.toString();
  return api<ItemList>(`${BASE}/items${qs ? `?${qs}` : ""}`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function getTaskItem(id: string, signal?: AbortSignal): Promise<ItemDetail> {
  return api<ItemDetail>(`${BASE}/items/${encodeURIComponent(id)}`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

/** `scope`: the board the item is made on - `project:<id>` writes it into that project's knowledge base (REVIEW-0083 N32). */
export function createTaskItem(body: ItemCreateBody, csrf: string, scope?: string): Promise<Item> {
  return api<Item>(`${BASE}/items${scope ? `?scope=${encodeURIComponent(scope)}` : ""}`, { method: "POST", body, csrf });
}

export function patchTaskItem(id: string, body: ItemPatchBody, csrf: string): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}`, { method: "PATCH", body, csrf });
}

/** A board move of a knowledge-base item: the KB state machine decides, the card follows. */
export function kbTransition(id: string, to: ItemStatus, csrf: string,
  extra: { reason?: string; dod?: string } = {}): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}/kb-transition`,
    { method: "POST", body: { to, ...extra }, csrf });
}

/** What waits for a human in the knowledge base (`kb queue`): escalated reviews, human-required
 *  decisions and incidents (escalated tasks), oldest first. */
export interface KbHumanQueueItem {
  id: string;
  uid: string;
  kind: "decision" | "review" | "incident";
  title: string;
  since: string;
  hours: number;
}

export interface KbHumanQueue {
  queue: KbHumanQueueItem[];
  max_age_hours: number;
  /** Autonomous building (A2) is paused because the oldest item waited longer than the limit. */
  paused: boolean;
}

export interface KbProjectionStatus {
  enabled: boolean;
  human_queue?: KbHumanQueue | null;
  state: "ok" | "blocked" | "held" | "diverged" | "error" | "off" | "idle";
  /** Set with state "off": "enable_plugin" = the Knowledge Graph plugin is installed but not enabled. */
  hint?: "enable_plugin";
  reason?: string;
  pending_uncommitted?: string[];
  sha?: string;
  blocking?: number;
  failing?: Record<string, number>;
  error?: string;
  items?: number;
  drift_total?: number;
  checked_at?: number;
  /** One projection state per project knowledge base (ADR-2316), keyed by project id. */
  projects?: Record<string, { state?: string; error?: string; reason?: string; graph_error?: string }>;
}

export function getKbStatus(signal?: AbortSignal): Promise<KbProjectionStatus> {
  return api<KbProjectionStatus>(`${BASE}/kb/status`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function deleteTaskItem(id: string, csrf: string): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}/delete`, { method: "POST", csrf });
}

export function restoreTaskItem(id: string, csrf: string): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}/restore`, { method: "POST", csrf });
}

export function decideTaskItem(id: string, decision: "pending" | "approved" | "rejected", version: number,
  csrf: string): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}/decision`,
    { method: "POST", body: { decision, version }, csrf });
}

export function addTaskDependency(id: string, dependsOnId: string, csrf: string): Promise<{ ok: boolean }> {
  return api(`${BASE}/items/${encodeURIComponent(id)}/dependencies`,
    { method: "POST", body: { depends_on_id: dependsOnId, dep_type: "depends_on" }, csrf });
}

export function removeTaskDependency(id: string, dependsOnId: string, csrf: string): Promise<{ ok: boolean }> {
  return api(`${BASE}/items/${encodeURIComponent(id)}/dependencies/${encodeURIComponent(dependsOnId)}`,
    { method: "DELETE", csrf });
}

export function linkTaskRun(id: string, runType: string, runRef: string, csrf: string): Promise<{ ok: boolean }> {
  return api(`${BASE}/items/${encodeURIComponent(id)}/runs`,
    { method: "POST", body: { run_type: runType, run_ref: runRef }, csrf });
}

export function unlinkTaskRun(id: string, runType: string, runRef: string, csrf: string): Promise<{ ok: boolean }> {
  const q = new URLSearchParams({ run_type: runType, run_ref: runRef });
  return api(`${BASE}/items/${encodeURIComponent(id)}/runs?${q}`, { method: "DELETE", csrf });
}

export function importInitiatives(csrf: string): Promise<{ inserted: number; skipped: number; planned: number }> {
  return api(`${BASE}/import`, { method: "POST", csrf });
}

// ── Team members and attributed work on knowledge-base boards ────────────────
// The knowledge base is the one writer: members live in its register, a KB card
// stores the member id, the board shows the GitHub login (or "former member").

export interface TeamMember {
  member_id: string;
  github_login: string;
  display_name: string;
  kind: "human" | "agent";
  verified: boolean;
  active: boolean;
  erased: boolean;
  added: string;
}

export interface TeamMembers {
  members: TeamMember[];
  error: string | null;
  /** The member this console's operator proved to be (GitHub verification), or null. */
  me: string | null;
}

export interface KbHistoryEntry {
  ts: string;
  op: string;
  actor?: string;
  member?: string;
  member_login?: string;
  via?: string;
  field?: string;
  from?: unknown;
  to?: unknown;
  from_login?: string | string[] | null;
  to_login?: string | string[] | null;
  reason_len?: number;
}

export interface KbWeekPerson {
  member_id: string | null;
  login: string;
  in_progress: { id: string; title: string }[];
  done: { id: string; title: string }[];
}

export interface KbWeek {
  week: string;
  start: string;
  end: string;
  people: KbWeekPerson[];
}

const scopeQs = (scope?: string, extra: Record<string, string> = {}) => {
  const q = new URLSearchParams(extra);
  if (scope) q.set("scope", scope);
  const s = q.toString();
  return s ? `?${s}` : "";
};

/** Set (member id or login), clear ("") or keep (undefined) a KB card's assignee; optionally replace its collaborators. */
export function kbAssign(id: string, body: { assignee?: string; collaborators?: string[] }, csrf: string): Promise<Item> {
  return api<Item>(`${BASE}/items/${encodeURIComponent(id)}/kb-assign`, { method: "POST", body, csrf });
}

export interface KbBody {
  id: string | null; type: string | null; title: string | null; status: string | null; path: string;
  body: string; truncated: boolean;
  links: { rel: string; to: string }[]; backlinks: string[]; children: string[];
}

/** The full description of a KB card (initiative, epic or task): the Markdown body of its knowledge-base file. */
export function getKbBody(id: string, signal?: AbortSignal): Promise<KbBody> {
  return api<KbBody>(`${BASE}/items/${encodeURIComponent(id)}/kb-body`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function getKbHistory(id: string, signal?: AbortSignal): Promise<{ history: KbHistoryEntry[] }> {
  return api<{ history: KbHistoryEntry[] }>(`${BASE}/items/${encodeURIComponent(id)}/kb-history`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function getKbWeek(week: string | undefined, scope?: string, signal?: AbortSignal): Promise<KbWeek> {
  return api<KbWeek>(`${BASE}/kb/week${scopeQs(scope, week ? { week } : {})}`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function getTeamMembers(scope?: string, signal?: AbortSignal): Promise<TeamMembers> {
  return api<TeamMembers>(`${BASE}/team/members${scopeQs(scope)}`, { signal, timeoutMs: POLL_TIMEOUT_MS });
}

export function addTeamMember(body: { login: string; name?: string; kind?: "human" | "agent" }, csrf: string,
  scope?: string): Promise<{ member_id: string }> {
  return api<{ member_id: string }>(`${BASE}/team/members${scopeQs(scope)}`, { method: "POST", body, csrf });
}

/** Proves with a GitHub token (sent once, never stored) that the operator IS this member. */
export function verifyTeamMember(memberId: string, token: string, csrf: string, scope?: string): Promise<{ member_id: string; verified: boolean; me: string }> {
  return api(`${BASE}/team/members/${encodeURIComponent(memberId)}/verify${scopeQs(scope)}`, { method: "POST", body: { token }, csrf });
}

export function changeTeamMember(memberId: string, change: "unverify" | "deactivate" | "activate" | "erase", csrf: string,
  scope?: string): Promise<{ member_id: string; changed: boolean }> {
  return api(`${BASE}/team/members/${encodeURIComponent(memberId)}/${change}${scopeQs(scope)}`, { method: "POST", csrf });
}
