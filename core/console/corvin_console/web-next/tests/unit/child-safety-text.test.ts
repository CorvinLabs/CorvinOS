import { describe, expect, it } from "vitest";
import { TEXT, hasChild, passwordAttrs } from "@/lib/child-safety-text";
import { accessText, countdown, passwordProblem } from "@/lib/child-safety";

describe("child safety password-manager rule", () => {
  it("treats every profile except the adult one as a child", () => {
    expect(hasChild("child_6_9")).toBe(true);
    expect(hasChild("teen_10_15")).toBe(true);
    expect(hasChild("novice")).toBe(false);
  });
  it("keeps password managers out while a child is registered", () => {
    const a = passwordAttrs("child_6_9", "new");
    expect(a.autoComplete).toBe("off");
    expect(a["data-lpignore"]).toBe("true");
    expect(a["data-1p-ignore"]).toBe("true");
  });
  it("allows saving for adults only", () => {
    expect(passwordAttrs("novice", "new").autoComplete).toBe("new-password");
    expect(passwordAttrs("novice", "current").autoComplete).toBe("current-password");
  });
  it("warns parents in both languages", () => {
    for (const l of ["en", "de"] as const) {
      expect(TEXT[l].pmChild.length).toBeGreaterThan(20);
      expect(TEXT[l].pmAdult.length).toBeGreaterThan(20);
      expect(TEXT[l].pmSwitchToChild.length).toBeGreaterThan(20);
    }
  });
});

describe("child safety German text", () => {
  it("keeps English output unchanged and translates on request", () => {
    expect(countdown(125)).toBe("2 min 5 s");
    expect(countdown(125, "de")).not.toBe(countdown(125));
    expect(passwordProblem("a", "b", "de")).not.toBe(passwordProblem("a", "b"));
    expect(accessText({ state: "closed", reason: "outside_window" } as never, "de")).not.toMatch(/Closed/);
  });
});
