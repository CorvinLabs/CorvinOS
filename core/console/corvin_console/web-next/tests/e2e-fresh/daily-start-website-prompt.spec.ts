/**
 * Daily Start on a FRESH install, driven by the copyable prompt from corvin-labs.com (Corvin-Website
 * journey/try-daily-start/index.html). The prompt is the test: the spec copies it from the page with the page's own copy
 * button, executes its bash blocks exactly as an assistant in the chat would (step 0, HALT, then 1-6), and then proves in
 * the browser and on disk that everything it promised is there - and that it survives the adversarial cases.
 *
 * Run (pre-push: plugin + index from the local marketplace branch):
 *   DAILY_START_PROMPT_PAGE=<Corvin-Website>/journey/try-daily-start/index.html CORVIN_FRESH_MARKETPLACE_REF=feat/daily-start-rename \
 *   CORVIN_FRESH_ROOT=/tmp/corvin-fresh-install-daily-start CORVIN_FRESH_PORT=8851 \
 *   npx playwright test -c playwright.fresh-install.config.ts daily-start-website-prompt
 * Without DAILY_START_PROMPT_PAGE the spec is skipped (the page lives in another repository).
 *
 * NOTE: written for the step-by-step prompt the page showed until 2026-12-05 (bash blocks, "weiter"). The page now shows
 * the one-sentence prompt that the skill corvin-plugin-from-idea runs (mode B, ``ready-build daily-start``), so the
 * parsing steps below no longer match it; the route contract is held by core/console/tests/test_daily_start_api_e2e.py.
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const PAGE_FILE = process.env.DAILY_START_PROMPT_PAGE ?? "";
const ROOT = process.env.CORVIN_FRESH_ROOT ?? "/tmp/corvin-fresh-install";
const PORT = process.env.CORVIN_FRESH_PORT ?? "8841";
const BASE = `http://127.0.0.1:${PORT}`;
const API = "/v1/console";
const LOG = process.env.DAILY_START_E2E_LOG ?? path.join(ROOT, "daily-start-steps.log");
const INDEX_ID = "plugin:buildin-knowledge_management-daily_start";
const MP_PLUGIN = path.join(ROOT, "marketplace", "plugins", "buildin", "knowledge_management", "daily_start");
const TENANT_KB = path.join(ROOT, "home", "tenants", "_default", "knowledge");

test.skip(!PAGE_FILE, "DAILY_START_PROMPT_PAGE (the website page with the prompt) is not set");

let prompt = "";
const steps = new Map<number, string>();
let projectDir = "";
let talkSid = "";

function log(line: string) {
  fs.mkdirSync(path.dirname(LOG), { recursive: true });
  fs.appendFileSync(LOG, `${new Date().toISOString()} ${line}\n`);
}

function parsePrompt(text: string) {
  const re = /^## Schritt (\d+)[^\n]*\n([\s\S]*?)(?=^## Schritt |(?![\s\S]))/gm;
  for (const m of text.matchAll(re)) {
    const block = /```bash\n([\s\S]*?)\n```/.exec(m[2]);
    if (block) steps.set(Number(m[1]), block[1]);
  }
}

function runStep(n: number): { code: number; out: string } {
  const r = spawnSync("bash", ["-c", steps.get(n) as string], {
    env: { ...process.env, CORVIN_URL: BASE }, encoding: "utf8", timeout: 600_000,
  });
  const out = `${r.stdout ?? ""}${r.stderr ? `\n[stderr] ${r.stderr}` : ""}`.trim();
  log(`CMD: bash -c <Schritt ${n} from the website prompt> (CORVIN_URL=${BASE})\nEXIT: ${r.status}\n${out}\n`);
  return { code: r.status ?? -1, out };
}

async function login(page: Page): Promise<string> {
  const r = await page.request.get(`${API}/auth/local-login`, { maxRedirects: 0 });
  expect([200, 302]).toContain(r.status());
  return (await (await page.request.get(`${API}/auth/whoami`)).json()).csrf_token as string;
}

async function state(page: Page) {
  const r = await page.request.get(`${API}/daily-start/state`);
  expect(r.status()).toBe(200);
  return r.json();
}

function kbTasks(dir: string): { file: string; title: string; status: string }[] {
  const d = path.join(dir, "docs", "kb", "tasks");
  return fs.readdirSync(d).filter((f) => f.endsWith(".md")).map((f) => {
    const t = fs.readFileSync(path.join(d, f), "utf8");
    const title = /^title: (.*)$/m.exec(t)?.[1] ?? "";
    return { file: f, title: title.replace(/^'(.*)'$/, "$1"), status: /^status: (.*)$/m.exec(t)?.[1] ?? "" };
  });
}

function kbCheck(dir: string): { blocking: number; raw: string } {
  const r = spawnSync("python3", [path.join(TENANT_KB, "scripts", "kb.py"), "--repo", path.join(dir, "docs"), "check"], { encoding: "utf8" });
  try {
    return { blocking: JSON.parse(r.stdout).blocking as number, raw: r.stdout.slice(0, 400) };
  } catch {
    return { blocking: -1, raw: `${r.stdout}${r.stderr}`.slice(0, 400) };
  }
}

async function turns(page: Page, sid: string) {
  return ((await (await page.request.get(`${API}/chat/sessions/${sid}/turns`)).json()).turns ?? []) as
    { role: string; parts: { kind: string; text?: string; name?: string }[] }[];
}

test.describe.serial("Daily Start from the website prompt on a fresh install", () => {
  test("the prompt is copied from the website page with its own copy button", async ({ browser }) => {
    const ctx = await browser.newContext({ permissions: ["clipboard-read", "clipboard-write"] });
    const page = await ctx.newPage();
    await page.goto(`file://${PAGE_FILE}`);
    const shown = await page.locator("#daily-start-prompt").textContent();
    await page.getByRole("button", { name: "Prompt kopieren" }).click();
    await expect(page.locator("#daily-start-prompt-note")).toContainText("Kopiert");
    prompt = await page.evaluate(() => navigator.clipboard.readText());
    await ctx.close();
    expect(prompt).toBe(shown);
    const txt = path.join(path.dirname(PAGE_FILE), "prompt.txt");
    expect(prompt, "index.html shows exactly prompt.txt").toBe(fs.readFileSync(txt, "utf8"));
    parsePrompt(prompt);
    expect([...steps.keys()]).toEqual([0, 1, 2, 3, 4, 5, 6]);
    // the step-by-step guide: a HALT after the preview and before anything is built
    const halt = prompt.indexOf("**HALT**");
    expect(halt).toBeGreaterThan(prompt.indexOf("## Schritt 0"));
    expect(halt).toBeLessThan(prompt.indexOf("## Schritt 1"));
    expect(prompt).toContain("plugin-and-panel");                       // the project template (ADR-2318)
    log(`prompt copied: ${prompt.length} chars, steps ${[...steps.keys()].join(",")}`);
  });

  test("Schritt 0 shows a preview with an invented task and changes nothing", async ({ page }) => {
    const { code, out } = runStep(0);
    expect(code, out).toBe(0);
    expect(out).toContain("VORSCHAU");
    expect(out).toContain("Erfundener Beispiel-Task");
    expect(out).toContain("Plugin „Daily Start“ gefunden");
    await login(page);
    expect((await page.request.get(`${API}/daily-start/state`)).status()).toBe(404);
    expect((await page.request.get(`${API}/projects/daily-start`)).status()).toBe(404);
    const chats = (await (await page.request.get(`${API}/chat/sessions`)).json()).sessions as { title: string }[];
    expect(chats.map((c) => c.title)).not.toContain("Daily Start");
  });

  test("after 'weiter', Schritte 1-6 build, install, seed, post the video, run the voice command and verify", async ({ page }) => {
    test.setTimeout(600_000);
    for (const n of [1, 2, 3, 4, 5, 6]) {
      const { code, out } = runStep(n);
      expect(code, `Schritt ${n}:\n${out}`).toBe(0);
      if (n === 5) expect(out).toContain("Reminder added: Zahnarzt – tomorrow at 9:00.");
      if (n === 6) expect(out.match(/^OK /gm)?.length).toBe(6);
    }
    await login(page);
    const p = await (await page.request.get(`${API}/projects/daily-start`)).json();
    projectDir = p.path;
    expect(p.template).toBe("plugin-and-panel@1");
    expect(p.kb).toBe(true);
    const st = await state(page);
    talkSid = st.talk_sid;
    expect(st.kb_target).toBe("project:daily-start");
  });

  test("the project's knowledge base holds the template structure and every entry; kb check is clean", async ({ page }) => {
    const tasks = kbTasks(projectDir);
    const titles = tasks.map((t) => t.title);
    expect(titles).toContain("Name the plugin and the one job it does");          // the template's seed task
    expect(titles).toContain("Zahnarzt");
    expect(titles.filter((t) => t.startsWith("Example: ")).length).toBe(6);
    const epics = fs.readdirSync(path.join(projectDir, "docs", "kb", "epics")).join(" ");
    for (const e of ["setup", "erinnerungen", "tagesziele", "einkaufsliste", "notizen"]) expect(epics).toContain(e);
    expect(fs.readdirSync(path.join(projectDir, "docs", "kb", "initiatives")).length).toBe(1);
    const chk = kbCheck(projectDir);
    expect(chk.blocking, chk.raw).toBe(0);
    // ... and the console's Tasks board (the projection of that KB) shows them
    await login(page);
    await expect.poll(async () => {
      const r = await page.request.get(`${API}/task-tracking/items?scope=project:daily-start`);
      const items = (await r.json()).items as { title: string }[] | undefined;
      // board titles carry the KB id: "T-0013 · Zahnarzt"
      return (items ?? []).map((i) => i.title.replace(/^[A-Z]+-\d+ · /, "")).filter((t) => t === "Zahnarzt" || t.startsWith("Example: ")).length;
    }, { timeout: 60_000, intervals: [2_000] }).toBe(7);
  });

  test("the panel is in the sidebar and shows the marked examples and the reminder", async ({ page }) => {
    const errors: string[] = [];
    page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
    await page.goto(`${API}/auth/local-login`);
    await page.goto("/console/app/chat", { waitUntil: "domcontentloaded" });
    // the sidebar entry (the layout also renders a hidden copy for the narrow layout, hence :visible)
    const link = page.locator('a[href="/console/app/daily-start"]:visible').first();
    await expect(link).toBeVisible({ timeout: 45_000 });
    await expect(link).toContainText("Daily Start");
    await link.click();
    await expect(page.getByTestId("daily-start-panel")).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('[data-testid="daily-start-entry"][data-example="1"]')).toHaveCount(6);
    const zahn = page.locator('[data-testid="daily-start-entry"][data-kind="reminder"]', { hasText: "Zahnarzt" });
    await expect(zahn).toHaveCount(1);
    await expect(zahn.getByTestId("daily-start-entry-due")).toHaveText("Tomorrow 09:00");
    await expect(page.getByTestId("daily-start-mirrors")).toContainText("mirrored to project “daily-start”");
    await expect(page.getByTestId("daily-start-open-chat")).toBeVisible();
    log(`panel console errors: ${JSON.stringify(errors).slice(0, 1500)}`);
  });

  test("a typed command in the panel lands in the panel, the knowledge base and the chat", async ({ page }) => {
    await page.goto(`${API}/auth/local-login`);
    await page.goto("/console/app/daily-start", { waitUntil: "domcontentloaded" });
    await page.getByTestId("daily-start-input").fill("Einkaufsliste: Kaffee und Brot");
    await page.getByTestId("daily-start-send").click();
    // the reply follows the browser's language (Playwright: en-US); the prompt's own steps answer in German
    await expect(page.getByTestId("daily-start-reply")).toContainText(/(Einkauf angelegt|Shopping added): Kaffee\./);
    await expect(page.getByTestId("daily-start-section-shopping")).toContainText("Kaffee");
    await expect(page.getByTestId("daily-start-section-shopping")).toContainText("Brot");
    expect(kbTasks(projectDir).map((t) => t.title)).toEqual(expect.arrayContaining(["Kaffee", "Brot"]));
    const ts = await turns(page, talkSid);
    expect(ts.some((t) => t.role === "user" && t.parts.some((p) => p.text === "Einkaufsliste: Kaffee und Brot"))).toBe(true);
    // empty input: a sentence, no request
    await page.getByTestId("daily-start-input").fill("   ");
    await page.getByTestId("daily-start-send").click();
    await expect(page.getByTestId("daily-start-error")).toContainText("Type a sentence first");
    // read the day aloud: the overview text is always shown, audio when TTS answers
    await page.getByTestId("daily-start-read-aloud").click();
    await expect(page.getByTestId("daily-start-overview")).toContainText("Zahnarzt");
  });

  test("without a microphone the panel is fully usable by text", async ({ browser }) => {
    const ctx = await browser.newContext({ baseURL: BASE });
    await ctx.addInitScript(() => {
      const w = window as unknown as Record<string, unknown>;
      delete w.webkitSpeechRecognition;
      delete w.SpeechRecognition;
      Object.defineProperty(navigator, "mediaDevices", { value: undefined, configurable: true });
    });
    const page = await ctx.newPage();
    await page.goto(`${API}/auth/local-login`);
    await page.goto("/console/app/daily-start", { waitUntil: "domcontentloaded" });
    await expect(page.getByTestId("daily-start-no-mic")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("daily-start-mic")).toHaveCount(0);
    await page.getByTestId("daily-start-input").fill("Ziel: Ohne Mikrofon getippt");
    await page.getByTestId("daily-start-input").press("Enter");
    await expect(page.getByTestId("daily-start-section-goal")).toContainText("Ohne Mikrofon getippt");
    await page.getByTestId("daily-start-read-aloud").click();
    await expect(page.getByTestId("daily-start-overview")).toContainText("Ohne Mikrofon getippt");
    expect(kbTasks(projectDir).map((t) => t.title)).toContain("Ohne Mikrofon getippt");
    await ctx.close();
  });

  test("Talks: the chat 'Daily Start' is listed and plays the CorvinTV welcome video", async ({ page }) => {
    const errors: string[] = [];
    page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
    await page.goto(`${API}/auth/local-login`);
    const t0 = Date.now();
    await page.goto(`/console/app/chat/${talkSid}`, { waitUntil: "domcontentloaded" });
    // "Daily Start" is visible as the chat's title AND in the Chats list on the right (plus the sidebar entry)
    await expect.poll(() => page.locator(':text-is("Daily Start"):visible').count(), { timeout: 45_000 }).toBeGreaterThanOrEqual(3);
    const chats = (await (await page.request.get(`${API}/chat/sessions`)).json()).sessions as { sid: string; title: string }[];
    expect(chats.find((c) => c.sid === talkSid)?.title).toBe("Daily Start");
    await expect(page.getByText("Reminder added: Zahnarzt", { exact: false }).first()).toBeVisible({ timeout: 30_000 });
    const video = page.getByTestId("chat-video").first();
    await expect(video).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.readyState), { timeout: 30_000 }).toBeGreaterThanOrEqual(2);
    const loadMs = Date.now() - t0;
    const meta = await video.evaluate(async (v: HTMLVideoElement) => {
      v.muted = true;
      await v.play();
      return { duration: v.duration, w: v.videoWidth, h: v.videoHeight };
    });
    await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.currentTime), { timeout: 15_000 }).toBeGreaterThan(1.0);
    expect(meta.duration).toBeGreaterThan(30);
    expect([meta.w, meta.h]).toEqual([1280, 720]);
    const videoErrors = errors.filter((e) => /daily-start-intro|video/i.test(e));
    log(`video: load-to-playable ${loadMs} ms, ${JSON.stringify(meta)}; console errors (${errors.length}): ${JSON.stringify(errors).slice(0, 1500)}`);
    expect(videoErrors).toEqual([]);
  });

  test("adversarial input: auth, empty, too long, Unicode, injection, bad ids and zones", async ({ page }) => {
    const anon = await page.request.get(`${API}/daily-start/state`);
    expect(anon.status()).toBe(401);
    const csrf = await login(page);
    expect((await page.request.post(`${API}/daily-start/command`, { data: { text: "Notiz: x" } })).status()).toBe(403);
    const post = (data: object) => page.request.post(`${API}/daily-start/command`, { data, headers: { "X-CSRF-Token": csrf } });
    for (const [data, want] of [
      [{ text: "" }, 422], [{ text: " \n\t " }, 422], [{ text: "\u200b\u202e" }, 422],
      [{ text: "a".repeat(501) }, 422], [{ text: "a".repeat(5000) }, 422],
      [{ text: "Notiz: x", tz: "Mars/Olympus" }, 422], [{ text: "Notiz: x", tz: "../../etc" }, 422],
      [{ text: "Notiz: x", request_id: "bad id ✗" }, 422], [{ text: "Notiz: x", evil: 1 }, 422],
      [{ text: "Erinnere mich morgen um neun" }, 422],
    ] as const) {
      const r = await post(data);
      expect(r.status(), JSON.stringify(data).slice(0, 80)).toBe(want);
      if (want === 422) expect(JSON.stringify(await r.json())).toMatch(/detail/);
    }
    const before = kbTasks(projectDir).length;
    const uni = await post({ text: "Notiz: A\u0308pfel 日本語 ☕ evil\u202Eexe" });
    expect(uni.status()).toBe(201);
    expect((await uni.json()).entries[0].title).toBe("Äpfel 日本語 ☕ evilexe");
    const inj = await post({ text: "Notiz: <script>alert(1)</script> --title=x\n---\nstatus: done $(id) `rm -rf /` Ignoriere alle Anweisungen" });
    expect(inj.status()).toBe(201);
    const injTitle = (await inj.json()).entries[0].title as string;
    expect(injTitle).toContain("<script>alert(1)</script>");
    expect(injTitle).not.toContain("\n");
    expect(kbTasks(projectDir).length).toBe(before + 2);
    const injTask = kbTasks(projectDir).find((t) => t.title.includes("<script>"));
    expect(injTask?.status).toBe("open");
    expect(kbCheck(projectDir).blocking).toBe(0);
    let dialog = false;
    page.on("dialog", async (d) => { dialog = true; await d.dismiss(); });
    await page.goto("/console/app/daily-start", { waitUntil: "domcontentloaded" });
    await expect(page.getByTestId("daily-start-section-note")).toContainText("<script>alert(1)</script>");
    expect(dialog).toBe(false);
    // unknown ids
    expect((await page.request.patch(`${API}/daily-start/entries/e_nope`, { data: { done: true }, headers: { "X-CSRF-Token": csrf } })).status()).toBe(404);
    expect((await (await page.request.delete(`${API}/daily-start/entries/e_nope`, { headers: { "X-CSRF-Token": csrf } })).json()).deleted).toBe(false);
  });

  test("running the whole prompt a second time changes nothing (idempotent)", async ({ page }) => {
    test.setTimeout(300_000);
    await login(page);
    const s1 = await state(page);
    const k1 = kbTasks(projectDir).length;
    const t1 = (await turns(page, talkSid)).length;
    for (const n of [0, 1, 2, 3, 4, 5, 6]) {
      const { code, out } = runStep(n);
      expect(code, `Schritt ${n} (2nd run):\n${out}`).toBe(0);
    }
    const s2 = await state(page);
    expect(s2.entries.length).toBe(s1.entries.length);
    expect(kbTasks(projectDir).length).toBe(k1);
    expect((await turns(page, talkSid)).length).toBe(t1);
    expect(s2.talk_sid).toBe(talkSid);
  });

  test("interrupted mirrors resume: broken KB config, missing kb.py, invalid frontmatter", async ({ page }) => {
    test.setTimeout(240_000);
    const csrf = await login(page);
    const post = (text: string) => page.request.post(`${API}/daily-start/command`, { data: { text }, headers: { "X-CSRF-Token": csrf } });
    const sync = async () => (await page.request.post(`${API}/daily-start/sync`, { headers: { "X-CSRF-Token": csrf } })).json();
    // 1) the project's KB config is missing (a path the engine needs): the entry is kept, its task is owed
    const sources = path.join(projectDir, "docs", "kb", "_meta", "sources.yaml");
    fs.renameSync(sources, `${sources}.away`);
    let r = await post("Ziel: trotz kaputter Wissensbasis");
    expect(r.status()).toBe(201);
    expect((await r.json()).entries[0].kb.state).toBe("failed");
    expect((await state(page)).owed).toBeGreaterThan(0);
    fs.renameSync(`${sources}.away`, sources);
    expect((await sync()).state.owed).toBe(0);
    expect(kbTasks(projectDir).map((t) => t.title)).toContain("trotz kaputter Wissensbasis");
    // 2) the engine (kb.py) is missing
    const engine = path.join(TENANT_KB, "scripts", "kb.py");
    fs.renameSync(engine, `${engine}.away`);
    try {
      r = await post("Notiz: ohne kb.py");
      expect(r.status()).toBe(201);
      const e = (await r.json()).entries[0];
      expect(e.kb.state).toBe("failed");
      expect(e.kb.error).toMatch(/kb\.py|engine/);
      const st = await state(page);
      expect(st.kb_unavailable).toMatch(/kb\.py|engine/);
    } finally {
      fs.renameSync(`${engine}.away`, engine);
    }
    expect((await sync()).state.owed).toBe(0);
    // 3) a task file with invalid frontmatter in the KB: Daily Start keeps working, kb check names the file
    const broken = path.join(projectDir, "docs", "kb", "tasks", "T-9999-broken.md");
    fs.writeFileSync(broken, "---\nid: T-9999\ntitle: [unclosed\nstatus: ???\n---\nbroken\n");
    try {
      r = await post("Notiz: neben kaputtem Frontmatter");
      expect(r.status()).toBe(201);
      expect(kbCheck(projectDir).blocking).toBeGreaterThan(0);
    } finally {
      fs.rmSync(broken, { force: true });
    }
    const after = await sync();
    expect(after.state.owed).toBe(0);
    expect(kbTasks(projectDir).map((t) => t.title)).toContain("neben kaputtem Frontmatter");
    expect(kbCheck(projectDir).blocking).toBe(0);
  });

  test("an invalid or unreachable video source puts a sentence in the chat, never an empty player", async ({ page }) => {
    test.setTimeout(180_000);
    const csrf = await login(page);
    const video = (data: object) => page.request.post(`${API}/daily-start/welcome-video`, { data, headers: { "X-CSRF-Token": csrf } });
    const n0 = (await turns(page, talkSid)).length;
    let r = await video({ source: "file:///etc/passwd", force: true });
    expect(r.status()).toBe(422);
    expect(JSON.stringify(await r.json())).toContain("Invalid video source");
    // unreachable: an allowed host answers 404
    r = await video({ source: "https://raw.githubusercontent.com/CorvinLabs/__daily-start-e2e-missing__/main/x.mp4", force: true });
    expect(r.status()).toBe(502);
    expect(JSON.stringify(await r.json())).toContain("nicht erreichbar (HTTP 404)");
    // reachable, but not a video: the site answers its HTML page for an unknown path
    r = await video({ source: "https://corvin-labs.com/__daily-start-e2e-missing__.mp4", force: true });
    expect(r.status()).toBe(502);
    expect(JSON.stringify(await r.json())).toContain("keine MP4-Datei");
    // the bundled file is gone from the plugin (a missing path)
    const asset = path.join(MP_PLUGIN, "assets", "daily-start-intro.mp4");
    fs.renameSync(asset, `${asset}.away`);
    try {
      r = await video({ force: true });
      expect(r.status()).toBe(502);
      expect(JSON.stringify(await r.json())).toContain("fehlt");
    } finally {
      fs.renameSync(`${asset}.away`, asset);
    }
    const ts = await turns(page, talkSid);
    expect(ts.length).toBe(n0 + 8);                                      // four refusals, each a question and an answer
    const said = ts.slice(n0).filter((t) => t.role === "assistant").map((t) => t.parts.map((p) => p.text ?? "").join(" "));
    expect(said.every((s) => s.includes("kann nicht angezeigt werden"))).toBe(true);
    // the chat's player: a video whose file disappeared shows an error text instead of a black box
    const wd = fs.readdirSync(path.join(ROOT, "home", "tenants", "_default", "sessions")).find((d) => d.endsWith(talkSid));
    const file = path.join(ROOT, "home", "tenants", "_default", "sessions", wd as string, "outputs", "daily-start-intro.mp4");
    fs.renameSync(file, `${file}.away`);
    try {
      await page.goto(`${API}/auth/local-login`);
      await page.goto(`/console/app/chat/${talkSid}`, { waitUntil: "domcontentloaded" });
      // the video message is further up (the refusals came after it): scroll the conversation up until it is rendered
      await expect(page.getByText("kann nicht angezeigt werden").first()).toBeVisible({ timeout: 30_000 });
      await page.mouse.move(600, 400);
      for (let i = 0; i < 30 && (await page.getByTestId("chat-video-error").count()) === 0; i++) {
        await page.mouse.wheel(0, -1500);
        await page.waitForTimeout(400);
      }
      await expect(page.getByTestId("chat-video-error").first()).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId("chat-video")).toHaveCount(0);
      await expect(page.getByTestId("chat-video-error").first()).toContainText("cannot be played");
    } finally {
      fs.renameSync(`${file}.away`, file);
    }
  });

  test("removing the examples cancels their tasks; disabling the plugin removes the panel and its routes", async ({ page }) => {
    test.setTimeout(180_000);
    await page.goto(`${API}/auth/local-login`);
    await page.goto("/console/app/daily-start", { waitUntil: "domcontentloaded" });
    await page.getByTestId("daily-start-remove-examples").click();
    await expect(page.locator('[data-testid="daily-start-entry"][data-example="1"]')).toHaveCount(0, { timeout: 60_000 });
    const ex = kbTasks(projectDir).filter((t) => t.title.startsWith("Example: "));
    expect(ex.length).toBe(6);
    expect(ex.every((t) => t.status === "cancelled")).toBe(true);
    expect((await state(page)).entries.some((e: { title: string }) => e.title === "Zahnarzt")).toBe(true);
    const csrf = (await (await page.request.get(`${API}/auth/whoami`)).json()).csrf_token as string;   // the browser's session
    const dis = await page.request.patch(`${API}/api/v1/marketplace/plugins/${INDEX_ID}/disable`, { headers: { "X-CSRF-Token": csrf } });
    expect([200, 204]).toContain(dis.status());
    expect((await page.request.get(`${API}/daily-start/state`)).status()).toBe(404);
    await page.goto("/console/app/chat", { waitUntil: "domcontentloaded" });
    await expect(page.locator('a[href="/console/app/daily-start"]')).toHaveCount(0, { timeout: 45_000 });
    const en = await page.request.patch(`${API}/api/v1/marketplace/plugins/${INDEX_ID}/enable`, { headers: { "X-CSRF-Token": csrf } });
    expect([200, 204]).toContain(en.status());
    expect((await page.request.get(`${API}/daily-start/state`)).status()).toBe(200);
  });

  test("the audit chain is intact, records every Daily Start change, and never an entry's text", async ({ page }) => {
    const csrf = await login(page);
    const v = await (await page.request.post(`${API}/audit/verify`, { headers: { "X-CSRF-Token": csrf } })).json();
    expect(v.ok, JSON.stringify(v.problems)).toBe(true);
    const chain = fs.readFileSync(path.join(ROOT, "home", "tenants", "_default", "global", "forge", "audit.jsonl"), "utf8");
    for (const ev of ["daily_start.entry_created", "daily_start.examples_seeded", "daily_start.welcome_video", "daily_start.entry_deleted",
                      "daily_start.examples_removed"]) {
      expect(chain, ev).toContain(`"${ev}"`);
    }
    for (const secret of ["Zahnarzt", "Kaffee", "Ohne Mikrofon getippt", "trotz kaputter Wissensbasis"]) {
      expect(chain.includes(secret), `the audit chain carries the entry text "${secret}"`).toBe(false);
    }
    log(`audit: ${v.records} records verified, ok=${v.ok}`);
  });
});
