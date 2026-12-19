/**
 * The voice summary (text + player) of a finished task shows directly under its
 * answer: found from the server's durable list, not from a live push that is lost
 * whenever no socket happens to be listening.
 */
import * as React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";
import { assignRecaps, RECAP_PENDING_MS } from "@/lib/task-recaps";
import { RecapProvider, useRecapProvider } from "@/hooks/use-task-recaps";
import { VoiceSummaryFooter } from "@/pages/chat";
import type { ChatMessage } from "@/lib/chat-registry";
import type { TaskVoiceSummary } from "@/lib/api/voice-summaries";

const SID = "recap-sid";
const URL_LIST = "/v1/console/voice/task-summaries";

const msg = (id: string, ts: number, over: Partial<ChatMessage> = {}): ChatMessage => ({
  id, role: "assistant", ts, parts: [{ kind: "text", text: `Answer ${id}` }], ...over,
});
const recap = (task_id: string, completed_at: number, over: Partial<TaskVoiceSummary> = {}): TaskVoiceSummary => ({
  sid: SID, task_id, title: "t", created_at: completed_at + 20, completed_at, lang: "de",
  text: `Recap ${task_id}`, audio_url: `/v1/console/chat/sessions/${SID}/workdir/voice-summary/tasks/${task_id}.mp3`, ...over,
});

describe("assignRecaps", () => {
  it("anchors each recap to the last answer that started before its task finished", () => {
    const m = [msg("a", 100), msg("b", 200), msg("c", 300)];
    const out = assignRecaps(m, [recap("t1", 150), recap("t2", 320)], false);
    expect(out.get("a")).toMatchObject({ state: "ready", summary: { task_id: "t1" } });
    expect(out.has("b")).toBe(false);
    expect(out.get("c")).toMatchObject({ state: "ready", summary: { task_id: "t2" } });
  });

  it("keeps the newest recap when two land on one answer, and ignores empty ones", () => {
    const out = assignRecaps([msg("a", 100)], [recap("old", 110), recap("new", 120), recap("none", 130, { text: " " })], false);
    expect(out.get("a")).toMatchObject({ summary: { task_id: "new" } });
  });

  it("tolerates a few seconds of clock difference", () => {
    expect(assignRecaps([msg("a", 103)], [recap("t", 100)], false).get("a")?.state).toBe("ready");
    expect(assignRecaps([msg("a", 200)], [recap("t", 100)], false).size).toBe(0);
  });

  it("never anchors to a streaming, side-note, user or textless message", () => {
    const m = [
      msg("s", 100, { streaming: true }), msg("n", 100, { btw: {} as never }),
      msg("u", 100, { role: "user" }), msg("e", 100, { parts: [] }),
    ];
    expect(assignRecaps(m, [recap("t", 150)], true).size).toBe(0);
  });

  it("marks only the newest finished answer as pending, and only without a recap", () => {
    const m = [msg("a", 100), msg("b", 200)];
    expect(assignRecaps(m, [], true).get("b")).toEqual({ state: "pending" });
    expect(assignRecaps(m, [], true).has("a")).toBe(false);
    expect(assignRecaps(m, [], false).size).toBe(0);
    expect(assignRecaps(m, [recap("t", 205)], true).get("b")?.state).toBe("ready");
  });
});

function Harness({ messages, streaming, voiceOn = true }: { messages: ChatMessage[]; streaming: boolean; voiceOn?: boolean }) {
  const value = useRecapProvider(SID, messages, { streaming, voiceOn });
  return (
    <RecapProvider value={value}>
      {messages.map((m) => <VoiceSummaryFooter key={m.id} m={m} onPlay={() => undefined} />)}
    </RecapProvider>
  );
}
const mount = (ui: React.ReactElement) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const r = render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
  return { ...r, rerenderUi: (u: React.ReactElement) => r.rerender(<QueryClientProvider client={qc}>{u}</QueryClientProvider>) };
};
afterEach(() => vi.useRealTimers());

