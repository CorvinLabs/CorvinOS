/** Team members on knowledge-base boards (ADR-2337): who an entry is attributed to, how a change reads,
 *  which members a card can be given, and how an ISO week moves across a year boundary. */
import { describe, expect, it } from "vitest";
import { assignable, historyText, isoWeek, isoWeekStart, kbScopeOf, shiftWeek, whoDid } from "@/pages/tasks/team-logic";
import type { KbHistoryEntry, TeamMember } from "@/lib/api/task-tracking";
import { canMove, kbRefusal } from "@/pages/tasks/encodings";

describe("knowledge-base refusals and moves in the drawer", () => {
  it("shows the KB's own reason for kb_owned / kb_refused, nothing for another 409", () => {
    expect(kbRefusal({ detail: { detail: { message: "written by the KB only", kb_owned: true } } })).toBe("Knowledge base: written by the KB only");
    expect(kbRefusal({ detail: { detail: { message: "x", kb_refused: true } } })).toBe("Knowledge base: x");
    expect(kbRefusal({ detail: { detail: "item changed since it was read" } })).toBeNull();
  });
  it("offers a KB task only the state machine's moves, a KB container none", () => {
    const t = { external_ref: "kb:u1", kind: "task", status: "open" } as const;
    expect(["in_progress", "blocked", "complete", "archived"].filter((s) => canMove(t, s as never))).toEqual(["in_progress", "archived"]);
    expect(canMove({ external_ref: "kb:u2", kind: "epic", status: "open" }, "in_progress")).toBe(false);
    expect(canMove({ external_ref: "kb:u3", kind: "task", status: "complete" }, "open")).toBe(false);
  });
});

const m = (member_id: string, github_login: string, extra: Partial<TeamMember> = {}): TeamMember => ({
  member_id, github_login, display_name: "", kind: "human", verified: false, active: true, erased: false, added: "", ...extra,
});

describe("the team a card's picker reads", () => {
  it("is the card's project knowledge base for a project card, the tenant's board otherwise", () => {
    expect(kbScopeOf(["kb", "prj-alpha"])).toBe("project:alpha");
    expect(kbScopeOf(["kb", "ready"])).toBeUndefined();
    expect(kbScopeOf(["prj-"])).toBeUndefined();
  });
});

describe("assignable members", () => {
  it("keeps active, not erased members with a login - humans first, then by login", () => {
    const got = assignable([
      m("M-0003", "zed"), m("M-0001", "bot", { kind: "agent" }), m("M-0002", "amy"),
      m("M-0004", "", { erased: true, active: false }), m("M-0005", "off", { active: false }),
    ]);
    expect(got.map((x) => x.member_id)).toEqual(["M-0002", "M-0003", "M-0001"]);
  });
});

describe("history entries", () => {
  const e = (x: Partial<KbHistoryEntry>): KbHistoryEntry => ({ ts: "2026-12-03T10:00:00+00:00", op: "transition", ...x });
  it("attributes an entry to the recorded member before the raw actor", () => {
    expect(whoDid(e({ member: "M-0001", member_login: "octocat", actor: "operator" }))).toBe("octocat");
    expect(whoDid(e({ member: "M-0009", actor: "operator" }))).toBe("M-0009");
    expect(whoDid(e({ actor: "agent:builder" }))).toBe("agent:builder");
  });
  it("reads status changes, assignments and collaborator lists, never [object Object]", () => {
    expect(historyText(e({ from: "open", to: "in_progress" }))).toBe("status: open → in_progress");
    expect(historyText(e({ op: "assign", field: "assignee", from: null, to: "M-0001", from_login: null, to_login: "octocat" })))
      .toBe("assignee: none → octocat");
    expect(historyText(e({ op: "assign", field: "assignee", from: "M-0001", to: null, from_login: "former member", to_login: null })))
      .toBe("assignee: former member → none");
    expect(historyText(e({ op: "assign", field: "collaborators", from: [], to: ["M-0002"], from_login: [], to_login: ["mona"] })))
      .toBe("collaborators: none → mona");
    expect(historyText(e({ op: "new" }))).toBe("created");
    expect(historyText(e({ op: "member_verify" }))).toBe("member verify");
    // a record from a pulled knowledge base may be malformed: render something, never throw
    expect(historyText({ ts: "x" } as unknown as KbHistoryEntry)).toBe("unknown change");
    expect(whoDid({ ts: "x", op: "new", actor: { a: 1 } } as unknown as KbHistoryEntry)).toBe("unknown");
    expect(historyText(e({ op: "assign", field: "assignee", from: { x: 1 }, to: ["M-1", { y: 2 }] }))).toBe("assignee: ? → M-1, ?");
  });
});

describe("ISO weeks (UTC)", () => {
  it("labels dates like ISO 8601 does, also around the new year", () => {
    expect(isoWeek(new Date("2026-12-03T12:00:00Z"))).toBe("2026-W49");
    expect(isoWeek(new Date("2026-12-31T12:00:00Z"))).toBe("2026-W53");   // 2026 has 53 ISO weeks
    expect(isoWeek(new Date("2027-01-04T00:00:00Z"))).toBe("2027-W01");
    expect(isoWeek(new Date("2025-12-29T00:00:00Z"))).toBe("2026-W01");   // Monday of 2026-W01
  });
  it("starts a week on Monday 00:00 UTC and rejects a week the year does not have", () => {
    expect(isoWeekStart("2026-W49")?.toISOString()).toBe("2026-11-30T00:00:00.000Z");
    expect(isoWeekStart("2027-W53")).toBeNull();
    expect(isoWeekStart("2026-49")).toBeNull();
  });
  it("moves forward and back across the year boundary", () => {
    expect(shiftWeek("2026-W53", 1)).toBe("2027-W01");
    expect(shiftWeek("2027-W01", -1)).toBe("2026-W53");
    expect(shiftWeek("2026-W49", -2)).toBe("2026-W47");
  });
});
