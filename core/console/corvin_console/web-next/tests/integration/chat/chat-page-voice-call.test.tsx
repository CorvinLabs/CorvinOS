/**
 * Voice call in the real ChatPage: the same phone button serves the main chat and
 * its side chat. Only the browser's audio devices and the socket are faked.
 */
import * as React from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, screen, fireEvent, render, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../utils/test-utils';
import { ChatPage as RealChatPage } from '@/pages/chat';
import { ensureConnected, sendMessage, subscribeEvents } from '@/lib/chat-registry';

vi.mock('@/lib/chat-registry', () => ({
  ensureConnected: vi.fn(),
  loadHistory: vi.fn(),
  registerHistoryReader: vi.fn(),
  refreshHistory: vi.fn(),
  sendMessage: vi.fn(() => 'msg-1'),
  cancelTurn: vi.fn(),
  consumePendingTitle: vi.fn(),
  closeSession: vi.fn(),
  subscribeEvents: vi.fn(() => () => {}),
  useChatSession: vi.fn(() => ({
    messages: [],
    streaming: false,
    error: null,
    reconnecting: false,
    latestResultText: null,
    pendingTitle: null,
  })),
}));

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    status: 'authenticated',
    session: { csrf_token: 'test-csrf', uid: 'u-1' },
    logout: vi.fn(),
    refresh: vi.fn(),
  }),
  AuthProvider: ({ children }: { children: React.ReactNode }) => children,
}));

vi.mock('@/hooks/use-tasks-with-live-updates', () => ({
  useTasksWithLiveUpdates: () => ({ tasks: [], isLoading: false, isConnected: false, isPolling: false }),
}));
vi.mock('@/hooks/use-chat-task-status', () => ({
  useChatTaskStatus: () => ({ phase: 'idle', task: null, activeCount: 0, nowS: 0 }),
}));
vi.mock('@/lib/task-db', () => ({
  exportTaskAsJSON: vi.fn(async () => null),
  deleteTask: vi.fn(async () => {}),
}));

const SID = 'sid-main-1';
const SIDE_SID = 'sid-side-1';

// vi.mock factories are hoisted above top-level const declarations - the mock
// state/functions must be created through vi.hoisted() or the factory below
// throws "Cannot access ... before initialization". The session list is
// stateful (a mutable array), not a fixed return value: creating the side
// chat must make it show up on the NEXT listChatSessions() call, exactly
// like the real backend + react-query invalidate->refetch — otherwise this
// test cannot tell "the toggle switched state" from "the toggle switched
// state AND the new session actually becomes visible to the rest of the app".
const { sessionsState, createSideChatSessionMock, listChatSessionsMock } = vi.hoisted(() => {
  const sessionsState = {
    sessions: [
      { sid: 'sid-main-1', chat_key: 'ck-main', title: 'Main', created_at: 0, last_active_at: 0, turn_count: 0, workdir: '', kind: 'main' as const, parent_sid: null as string | null },
    ],
  };
  return {
    sessionsState,
    listChatSessionsMock: vi.fn(async () => ({ sessions: sessionsState.sessions })),
    createSideChatSessionMock: vi.fn(async () => {
      const side = {
        sid: 'sid-side-1', chat_key: 'ck-side', title: 'Idea board', created_at: 0,
        last_active_at: 0, turn_count: 0, workdir: '', kind: 'side' as const, parent_sid: 'sid-main-1',
      };
      sessionsState.sessions = [...sessionsState.sessions, side];
      return { ok: true as const, session: side };
    }),
  };
});

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    listChatSessions: listChatSessionsMock,
    getChatTurns: vi.fn(async () => ({ turns: [] })),
    getProfile: vi.fn(async () => ({
      profile: { identity: { display_language: 'en', default_persona: 'corvin' } },
    })),
    getPerChatEngine: vi.fn(async () => ({
      effective_engine: 'claude_code', source: 'tenant_default', per_chat_model: null,
    })),
    ttsBlob: vi.fn(async () => new Blob(['fake'], { type: 'audio/mpeg' })),
    getSetupStatus: vi.fn(async () => ({
      first_run: true, engine_connected: false, claude_cli_ok: false, anthropic_key_set: false,
      bridges_configured: [], setup_complete: false,
    })),
    createSideChatSession: createSideChatSessionMock,
  };
});

