/**
 * Child Safety on a FRESH install: boot alone installs and enables the plugin, it is in the sidebar, and a parent
 * sets it up in the browser: password + recovery code, a weekly window, a lock and a timed release. The page of a
 * person without the parent token has no controls, and the API refuses them. Nothing in this file installs anything.
 *
 * Run (built SPA):  npx playwright test -c playwright.fresh-install.config.ts child-safety-default
 * Before the plugin is published:  CORVIN_FRESH_MARKETPLACE_REF=<marketplace ref>
 *
 * Needs the host's clock and the browser's clock in the same time zone (same machine), and not to be run in the
 * last minute of a day: the schedule step opens only TOMORROW.
 */
import { expect, test, type Page } from "@playwright/test";

const API = "/v1/console";
const PW = "Sommer-2026!";
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;

async function login(page: Page): Promise<void> {
  const r = await page.request.get(`${API}/auth/local-login`, { maxRedirects: 0 });
  expect([200, 302]).toContain(r.status());
  await expect.poll(async () => (await page.request.get(`${API}/auth/whoami`)).status(), { timeout: 20_000 }).toBe(200);
}

test("a fresh install has Child Safety; a parent sets it up, schedules, locks and releases", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await login(page);
  await expect.poll(async () => (await page.request.get(`${API}/child-safety/status`)).status(),
    { timeout: 100_000, intervals: [2_000] }).toBe(200);

  // preinstalled and listed, nothing protected yet
  const standard = (await (await page.request.get(`${API}/api/v1/marketplace/default-plugins`)).json()).plugins as any[];
  expect(standard.find((p) => p.index_id === "plugin:buildin-security_compliance-child_safety"))
    .toMatchObject({ offered: true, installed: true, enabled: true });
  expect((await (await page.request.get(`${API}/child-safety/status`)).json()).configured).toBe(false);

  await page.goto("/console/app/child-safety", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("link", { name: "Child Safety" })).toBeVisible({ timeout: 45_000 });
  await expect(page.getByTestId("setup-card")).toBeVisible();

  // setup: a weak or mismatching password cannot be submitted
  const turnOn = page.getByRole("button", { name: "Turn on protection" });
  await page.getByLabel("Parent password").fill(PW);
  await page.getByLabel("Repeat password").fill("different-one");
  await expect(turnOn).toBeDisabled();
  await page.getByLabel("Repeat password").fill(PW);
  await page.getByLabel(/Young child/).check();
  await turnOn.click();

  // the recovery code is shown once and must be acknowledged
  const notice = page.getByTestId("recovery-notice");
  await expect(notice).toBeVisible();
  await expect(notice.locator("code")).toHaveText(/^[0-9A-F]{5}(-[0-9A-F]{5}){3}$/);
  await expect(notice.getByRole("button", { name: "Continue" })).toBeDisabled();
  await notice.getByRole("checkbox").check();
  await notice.getByRole("button", { name: "Continue" }).click();
  await expect(notice).toBeHidden();
  await expect(page.getByTestId("parent-area")).toBeVisible();
  await expect(page.getByTestId("access-badge")).toHaveText("Open");        // no schedule yet: not limited by the clock

  // a weekly window that opens only tomorrow: today is closed
  const today = (new Date().getDay() + 6) % 7;
  const tomorrow = DAYS[(today + 1) % 7];
  await page.getByRole("tab", { name: "Schedule" }).click();
  await page.getByTestId(`day-${tomorrow}`).getByRole("button", { name: /Add/ }).click();
  await page.getByRole("button", { name: "Save schedule" }).click();
  await expect(page.getByText("Saved.")).toBeVisible();
  await expect(page.getByTestId("access-badge")).toHaveText("Closed");

  // a timed release beats the schedule, "back to the schedule" ends it, a lock beats everything
  await page.getByRole("tab", { name: "Access" }).click();
  await page.getByRole("button", { name: /Allow for 60 min/ }).click();
  await expect(page.getByTestId("access-badge")).toHaveText("Open");
  await expect(page.getByTestId("access-text")).toContainText("released by a parent");
  await page.getByRole("button", { name: "Back to the schedule" }).click();
  await expect(page.getByTestId("access-badge")).toHaveText("Closed");
  await page.getByRole("button", { name: /Allow for 60 min/ }).click();
  await page.getByRole("button", { name: /Lock until I unlock/ }).click();
  await expect(page.getByTestId("access-text")).toContainText("Locked by a parent");

  // the parent logs out: the page keeps the status and offers no controls; the API refuses without the token
  await page.getByRole("button", { name: "Log out of parent area" }).click();
  await expect(page.getByTestId("parent-login")).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(0);
  await expect(page.getByTestId("access-text")).toContainText("Locked by a parent");
  const refused = await page.request.post(`${API}/child-safety/access`, {
    data: { action: "clear" }, headers: { "X-CSRF-Token": "x", "X-Parent-Token": "guess" },
  });
  expect([401, 403]).toContain(refused.status());

  // a wrong password is refused; the right one opens the parent area again, also after a reload
  await page.getByLabel("Parent password").fill("not-the-password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("alert")).toContainText("wrong password");
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.getByTestId("parent-login")).toBeVisible();                // the token lives in memory only
  await page.getByLabel("Parent password").fill(PW);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByTestId("parent-area")).toBeVisible();

  // leave the install the way a fresh one is expected to be only where the spec's own state allows: unlocked
  await page.getByRole("button", { name: "Back to the schedule" }).click();
  expect(errors, errors.join("\n")).toEqual([]);
});
