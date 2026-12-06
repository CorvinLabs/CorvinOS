import { describe, expect, it } from "vitest";
import { formatDue, groupEntries, mirrorNote, replyLang, type Entry } from "@/lib/api/daily-start";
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

  it("never claims a mirror that is not there", () => {
    expect(mirrorNote({ kb_target: null, kb: {}, talk_sid: null })).toContain("not set up here");
    expect(mirrorNote({ kb_target: "project:daily-start", kb: { ok: 3 }, talk_sid: "s" })).toBe(
      "Tasks board: mirrored to project “daily-start” · Chats: conversation “Daily Start”");
    expect(mirrorNote({ kb_target: "tenant", kb: { ok: 1, failed: 2 }, talk_sid: null })).toContain("2 entries still to be written");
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