vi.mock('@/components/chat/CanvasPane', () => ({
  CanvasPane: ({ ownerScope, ownerRef }: { ownerScope: string; ownerRef: string }) => (
    <div data-testid="canvas-pane" data-owner-scope={ownerScope} data-owner-ref={ownerRef} />
  ),
}));

function renderRealChatPage(sid: string) {
  return render(
    <MemoryRouter initialEntries={[`/app/chat/${sid}`]}>
      <QueryClientProvider client={createTestQueryClient()}>
        <Routes>
          <Route path="/app/chat/:sid" element={<RealChatPage />} />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

class FakeSocket {
  static OPEN = 1;
  static all: FakeSocket[] = [];
  readyState = 1;
  binaryType = '';
  sent: string[] = [];
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) { FakeSocket.all.push(this); }
  send(data: string) { this.sent.push(data); }
  close() { this.readyState = 3; }
  emit(msg: object) { act(() => this.onmessage?.({ data: JSON.stringify(msg) })); }
}

const stopTrack = vi.fn();

describe('ChatPage voice call', () => {
  beforeEach(() => {
    window.localStorage.clear();
    FakeSocket.all = [];
    stopTrack.mockClear();
    sessionsState.sessions = [
      { sid: SID, chat_key: 'ck-main', title: 'Main', created_at: 0, last_active_at: 0, turn_count: 0, workdir: '', kind: 'main', parent_sid: null },
    ];
    vi.stubGlobal('WebSocket', FakeSocket);
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] })) },
    });
    vi.stubGlobal('AudioContext', class {
      audioWorklet = { addModule: vi.fn(async () => {}) };
      createMediaStreamSource() { return { connect: vi.fn() }; }
      async close() {}
    });
    vi.stubGlobal('AudioWorkletNode', class { port = { onmessage: null }; });
  });
  afterEach(() => { vi.clearAllMocks(); vi.unstubAllGlobals(); });

  it('delegates into the chat, speaks the answer once, and works in the side chat too', async () => {
    let onEvent: (evt: object) => void = () => {};
    (subscribeEvents as ReturnType<typeof vi.fn>).mockImplementation((_sid: string, cb: (evt: object) => void) => {
      onEvent = cb;
      return () => {};
    });
    renderRealChatPage(SID);
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SID));

    fireEvent.click(screen.getByTestId('voice-call-button'));
    const main = FakeSocket.all[0];
    expect(main.url).toContain(`/v1/console/chat/sessions/${SID}/voice-call`);
    main.emit({ type: 'ready' });
    expect(screen.getByTestId('voice-call-bar')).toHaveTextContent('Listening');

    main.emit({ type: 'delegate', text: 'open tasks please' });
    expect((sendMessage as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.slice(0, 2))
      .toEqual([SID, expect.stringContaining('open tasks please')]);

    act(() => onEvent({ type: 'result', text: 'Three tasks are open.', annotation_pending: true }));
    act(() => onEvent({ type: 'result', text: 'Three tasks are open. Extra.' }));
    expect(main.sent.filter((m) => m.includes('announce')))
      .toEqual([JSON.stringify({ type: 'announce', text: 'Three tasks are open.' })]);

    fireEvent.click(screen.getByRole('button', { name: /open side chat/i }));
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SIDE_SID));
    await waitFor(() => expect(main.readyState).toBe(3));
    expect(stopTrack).toHaveBeenCalled();
    expect(screen.queryByTestId('voice-call-bar')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('voice-call-button'));
    const side = FakeSocket.all[1];
    expect(side.url).toContain(`/v1/console/chat/sessions/${SIDE_SID}/voice-call`);
    side.emit({ type: 'ready' });
    side.emit({ type: 'delegate', text: 'an idea for later' });
    expect((sendMessage as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.slice(0, 2))
      .toEqual([SIDE_SID, expect.stringContaining('an idea for later')]);

    fireEvent.click(screen.getByRole('button', { name: /^end call$/i }));
    expect(side.readyState).toBe(3);
    expect(screen.queryByTestId('voice-call-bar')).not.toBeInTheDocument();
  });
});
