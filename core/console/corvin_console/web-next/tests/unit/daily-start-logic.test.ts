import { describe, expect, it } from "vitest";
import {
  browserTimeZone, entryDue, formatDue, groupEntries, mirrorNote, needsZoneFix, replyLang, retryOutcome, serverTimeZone, showRetry,
  utcOffset, type Entry,
} from "@/lib/api/daily-start";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { videoErrorText } from "@/components/chat/ChatVideo";

const e = (over: Partial<Entry>): Entry => ({
  id: "e_1", kind: "note", title: "x", due: null, done: false, example: false, source: "panel",
  created_at: "2026-12-05T07:00+01:00", ...over,
});

describe("Daily Start panel logic", () => {
  it("groups by kind and sorts reminders by due time, undated last", () => {
    const g = groupEntries([
      e({ id: "a", kind: "reminder", due: "2026-12-06T09:00+01:00" }),
      e({ id: "b", kind: "reminder", due: null }),
      e({ id: "c", kind: "reminder", due: "2026-12-05T15:00+01:00" }),
      e({ id: "d", kind: "shopping" }),
    ]);
    expect(g.reminder.map((x) => x.id)).toEqual(["c", "a", "b"]);
    expect(g.shopping).toHaveLength(1);
    expect(g.goal).toHaveLength(0);
  });

  it("formats a due time relative to now in the given zone", () => {
    const now = new Date("2026-12-05T07:30:00+01:00");
    expect(formatDue("2026-12-06T09:00+01:00", now, "Europe/Berlin")).toBe("Tomorrow 09:00");
    expect(formatDue("2026-12-05T15:00+01:00", now, "Europe/Berlin")).toBe("Today 15:00");
    expect(formatDue("2026-12-11T09:00+01:00", now, "Europe/Berlin")).toBe("Fri, Dec 11 09:00");
    expect(formatDue(null, now)).toBe("");
    expect(formatDue("not a date", now)).toBe("");
  });

  it("shows a floating example at its wall-clock hour and asks to fix it in the browser's zone (R3-B5)", () => {
    const now = new Date("2026-12-05T07:30:00+01:00");
    // seeded on a UTC server without a zone: "15:00" meant where the person is - never "Today 16:00" in Berlin
    const floating = e({ kind: "reminder", due: "2026-12-05T15:00+00:00", floating: true });
    expect(entryDue(floating, now, "Europe/Berlin")).toBe("15:00, your time");
    expect(entryDue({ ...floating, floating: false }, now, "Europe/Berlin")).toBe("Today 16:00");
    expect(entryDue(e({ kind: "reminder", due: "2026-12-05T15:00+01:00" }), now, "Europe/Berlin")).toBe("Today 15:00");
    expect(needsZoneFix({ floating: 1 }, "Europe/Berlin")).toBe(true);
    expect(needsZoneFix({ floating: 1 }, undefined)).toBe(false);
    expect(needsZoneFix({ floating: 0 }, "Europe/Berlin")).toBe(false);
    expect(needsZoneFix({}, "Europe/Berlin")).toBe(false);
  });

  it("the panel sends the browser's zone when examples float", () => {
    const page = readFileSync(resolve(__dirname, "../../src/pages/daily-start.tsx"), "utf8");
    expect(page).toMatch(/needsZoneFix\(state\.data, serverTz\)/);
    // the load effect itself (the retry button also passes the zone, so the plain call would prove nothing)
    expect(page).toMatch(/zoneFixSent\.current = true;\s*syncMirrors\(csrf, serverTz\)\.then\(\(r\) => put\(r\.state\)\)/);
    expect(page).toMatch(/entryDue\(e, new Date\(\), tz\)/);
  });

  it("never claims a mirror that is not there", () => {
    const base = { kb_project: "daily-start", owed: 0 };
    expect(mirrorNote({ ...base, kb_target: null, kb: {}, talk_sid: null })).toContain("no Daily Start project yet");
    expect(mirrorNote({ ...base, kb_target: "project:daily-start", kb: { ok: 3 }, talk_sid: "s" })).toBe(
      "Tasks board: mirrored to project “daily-start” · Chats: conversation “Daily Start”");
    expect(mirrorNote({ ...base, kb_target: "project:daily-start", kb: { ok: 1, failed: 2 }, owed: 2, talk_sid: null }))
      .toContain("2 entries still to be written");
  });

  it("counts entries kept without a project and says how to get one (B5, B7)", () => {
    const note = mirrorNote({ kb_project: "daily-start", kb_target: null, kb: { unavailable: 2 }, owed: 2, talk_sid: null });
    expect(note).toContain("2 entries are kept in Daily Start only");
    expect(note).toContain("Set up Daily Start for me");
    expect(note).not.toContain("mirrored");
    // the target appeared, the kept ones are not written yet: never "mirrored"
    const after = mirrorNote({ kb_project: "daily-start", kb_target: "project:daily-start", kb: { ok: 1, unavailable: 2 },
      owed: 2, talk_sid: "s" });
    expect(after).toContain("2 entries still to be written");
    expect(after).not.toContain("Tasks board: mirrored");
  });

  it("offers Retry only when something is owed and a target exists (B14)", () => {
    expect(showRetry({ owed: 0, kb_target: "project:daily-start" })).toBe(false);
    expect(showRetry({ owed: 2, kb_target: "project:daily-start" })).toBe(true);
    expect(showRetry({ owed: 2, kb_target: null })).toBe(false);
    expect(showRetry({ owed: 1, kb_target: null, owed_status: 1 })).toBe(true);    // a change owed in an earlier project
  });

  it("tells entries still to write apart from status changes in an earlier project (R2-B3)", () => {
    const base = { kb_project: "daily-start", kb_target: "project:daily-start", talk_sid: "s" };
    const st = mirrorNote({ ...base, kb: { ok: 2 }, owed: 1, owed_new: 0, owed_status: 1, owed_status_where: ["project:old"] });
    expect(st).toContain("1 status change still to be made in project “old”");
    expect(st).not.toContain("still to be written");
    const both = mirrorNote({ ...base, kb: { ok: 1, failed: 1 }, owed: 3, owed_new: 1, owed_status: 2,
      owed_status_where: ["project:daily-start"] });
    expect(both).toContain("1 entry still to be written to project “daily-start”");
    expect(both).toContain("2 status changes still to be made in project “daily-start”");
    const gone = mirrorNote({ ...base, kb: { ok: 1 }, owed: 0, owed_new: 0, owed_status: 0, status_detached: 1 });
    expect(gone).toContain("1 entry marked done here could not be marked done on the Tasks board");
    expect(gone).not.toContain("still to be");
    // without a target the kept entries and an earlier project's pending changes are both named
    const none = mirrorNote({ kb_project: "daily-start", kb_target: null, kb: { unavailable: 1, ok: 1 }, owed: 2, owed_new: 1,
      owed_status: 1, owed_status_where: ["project:old"], talk_sid: null });
    expect(none).toContain("no Daily Start project yet");
    expect(none).toContain("1 status change still to be made in project “old”");
  });

  it("says what a Retry did when the server was busy or has more to do (R2-12)", () => {
    expect(retryOutcome({ busy: true, more_owed: false })).toMatch(/busy, try again in a moment/);
    expect(retryOutcome({ busy: false, more_owed: true })).toMatch(/more is still to be written/);
    expect(retryOutcome({ busy: false, more_owed: false })).toBeNull();
    expect(retryOutcome({})).toBeNull();
  });

  it("the panel shows the Retry outcome and seeds examples in the browser's zone (R2-12, R2-B10)", () => {
    const page = readFileSync(resolve(__dirname, "../../src/pages/daily-start.tsx"), "utf8");
    expect(page).toContain("retryOutcome(");
    expect(page).toContain("seedExamples(csrf, serverTz)");
  });

  it("drops 'Etc/Unknown' and sends the UTC offset instead (R5-3)", () => {
    expect(browserTimeZone("Europe/Berlin")).toBe("Europe/Berlin");
    expect(browserTimeZone("Etc/Unknown")).toBeUndefined();
    expect(serverTimeZone("Etc/Unknown", -60)).toBe("+01:00");      // Berlin in winter: 60 minutes EAST of UTC
    expect(serverTimeZone("Etc/Unknown", 420)).toBe("-07:00");      // Los Angeles in summer
    expect(serverTimeZone("Etc/Unknown", -330)).toBe("+05:30");
    expect(serverTimeZone("America/Los_Angeles", 480)).toBe("America/Los_Angeles");
    expect(utcOffset(0)).toBe("+00:00");
    const page = readFileSync(resolve(__dirname, "../../src/pages/daily-start.tsx"), "utf8");
    for (const call of ["sendCommand(csrf, vars.t, vars.via, lang, serverTz)", "syncMirrors(csrf, serverTz)",
      "getOverview(lang, serverTz)"]) {
      expect(page).toContain(call);
    }
    expect(page).toContain("entryDue(e, new Date(), tz)");          // display: the browser's own clock
  });

  it("the panel's visible text is English (C5)", () => {
    const page = readFileSync(resolve(__dirname, "../../src/pages/daily-start.tsx"), "utf8");
    for (const german of ["Erinnere", "morgen um", "Zahnarzt", "Einkauf", "Notiz"]) {
      expect(page.includes(german), german).toBe(false);
    }
  });

  it("picks the reply language from the browser", () => {
    expect(replyLang("de-DE")).toBe("en");
    expect(replyLang("en-US")).toBe("en");
    expect(replyLang(undefined)).toBe("en");
  });

  it("names a broken video source instead of showing an empty player", () => {
    expect(videoErrorText(4)).toMatch(/cannot be played/);
    expect(videoErrorText(2)).toMatch(/not reachable/);
    expect(videoErrorText(undefined)).toBe("This video cannot be played.");
  });
});
