/**
 * The voice summary of a finished task, shown under its answer.
 *
 * Source of truth is the server's list (GET /voice/task-summaries), never a live
 * push: a push is lost when no socket listens (reload, reconnect, another tab),
 * the list is always there. The list is refetched fast while a summary is still
 * being made (turn just ended, or its audio is outstanding) and slowly otherwise,
 * and the moment a turn ends, so the summary shows up without any reload.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { listTaskVoiceSummaries } from "@/lib/api";
import type { ChatMessage } from "@/lib/chat-registry";
import { assignRecaps, hasUnfinishedAudio, RECAP_PENDING_MS, type RecapEntry } from "@/lib/task-recaps";

const FAST_MS = 2_000;
const SLOW_MS = 15_000;

type RecapMap = ReadonlyMap<string, RecapEntry>;
const EMPTY: RecapMap = new Map();
const RecapContext = React.createContext<RecapMap>(EMPTY);

export const RecapProvider = RecapContext.Provider;

/** The recap (or "pending" note) of one message, or null. */
export function useRecapFor(messageId: string): RecapEntry | null {
  return React.useContext(RecapContext).get(messageId) ?? null;
}

export function useRecapProvider(
  sid: string,
  messages: readonly ChatMessage[],
  opts: { streaming: boolean; voiceOn: boolean },
): RecapMap {
  const { streaming, voiceOn } = opts;
  const qc = useQueryClient();
  const queryKey = ["task-voice-summaries", "chat", sid];

  // Pending from the moment a turn ends until a recap shows up or the window closes.
  const [pendingSince, setPendingSince] = React.useState<number | null>(null);
  const wasStreaming = React.useRef(streaming);
  React.useEffect(() => {
    if (wasStreaming.current && !streaming) {
      setPendingSince(Date.now());
      void qc.invalidateQueries({ queryKey });
    }
    if (streaming) setPendingSince(null);
    wasStreaming.current = streaming;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streaming, qc, sid]);
  React.useEffect(() => {
    if (pendingSince === null) return;
    const left = pendingSince + RECAP_PENDING_MS - Date.now();
    const t = setTimeout(() => setPendingSince(null), Math.max(0, left));
    return () => clearTimeout(t);
  }, [pendingSince]);

  const waiting = voiceOn && pendingSince !== null;
  const q = useQuery({
    queryKey,
    queryFn: ({ signal }) => listTaskVoiceSummaries(sid, signal),
    enabled: !!sid,
    retry: false,
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      const data = query.state.data?.summaries ?? [];
      return waiting || hasUnfinishedAudio(data) ? FAST_MS : SLOW_MS;
    },
  });

  const summaries = q.data?.summaries;
  // A recap that has arrived ends the wait; an unreadable list must not leave a note hanging.
  return React.useMemo(
    () => assignRecaps(messages, summaries ?? [], waiting && !q.isError),
    [messages, summaries, waiting, q.isError],
  );
}
