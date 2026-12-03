/** A plugin enabled while the console is open (the boot provisioner of a fresh install, another tab) reaches the sidebar
 *  without a reload: the manifest is asked again on a short poll, not only after five minutes. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import React from "react";
import { server } from "../fixtures/server";
import { MANIFEST_POLL_MS, useConsoleManifest } from "@/adapters/capabilities";
import { mergeManifestNav } from "@/components/layout";

afterEach(() => { cleanup(); vi.useRealTimers(); });

const panel = (id: string, route: string, title: string, group = "marketplace") => ({
  id, title, route, icon: "Network", kind: "plugin", source: "installed", nav_group: group, requiredFlag: null, requiredCapability: null,
  element: { kind: "react-component", component: "X" }, version: "1.0.0", audit_events: [], tenant_scoped: true });
const manifest = (panels: ReturnType<typeof panel>[]) => ({
  version: "2.0", timestamp: "t", contract_version: "1", capabilities: [], flags: {}, hash: "h",
  panels, nav_groups: [{ id: "marketplace", label: "Marketplace", collapsible: true, defaultOpen: true, items: panels.map((p) => ({ panel_id: p.id })) }] });

describe("the console manifest", () => {
  it("is asked again on a short poll, and a plugin that appears meanwhile is added to the sidebar", async () => {
    let calls = 0;
    server.use(http.get("*/capabilities/manifest", () => {
      calls += 1;
      return HttpResponse.json(manifest(calls === 1 ? [] : [panel("plugin-corvin_knowledge", "corvin-knowledge", "Knowledge Graph")]));
    }));
    const qc = new QueryClient();
    const { result } = renderHook(() => useConsoleManifest(), {
      wrapper: ({ children }: { children: React.ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider> });
    await waitFor(() => expect(result.current.data).toBeTruthy());
    const base = [{ id: "marketplace", label: "Marketplace", items: [{ to: "/app/marketplace", label: "Marketplace", icon: (() => null) as never }] }];
    expect(mergeManifestNav(base as never, result.current.data!).flatMap((g) => g.items.map((i) => i.label))).toEqual(["Marketplace"]);
    expect(MANIFEST_POLL_MS).toBeLessThanOrEqual(30_000);
    await qc.refetchQueries({ queryKey: ["console-manifest"] });          // what the poll does every MANIFEST_POLL_MS
    await waitFor(() => expect(result.current.data?.panels.length).toBe(1));
    expect(mergeManifestNav(base as never, result.current.data!).flatMap((g) => g.items.map((i) => i.label)))
      .toEqual(["Marketplace", "Knowledge Graph"]);
    expect(calls).toBe(2);
  });
});
