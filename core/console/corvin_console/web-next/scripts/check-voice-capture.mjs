// Runs the voice-call capture worklet in real Chromium with a WAV file as microphone.
// Usage: node scripts/check-voice-capture.mjs <speech.wav>
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { chromium } from "playwright";

const wav = resolve(process.argv[2] ?? "");
const worklet = readFileSync(new URL("../public/voice-capture-worklet.js", import.meta.url));
const server = createServer((req, res) => {
  const js = req.url === "/voice-capture-worklet.js";
  res.setHeader("content-type", js ? "text/javascript" : "text/html");
  res.end(js ? worklet : "<!doctype html><title>capture</title>");
});
await new Promise((ok) => server.listen(0, "127.0.0.1", ok));

const browser = await chromium.launch({
  args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
    `--use-file-for-fake-audio-capture=${wav}`],
});
try {
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  const result = await page.evaluate(async () => {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    const ctx = new AudioContext();
    await ctx.audioWorklet.addModule("voice-capture-worklet.js");
    const node = new AudioWorkletNode(ctx, "voice-capture");
    let samples = 0;
    let loudest = 0;
    node.port.onmessage = (e) => {
      const pcm = new Int16Array(e.data);
      samples += pcm.length;
      const rms = Math.sqrt(pcm.reduce((s, v) => s + (v / 32768) ** 2, 0) / pcm.length);
      loudest = Math.max(loudest, rms);
    };
    ctx.createMediaStreamSource(stream).connect(node);
    await new Promise((ok) => setTimeout(ok, 8000));
    return { samplesPerSecond: Math.round(samples / 8), loudest };
  });
  console.log(JSON.stringify(result));
  const good = Math.abs(result.samplesPerSecond - 16000) < 1500 && result.loudest > 0.02;
  process.exitCode = good ? 0 : 1;
} finally {
  await browser.close();
  server.close();
}
