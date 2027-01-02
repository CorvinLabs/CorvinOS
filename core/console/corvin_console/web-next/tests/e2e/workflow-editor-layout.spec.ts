/**
 * Workflow editor in the office suite layout: menu, side bar tabs, input bar under the canvas.
 *
 * Runs on the isolated sandbox backend. Workflows are created through the API and deleted afterwards.
 * No design message is sent (that would spawn a paid engine turn): `/phase` is answered by the server
 * itself, the real run has only an approval node, and the run of the Stop test never reaches the server.
 */
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { resolveConsoleOrigin } from "./sandbox-origin";

const ORIGIN = resolveConsoleOrigin();
const API = `${ORIGIN}/v1/console`;
const STATE = "./tests/e2e/auth-state.json";
const YAML = `awp: "1.0.0"
workflow:
  name: qa_layout
  description: editor layout e2e
orchestration:
  engine: dag
  graph:
    - id: draft
      type: approval
      depends_on: []
      message: ok?
`;

test.describe.configure({ mode: "serial" });

let wid = "";

async function headers(request: APIRequestContext) {
  const who = await request.get(`${API}/auth/whoami`);
  expect(who.status()).toBe(200);
  return { "X-CSRF-Token": (await who.json()).csrf_token as string };
}

test.beforeEach(async ({ playwright }) => {
  wid = `qa_wf_layout_${Date.now().toString(36)}`;
  const ctx = await playwright.request.newContext({ storageState: STATE });
  const h = await headers(ctx);
  const made = await ctx.post(`${API}/workflows`, { headers: h, data: { id: wid, title: "QA layout" } });
  expect(made.status(), await made.text()).toBeLessThan(300);
  const put = await ctx.put(`${API}/workflows/${wid}/yaml`, { headers: h, data: { yaml: YAML } });
  expect(put.status(), await put.text()).toBe(200);
  await ctx.dispose();
});

test.afterEach(async ({ playwright }) => {
  const ctx = await playwright.request.newContext({ storageState: STATE });
  await ctx.delete(`${API}/workflows/${wid}`, { headers: await headers(ctx) });
  await ctx.dispose();
});

const menu = (page: Page, name: string) =>
  page.getByRole("tablist", { name: "Workflow menu" }).getByRole("tab", { name, exact: true });
const side = (page: Page, id: string) => page.getByTestId(`inspector-tab-${id}`);

async function openEditor(page: Page) {
  await page.goto(`${ORIGIN}/console/app/workflows/${wid}`);
  await expect(page.getByTestId("workflow-composer-textarea")).toBeEnabled({ timeout: 20_000 });
}

test("chat on the right, input under the canvas, and the collapsed side bar is remembered", async ({ page }) => {
  await openEditor(page);
  const bar = (await page.getByTestId("workflow-edit-window").boundingBox())!;
  const input = (await page.getByTestId("workflow-composer").boundingBox())!;
  const node = (await page.getByText("draft", { exact: true }).first().boundingBox())!;
  expect(input.x + input.width).toBeLessThanOrEqual(bar.x + 1);
  expect(node.x + node.width).toBeLessThan(bar.x);
  expect(node.y + node.height).toBeLessThan(input.y);
  await expect(page.locator(".chat-composer-pill")).toHaveCSS("border-top-left-radius", "20px");

  await page.getByRole("button", { name: "Collapse side bar" }).click();
  await expect(page.getByTestId("workflow-design-dropzone")).toBeHidden();
  await expect(page.getByTestId("workflow-composer-textarea")).toBeVisible();
  await page.reload();
  await expect(page.getByRole("button", { name: "Expand side bar" })).toBeVisible({ timeout: 20_000 });
});

test("Insert adds a node on the server and opens it in the Node tab", async ({ page }) => {
  await openEditor(page);
  await menu(page, "Insert").click();
  await page.getByTestId("menu-add-approval").click();
  await expect(side(page, "node")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("node-save")).toBeVisible();
  await expect(page.getByText("2 nodes")).toBeVisible();
  const saved = await (await page.request.get(`${API}/workflows/${wid}`)).json();
  expect(saved.graph).toHaveLength(2);

  await side(page, "chat").click();
  await page.getByText("draft", { exact: true }).first().click();
  await expect(side(page, "node")).toHaveAttribute("aria-selected", "true");
  for (const id of ["io", "ready"]) {
    await side(page, id).click();
    await expect(page.getByTestId("workflow-design-dropzone")).toBeHidden();
  }
});

