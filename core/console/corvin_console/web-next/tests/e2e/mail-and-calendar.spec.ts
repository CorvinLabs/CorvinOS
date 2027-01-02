/** The whole Mail & Calendar path against a local IMAP + SMTP server: consent, account, mail, release, calendar. */
import { spawn, type ChildProcess } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../../../..");
let mail: ChildProcess;
let account: Record<string, string>;

test.beforeAll(async () => {
  const python = process.env.CORVIN_E2E_PYTHON ?? path.join(REPO, ".venv/bin/python");
  mail = spawn(python, [path.join(REPO, "core/console/tests/mail_fake_server.py")], { stdio: ["ignore", "pipe", "inherit"] });
  account = await new Promise((resolve, reject) => {
    mail.stdout!.once("data", (line) => resolve(JSON.parse(String(line))));
    mail.once("exit", (code) => reject(new Error(`the fake mail server ended (${code})`)));
  });
});
test.afterAll(() => { mail.kill(); });

test("mail and calendar", async ({ page }) => {
  const broken: string[] = [];
  page.on("pageerror", (e) => broken.push(e.message));
  page.on("response", (r) => { if (r.status() >= 500 && r.url().includes("/mail")) broken.push(`${r.status()} ${r.url()}`); });

  await page.goto("/console/");
  await page.waitForLoadState("networkidle").catch(() => {});

  // The plugin is consent-gated: installing with consent and enabling is what the Marketplace page does.
  const enabled = await page.evaluate(async () => {
    const me = await (await fetch("/v1/console/auth/whoami", { credentials: "include" })).json();
    const init = { method: "POST", credentials: "include" as const, headers: { "X-CSRF-Token": me.csrf_token, "Content-Type": "application/json" }, body: JSON.stringify({ consent_granted: true }) };
    const job = await (await fetch("/v1/console/api/v1/marketplace/plugins/plugin:buildin-media-mail/install", init)).json();
    if (job.status !== "completed") return job.error ?? job.status;
    return (await (await fetch("/v1/console/plugins/mail/enable", init)).json()).enabled;
  });
  expect(enabled).toBe(true);

  await page.goto("/console/app/mail");
  await expect(page.getByText("Connect a mailbox")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("link", { name: "Mail & Calendar" }).first()).toBeVisible();

  await page.getByRole("button", { name: "Add account" }).first().click();
  const dialog = page.getByRole("dialog", { name: "Add a mail account" });
  await dialog.getByLabel("Provider").selectOption("custom");
  await dialog.getByLabel("E-mail address").fill(account.email);
  await dialog.getByLabel("App password").fill(account.password);
  for (const side of ["IMAP", "SMTP"]) {
    await dialog.getByLabel(`${side} server`).fill("127.0.0.1");
    await dialog.getByLabel(`${side} port`).fill(String(account[`${side.toLowerCase()}_port`]));
    await dialog.getByLabel(`${side} security`).selectOption("none");
  }
  await dialog.getByRole("button", { name: "Sign in and add" }).click();

  await page.getByRole("list", { name: "Messages" }).getByText("Offer for Friday").click();
  await expect(page.getByTestId("reading")).toContainText("send me the offer");

  await page.getByRole("button", { name: "Reply", exact: true }).click();
  const compose = page.getByTestId("compose");
  const body = compose.getByLabel("Message", { exact: true });
  await body.fill(`Here is the offer.\n${await body.inputValue()}`);
  await compose.locator("input[type=file]").setInputFiles({ name: "offer.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.4 demo") });
  await expect(compose.getByText("offer.pdf")).toBeVisible();

  await compose.getByRole("button", { name: "Draw" }).click();
  const box = (await page.getByTestId("sketch").boundingBox())!;
  await page.mouse.move(box.x + 60, box.y + 60);
  await page.mouse.down();
  await page.mouse.move(box.x + 260, box.y + 160, { steps: 8 });
  await page.mouse.up();
  await page.getByRole("button", { name: "Insert into mail" }).click();
  await expect(compose.getByText("sketch.png")).toBeVisible();

  await compose.getByRole("button", { name: "Check and send" }).click();
  const card = page.getByRole("dialog", { name: "Release this mail" });
  await expect(card).toContainText("ada@example.test");
  await expect(card.getByRole("link", { name: "offer.pdf" })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath("release-card.png") });
  await card.getByRole("button", { name: "Send now" }).click();
  await expect(page.getByRole("status").getByText("Sent to 1 recipient")).toBeVisible();

  await page.getByRole("tab", { name: "Calendar" }).click();
  await page.getByTestId("calendar").getByRole("button", { name: "New event" }).click();
  await page.getByLabel("Title").fill("Offer review");
  await page.getByLabel("Repeat").selectOption("FREQ=WEEKLY");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByTestId("calendar").getByText("Offer review").first()).toBeVisible();

  // A narrow window keeps the composer usable.
  await page.setViewportSize({ width: 1100, height: 800 });
  await page.getByRole("tab", { name: "Mail", exact: true }).click();
  await page.getByRole("button", { name: "New mail" }).click();
  const narrow = await page.getByTestId("compose").getByLabel("Message", { exact: true }).boundingBox();
  expect(narrow!.width).toBeGreaterThan(220);

  expect(broken).toEqual([]);
});
