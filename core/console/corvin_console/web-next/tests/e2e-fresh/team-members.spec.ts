/**
 * Team members on a FRESH install (ADR-2337): the tenant's own knowledge base (created by the standard
 * Knowledge Graph plugin, >= 1.4.0) carries a team register; the operator adds a member in Tasks > Team,
 * assigns a card in its drawer, sees the change in the card's knowledge-base timeline, sees the task in the
 * week view once it is in progress, and erases the member - the card then reads "former member".
 *
 * Everything goes through the real browser and the real routes against a `git archive HEAD` backend with an
 * empty CORVIN_HOME; nothing here writes a knowledge-base file by hand.
 *
 * Run:  npx playwright test -c playwright.fresh-install.config.ts team-members
 *       (pre-push: CORVIN_FRESH_MARKETPLACE_REF=HEAD takes the plugin from the local marketplace commit)
 */
import { expect, test, type Page } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

const ROOT = process.env.CORVIN_FRESH_ROOT ?? "/tmp/corvin-fresh-install";
const KB = path.join(ROOT, "home", "tenants", "_default", "knowledge");
const API = "/v1/console";
const TT = `${API}/task-tracking`;

async function login(page: Page): Promise<string> {
  const r = await page.request.get(`${API}/auth/local-login`, { maxRedirects: 0 });
  expect([200, 302]).toContain(r.status());
  await expect.poll(async () => (await page.request.get(`${API}/auth/whoami`)).status(), { timeout: 20_000 }).toBe(200);
  return (await (await page.request.get(`${API}/auth/whoami`)).json()).csrf_token as string;
}

const card = async (page: Page, kbId: string) =>
  ((await (await page.request.get(`${TT}/items`)).json()).items as any[]).find((i) => String(i.title).startsWith(`${kbId} · `));