test("a message sent from the Node tab brings the chat with its answer to the front", async ({ page }) => {
  await openEditor(page);
  await side(page, "node").click();
  const input = page.getByTestId("workflow-composer-textarea");
  await input.fill("/phase");
  await input.press("Escape"); // close the palette so Enter sends, not inserts
  await input.press("Enter");
  await expect(side(page, "chat")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByText(/Current design phase: /)).toBeVisible();
});

test("Stop is reachable from every menu while a run is going", async ({ page }) => {
  await page.route(`**/v1/console/workflows/${wid}/runs`, (route) =>
    route.request().method() === "POST" ? undefined : route.continue());
  await openEditor(page);
  await page.getByRole("button", { name: "Test", exact: true }).click();
  for (const name of ["Insert", "File", "View", "Home"]) {
    await menu(page, name).click();
    await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
  }
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(page.getByRole("button", { name: "Test", exact: true })).toBeVisible();
});

test("Home saves, checks and really runs the workflow up to the approved node", async ({ page }) => {
  await openEditor(page);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("button", { name: "Saved ✓" })).toBeVisible();
  await expect(page.getByTestId("save-error")).toHaveCount(0);

  const testButton = page.getByRole("button", { name: "Test", exact: true });
  await testButton.click();
  const bar = page.getByTestId("approval-bar");
  await expect(bar).toContainText("draft", { timeout: 20_000 });
  await bar.getByRole("button", { name: "Approve" }).click();
  await expect(testButton).toBeVisible({ timeout: 20_000 });
  await expect(bar).toHaveCount(0);

  await menu(page, "View").click();
  await page.getByRole("link", { name: "Run history" }).click();
  await expect(page).toHaveURL(new RegExp(`/app/workflows/${wid}/runs$`));
  const runs = (await (await page.request.get(`${API}/workflows/${wid}/runs`)).json()).runs;
  expect(runs).toHaveLength(1);
  expect(runs[0].status).toBe("complete");
});

test("File downloads the package and deletes the workflow only after the confirmation", async ({ page }) => {
  await openEditor(page);
  await menu(page, "File").click();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download .awpkg" }).click();
  expect((await download).suggestedFilename()).toMatch(/\.awpkg$/);

  await page.getByRole("button", { name: "New workflow" }).click();
  await expect(page.getByRole("dialog")).toContainText("New workflow");
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();

  const status = async () => (await page.request.get(`${API}/workflows/${wid}`)).status();
  const confirm = page.getByRole("dialog").or(page.getByRole("alertdialog"));
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await confirm.getByRole("button", { name: "Cancel" }).click();
  expect(await status()).toBe(200);
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await confirm.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(page).toHaveURL(/\/app\/workflows$/);
  expect(await status()).toBe(404);
});

test("the Output tab shows what a run produced, readable, also in the embedded page", async ({ page }) => {
  const who = await page.request.get(`${API}/auth/whoami`);
  const h = { "X-CSRF-Token": (await who.json()).csrf_token as string };
  const yaml = `awp: "1.0.0"
workflow:
  name: qa_output
  description: output e2e
orchestration:
  engine: dag
  graph:
    - id: write
      type: code
      language: python3
      depends_on: []
      outputs: [report, count]
      source: |
        def main():
            return {"report": "# Headline\\n\\n- **first** point", "count": 3}
`;
  const put = await page.request.put(`${API}/workflows/${wid}/yaml`, { headers: h, data: { yaml } });
  expect(put.status(), await put.text()).toBe(200);
  await page.goto(`${ORIGIN}/console/app/workflows/${wid}?embed=1`);
  await side(page, "output").click();
  await expect(page.getByText("No run yet.")).toBeVisible({ timeout: 20_000 });
  await page.getByRole("button", { name: "Test", exact: true }).click();
  await expect(side(page, "output")).toHaveAttribute("aria-selected", "true");
  const report = page.getByTestId("output-field-report");
  await expect(report.getByRole("heading", { name: "Headline" })).toBeVisible({ timeout: 20_000 });
  await expect(report.locator("strong")).toHaveText("first");
  await expect(page.getByTestId("output-field-count")).toContainText("3");
  await page.getByRole("link", { name: "Full view" }).click();
  await expect(page.getByTestId("output-field-report").first().getByRole("heading", { name: "Headline" })).toBeVisible();
});

