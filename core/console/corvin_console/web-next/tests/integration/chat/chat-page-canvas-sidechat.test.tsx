/**
 * ChatPage: the side-chat toggle and the always-right canvas pane
 * (ADR-2371 / CONCEPT-0154, operator instruction 2026-12-22).
 *
 * Mounts the REAL ChatPage/ChatPane (not a shallow render) through the same
 * harness `chat-page.test.tsx` already established, so this proves the
 * actual wiring: clicking "Side chat" creates/opens the ADR-2363 side
 * session and re-points the SAME <ChatPane> at it (verified via
 * `ensureConnected` being called with the new sid — the real component's
 * own mount side effect, not a mock of the thing under test); clicking
 * "Canvas" mounts the canvas pane docked to the right.
 *
 * CanvasPane itself is mocked here — its own data-loading/drawing/WS logic
 * is covered by the backend E2E suite (`core/console/tests/test_canvas_routes_e2e.py`)
 * and, for the browser-only canvas-2d/pointer-event parts, by nothing yet
 * (browser automation was unavailable in this environment; flagging rather
 * than claiming visual coverage that doesn't exist).
 */
import * as React from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, fireEvent, render, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../utils/test-utils';
import { ChatPage as RealChatPage } from '@/pages/chat';
import { ensureConnected } from '@/lib/chat-registry';

vi.mock('@/lib/chat-registry', () => ({
  ensureConnected: vi.fn(),
  loadHistory: vi.fn(),
  registerHistoryReader: vi.fn(),
  refreshHistory: vi.fn(),
  sendMessage: vi.fn(() => null),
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

describe('ChatPage: side-chat toggle + always-right canvas pane', () => {
  beforeEach(() => {
    window.localStorage.clear();
    sessionsState.sessions = [
      { sid: SID, chat_key: 'ck-main', title: 'Main', created_at: 0, last_active_at: 0, turn_count: 0, workdir: '', kind: 'main', parent_sid: null },
    ];
    createSideChatSessionMock.mockClear();
    listChatSessionsMock.mockClear();
    (ensureConnected as ReturnType<typeof vi.fn>).mockClear();
  });
  afterEach(() => vi.clearAllMocks());

  it('shows the Side chat and Canvas toggles above a plain chat', async () => {
    renderRealChatPage(SID);
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SID));
    expect(screen.getByRole('button', { name: /open side chat/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /show canvas/i })).toBeInTheDocument();
  });

  it('Canvas toggle mounts CanvasPane docked to this chat, Canvas toggle again hides it', async () => {
    renderRealChatPage(SID);
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SID));

    expect(screen.queryByTestId('canvas-pane')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /show canvas/i }));
    const pane = await screen.findByTestId('canvas-pane');
    expect(pane).toHaveAttribute('data-owner-scope', 'chat');
    expect(pane).toHaveAttribute('data-owner-ref', SID);

    fireEvent.click(screen.getByRole('button', { name: /hide canvas/i }));
    await waitFor(() => expect(screen.queryByTestId('canvas-pane')).not.toBeInTheDocument());
  });

  it('Side chat toggle creates the ADR-2363 side session and re-points ChatPane at it', async () => {
    renderRealChatPage(SID);
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SID));

    fireEvent.click(screen.getByRole('button', { name: /open side chat/i }));

    await waitFor(() => expect(createSideChatSessionMock).toHaveBeenCalledWith(SID, 'test-csrf'));
    // The real <ChatPane> remounted against the side session's sid - its own
    // mount effect (ensureConnected) is the proof, not a mock of the toggle itself.
    await waitFor(() => expect(ensureConnected).toHaveBeenCalledWith(SIDE_SID));
    expect(screen.getByRole('button', { name: /back to main chat/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /back to main chat/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /open side chat/i })).toBeInTheDocument());
  });
});
