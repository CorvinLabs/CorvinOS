import { describe, expect, it } from "vitest";
import { presentAction } from "@/components/slides/present-keys";

describe("presentation keys", () => {
  it("answers a presentation clicker and the usual keys", () => {
    for (const key of ["ArrowRight", "PageDown", " ", "ArrowDown"]) expect(presentAction(key, false)).toBe("next");
    for (const key of ["ArrowLeft", "PageUp", "Backspace"]) expect(presentAction(key, false)).toBe("previous");
    expect(presentAction(".", false)).toBe("black");
    expect(presentAction("Escape", false)).toBe("exit");
  });

  it("plays the narration with Enter or P and seeks with Shift and the arrows", () => {
    expect(presentAction("Enter", false)).toBe("enter");
    expect(presentAction("p", false)).toBe("voice");
    expect([presentAction("ArrowLeft", true), presentAction("ArrowRight", true)]).toEqual(["back5", "forward5"]);
    expect(presentAction("x", false)).toBeNull();
  });
});