test("inputs typed in the I/O tab reach the run", async ({ page }) => {
  const h = await headers(page.request);
  const yaml = `awp: "1.0.0"
workflow:
  name: qa_inputs
  description: inputs e2e
  inputs:
    - name: who
      description: "Who to greet"
      required: false
orchestration:
  engine: dag
  graph:
    - id: greet
      type: code
      language: python3
      depends_on: []
      inputs: {who: who}
      outputs: [text]
      source: |
        def main(who=None):
            return {"text": "Hello " + (who or "nobody")}
`;
  const put = await page.request.put(`${API}/workflows/${wid}/yaml`, { headers: h, data: { yaml } });
  expect(put.status(), await put.text()).toBe(200);
  await openEditor(page);
  await side(page, "io").click();
  await page.getByLabel("Value for who").fill("Ada");
  await page.getByRole("button", { name: "Test", exact: true }).click();
  await expect(page.getByTestId("output-field-text")).toContainText("Hello Ada", { timeout: 20_000 });
});

test("Verify follows the check, shows what was proven and offers the repaired draft", async ({ page }) => {
  let state: Record<string, unknown> = { running: false, busy_with: null, log: [], error: null, result: null, current: false };
  await page.route(`**/v1/console/workflows/${wid}/verify`, (route) => {
    if (route.request().method() === "POST") {
      state = { ...state, running: true, log: ["Round 1: trial run"] };
      return route.fulfill({ status: 202, json: { running: true } });
    }
    return route.fulfill({ json: state });
  });
  await openEditor(page);
  await page.getByRole("button", { name: "Verify…" }).click();
  await page.getByTestId("verify-start").click();
  await expect(page.getByTestId("verify-progress")).toContainText("Round 1: trial run");
  await expect(page.getByTestId("verify-stop")).toBeVisible();
  const proposed = YAML.replace("ok?", "really ok?");
  state = {
    running: false, busy_with: null, log: [], error: null, current: true,
    result: {
      verified: false, reason: "defects are left after 4 round(s)", rounds: [], changed: false, access: "", proposed_yaml: proposed,
      findings: [{ stage: "review", step: "draft", problem: "truth: wrong number", blocking: true }], unproven: ["draft"],
    },
  };
  await expect(page.getByTestId("verify-result")).toContainText("Not verified.");
  await expect(page.getByTestId("verify-result")).toContainText("truth: wrong number");
  await page.getByTestId("verify-use-proposal").click();
  await expect.poll(async () => (await (await page.request.get(`${API}/workflows/${wid}`)).json()).yaml).toContain("really ok?");
});

test("a fetch step needs its host allowed: asked for in Ready, allowed with one click, removable", async ({ page }) => {
  const h = await headers(page.request);
  const yaml = `awp: "1.0.0"
workflow:
  name: qa_fetch
  description: fetch e2e
orchestration:
  engine: dag
  graph:
    - id: page
      type: fetch
      depends_on: []
      url: "https://allow-me.example.org/data"
      format: text
`;
  await page.request.put(`${API}/workflow-fetch-hosts`, { headers: h, data: { hosts: [] } });
  const put = await page.request.put(`${API}/workflows/${wid}/yaml`, { headers: h, data: { yaml } });
  expect(put.status(), await put.text()).toBe(200);
  await openEditor(page);
  await page.getByRole("button", { name: "Test", exact: true }).click();
  await side(page, "output").click();
  await expect(page.getByTestId("run-outputs")).toContainText("is not allowed", { timeout: 20_000 });

  await side(page, "ready").click();
  await expect(page.getByTestId("fetch-hosts-panel")).toContainText("allow-me.example.org is not allowed yet");
  await page.getByRole("button", { name: "Allow allow-me.example.org" }).click();
  await expect(page.getByTestId("fetch-hosts-panel")).not.toContainText("not allowed yet");
  expect((await (await page.request.get(`${API}/workflow-fetch-hosts`)).json()).hosts).toEqual(["allow-me.example.org"]);
  await page.getByRole("button", { name: "Remove allow-me.example.org" }).click();
  await expect(page.getByTestId("fetch-hosts-panel")).toContainText("not allowed yet");
  expect((await page.request.put(`${API}/workflow-fetch-hosts`, { headers: h, data: { hosts: ["127.0.0.1"] } })).status()).toBe(400);
  expect((await page.request.put(`${API}/workflow-fetch-hosts`, { data: { hosts: [] } })).status()).toBe(403);
});
