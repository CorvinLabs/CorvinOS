/**
 * Pure helpers for team members and attributed work on knowledge-base boards.
 * Kept out of the components so the encodings (who is shown for a change, how a week moves)
 * are unit-testable - a wrong label here would be invisible in a screenshot until a tenant hits it.
 */
import type { KbHistoryEntry, TeamMember } from "@/lib/api/task-tracking";

/** The board scope a KB card's team lives in: a project card carries `prj-<id>` (ADR-2316), else the tenant's board. */
export function kbScopeOf(labels: string[]): string | undefined {
  const prj = labels.find((l) => l.startsWith("prj-") && l.length > 4);
  return prj ? `project:${prj.slice(4)}` : undefined;
}

/** Members a card can be given: active and not erased, humans first, then by login. */
export function assignable(members: TeamMember[]): TeamMember[] {
  return members
    .filter((m) => m.active && !m.erased && m.github_login)
    .sort((a, b) => (a.kind === b.kind ? a.github_login.localeCompare(b.github_login) : a.kind === "human" ? -1 : 1));
}

/** The person an entry is attributed to: the member it was recorded for, else the raw actor. */
export function whoDid(h: KbHistoryEntry): string {
  const s = (v: unknown) => (typeof v === "string" && v ? v : null);   // a pulled KB may carry anything here
  return s(h.member_login) ?? s(h.member) ?? s(h.actor) ?? "unknown";
}

const one = (v: unknown): string => (typeof v === "string" || typeof v === "number" ? String(v) : "?");
const list = (v: unknown): string => (Array.isArray(v) ? (v.length ? v.map(one).join(", ") : "none") : v == null || v === "" ? "none" : one(v));

/** One line per KB history entry, e.g. "status: open → in_progress" or "assignee: none → octocat". */
export function historyText(h: KbHistoryEntry): string {
  if (typeof h.op !== "string" || !h.op) return "unknown change";
  switch (h.op) {
    case "new": return "created";
    case "transition": return `status: ${list(h.from)} → ${list(h.to)}`;
    case "assign":
      return `${h.field ?? "assignee"}: ${list(h.from_login ?? h.from)} → ${list(h.to_login ?? h.to)}`;
    default: return h.field ? `${h.field} changed` : h.op.replace(/_/g, " ");
  }
}

const WEEK_RE = /^(\d{4})-W(\d{2})$/;

/** Monday 00:00 UTC of an ISO week. */
export function isoWeekStart(week: string): Date | null {
  const m = WEEK_RE.exec(week);
  if (!m) return null;
  const year = Number(m[1]);
  const w = Number(m[2]);
  const jan4 = new Date(Date.UTC(year, 0, 4));
  const day = (jan4.getUTCDay() + 6) % 7;                   // Monday = 0
  const start = new Date(jan4.getTime() - day * 86_400_000 + (w - 1) * 7 * 86_400_000);
  return isoWeek(start) === week ? start : null;           // rejects W53 in a 52-week year
}

/** The ISO week label (YYYY-Www, UTC) of a date. */
export function isoWeek(d: Date): string {
  const t = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
  const day = (t.getUTCDay() + 6) % 7;
  t.setUTCDate(t.getUTCDate() - day + 3);                    // the week's Thursday decides the year
  const firstThu = new Date(Date.UTC(t.getUTCFullYear(), 0, 4));
  const w = 1 + Math.round(((t.getTime() - firstThu.getTime()) / 86_400_000 - 3 + ((firstThu.getUTCDay() + 6) % 7)) / 7);
  return `${t.getUTCFullYear()}-W${String(w).padStart(2, "0")}`;
}

/** The week `delta` weeks after `week` (negative: before). */
export function shiftWeek(week: string, delta: number): string {
  const s = isoWeekStart(week);
  if (!s) return week;
  return isoWeek(new Date(s.getTime() + delta * 7 * 86_400_000));
}
