/**
 * An installed plugin with a console panel appears in the sidebar AND its link leads somewhere usable, on the served bundle.
 * The manifest and the plugin registry are stubbed at the network boundary (one example plugin with no page of its own in this
 * bundle); the sidebar, the routing, the plugin panel and its Enable/Disable call are real. Before the fix the link ended in
 * "Page not found".
 */
import { test, expect, type Page } from "@playwright/test";

const PANEL = { id: "plugin-example_plugin", title: "Example plugin", route: "example-plugin", icon: "Package", kind: "plugin",
  source: "installed", nav_group: "marketplace", requiredFlag: null, requiredCapability: null,
  element: { kind: "react-component", component: "ExamplePluginPage" }, version: "1.0.0",
  audit_events: ["console_panel_opened"], tenant_scoped: true };
const MANIFEST = (withPlugin: boolean) => ({ version: "2.0", timestamp: "t", contract_version: "1", capabilities: [], flags: {}, hash: "h",
  panels: withPlugin ? [PANEL] : [],
  nav_groups: [{ id: "marketplace", label: "Marketplace", collapsible: true, defaultOpen: true, items: withPlugin ? [{ panel_id: PANEL.id }] : [] }] });
const REC = { plugin_id: "example_plugin", version: "0.3.0", display_name: "Example plugin", plugin_type: "context_retriever", origin: "community",
  pii_risk: "low", locality: "local", network_egress: "none", egress_hosts: [], enabled: true, runtime_loaded: true, contained_by: null,
  requires_consent: false, settings: {}, settings_schema: {}, dependencies: [], installed_at: "2026-12-01T10:00:00Z", last_error_type: null };

async function stub(page: Page, state: { manifestCalls: number; disabled: boolean }) {
  await page.route(/\/v1\/console\/capabilities\/manifest/, (r) => {
    state.manifestCalls += 1;
    // the plugin appears from the second call on: enabled by the boot provisioner while this tab was already open
    return r.fulfill({ json: MANIFEST(state.manifestCalls > 1) });
  });
  await page.route(/\/v1\/console\/plugins$/, (r) => r.fulfill({ json: { plugins: [{ ...REC, enabled: !state.disabled }], total: 1, lifecycle_enabled: true } }));
  await page.route(/\/v1\/console\/plugins\/example_plugin\/disable/, (r) => { state.disabled = true; return r.fulfill({ json: { ...REC, enabled: false } }); });
}

test("a plugin enabled while the console is open appears in the sidebar and its panel is usable", async ({ page }) => {
  const state = { manifestCalls: 0, disabled: false };
  await stub(page, state);
  await page.goto("/console/app/chat");
  const link = page.locator('nav a[href$="/app/example-plugin"]:visible').first();    // the sidebar is also in the (hidden) mobile drawer
  await expect(page.locator('nav a[href$="/app/chat"]:visible').first()).toBeVisible({ timeout: 30_000 });
  await expect(link).toHaveCount(0);                                              // not there at first
  await expect(link).toBeVisible({ timeout: 40_000 });                            // the manifest poll brings it in, no reload
  await link.click();
  await expect(page.getByText("Page not found.")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Example plugin" })).toBeVisible();
  await expect(page.getByTestId("plugin-details")).toContainText("Enabled and running");
  await expect(page.getByTestId("plugin-details")).toContainText("No network access");
  await page.getByRole("button", { name: "Disable" }).click();
  await expect.poll(() => state.disabled).toBe(true);
  await expect(page.getByTestId("plugin-details")).toContainText("Installed, not enabled", { timeout: 15_000 });
});
