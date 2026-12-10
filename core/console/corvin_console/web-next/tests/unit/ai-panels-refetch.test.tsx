/** The sidebar's panel list is fetched again when a chat turn ends, not after the 30 s stale window. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import { useAiPanels } from "@/adapters/ai-panels";
import { useConsoleManifest } from "@/adapters/capabilities";
import { __resetForTests, ensureConnected } from "@/lib/chat-registry";

/** Stands in for the network; the registry's real message path runs. */
class FakeSocket {
  static last: FakeSocket | null = null;
  static OPEN = 1;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  constructor(public url: string) { FakeSocket.last = this; }
  send() {}
  close() {}
}

afterEach(() => { vi.unstubAllGlobals(); __resetForTests(); });

describe("useAiPanels", () => {
  it("shows a panel installed during a turn as soon as the turn ended", async () => {
    let panels: Array<{ id: string; title: string }> = [];
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ panels }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("WebSocket", FakeSocket as unknown as typeof WebSocket);
    __resetForTests();
    ensureConnected("panel-turn");
    FakeSocket.last!.onopen?.();
    const client = new QueryClient();
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    const { result, unmount } = renderHook(() => useAiPanels(), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual([]));
    panels = [{ id: "my-panel", title: "My panel" }];
    await act(async () => { FakeSocket.last!.onmessage?.({ data: JSON.stringify({ type: "done" }) }); });
    await waitFor(() => expect(result.current.data?.map((p) => p.title)).toEqual(["My panel"]));
    const calls = fetchMock.mock.calls.length;
    unmount();
    FakeSocket.last!.onmessage?.({ data: JSON.stringify({ type: "done" }) });
    expect(fetchMock.mock.calls.length).toBe(calls); // the listener is gone
  });

  it("the plugin manifest is fetched again at turn end too", async () => {
    const fetchMock = vi.fn(async () => new Response("{}", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("WebSocket", FakeSocket as unknown as typeof WebSocket);
    __resetForTests();
    ensureConnected("plugin-turn");
    FakeSocket.last!.onopen?.();
    const client = new QueryClient();
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    const { unmount } = renderHook(() => useConsoleManifest(), { wrapper });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await act(async () => { FakeSocket.last!.onmessage?.({ data: JSON.stringify({ type: "done" }) }); });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    unmount();
  });
});