test.describe.serial("team members on a fresh install", () => {
  let task = "";

  test("the tenant knowledge base is bound and its engine knows team members", async ({ page }) => {
    test.setTimeout(240_000);
    const csrf = await login(page);
    await expect.poll(async () => { const s = await (await page.request.get(`${TT}/kb/status`)).json(); return `${s.enabled}/${s.state}`; },
      { timeout: 180_000, intervals: [2_000] }).toBe("true/ok");
    const ms = await page.request.get(`${TT}/team/members`);
    expect(ms.status(), await ms.text()).toBe(200);
    expect(await ms.json()).toMatchObject({ members: [], me: null });
    const h = { "X-CSRF-Token": csrf };
    const ini = await page.request.post(`${TT}/items`, { headers: h, data: { kind: "initiative", title: "Team work" } });
    expect(ini.status(), await ini.text()).toBe(201);
    const epic = await page.request.post(`${TT}/items`, { headers: h, data: { kind: "epic", title: "Shared board", parent_id: (await ini.json()).id } });
    expect(epic.status(), await epic.text()).toBe(201);
    const t = await page.request.post(`${TT}/items`, { headers: h, data: { kind: "task", title: "Build the week view", parent_id: (await epic.json()).id } });
    expect(t.status(), await t.text()).toBe(201);
    task = String((await t.json()).title).split(" · ")[0];
    expect(task).toMatch(/^T-\d{4}$/);
  });

  test("a member is added in Tasks > Team; the register, not the item, holds the login", async ({ page }) => {
    await login(page);
    await page.goto("/console/app/initiatives?view=team&scope=bound", { waitUntil: "domcontentloaded" });
    await expect(page.getByTestId("team-members")).toBeVisible({ timeout: 45_000 });
    await page.getByLabel("GitHub login").fill("octocat");
    await page.getByLabel("Display name").fill("Octo Cat");
    await page.getByRole("button", { name: "Add member" }).click();
    await expect(page.getByTestId("team-member-row").filter({ hasText: "octocat" })).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("team-member-row").filter({ hasText: "M-0001" })).toContainText("not verified");
    expect(fs.readFileSync(path.join(KB, "kb", "_meta", "members.yaml"), "utf8")).toContain("github_login: octocat");
  });

  test("a refused GitHub verification is shown inside the dialog, the member stays unverified", async ({ page }) => {
    await login(page);
    await page.goto("/console/app/initiatives?view=team&scope=bound", { waitUntil: "domcontentloaded" });
    await page.getByRole("button", { name: "Verify it's me" }).first().click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("GitHub token").fill("not-a-real-token");
    await dialog.getByRole("button", { name: "Verify" }).click();
    // GitHub (or this tenant's egress policy) refuses: the reason must be readable where the operator looks
    await expect(dialog.getByTestId("team-verify-error")).toBeVisible({ timeout: 30_000 });
    await expect(dialog.getByLabel("GitHub token")).toHaveValue("");
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByTestId("team-member-row").filter({ hasText: "M-0001" })).toContainText("not verified");
  });

  test("the drawer assigns the card through the knowledge base and shows who changed what", async ({ page }) => {
    await login(page);
    const c = await card(page, task);
    await page.goto(`/console/app/initiatives?scope=bound&item=${encodeURIComponent(c.id)}`, { waitUntil: "domcontentloaded" });
    const picker = page.getByTestId("kb-assignee");
    await expect(picker).toBeEnabled({ timeout: 45_000 });
    await picker.selectOption({ label: "octocat" });
    await expect.poll(async () => (await card(page, task)).assignee, { timeout: 30_000 }).toBe("octocat");
    const file = fs.readdirSync(path.join(KB, "kb", "tasks")).find((f) => f.startsWith(`${task}-`))!;
    const text = fs.readFileSync(path.join(KB, "kb", "tasks", file), "utf8");
    expect(text).toContain("assignee: M-0001");
    expect(text).not.toContain("octocat");
    await expect(page.getByTestId("kb-history")).toContainText("assignee: none → octocat", { timeout: 30_000 });
  });

  test("the drawer moves the card through the knowledge base, and the week view lists it under its assignee", async ({ page }) => {
    await login(page);
    const c = await card(page, task);
    await page.goto(`/console/app/initiatives?scope=bound&item=${encodeURIComponent(c.id)}`, { waitUntil: "domcontentloaded" });
    // a KB card's title is the knowledge base's; its status offers only the moves the KB allows from "open"
    await expect(page.getByLabel("Title")).toBeDisabled({ timeout: 45_000 });
    await expect(page.getByRole("button", { name: "Delete" })).toBeDisabled();       // deletion is the KB's too
    const status = page.getByLabel("Status", { exact: true });
    await expect(status.locator("option")).toHaveCount(3);          // open, in progress, archived (cancel)
    await status.selectOption("in_progress");
    await expect.poll(async () => (await card(page, task)).status, { timeout: 30_000 }).toBe("in_progress");
    const file = fs.readdirSync(path.join(KB, "kb", "tasks")).find((f) => f.startsWith(`${task}-`))!;
    expect(fs.readFileSync(path.join(KB, "kb", "tasks", file), "utf8")).toContain("status: in_progress");
    await page.goto("/console/app/initiatives?view=team&scope=bound", { waitUntil: "domcontentloaded" });
    const person = page.getByTestId("team-week-person").filter({ hasText: "octocat" });
    await expect(person).toBeVisible({ timeout: 45_000 });
    await expect(person).toContainText(task);
  });

  test("erasing the member turns the card into 'former member'", async ({ page }) => {
    await login(page);
    await page.goto("/console/app/initiatives?view=team&scope=bound", { waitUntil: "domcontentloaded" });
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "Erase octocat" }).click();
    await expect(page.getByTestId("team-member-row").filter({ hasText: "M-0001" })).toContainText("former member", { timeout: 30_000 });
    await expect.poll(async () => (await card(page, task)).assignee, { timeout: 30_000 }).toBe("former member");
    // the drawer says so too: the picker shows the former member as the current value, not an empty "Unassigned"
    const c = await card(page, task);
    await page.goto(`/console/app/initiatives?scope=bound&item=${encodeURIComponent(c.id)}`, { waitUntil: "domcontentloaded" });
    const picker = page.getByTestId("kb-assignee");
    await expect(picker.locator("option:checked")).toHaveText("former member", { timeout: 45_000 });
    expect(fs.readFileSync(path.join(KB, "kb", "_meta", "members.yaml"), "utf8")).not.toContain("octocat");
  });
});
