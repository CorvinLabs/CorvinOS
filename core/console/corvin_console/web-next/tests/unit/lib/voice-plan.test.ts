import { describe, expect, it } from "vitest";
import type { VoicePlan } from "@/lib/api/profile";
import { planHeadline, planSourceText, planStepDetail, planStepState } from "@/lib/voice-plan";

const plan: VoicePlan = {
  lang: "zh-Hans",
  language: "Mandarin Chinese",
  source: "query",
  speaks_with: "edge",
  last_resort: "piper-other-language",
  steps: [
    { provider: "openai", voice: "shimmer", model: "gpt-4o-mini-tts", accent_hint: true, native: true, ready: false },
    { provider: "edge", voice: "zh-CN-XiaoxiaoNeural", model: "", accent_hint: false, native: true, ready: true },
    { provider: "piper", voice: "", model: "", accent_hint: false, native: false, ready: false },
  ],
};

describe("voice-plan", () => {
  it("marks the provider that speaks, the unready one and the one without a voice", () => {
    expect(plan.steps.map((s) => planStepState(plan, s))).toEqual(["not-ready", "speaks", "no-voice"]);
  });

  it("names model, voice and accent hint, and says when a provider has no voice", () => {
    expect(planStepDetail(plan, plan.steps[0])).toBe("gpt-4o-mini-tts · voice shimmer · Mandarin Chinese accent hint");
    expect(planStepDetail(plan, plan.steps[1])).toBe("zh-CN-XiaoxiaoNeural");
    expect(planStepDetail(plan, plan.steps[2])).toBe("no voice for Mandarin Chinese");
  });

  it("states the speaking provider, and the last resort when none is ready", () => {
    expect(planHeadline(plan)).toBe("Mandarin Chinese is spoken by edge-tts.");
    expect(planHeadline({ ...plan, speaks_with: "" })).toMatch(/^No voice for Mandarin Chinese is ready\. As a last resort/);
  });

  it("explains where the language came from", () => {
    expect(planSourceText({ ...plan, source: "configured_default" })).toMatch(/language you write in/);
    expect(planSourceText({ ...plan, source: "operator_pin" })).toBe("Your language setting.");
    expect(planSourceText(plan)).toBe("");
  });
});
