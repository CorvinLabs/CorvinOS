/** Pure helpers of the Child Safety page (kept out of the component so they are unit-tested). */
import type { Access, Day, Schedule } from "./api/child-safety";
import { TEXT, type Lang } from "./child-safety-text";

export const DAYS: Day[] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
export const DAY_LABEL: Record<Day, string> = {
  mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday",
};
export const MIN_PASSWORD = 8;
export const MAX_WINDOWS = 6;

export function emptySchedule(): Schedule {
  return { mon: [], tue: [], wed: [], thu: [], fri: [], sat: [], sun: [] };
}

export function toMinutes(hhmm: string): number | null {
  const m = /^(\d{1,2}):(\d{2})$/.exec(hhmm);
  if (!m) return null;
  const h = Number(m[1]);
  const mi = Number(m[2]);
  if (mi > 59 || h > 24 || (h === 24 && mi !== 0)) return null;
  return h * 60 + mi;
}

/** The first problem in a schedule, or null. Mirrors the server (`core/child_safety/state.py`), which is the authority. */
export function scheduleProblem(s: Schedule, lang: Lang = "en"): string | null {
  const T = TEXT[lang];
  for (const day of DAYS) {
    const dl = T.days[day];
    const wins = s[day] ?? [];
    if (wins.length > MAX_WINDOWS) return T.sched.atMost(dl, MAX_WINDOWS);
    const spans: [number, number][] = [];
    for (const [a, b] of wins) {
      const x = toMinutes(a);
      const y = toMinutes(b);
      if (x === null || y === null) return T.sched.hhmm(dl);
      if (x >= y) return T.sched.order(dl);
      spans.push([x, y]);
    }
    spans.sort((p, q) => p[0] - q[0]);
    for (let i = 1; i < spans.length; i++) {
      if (spans[i][0] < spans[i - 1][1]) return T.sched.overlap(dl);
    }
  }
  return null;
}

export function passwordProblem(pw: string, confirm?: string, lang: Lang = "en"): string | null {
  const T = TEXT[lang].pw;
  if (pw.length < MIN_PASSWORD) return T.short(MIN_PASSWORD);
  if (new Set(pw).size < 4) return T.simple;
  if (confirm !== undefined && pw !== confirm) return T.mismatch;
  return null;
}

export function accessText(a: Access, lang: Lang = "en"): string {
  const T = TEXT[lang].access;
  const until = a.until ? new Date(a.until * 1000).toLocaleString() : null;
  switch (a.reason) {
    case "protection_off": return T.protection_off;
    case "parent_unlocked": return T.parentUnlocked(until ?? "");
    case "parent_locked": return T.parentLocked(until ?? "");
    case "in_window": return T.in_window;
    case "outside_window": return T.outside_window;
    default: return a.allowed ? T.open_default : T.closed_default;
  }
}

export function countdown(seconds: number, lang: Lang = "en"): string {
  const T = TEXT[lang];
  if (seconds <= 0) return `0 ${T.secShort}`;
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return m > 0 ? `${m} ${T.minShort} ${s} ${T.secShort}` : `${s} ${T.secShort}`;
}

export function targetLabel(kind: string, target: string, lang: Lang = "en"): string {
  return TEXT[lang].target[target] ?? `${kind}: ${target}`;
}

/** Copy a schedule's windows from one day to the given others. */
export function copyDay(s: Schedule, from: Day, to: Day[]): Schedule {
  const next = { ...s };
  for (const d of to) next[d] = s[from].map(([a, b]) => [a, b] as [string, string]);
  return next;
}