describe("voice summary under the answer", () => {
  it("shows the text and a player as soon as the recap exists", async () => {
    server.use(http.get(URL_LIST, () => HttpResponse.json({ tenant_id: "t", count: 1, now: 1000, summaries: [recap("t1", 150)] })));
    mount(<Harness messages={[msg("a", 100)]} streaming={false} />);
    const card = await screen.findByTestId("task-recap");
    expect(card.textContent).toContain("Recap t1");
    expect(card.querySelector("audio")?.getAttribute("src")).toContain("/voice-summary/tasks/t1.mp3");
    expect(screen.queryByTestId("voice-summary-play")).toBeNull();
  });

  it("shows a pending note the moment a turn ends, then swaps in the recap without a reload", async () => {
    let list: TaskVoiceSummary[] = [];
    let calls = 0;
    server.use(http.get(URL_LIST, () => { calls++; return HttpResponse.json({ tenant_id: "t", count: list.length, now: 1000, summaries: list }); }));
    const live = [msg("a", 100, { streaming: true })];
    const done = [msg("a", 100)];
    const { rerenderUi } = mount(<Harness messages={live} streaming />);
    rerenderUi(<Harness messages={done} streaming={false} />);
    expect(await screen.findByTestId("task-recap-pending")).toBeTruthy();
    const seen = calls;
    list = [recap("t1", 150)];
    // The pending state polls on its own; nothing here triggers a refetch by hand.
    expect((await screen.findByTestId("task-recap", {}, { timeout: 6000 })).textContent).toContain("Recap t1");
    expect(calls).toBeGreaterThan(seen);
    expect(screen.queryByTestId("task-recap-pending")).toBeNull();
  }, 12000);

  it("shows the text at once when its audio is still being made, and the player after", async () => {
    let audio: string | null = null;
    server.use(http.get(URL_LIST, () => HttpResponse.json({ tenant_id: "t", count: 1, now: 1000, summaries: [recap("t1", 150, { audio_url: audio })] })));
    mount(<Harness messages={[msg("a", 100)]} streaming={false} />);
    const card = await screen.findByTestId("task-recap");
    expect(card.querySelector("audio")).toBeNull();
    expect(screen.getByTestId("task-recap-audio-pending")).toBeTruthy();
    audio = "/v1/console/chat/sessions/x/workdir/voice-summary/tasks/t1.mp3";
    await waitFor(() => expect(screen.getByTestId("task-recap").querySelector("audio")).not.toBeNull(), { timeout: 6000 });
  }, 12000);

  it("stops saying 'pending' when no recap comes, and offers the play button again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server.use(http.get(URL_LIST, () => HttpResponse.json({ tenant_id: "t", count: 0, now: 1000, summaries: [] })));
    const { rerenderUi } = mount(<Harness messages={[msg("a", 100, { streaming: true })]} streaming />);
    rerenderUi(<Harness messages={[msg("a", 100)]} streaming={false} />);
    expect(await screen.findByTestId("task-recap-pending")).toBeTruthy();
    await act(async () => { vi.advanceTimersByTime(RECAP_PENDING_MS + 3000); });
    await waitFor(() => expect(screen.queryByTestId("task-recap-pending")).toBeNull());
    expect(screen.getByTestId("voice-summary-play")).toBeTruthy();
  });

  it("keeps the old behaviour when voice is off: the play button, no pending note", async () => {
    server.use(http.get(URL_LIST, () => HttpResponse.json({ tenant_id: "t", count: 0, now: 1000, summaries: [] })));
    const { rerenderUi } = mount(<Harness messages={[msg("a", 100, { streaming: true })]} streaming voiceOn={false} />);
    rerenderUi(<Harness messages={[msg("a", 100)]} streaming={false} voiceOn={false} />);
    expect(await screen.findByTestId("voice-summary-play")).toBeTruthy();
    expect(screen.queryByTestId("task-recap-pending")).toBeNull();
  });

  it("falls back to the play button when the list cannot be loaded", async () => {
    server.use(http.get(URL_LIST, () => new HttpResponse(null, { status: 500 })));
    mount(<Harness messages={[msg("a", 100)]} streaming={false} />);
    expect(await screen.findByTestId("voice-summary-play")).toBeTruthy();
  });
});
