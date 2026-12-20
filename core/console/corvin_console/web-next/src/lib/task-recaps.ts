import type { TaskVoiceSummary } from "@/lib/api/voice-summaries";
import type { ChatMessage } from "@/lib/chat-registry";

/** How long a finished turn is announced as "voice summary is being prepared". */
export const RECAP_PENDING_MS = 3 * 60_000;
/** Clock difference tolerated between a message's time and its task's end (seconds). */
export const RECAP_SLACK_S = 5;

export type RecapEntry =
  | { state: "ready"; summary: TaskVoiceSummary }
  | { state: "pending" };

const hasText = (m: ChatMessage): boolean => m.parts.some((p) => p.kind === "text" && p.text.trim() !== "");

/** An answer a recap can belong to: a finished assistant message with text. */
const isFinishedAnswer = (m: ChatMessage): boolean =>
  m.role === "assistant" && !m.streaming && !m.btw && hasText(m);

/**
 * Which message each recap belongs to, and which message still waits for one.
 *
 * A recap carries its task's end time; the message it summarises is the last
 * finished answer that STARTED before that moment (a live message is stamped
 * when it starts streaming, a reloaded one when it was written - both precede
 * the end). The next turn starts after it, so it can never take it over.
 * Pure: the server's list and the message list in, a map by message id out.
 */
export function assignRecaps(
  messages: readonly ChatMessage[],
  summaries: readonly TaskVoiceSummary[],
  pending: boolean,
): Map<string, RecapEntry> {
  const answers = messages.filter(isFinishedAnswer);
  const out = new Map<string, RecapEntry>();
  const doneAt = new Map<string, number>();
  for (const s of summaries) {
    if (!s.task_id || !s.text.trim()) continue;
    const done = s.completed_at ?? s.created_at ?? 0;
    let target: ChatMessage | undefined;
    for (const m of answers) if (m.ts <= done + RECAP_SLACK_S) target = m;
    if (!target) continue;
    if (done >= (doneAt.get(target.id) ?? -Infinity)) {
      doneAt.set(target.id, done);
      out.set(target.id, { state: "ready", summary: s });
    }
  }
  const last = answers[answers.length - 1];
  if (pending && last && !out.has(last.id)) out.set(last.id, { state: "pending" });
  return out;
}

/** True while any recap still lacks its audio: the list is polled quickly until it has it. */
export const hasUnfinishedAudio = (summaries: readonly TaskVoiceSummary[]): boolean =>
  summaries.some((s) => s.task_id && s.text.trim() && !s.audio_url);
