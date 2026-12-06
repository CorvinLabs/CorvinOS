/**
 * Daily Start dictation through the console's own speech path, with a fake microphone that plays a recorded sentence.
 * Runs AFTER daily-start-website-prompt.spec.ts (file order) on the same fresh backend, where the prompt installed the plugin.
 * Chromium's Web Speech API needs Google's service, so the test removes it and the hook takes the console's fallback:
 * MediaRecorder -> POST /v1/console/voice/transcribe. Skipped without DAILY_START_DICTATION_WAV.
 */
import fs from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";

const API = "/v1/console";
const WAV = process.env.DAILY_START_DICTATION_WAV ?? "";
const LOG = process.env.DAILY_START_E2E_LOG ?? "";

test.skip(!WAV || !fs.existsSync(WAV), "DAILY_START_DICTATION_WAV (a recording of a sentence) is not set");
test.use({
  launchOptions: { args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", `--use-file-for-fake-audio-capture=${WAV}`] },
  permissions: ["microphone"],
});

test("the dictated sentence 'Erinnere mich morgen um neun an den Zahnarzt' lands in the panel, the KB and the chat", async ({ page }) => {
  test.setTimeout(120_000);
  // Chromium's Web Speech API needs Google's service; the console's own fallback is the transcription route
  await page.addInitScript(() => {
    const w = window as unknown as Record<string, unknown>;
    delete w.webkitSpeechRecognition;
    delete w.SpeechRecognition;
  });
  await page.goto(`${API}/auth/local-login`);
  const before = (await (await page.request.get(`${API}/daily-start/state`)).json()).entries as { title: string }[];
  const n0 = before.filter((e) => e.title === "Zahnarzt").length;
  await page.goto("/console/app/daily-start", { waitUntil: "domcontentloaded" });
  await page.getByTestId("daily-start-mic").click();
  await page.waitForTimeout(5_500);
  await page.getByTestId("daily-start-mic").click();
  await expect(page.getByTestId("daily-start-input")).toHaveValue(/morgen um neun an den Zahnarzt/i, { timeout: 60_000 });
  await page.getByTestId("daily-start-send").click();
  await expect(page.getByTestId("daily-start-reply")).toContainText("Zahnarzt");
  const st = await (await page.request.get(`${API}/daily-start/state`)).json();
  const mine = (st.entries as { title: string; source: string; kind: string; due: string; kb: { state: string; ref: string } }[])
    .filter((x) => x.title === "Zahnarzt");
  expect(mine.length).toBe(n0 + 1);
  const e = mine.find((x) => x.source === "voice");
  expect(e?.kind).toBe("reminder");
  expect(e?.due).toMatch(/T09:00/);
  expect(e?.kb.state).toBe("ok");
  // the knowledge base: the task the entry names exists in the project's KB
  const proj = await (await page.request.get(`${API}/projects/daily-start`)).json();
  const tasks = fs.readdirSync(path.join(proj.path, "docs", "kb", "tasks"));
  expect(tasks.some((f) => f.startsWith(`${e?.kb.ref}-`))).toBe(true);
  // the chat: the dictated sentence and the answer are a turn of "Daily Start"
  const turns = (await (await page.request.get(`${API}/chat/sessions/${st.talk_sid}/turns`)).json()).turns as
    { role: string; parts: { text?: string }[] }[];
  expect(turns.some((t) => t.role === "user" && /morgen um neun an den Zahnarzt/i.test(t.parts.map((p) => p.text ?? "").join(" ")))).toBe(true);
  if (LOG) fs.appendFileSync(LOG, `${new Date().toISOString()} dictation: ${JSON.stringify(e)}\n`);
});
