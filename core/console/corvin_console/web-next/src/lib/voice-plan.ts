/**
 * voice-plan — the words the Voice page uses to say which voice speaks the
 * user's language (`GET /v1/console/voice/status` → `voice_plan`).
 *
 * Kept out of the component so the mapping from the server's plan to the
 * sentence the operator reads is testable: a wrong mapping (e.g. calling a
 * provider "ready" that has no voice for the language) is invisible in a
 * screenshot until someone writes in that language.
 */
import type { VoicePlan, VoicePlanStep } from "@/lib/api/profile";

export const PLAN_PROVIDER_LABELS: Record<string, string> = {
  openai: "OpenAI TTS",
  edge: "edge-tts",
  piper: "Piper (offline)",
};

export type PlanStepState = "speaks" | "ready" | "no-voice" | "not-ready";

export function planStepState(plan: VoicePlan, step: VoicePlanStep): PlanStepState {
  if (step.native === false) return "no-voice";
  if (!step.ready) return "not-ready";
  return plan.speaks_with === step.provider ? "speaks" : "ready";
}

/** "gpt-4o-mini-tts · voice nova · accent hint" / "de-DE-KatjaNeural" / "no voice for German". */
export function planStepDetail(plan: VoicePlan, step: VoicePlanStep): string {
  const language = plan.language || plan.lang;
  if (step.native === false) return `no voice for ${language}`;
  if (step.provider === "piper" && !step.voice) return `no offline voice for ${language} yet`;
  const parts: string[] = [];
  if (step.model) parts.push(step.model);
  if (step.voice) parts.push(step.provider === "openai" ? `voice ${step.voice}` : step.voice);
  if (step.accent_hint) parts.push(`${language} accent hint`);
  return parts.join(" · ");
}

/** The one-line headline above the rows. */
export function planHeadline(plan: VoicePlan): string {
  const language = plan.language || plan.lang;
  if (!plan.speaks_with) {
    return `No voice for ${language} is ready. As a last resort an installed offline voice of another language reads it; without one, replies stay text-only.`;
  }
  const label = PLAN_PROVIDER_LABELS[plan.speaks_with] ?? plan.speaks_with;
  return `${language} is spoken by ${label}.`;
}

/** Where the plan's language came from, in operator words. */
export function planSourceText(plan: VoicePlan): string {
  switch (plan.source) {
    case "operator_pin":
      return "Your language setting.";
    case "configured_default":
      return "The install language. Each reply is summarised and spoken in the language you write in; this is the language used when a message does not show one.";
    case "last_resort":
      return "No language is configured, so English is the fallback until you write.";
    default:
      return "";
  }
}
