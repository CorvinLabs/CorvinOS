/** Pure helpers of the Child Safety page (kept out of the component so they are unit-tested). */
import type { Access, Day, Schedule } from "./api/child-safety";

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
export function scheduleProblem(s: Schedule): string | null {
  for (const day of DAYS) {
    const wins = s[day] ?? [];
    if (wins.length > MAX_WINDOWS) return `${DAY_LABEL[day]}: at most ${MAX_WINDOWS} windows`;
    const spans: [number, number][] = [];
    for (const [a, b] of wins) {
      const x = toMinutes(a);
      const y = toMinutes(b);
      if (x === null || y === null) return `${DAY_LABEL[day]}: enter times as HH:MM`;
      if (x >= y) return `${DAY_LABEL[day]}: the start must be before the end`;
      spans.push([x, y]);
    }
    spans.sort((p, q) => p[0] - q[0]);
    for (let i = 1; i < spans.length; i++) {
      if (spans[i][0] < spans[i - 1][1]) return `${DAY_LABEL[day]}: windows overlap`;
    }
  }
  return null;
}

export function passwordProblem(pw: string, confirm?: string): string | null {
  if (pw.length < MIN_PASSWORD) return `At least ${MIN_PASSWORD} characters`;
  if (new Set(pw).size < 4) return "Too simple";
  if (confirm !== undefined && pw !== confirm) return "The passwords do not match";
  return null;
}

export function accessText(a: Access): string {
  const until = a.until ? new Date(a.until * 1000).toLocaleString() : null;
  switch (a.reason) {
    case "protection_off": return "Protection is off";
    case "parent_unlocked": return `Open - released by a parent${until ? ` until ${until}` : ""}`;
    case "parent_locked": return `Locked by a parent${until ? ` until ${until}` : " until a parent unlocks"}`;
    case "in_window": return "Open - inside the allowed time";
    case "outside_window": return "Closed - outside the allowed time";
    default: return a.allowed ? "Open - no time limits set" : "Closed";
  }
}

export function countdown(seconds: number): string {
  if (seconds <= 0) return "0 s";
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return m > 0 ? `${m} min ${s} s` : `${s} s`;
}

export function targetLabel(kind: string, target: string): string {
  const names: Record<string, string> = {
    web: "Internet and browser", shell: "Commands (shell)", fs_write: "Writing files", forge: "Creating tools",
    send: "Sending messages to other systems", datasource: "Databases", orchestration: "Automated workflows",
    other: "Other tools", personal_data: "Sharing personal data", secret: "Passwords and card numbers",
    scam_payment: "Payment requests", access: "Usage time",
  };
  return names[target] ?? `${kind}: ${target}`;
}

/** Copy a schedule's windows from one day to the given others. */
export function copyDay(s: Schedule, from: Day, to: Day[]): Schedule {
  const next = { ...s };
  for (const d of to) next[d] = s[from].map(([a, b]) => [a, b] as [string, string]);
  return next;
}
