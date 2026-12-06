/** The sidebar panel of an installed plugin that has no page of its own in this bundle (the "Page not found" a sidebar link led
 *  to): it shows the registry's real facts, offers Enable/Disable only where the host allows it and says why otherwise. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";
import { manifestPanelRoutes } from "@/panels/registry";
import { pluginDetails, pluginIdOfPanel, toggleVerdict } from "@/components/manifest-plugin-panel-logic";
import type { PluginSummary } from "@/lib/api/plugins";
import type { PanelDescriptor } from "@/adapters/capabilities";

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ session: { csrf_token: "csrf-1" } }) }));

afterEach(cleanup);

const rec = (extra: Partial<PluginSummary> = {}): PluginSummary => ({
  plugin_id: "demo_plugin", version: "0.2.0", display_name: "Demo plugin", plugin_type: "context_retriever", origin: "community",
  pii_risk: "low", locality: "local", network_egress: "none", egress_hosts: [], enabled: true, runtime_loaded: true, contained_by: null,
  requires_consent: false, settings: { mode: "fast" }, settings_schema: {}, dependencies: [], installed_at: "2026-12-01T10:00:00Z",
  last_error_type: null, ...extra });
const panel = (kind: PanelDescriptor["kind"] = "plugin"): PanelDescriptor => ({
  id: "plugin-demo_plugin", title: "Demo", route: "demo-plugin", icon: "Package", kind, source: "installed", nav_group: "marketplace",
  requiredFlag: null, requiredCapability: null, element: { kind: "react-component", component: "DemoPluginPage" }, version: "1.0.0",
  audit_events: [], tenant_scoped: true });

function mountRoute(p: PanelDescriptor) {
  const routes = manifestPanelRoutes([p]);
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/app/demo-plugin"]}><Routes><Route path="/app">{routes.map((r) => r)}</Route></Routes></MemoryRouter>
    </QueryClientProvider>);
}
const registry = (plugins: PluginSummary[], lifecycle: boolean) =>
  server.use(http.get("*/plugins", () => HttpResponse.json({ plugins, total: plugins.length, lifecycle_enabled: lifecycle })));

describe("the plugin panel logic", () => {
  it("names the plugin from its panel id and says only what the registry holds", () => {
    expect(pluginIdOfPanel("plugin-demo_plugin")).toBe("demo_plugin");
    const d = Object.fromEntries(pluginDetails(rec()).map((x) => [x.label, x.value]));
    expect(d).toMatchObject({ State: "Enabled and running", Version: "0.2.0", Network: "No network access", "Personal data": "low" });
    expect(d.Origin).toMatch(/consent/);
    expect(Object.fromEntries(pluginDetails(rec({ enabled: false })).map((x) => [x.label, x.value])).State).toBe("Installed, not enabled");
    const why = Object.fromEntries(pluginDetails(rec({ runtime_loaded: false, contained_by: "not_loaded" })).map((x) => [x.label, x.value]));
    expect(why.State).toBe("Enabled, not running right now");
    expect(why["Not running because"]).toMatch(/not loaded in this process/);                 // words, never the raw token
    // a data-only plugin (a card) has nothing to run - never "restart the console" (review C12)
    const card = Object.fromEntries(pluginDetails(rec({ runtime_loaded: false, contained_by: "no_code" })).map((x) => [x.label, x.value]));
    expect(card["Not running because"]).toMatch(/data-only plugin/);
    expect(card["Not running because"]).not.toMatch(/restart/);
    const notHere = Object.fromEntries(pluginDetails(rec({ enabled: false, contained_by: "not_installed" })).map((x) => [x.label, x.value]));
    expect(notHere["Not running because"]).toMatch(/not installed for this workspace/);
    expect(Object.fromEntries(pluginDetails(rec({ contained_by: "some_new_reason" })).map((x) => [x.label, x.value]))["Not running because"]).toBe("some new reason");
    expect(Object.fromEntries(pluginDetails(rec({ network_egress: "allowlist", egress_hosts: ["api.example.com"] })).map((x) => [x.label, x.value])).Network)
      .toBe("allowlist: api.example.com");
  });
  it("offers the toggle only when the host allows it, and says why not", () => {
    expect(toggleVerdict(rec(), true).allowed).toBe(true);
    expect(toggleVerdict(rec(), false)).toMatchObject({ allowed: false, why: expect.stringMatching(/switched off/) });
    expect(toggleVerdict(rec({ enabled: false, requires_consent: true }), true)).toMatchObject({ allowed: false, why: expect.stringMatching(/consent/) });
    expect(toggleVerdict(rec({ requires_consent: true }), true).allowed).toBe(true);      // already enabled: disabling needs no consent
    expect(toggleVerdict(undefined, true).why).toMatch(/not in the registry/);
  });
});

describe("a plugin panel the bundle has no page for", () => {
  it("is routed to the plugin panel instead of nothing; another kind of panel with an unknown page still is not", () => {
    expect(manifestPanelRoutes([panel("plugin")])[0]).not.toBeNull();
    expect(manifestPanelRoutes([panel("feature")])[0]).toBeNull();
  });
  it("shows the real state and toggles through the registry route", async () => {
    registry([rec()], true);
    let called = "";
    server.use(http.post("*/plugins/demo_plugin/disable", () => { called = "disable"; return HttpResponse.json(rec({ enabled: false })); }));
    mountRoute(panel());
    expect(await screen.findByRole("heading", { name: "Demo plugin" })).toBeTruthy();
    expect(screen.getByTestId("plugin-details").textContent).toContain("Enabled and running");
    expect((screen.getByDisplayValue("fast") as HTMLInputElement).readOnly).toBe(true);        // real settings, read-only here
    fireEvent.click(screen.getByRole("button", { name: "Disable" }));
    await waitFor(() => expect(called).toBe("disable"));
  });
  it("without runtime lifecycle there is no toggle and the sentence says where to change it", async () => {
    registry([rec()], false);
    mountRoute(panel());
    await screen.findByTestId("plugin-details");
    expect(screen.queryByRole("button", { name: /^(Disable|Enable)$/ })).toBeNull();
    expect(screen.getByRole("status").textContent).toMatch(/Settings - Features/);
  });
  it("a plugin that is not in the registry is said so, never an invented state", async () => {
    registry([], true);
    mountRoute(panel());
    expect((await screen.findByRole("status")).textContent).toMatch(/not in the registry/);
    expect(screen.queryByTestId("plugin-details")).toBeNull();
  });
  it("a registry that cannot be read is reported", async () => {
    server.use(http.get("*/plugins", () => HttpResponse.json({ detail: "nope" }, { status: 404 })));
    mountRoute(panel());
    expect(await screen.findByTestId("plugin-panel-error")).toBeTruthy();
  });
});
