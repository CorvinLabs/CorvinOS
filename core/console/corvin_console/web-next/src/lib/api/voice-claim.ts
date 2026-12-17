/**
 * api/voice-claim — one owner per spoken voice summary (POST /v1/console/voice/claim).
 *
 * A finished chat turn is claimed by `/voice/tts` itself (see `VoiceClaim` in memory.ts). Audio
 * that already exists — a task's recap, played from its URL — has no synthesis request to carry
 * the claim, so it asks here first. Every client of the chat (this tab, another tab, the console
 * inside the IDE) asks the same server, so the recap is played once.
 */
import { api } from "./client";

/** The claim key of a task recap. */
export const recapClaimKey = (taskId: string): string => `recap:${taskId}`;

/**
 * True when this client may play `key`. Fails OPEN: a console that cannot answer the claim must not
 * make the recap silent (the worst case is the old behaviour, a second voice).
 */
export async function claimVoice(sid: string, key: string, csrf: string): Promise<boolean> {
  try {
    const r = await api<{ granted?: boolean }>("/voice/claim", { method: "POST", body: { sid, key }, csrf });
    return r?.granted !== false;
  } catch {
    return true;
  }
}
