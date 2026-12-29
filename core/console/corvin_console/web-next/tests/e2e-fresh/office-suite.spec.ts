/**
 * The office suite on a FRESH install, in the browser: one person goes through Sheets, Documents, Slides, Paint and
 * the Storage, and each app uses what the others made. Nothing in this file installs anything.
 *
 * Run (built SPA):  npx playwright test -c playwright.fresh-install.config.ts office-suite
 * Before the plugins are published:  CORVIN_FRESH_MARKETPLACE_REF=<marketplace ref>
 */
import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";

const API = "/v1/console";

async function login(page: Page): Promise<void> {
  const r = await page.request.get(`${API}/auth/local-login`, { maxRedirects: 0 });
  expect([200, 302]).toContain(r.status());
  await expect.poll(async () => (await page.request.get(`${API}/auth/whoami`)).status(), { timeout: 20_000 }).toBe(200);
}

async function type(page: Page, cell: string, value: string): Promise<void> {
  await page.locator(`[data-cell="${cell}"]`).dblclick();
  await page.getByLabel("Cell editor").fill(value);
  await page.getByLabel("Cell editor").press("Enter");
}

test("Sheets, Documents, Slides, Paint and the Storage work on the same files", async ({ page }) => {
  test.setTimeout(400_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("dialog", (d) => { errors.push(`browser dialog: ${d.message()}`); void d.dismiss(); }); // dead inside VS Code
  await login(page);
  for (const path of ["documents", "sheets", "slides/decks", "office/items"]) {
    await expect.poll(async () => (await page.request.get(`${API}/${path}`)).status(),
      { timeout: 150_000, intervals: [2_000] }).toBe(200);
  }
  const manifest = await (await page.request.get(`${API}/capabilities/manifest`)).json();
  const routes = manifest.panels_catalog.panels.map((p: { route: string }) => p.route);
  for (const route of ["/app/storage", "/app/sheets", "/app/documents", "/app/slides", "/app/paint"]) expect(routes).toContain(route);

  // ── Sheets: a table with a formula and a chart ──
  await page.goto("/console/app/sheets", { waitUntil: "domcontentloaded" });
  for (const name of ["Sheets", "Documents", "Storage"]) await expect(page.getByRole("link", { name, exact: true })).toBeVisible({ timeout: 45_000 });
  const nav = page.getByRole("navigation").first();
  await expect(nav.getByText("Workspace", { exact: true })).toBeVisible();
  await page.getByLabel("New spreadsheet title").fill("Revenue");
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.locator('[data-cell="A1"]')).toBeVisible();
  for (const [cell, value] of [["A1", "City"], ["B1", "Revenue"], ["A2", "Berlin"], ["B2", "1200"], ["A3", "Hamburg"], ["B3", "800"],
    ["A4", "Total"], ["B4", "=SUM(B2:B3)"]]) await type(page, cell, value);
  await expect(page.locator('[data-cell="B4"]')).toHaveText("2000");
  // keyboard: select, type over, undo
  await page.locator('[data-cell="B3"]').click();
  await page.keyboard.type("900");
  await page.keyboard.press("Enter");
  await expect(page.locator('[data-cell="B4"]')).toHaveText("2100");
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.locator('[data-cell="B4"]')).toHaveText("2000");
  await page.locator('[data-cell="A1"]').click();
  await page.locator('[data-cell="B1"]').click({ modifiers: ["Shift"] });
  await page.getByRole("button", { name: "Bold" }).click();
  await expect(page.locator('[data-cell="A1"]')).toHaveCSS("font-weight", "700");
  await page.locator('[data-cell="A1"]').click();
  await page.locator('[data-cell="B3"]').click({ modifiers: ["Shift"] });
  await page.getByLabel("Insert chart").selectOption("bar");
  const chart = page.getByRole("region", { name: "Charts" }).getByRole("img");
  await expect.poll(() => chart.evaluate((i: HTMLImageElement) => i.naturalWidth).catch(() => 0)).toBeGreaterThan(500);
  // a chart's title is typed next to the grid, never into it
  await page.getByLabel("Chart title").fill("Revenue by city");
  await page.getByLabel("Chart title").press("Backspace");
  await page.getByLabel("Chart title").press("Enter");
  await page.locator(`[aria-label="Grid"]`).press("Control+Home");
  await expect(page.locator(`[data-cell="A1"]`)).toHaveText("City");
  // copying a formula moves its references; a row far down is reachable
  await page.locator('[data-cell="B4"]').click();
  await page.keyboard.press("Control+c");
  await page.locator('[data-cell="C4"]').click();
  await page.keyboard.press("Control+v");
  await expect(page.locator('[data-cell="C4"]')).toHaveText("0");
  await expect(page.getByLabel("Formula bar")).toHaveValue("=SUM(C2:C3)");
  await page.keyboard.press("Delete");
  await expect(page.locator('[data-cell="C4"]')).toHaveText("");
  for (let i = 0; i < 20; i += 1) await page.keyboard.press("PageDown");
  await page.keyboard.type("far");
  await page.keyboard.press("Enter");
  await expect(page.locator("[data-cell]", { hasText: "far" })).toBeVisible();
  await page.getByRole("button", { name: "Undo" }).click();
  await page.locator('[aria-label="Grid"]').press("Control+Home");
  await expect(page.locator('[data-cell="A1"]')).toBeVisible();
  // leaving a cell for the chat leaves the keyboard there
  await page.locator('[data-cell="F1"]').dblclick();
  await page.getByLabel("Cell editor").fill("x");
  await page.getByPlaceholder(/Message Corvin/).click();
  await page.keyboard.type("hello");
  await expect(page.getByPlaceholder(/Message Corvin/)).toHaveValue("hello");
  await page.getByPlaceholder(/Message Corvin/).fill("");
  await expect(page.locator('[data-cell="F1"]')).toHaveText("x");
  await page.locator('[data-cell="F1"]').click();
  await page.keyboard.press("Delete");
  await page.screenshot({ path: "test-results/office-sheets.png" });
  const xlsx = page.waitForEvent("download");
  await page.getByRole("button", { name: ".xlsx", exact: true }).click();
  const xlsxFile = await xlsx;
  expect(xlsxFile.suggestedFilename()).toBe("Revenue.xlsx");
  expect(readFileSync((await xlsxFile.path())!).subarray(0, 2).toString()).toBe("PK");

  // ── Documents: the range as a linked table, and the chart ──
  await page.goto("/console/app/documents", { waitUntil: "domcontentloaded" });
  await page.getByLabel("New document title").fill("Quarterly report");
  await page.getByRole("button", { name: "Create" }).click();
  const sheet = page.getByRole("article", { name: "Page" });
  await expect(sheet).toBeVisible();
  await page.getByRole("button", { name: "From Storage…", exact: true }).click();
  const picker = page.getByRole("dialog", { name: "Insert from Storage" });
  await picker.getByRole("button", { name: /Revenue/ }).click();
  await picker.getByLabel("Range", { exact: true }).fill("A1:B4");
  await picker.getByRole("button", { name: "Choose" }).click();
  await expect(sheet.getByRole("cell", { name: "Berlin" })).toBeVisible();
  await page.getByRole("button", { name: "From Storage…", exact: true }).click();
  await picker.getByRole("button", { name: /Revenue/ }).click();
  await picker.getByLabel("What to insert").selectOption({ index: 2 });
  await picker.getByRole("button", { name: "Choose" }).click();
  await expect(sheet.getByTestId("block-image-picture")).toBeVisible();

  // the number changes in Sheets; the linked table follows on request
  const books = (await (await page.request.get(`${API}/sheets`)).json()).workbooks;
  const wbId = books.find((w: { title: string }) => w.title === "Revenue").wb_id;
  await page.goto(`/console/app/sheets?wb=${wbId}`, { waitUntil: "domcontentloaded" });
  await type(page, "B2", "5000");
  await expect(page.locator('[data-cell="B4"]')).toHaveText("5800");
  await page.goto("/console/app/documents", { waitUntil: "domcontentloaded" });
  await page.getByRole("button", { name: "Refresh linked tables" }).click();
  await expect(sheet.getByRole("cell", { name: "5800" })).toBeVisible();
  await page.screenshot({ path: "test-results/office-documents.png" });

  // ── Slides: the chart on a slide ──
  await page.goto("/console/app/slides", { waitUntil: "domcontentloaded" });
  await page.getByLabel("New presentation title").fill("Board meeting");
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.getByLabel("Slide title", { exact: true })).toHaveValue("Board meeting");
  await page.getByRole("tab", { name: "Insert" }).click();
  await page.getByRole("button", { name: "From Storage…", exact: true }).click();
  await picker.getByRole("button", { name: /Revenue/ }).click();
  await picker.getByLabel("What to insert").selectOption({ index: 2 });
  await picker.getByRole("button", { name: "Choose" }).click();
  await expect(page.getByLabel("Slide canvas").getByTestId("element-image")).toBeVisible();
  await page.screenshot({ path: "test-results/office-slides.png" });

  // ── Paint: the chart as a drawing to scribble on ──
  await page.goto("/console/app/paint", { waitUntil: "domcontentloaded" });
  await page.getByRole("button", { name: "From Storage…", exact: true }).click();
  const paintPicker = page.getByRole("dialog", { name: "Open a picture or chart in Paint" });
  await paintPicker.getByRole("button", { name: /Revenue/ }).dblclick();
  await expect.poll(async () => (await (await page.request.get(`${API}/office/items?view=all&kind=drawing`)).json()).items.length).toBeGreaterThan(0);
  await expect(page.locator("canvas").first()).toBeVisible();
  await page.waitForTimeout(1200);
  await page.screenshot({ path: "test-results/office-paint.png" });

  // ── Storage: everything in one place, folders, upload, open in another app, trash ──
  await page.goto("/console/app/storage", { waitUntil: "domcontentloaded" });
  const rows = page.getByTestId("storage-item");
  for (const name of ["Revenue", "Quarterly report", "Board meeting"]) await expect(rows.filter({ hasText: name }).first()).toBeVisible();
  await expect(rows.filter({ hasText: "Drawing" }).first()).toBeVisible();
  await page.getByLabel("New", { exact: true }).selectOption("folder");
  await page.getByRole("dialog", { name: "Folder name" }).getByRole("textbox").fill("Quarter");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Quarter", exact: true })).toBeVisible();
  await page.getByLabel("Actions for Quarterly report").selectOption({ label: "Quarter" });
  await expect(rows.filter({ hasText: "Quarterly report" })).toHaveCount(0);
  await page.getByRole("button", { name: "Quarter", exact: true }).click();
  await expect(rows.filter({ hasText: "Quarterly report" })).toBeVisible();
  await page.getByLabel("Folder path").getByRole("button", { name: "My files" }).click();

  await page.getByLabel("Upload files").setInputFiles({ name: "cities.csv", mimeType: "text/csv", buffer: Buffer.from("City;Inhabitants\nBerlin;3700000\n") });
  await expect(rows.filter({ hasText: "cities.csv" })).toBeVisible();
  await page.screenshot({ path: "test-results/office-storage.png" });
  await page.getByLabel("Open cities.csv in").selectOption("sheets");
  await expect(page).toHaveURL(/\/app\/sheets/);
  await expect(page.locator('[data-cell="B2"]')).toHaveText("3700000");

  await page.goto("/console/app/storage", { waitUntil: "domcontentloaded" });
  await page.getByLabel("Actions for Board meeting").selectOption("trash");
  await expect(rows.filter({ hasText: "Board meeting" })).toHaveCount(0);
  expect(JSON.stringify(await (await page.request.get(`${API}/slides/decks`)).json())).not.toContain("Board meeting");
  await page.getByRole("tab", { name: "Trash" }).click();
  await rows.filter({ hasText: "Board meeting" }).getByRole("button", { name: "Restore" }).click();
  await expect(rows).toHaveCount(0);
  await page.getByRole("tab", { name: "All files" }).click();
  await page.getByLabel("Search storage").fill("quarterly");
  await expect(rows).toHaveCount(1);
  await rows.getByRole("button", { name: "Quarterly report", exact: true }).click();
  await expect(page.getByRole("article", { name: "Page" }).getByRole("cell", { name: "5800" })).toBeVisible();

  // a real agent turn in the panel chat (needs a signed-in claude CLI: costs a few cents)
  if (process.env.CORVIN_OFFICE_AGENT === "1") {
    await page.goto(`/console/app/sheets?wb=${wbId}`, { waitUntil: "domcontentloaded" });
    const composer = page.getByPlaceholder(/Message Corvin/);
    await composer.fill("In this spreadsheet put the word Checked into cell D1, then insert the range A1:B4 into the document called Quarterly report.");
    await composer.press("Enter");
    await expect(page.locator('[data-cell="D1"]')).toHaveText("Checked", { timeout: 200_000 });
    await expect.poll(async () => {
      const docs = (await (await page.request.get(`${API}/documents`)).json()).documents;
      const id = docs.find((d: { title: string }) => d.title === "Quarterly report").doc_id;
      const doc = await (await page.request.get(`${API}/documents/${id}`)).json();
      return doc.blocks.filter((b: { type: string; added_by: string }) => b.type === "table" && b.added_by === "agent").length;
    }, { timeout: 200_000, intervals: [3_000] }).toBeGreaterThan(0);
    await page.screenshot({ path: "test-results/office-agent.png" });
  }
  expect(errors).toEqual([]);
});
