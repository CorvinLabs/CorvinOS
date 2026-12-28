/**
 * Slides on a FRESH install: boot alone installs and enables the plugin, and a person builds a deck in the
 * browser and downloads it as .pptx. Nothing in this file installs anything.
 *
 * Run (built SPA):  npx playwright test -c playwright.fresh-install.config.ts slides-default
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

test("a fresh install has Slides; a person builds a deck and downloads it", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await login(page);
  await expect.poll(async () => (await page.request.get(`${API}/slides/decks`)).status(),
    { timeout: 100_000, intervals: [2_000] }).toBe(200);

  // preinstalled like Paint and CorvinTV, and listed in the marketplace
  const standard = (await (await page.request.get(`${API}/api/v1/marketplace/default-plugins`)).json()).plugins as any[];
  for (const id of ["plugin:buildin-media-corvintv", "plugin:buildin-media-paint", "plugin:buildin-media-slides"]) {
    expect(standard.find((p) => p.index_id === id), id).toMatchObject({ offered: true, installed: true, enabled: true });
  }
  const listed = await (await page.request.get(`${API}/api/v1/marketplace/plugins?limit=200`)).json();
  expect(JSON.stringify(listed)).toContain("plugin:buildin-media-slides");

  await page.goto("/console/app/slides", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("link", { name: "Slides" })).toBeVisible({ timeout: 45_000 });

  await page.getByLabel("New presentation title").fill("Launch plan");
  await page.getByRole("button", { name: "Create" }).click();
  const canvas = page.getByLabel("Slide canvas");
  await expect(page.getByLabel("Slide title", { exact: true })).toHaveValue("Launch plan");

  // a text box, edited through the properties bar
  await page.getByRole("tab", { name: "Insert" }).click();
  await page.getByRole("button", { name: "Text box" }).click();
  const text = canvas.getByTestId("element-text");
  await expect(text).toBeVisible();
  await text.click();
  await page.getByLabel("Element text").fill("Ship on Friday");
  await page.getByLabel("Speaker notes").click();
  await expect(canvas.getByText("Ship on Friday")).toBeVisible();

  // a shape, moved with the mouse: the new place is stored
  await page.getByLabel("Insert shape").selectOption("star");
  const star = canvas.getByTestId("element-shape");
  await expect(star).toBeVisible();
  const before = (await star.boundingBox())!;
  await page.mouse.move(before.x + before.width / 2, before.y + before.height / 2);
  await page.mouse.down();
  await page.mouse.move(before.x + before.width / 2 + 90, before.y + before.height / 2 + 30, { steps: 5 });
  await page.mouse.up();
  await expect.poll(async () => (await star.boundingBox())!.x).toBeGreaterThan(before.x + 50);

  await page.getByLabel("Upload image").setInputFiles({ name: "dot.png", mimeType: "image/png", buffer: PNG });
  await expect(canvas.getByTestId("element-image")).toBeVisible();

  // a drawing made with Paint, on this slide
  await page.getByRole("button", { name: "Drawing (Paint)" }).click();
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
  await dialog.getByRole("button", { name: "Insert into slide" }).click();
  await expect(canvas.getByTestId("element-drawing")).toBeVisible();

  // second slide, undo
  await page.getByRole("tab", { name: "Home" }).click();
  await page.getByRole("button", { name: "New slide" }).click();
  await expect(page.getByRole("button", { name: /^Slide 2:/ })).toBeVisible();
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.getByRole("button", { name: /^Slide 2:/ })).toHaveCount(0);

  // the notes are read aloud through the voice chain and the audio lands on the slide
  await page.getByLabel("Speaker notes").fill("This is a test of the narration.");
  await page.getByLabel("Slide title", { exact: true }).click();
  await page.getByRole("button", { name: "Speak", exact: true }).click();
  await expect(page.getByLabel("Narration")).toBeVisible({ timeout: 90_000 });

  await page.screenshot({ path: "test-results/slides-panel.png" });
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download .pptx" }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe("Launch plan.pptx");
  expect(readFileSync((await file.path())!).subarray(0, 2).toString()).toBe("PK");
  await file.saveAs("test-results/slides-panel.pptx");

  // presenting, full screen: nothing speaks until Enter; the arrows move; B blanks
  await page.getByRole("button", { name: "Present", exact: true }).click();
  const show = page.getByTestId("presentation");
  const narration = page.getByTestId("present-narration");
  await expect(show.getByTestId("present-counter")).toHaveText("1 / 1");
  await page.waitForTimeout(800);
  expect(await narration.evaluate((a: HTMLAudioElement) => a.paused)).toBe(true);
  await page.keyboard.press("Enter");
  await expect.poll(() => narration.evaluate((a: HTMLAudioElement) => !a.paused && a.currentTime > 0)).toBe(true);
  await page.keyboard.press("Enter");
  await expect.poll(() => narration.evaluate((a: HTMLAudioElement) => a.paused)).toBe(true);
  const slider = (await show.getByLabel("Narration position").boundingBox())!;
  await page.mouse.click(slider.x + slider.width * 0.6, slider.y + slider.height / 2); // seek with the mouse
  await expect.poll(() => narration.evaluate((a: HTMLAudioElement) => a.currentTime / a.duration)).toBeGreaterThan(0.45);
  await page.keyboard.press("b");
  await expect(show.getByTestId("present-blank")).toBeVisible();
  await page.keyboard.press("b");
  await page.screenshot({ path: "test-results/slides-present.png" });
  await page.keyboard.press("Escape");
  await expect(show).toHaveCount(0);

  // presenter view with its audience window: the window follows, and its keys drive the presenter
  await page.getByRole("tab", { name: "Home" }).click();
  await page.getByRole("button", { name: "New slide" }).click();
  await expect(page.getByRole("button", { name: /^Slide 2:/ })).toBeVisible();
  await page.getByRole("button", { name: /^Slide 1:/ }).click();
  await page.getByRole("button", { name: "Presenter view" }).click();
  await expect(page.getByTestId("present-notes")).toHaveText("This is a test of the narration.");
  const popup = page.waitForEvent("popup");
  await page.getByRole("button", { name: "Open audience window" }).click();
  const audience = await popup;
  await expect(audience.getByTestId("audience").getByText("Ship on Friday")).toBeVisible({ timeout: 30_000 });
  await audience.getByTestId("audience").click({ position: { x: 5, y: 5 } }); // full screen
  await audience.keyboard.press("PageDown"); // a clicker in front of the audience window
  await expect(page.getByTestId("present-counter")).toHaveText("2 / 2");
  await expect(audience.getByTestId("audience").getByText("New slide")).toBeVisible();
  await page.keyboard.press("ArrowLeft");
  await expect(audience.getByTestId("audience").getByText("Ship on Friday")).toBeVisible();
  await audience.keyboard.press("Enter");
  await expect.poll(() => narration.evaluate((a: HTMLAudioElement) => !a.paused)).toBe(true);
  await page.screenshot({ path: "test-results/slides-presenter.png" });
  await page.keyboard.press("Escape");
  await expect.poll(() => audience.isClosed()).toBe(true);
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.getByRole("button", { name: /^Slide 2:/ })).toHaveCount(0);

  // a theme, visible in the preview
  await page.getByRole("tab", { name: "Design" }).click();
  await page.getByLabel("Theme", { exact: true }).selectOption("dark");
  await expect(canvas.locator('rect[fill="#14182a"]').first()).toBeVisible();

  // the downloaded file opens again, with a note on what was not taken over
  await page.getByLabel("Open presentation file").setInputFiles("test-results/slides-panel.pptx");
  await expect(page.getByRole("status")).toContainText("Opened", { timeout: 30_000 });
  await expect(canvas.getByText("Ship on Friday")).toBeVisible();

  // a real agent turn in the panel chat (needs a signed-in claude CLI: CLAUDE_CONFIG_DIR, costs a few cents)
  if (process.env.CORVIN_SLIDES_AGENT === "1") {
    const composer = page.getByPlaceholder(/Message Corvin/);
    await composer.fill("Add one slide with the title Ravens and three short bullet points about ravens to this deck.");
    await composer.press("Enter");
    await expect(page.getByRole("button", { name: /^Slide \d+: .*Ravens/i })).toBeVisible({ timeout: 180_000 });
    await page.getByRole("button", { name: /^Slide \d+: .*Ravens/i }).click();
    await page.screenshot({ path: "test-results/slides-agent.png" });
  }
  expect(errors).toEqual([]);
});
