/**
 * Documents on a FRESH install: boot alone installs and enables the plugin, and a person writes a document in
 * the browser and downloads it as .docx. Nothing in this file installs anything.
 *
 * Run (built SPA):  npx playwright test -c playwright.fresh-install.config.ts documents-default
 * Before the plugin is published:  CORVIN_FRESH_MARKETPLACE_REF=<marketplace ref>
 */
import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";

const API = "/v1/console";
const PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC", "base64");

async function login(page: Page): Promise<void> {
  const r = await page.request.get(`${API}/auth/local-login`, { maxRedirects: 0 });
  expect([200, 302]).toContain(r.status());
  await expect.poll(async () => (await page.request.get(`${API}/auth/whoami`)).status(), { timeout: 20_000 }).toBe(200);
}

test("a fresh install has Documents; a person writes a document and downloads it", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await login(page);
  await expect.poll(async () => (await page.request.get(`${API}/documents`)).status(),
    { timeout: 150_000, intervals: [2_000] }).toBe(200);

  // the catalogue the VS Code plugin builds its console windows from
  const manifest = await (await page.request.get(`${API}/capabilities/manifest`)).json();
  expect(manifest.panels_catalog.panels.map((p: { route: string }) => p.route)).toContain("/app/documents");

  await page.goto("/console/app/documents", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("link", { name: "Documents" })).toBeVisible({ timeout: 45_000 });

  await page.getByLabel("New document title").fill("Project report");
  await page.getByLabel("Template", { exact: true }).selectOption("report");
  await page.getByRole("button", { name: "Create" }).click();
  const sheet = page.getByRole("article", { name: "Page" });
  await expect(sheet.getByTestId("block-heading").getByText("Report title")).toBeVisible();
  await expect(sheet.getByTestId("toc")).toContainText("Summary");

  // writing: a new paragraph, Enter starts the next one, the toolbar makes a word bold
  await sheet.getByRole("button", { name: "Click to write…" }).click();
  await page.getByLabel("New paragraph").fill("First new paragraph.");
  await page.keyboard.press("Enter");
  await page.getByLabel("New paragraph").fill("Second one with strength.");
  await page.getByLabel("New paragraph").evaluate((el: HTMLTextAreaElement) => {
    const at = el.value.indexOf("strength");
    el.setSelectionRange(at, at + "strength".length);
  });
  await page.getByRole("button", { name: "Bold" }).click();
  await page.getByLabel("New paragraph").press("Enter");
  await page.keyboard.press("Escape");
  await expect(sheet.getByText("First new paragraph.")).toHaveCount(1);
  await expect(sheet.locator("strong", { hasText: "strength" })).toHaveCount(1);

  // typed as fast as the keyboard goes: every paragraph once, in order
  await sheet.getByRole("button", { name: "Click to write…" }).click();
  for (const word of ["alpha", "bravo", "charlie", "delta", "echo"]) await page.keyboard.type(`${word}\n`);
  await page.keyboard.press("Escape");
  await expect.poll(async () => {
    const { documents } = await (await page.request.get(`${API}/documents`)).json();
    const doc = await (await page.request.get(`${API}/documents/${documents[0].doc_id}`)).json();
    return doc.blocks.map((b: { text?: string }) => b.text).filter((t?: string) => /^(alpha|bravo|charlie|delta|echo)$/.test(t ?? "")).join(" ");
  }).toBe("alpha bravo charlie delta echo");

  // the style list turns the paragraph into a heading, which the outline lists
  await sheet.getByText("First new paragraph.").click();
  await page.getByLabel("Paragraph style").selectOption("h2");
  await expect(page.getByRole("navigation", { name: "Outline" })).toContainText("First new paragraph.");

  // table: inserted and edited in place
  await page.getByLabel("Insert", { exact: true }).selectOption("table");
  await page.getByLabel("Cell 2, 1").fill("Cell text");
  await page.getByLabel("Cell 2, 2").click();
  await page.getByLabel("Cell 2, 2").blur();
  await expect.poll(async () => {
    const { documents } = await (await page.request.get(`${API}/documents`)).json();
    return (await (await page.request.get(`${API}/documents/${documents[0].doc_id}`)).text()).includes("Cell text");
  }).toBe(true);

  await page.getByLabel("Upload picture").setInputFiles({ name: "dot.png", mimeType: "image/png", buffer: PNG });
  await expect(sheet.getByTestId("block-image-picture")).toBeVisible();

  // a drawing made with Paint, taken into the document
  await page.getByLabel("Insert", { exact: true }).selectOption("drawing");
  const dialog = page.getByRole("dialog", { name: "Drawing" });
  const surface = dialog.locator("canvas").first();
  await expect(surface).toBeVisible();
  await page.waitForTimeout(800);
  const box = (await surface.boundingBox())!;
  await page.mouse.move(box.x + box.width * 0.3, box.y + box.height * 0.4);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.5, box.y + box.height * 0.6, { steps: 8 });
  await page.mouse.up();
  await page.waitForTimeout(800);
  await dialog.getByRole("button", { name: "Insert into document" }).click();
  await expect(sheet.getByTestId("block-drawing-picture")).toBeVisible();

  // and opened again in Paint, updated
  await sheet.getByTestId("block-drawing").click();
  await page.getByRole("button", { name: "Edit in Paint" }).click();
  await expect(dialog.locator("canvas").first()).toBeVisible();
  await page.waitForTimeout(1200);
  await dialog.getByRole("button", { name: "Update drawing" }).click();
  await expect(dialog).toHaveCount(0);

  // undo, redo, find and replace
  await page.getByRole("button", { name: "Find & replace" }).click();
  await page.getByLabel("Find", { exact: true }).fill("Background");
  await page.getByLabel("Replace with").fill("Context");
  await page.getByRole("button", { name: "Replace all" }).click();
  await expect(sheet.getByTestId("block-heading").getByText("Context")).toBeVisible();
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(sheet.getByTestId("block-heading").getByText("Background")).toBeVisible();
  await page.getByRole("button", { name: "Redo" }).click();
  await expect(sheet.getByTestId("block-heading").getByText("Context")).toBeVisible();

  await page.screenshot({ path: "test-results/documents-panel.png" });
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: ".docx", exact: true }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe("Project report.docx");
  expect(readFileSync((await file.path())!).subarray(0, 2).toString()).toBe("PK");
  await file.saveAs("test-results/documents-panel.docx");

  // the downloaded file opens again, with a note on what was not taken over
  await page.getByLabel("Open document file").setInputFiles("test-results/documents-panel.docx");
  await expect(page.getByRole("status")).toContainText("Opened", { timeout: 30_000 });
  await expect(sheet.getByText("Cell text")).toBeVisible();

  const preview = page.getByRole("button", { name: "Print preview" });
  if (await preview.isEnabled()) {
    await preview.click();
    await expect(page.getByTitle("Print preview")).toBeVisible({ timeout: 90_000 });
    await page.screenshot({ path: "test-results/documents-preview.png" });
    await page.getByRole("button", { name: "Edit", exact: true }).click();
  }

  // a real agent turn in the panel chat (needs a signed-in claude CLI: CLAUDE_CONFIG_DIR, costs a few cents)
  if (process.env.CORVIN_DOCUMENTS_AGENT === "1") {
    const composer = page.getByPlaceholder(/Message Corvin/);
    await composer.fill("Add a heading Ravens with two sentences and a small drawing of a bird to this document.");
    await composer.press("Enter");
    await expect(sheet.getByTestId("block-heading").getByText(/Ravens/i)).toBeVisible({ timeout: 180_000 });
    await page.screenshot({ path: "test-results/documents-agent.png" });
  }
  expect(errors).toEqual([]);
});
