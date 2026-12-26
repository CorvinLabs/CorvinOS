import { afterEach, describe, expect, it } from "vitest";
import { canvasHintSuffix, setOpenCanvasContext, stripCanvasHint } from "@/lib/canvas-context";

describe("canvas hint", () => {
  afterEach(() => setOpenCanvasContext(null));

  it("is empty without an open canvas", () => {
    expect(canvasHintSuffix()).toBe("");
  });

  it("tells the agent the canvas and is hidden again from the person's bubble", () => {
    setOpenCanvasContext({ canvasId: "c1", ownerRef: "s1", version: 3, agentInboxPath: "/x/agent_ops_inbox.jsonl" });
    const sent = "Male [ein] Haus\n\nbitte" + canvasHintSuffix();
    expect(sent).toContain("base_version=3");
    expect(sent).toContain('layer.group="turn-');
    expect(stripCanvasHint(sent)).toBe("Male [ein] Haus\n\nbitte");
  });
});
