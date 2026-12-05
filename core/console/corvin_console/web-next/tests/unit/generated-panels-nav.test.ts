/**
 * Generated panels (ADR-2123) belong in the Marketplace sidebar group with the plugin panels, never in a separate
 * "Your panels" group. Rule under test: attachGeneratedPanels (layout.tsx).
 */
import { describe, it, expect } from "vitest";
import { attachGeneratedPanels } from "@/components/layout";

const Icon = () => null;
const marketplace = () => ({
  id: "marketplace", label: "Marketplace", collapsible: true, defaultOpen: true,
  items: [{ to: "/app/marketplace", label: "Marketplace", icon: Icon }],
});
const primary = () => ({ id: "primary", items: [{ to: "/app/chat", label: "Chat", icon: Icon }] });
const ids = (gs: { id: string }[]) => gs.map((g) => g.id);

describe("attachGeneratedPanels", () => {
  it("puts a generated panel into the Marketplace group next to the plugin panels", () => {
    const plugin = { ...marketplace(), items: [...marketplace().items, { to: "/app/plugin-x", label: "Plugin X", icon: Icon }] };
    const out = attachGeneratedPanels([primary(), plugin], [{ id: "trading-agent", title: "Trading Agent" }]);
    const mk = out.find((g) => g.id === "marketplace")!;
    expect(mk.items.map((i) => i.to)).toEqual(["/app/marketplace", "/app/plugin-x", "/app/trading-agent"]);
    expect(mk.items[2].label).toBe("Trading Agent");
  });

  it("never creates a 'Your panels' group", () => {
    const out = attachGeneratedPanels([primary(), marketplace()], [{ id: "a", title: "A" }, { id: "b", title: "B" }]);
    expect(ids(out)).not.toContain("ai-panels");
    expect(out.flatMap((g) => g.items.map((i) => i.label))).toEqual(["Chat", "Marketplace", "A", "B"]);
  });

  it("still lands in Marketplace when that group is missing, so the entry never disappears", () => {
    const out = attachGeneratedPanels([primary()], [{ id: "solo", title: "Solo" }]);
    const mk = out.find((g) => g.id === "marketplace");
    expect(mk?.label).toBe("Marketplace");
    expect(mk?.items.map((i) => i.to)).toEqual(["/app/solo"]);
  });

  it("does not duplicate a panel that another entry already links", () => {
    const out = attachGeneratedPanels([primary(), marketplace()], [{ id: "chat", title: "Chat again" }]);
    expect(out.flatMap((g) => g.items.map((i) => i.to)).filter((t) => t === "/app/chat")).toHaveLength(1);
    expect(out.find((g) => g.id === "marketplace")!.items).toHaveLength(1);
  });

  it("leaves the groups untouched without generated panels, and does not mutate its input", () => {
    const input = [primary(), marketplace()];
    const snapshot = JSON.stringify(input.map((g) => g.items.length));
    expect(attachGeneratedPanels(input, undefined)).toEqual(input);
    expect(attachGeneratedPanels(input, [])).toEqual(input);
    attachGeneratedPanels(input, [{ id: "x", title: "X" }]);
    expect(JSON.stringify(input.map((g) => g.items.length))).toBe(snapshot);
  });
});
