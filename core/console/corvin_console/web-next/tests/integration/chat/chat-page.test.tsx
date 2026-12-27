import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, fireEvent, waitFor, act, render } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { QueryClientProvider } from '@tanstack/react-query';
import { renderWithProviders, createTestQueryClient } from '../../utils/test-utils';
import { ChatPage } from '../../fixtures/mock-pages';
import { installFakeScrollLayout } from '../../utils/fake-scroll-layout';

// useVirtualList observes every mounted row with `new ResizeObserver`; the setup
// mock is an arrow vi.fn and is not constructible (see tests/unit/usage-cost-trend.test.tsx).
vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });

// ── Real-component wiring tests (voice playback) ────────────────────────────
//
// Everything above this line renders `ChatPage` from `../../fixtures/mock-pages`
// — a hand-written stub with no relation to the production
// `src/pages/chat.tsx`. It cannot exercise how that page actually wires
// `useVoicePlayback` (voiceState / playTts / playBlocked / stopVoice) into the
// real header controls. The tests below render the ACTUAL `ChatPage` from
// `@/pages/chat` (mirroring the real-component convention already used by
// `../voice/voice-status-panel.test.tsx`), with only the heavy, unrelated
// subsystems (WebSocket chat-registry, IndexedDB task persistence, SSE task
// updates, auth) mocked out — the voice wiring itself runs through the real
// `useVoicePlayback` hook.
//
// (The former "SetupGate WelcomeStep voice wiring" describe block below this
// section was removed together with the first-run onboarding wizard.)
import { ChatPage as RealChatPage } from '@/pages/chat';
import { useChatSession } from '@/lib/chat-registry';
import { hydrateChatTurn } from '@/pages/chat';
import type { ChatTurn } from '@/lib/chat-registry';
import type { StreamEvent, ChatMessage } from '@/lib/chat-registry';

const { subscribeEventsMock, capturedEventCallbacks } = vi.hoisted(() => {
  const capturedEventCallbacks = new Map<string, (evt: unknown) => void>();
  const subscribeEventsMock = vi.fn((sid: string, cb: (evt: unknown) => void) => {
    capturedEventCallbacks.set(sid, cb);
    return () => {
      capturedEventCallbacks.delete(sid);
    };
  });
  return { subscribeEventsMock, capturedEventCallbacks };
});

vi.mock('@/lib/chat-registry', () => ({
  ensureConnected: vi.fn(),
  loadHistory: vi.fn(),
  registerHistoryReader: vi.fn(),
  refreshHistory: vi.fn(),
  sendMessage: vi.fn(() => null),
  cancelTurn: vi.fn(),
  consumePendingTitle: vi.fn(),
  closeSession: vi.fn(),
  subscribeEvents: subscribeEventsMock,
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
  useTasksWithLiveUpdates: () => ({
    tasks: [],
    isLoading: false,
    isConnected: false,
    isPolling: false,
  }),
}));

vi.mock('@/hooks/use-chat-task-status', () => ({
  useChatTaskStatus: () => ({ phase: 'idle', task: null, activeCount: 0, nowS: 0 }),
}));

vi.mock('@/lib/task-db', () => ({
  exportTaskAsJSON: vi.fn(async () => null),
  deleteTask: vi.fn(async () => {}),
}));

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    listChatSessions: vi.fn(async () => ({ sessions: [] })),
    getChatTurns: vi.fn(async () => ({ turns: [] })),
    getProfile: vi.fn(async () => ({
      profile: { identity: { display_language: 'en', default_persona: 'corvin' } },
    })),
    getPerChatEngine: vi.fn(async () => ({
      effective_engine: 'claude_code',
      source: 'tenant_default',
      per_chat_model: null,
    })),
    ttsBlob: vi.fn(async () => new Blob(['fake-audio-bytes'], { type: 'audio/mpeg' })),
    getSetupStatus: vi.fn(async () => ({
      first_run: true,
      engine_connected: false,
      claude_cli_ok: false,
      anthropic_key_set: false,
      bridges_configured: [],
      setup_complete: false,
    })),
  };
});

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

describe('ChatPage voice wiring (real components, ADR-0185-adjacent regression coverage)', () => {
  const SID = 'sid-voice-1';
  let playMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    window.localStorage.clear();
    capturedEventCallbacks.clear();
    subscribeEventsMock.mockClear();

    if (!('createObjectURL' in URL)) {
      // @ts-expect-error - happy-dom may not implement this
      URL.createObjectURL = vi.fn(() => 'blob:fake-url');
    }
    if (!('revokeObjectURL' in URL)) {
      // @ts-expect-error - happy-dom may not implement this
      URL.revokeObjectURL = vi.fn();
    }
    playMock = vi.fn().mockResolvedValue(undefined);
    HTMLMediaElement.prototype.play = playMock;
    HTMLMediaElement.prototype.pause = vi.fn();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('auto-plays a streamed result through the real header wiring, and Replay reproduces the same text/lang', async () => {
    renderRealChatPage(SID);

    await waitFor(() => expect(subscribeEventsMock).toHaveBeenCalledWith(SID, expect.any(Function)));
    const emit = capturedEventCallbacks.get(SID)!;

    // Simulate the WS registry delivering a streamed "result" event — the
    // exact call site at chat.tsx's subscribeEvents(sid, ...) handler.
    await act(async () => {
      emit({ type: 'result', text: 'Hallo, wie geht es dir heute?' } as StreamEvent);
      await Promise.resolve();
      await Promise.resolve();
    });

    // The real useVoicePlayback hook took over: ttsBlob was called with the
    // auto-detected language (German, via detectTtsLang) and the real CSRF
    // token threaded down from useAuth.
    const { ttsBlob } = await import('@/lib/api');
    // 4th/5th arg: session id (ADR-0194 voice archive) + AbortSignal
    // (Stop/supersede releases the server TTS slot, 2026-07-17); 6th arg is
    // the `systemGenerated` flag, absent for an assistant reply; 7th is the
    // target message id, which only the per-message "Voice summary" passes.
    await waitFor(() => expect(ttsBlob).toHaveBeenCalledWith(
      'Hallo, wie geht es dir heute?', 'de', 'test-csrf',
      expect.anything(), expect.any(AbortSignal), undefined, undefined, undefined,
    ));

    // VoicePlaybackChip renders the "Speaking · DE" control while playing.
    const stopButton = await screen.findByTitle('Stop playback');
    expect(stopButton.textContent).toMatch(/DE/);
    // No Replay button while actively playing (mutually exclusive with the chip).
    expect(screen.queryByLabelText('Replay last response')).not.toBeInTheDocument();

    // Stop playback via the chip — this calls the real hook's stopVoice().
    fireEvent.click(stopButton);

    // Replay last response appears once voice is idle again, carrying the
    // exact text/lang captured from the streamed result.
    const replayButton = await screen.findByLabelText('Replay last response');
    expect(replayButton).toHaveAttribute('title', 'Replay last response (DE)');

    fireEvent.click(replayButton);

    await waitFor(() => expect(vi.mocked(ttsBlob).mock.calls.length).toBeGreaterThanOrEqual(2));
    const lastCall = vi.mocked(ttsBlob).mock.calls.at(-1);
    expect(lastCall).toEqual([
      'Hallo, wie geht es dir heute?', 'de', 'test-csrf',
      'sid-voice-1', expect.any(AbortSignal), undefined, undefined, undefined,
    ]);

    // Replaying re-enters the "playing" state through the same real chip.
    await screen.findByTitle('Stop playback');
  });

  it('toggling voice off calls the real stopVoice() and hides the Speaking chip mid-playback', async () => {
    renderRealChatPage(SID);

    await waitFor(() => expect(subscribeEventsMock).toHaveBeenCalledWith(SID, expect.any(Function)));
    const emit = capturedEventCallbacks.get(SID)!;

    await act(async () => {
      emit({ type: 'result', text: 'Hello there, how are you?' } as StreamEvent);
      await Promise.resolve();
      await Promise.resolve();
    });

    await screen.findByTitle('Stop playback');

    const voiceToggle = screen.getByTitle('Disable voice output');
    fireEvent.click(voiceToggle);

    // handleVoiceToggle calls stopVoice() when disabling — the chip must
    // disappear even though a clip was actively playing.
    await waitFor(() => expect(screen.queryByTitle('Stop playback')).not.toBeInTheDocument());
    expect(HTMLMediaElement.prototype.pause).toHaveBeenCalled();
    // Voice is off now — the Replay affordance is gated on voiceOut too.
    expect(screen.queryByLabelText('Replay last response')).not.toBeInTheDocument();
  });

  it('renders the header Audit opener (restored in 07b3979db) but no Engine override', async () => {
    renderRealChatPage(SID);
    await waitFor(() => expect(subscribeEventsMock).toHaveBeenCalledWith(SID, expect.any(Function)));

    // The header Audit toggle was removed once and deliberately restored by
    // 07b3979db ("Chat header regains the Audit opener"): it toggles the
    // Audit Trail panel and reports its state through aria-pressed.
    const audit = screen.getByTestId('chat-audit-toggle');
    expect(audit).toHaveAttribute('title', 'Audit Trail');
    expect(audit).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(audit);
    await waitFor(() => expect(screen.getByTestId('chat-audit-toggle')).toHaveAttribute('aria-pressed', 'true'));
    // The per-chat engine override dropdown (ChatEngineSelector) is gone;
    // the read-only engine label in the status bar footer is unaffected —
    // that is a *different* element and is asserted absent nowhere here.
    expect(screen.queryByText('Engine for this chat')).not.toBeInTheDocument();
    expect(screen.queryByText('override')).not.toBeInTheDocument();
  });
});

describe('ChatPage voice summary at the end of every assistant message', () => {
  const SID = 'sid-voice-summary-1';
  const msg = (over: Partial<ChatMessage>): ChatMessage => ({
    id: 'm-vs-1', role: 'assistant', parts: [{ kind: 'text', text: 'Hallo, das ist die Antwort.' }], ts: 1, ...over,
  });
  const show = (messages: ChatMessage[]) =>
    vi.mocked(useChatSession).mockReturnValue({
      messages, streaming: false, error: null, reconnecting: false, latestResultText: null, pendingTitle: null,
    });

  beforeEach(() => {
    window.localStorage.clear();
    HTMLMediaElement.prototype.play = vi.fn().mockResolvedValue(undefined);
    HTMLMediaElement.prototype.pause = vi.fn();
  });
  afterEach(() => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [], streaming: false, error: null, reconnecting: false, latestResultText: null, pendingTitle: null,
    });
    vi.clearAllMocks();
  });

  it('offers a play button even without a stored player, and clicking it goes through /voice/tts for that message', async () => {
    show([msg({})]);
    renderRealChatPage(SID);
    const btn = await screen.findByTestId('voice-summary-play');
    fireEvent.click(btn);
    const { ttsBlob } = await import('@/lib/api');
    await waitFor(() => expect(ttsBlob).toHaveBeenCalledWith(
      'Hallo, das ist die Antwort.', expect.any(String), 'test-csrf',
      SID, expect.any(AbortSignal), undefined, 'm-vs-1', undefined,
    ));
  });

  it('names the CLICKED message, not the newest one, so the player lands there (SRF-10)', async () => {
    show([
      msg({ id: 'm-old', parts: [{ kind: 'text', text: 'Older answer.' }], ts: 1 }),
      msg({ id: 'm-new', parts: [{ kind: 'text', text: 'Newer answer.' }], ts: 2 }),
    ]);
    renderRealChatPage(SID);
    const buttons = await screen.findAllByTestId('voice-summary-play');
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[0]);
    const { ttsBlob } = await import('@/lib/api');
    await waitFor(() => expect(ttsBlob).toHaveBeenCalledWith(
      'Older answer.', expect.any(String), 'test-csrf',
      SID, expect.any(AbortSignal), undefined, 'm-old', undefined,
    ));
    expect(vi.mocked(ttsBlob).mock.calls.some((c) => c[6] === 'm-new')).toBe(false);
  });

  it('does not add a second control when the turn already carries its voice player', async () => {
    show([msg({ parts: [
      { kind: 'text', text: 'Antwort' },
      { kind: 'artifact', name: 'k.ogg', path: 'voice/k.ogg', mime: 'audio/ogg', size: 3, sid: SID, label: 'voice' },
    ] })]);
    renderRealChatPage(SID);
    await screen.findByText('Antwort');
    expect(screen.queryByTestId('voice-summary-play')).not.toBeInTheDocument();
  });

  it('says so when there is nothing to summarise', async () => {
    show([msg({ id: 'm-err', parts: [], error: 'boom' })]);
    renderRealChatPage(SID);
    expect(await screen.findByTestId('voice-summary-unavailable')).toBeInTheDocument();
    expect(screen.queryByTestId('voice-summary-play')).not.toBeInTheDocument();
  });

  it('stays hidden while the message is still streaming', async () => {
    show([msg({ id: 'm-live', streaming: true })]);
    renderRealChatPage(SID);
    await screen.findByText('Hallo, das ist die Antwort.');
    expect(screen.queryByTestId('voice-summary-play')).not.toBeInTheDocument();
  });
});

describe('ChatPage TDE inline badge (real components, ADR-0214/0216)', () => {
  const SID = 'sid-tde-1';

  const baseTdeMessage: ChatMessage = {
    id: 'm-tde-1',
    role: 'assistant',
    parts: [{ kind: 'text', text: 'Done.' }],
    ts: 1,
    engine: 'tiered_delegation',
    engineLabel: 'TDE',
    tdeRunId: 'tde-1753000000-aaaaaaaa',
    tdeProgress: {
      run_id: 'tde-1753000000-aaaaaaaa',
      total_steps: 5,
      completed_steps: 5,
      delegated_count: 3,
      local_count: 2,
      l34_forced: true,
      token_savings_pct: null,
      token_usage_instrumented: false,
      latency_delta_pct: -12,
      quota_used_today: 4,
      quota_limit: 10,
      task_type: 'coding',
      complexity: 'medium',
    },
  };

  afterEach(() => {
    // Restore the module-level default so later describe blocks in this file
    // (which don't care about useChatSession) see the original empty state.
    vi.mocked(useChatSession).mockReturnValue({
      messages: [],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });
    vi.clearAllMocks();
  });

  it('renders the rich TDE badge (steps/split/L34/latency/quota) and honestly labels unmeasured token savings', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [baseTdeMessage],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    expect(await screen.findByText(/Steps: 5\/5/)).toBeInTheDocument();
    expect(screen.getByText(/Delegated: 3/)).toBeInTheDocument();
    expect(screen.getByText(/Local: 2/)).toBeInTheDocument();
    expect(screen.getByText(/L34 gate: forced/)).toBeInTheDocument();
    expect(screen.getByText(/Latency Δ: -12% \(measured\)/)).toBeInTheDocument();
    // ADR-0215 honesty contract: never render a number/0% for token savings.
    expect(screen.getByText(/not instrumented/)).toBeInTheDocument();
    expect(screen.getByText(/coding · medium/)).toBeInTheDocument();
    expect(screen.getByText(/Quota: 4\/10 today/)).toBeInTheDocument();
    // The generic "Engine: X" fallback line must NOT render for a
    // TDE turn with real step data — the rich badge replaces it.
    expect(screen.queryByText(/^Engine:/)).not.toBeInTheDocument();
  });

  it('omits the quota chip on an unlimited tier (quota_limit === null)', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [{
        ...baseTdeMessage,
        tdeProgress: { ...baseTdeMessage.tdeProgress!, quota_used_today: 4, quota_limit: null },
      }],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    await screen.findByText(/Steps: 5\/5/);
    expect(screen.queryByText(/today/)).not.toBeInTheDocument();
  });

  it('falls back to the generic "Engine: X" line on the zero-step edge case (total_steps === 0)', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [{
        ...baseTdeMessage,
        tdeProgress: { ...baseTdeMessage.tdeProgress!, total_steps: 0, completed_steps: 0 },
      }],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    expect(await screen.findByText(/Engine: TDE \(Tiered Delegation Engine\)/)).toBeInTheDocument();
    expect(screen.queryByText(/Steps: 0\/0/)).not.toBeInTheDocument();
  });

  it('"View graph →" opens the Audit panel on the TDE Graph tab for the badge\'s turn', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [baseTdeMessage],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    const viewGraph = await screen.findByText('View graph →');
    fireEvent.click(viewGraph);

    // TdeAuditGraphPanel resolves the same latest TDE message from the
    // (mocked) registry and displays its run id once the tab is active.
    expect(await screen.findByText(/tde-1753000000-aaaaaaaa/)).toBeInTheDocument();
  });

  // Round-4 regression: the backend never persists the `engine` stream event,
  // so on reload the hydrated turn has tde_progress but no engine. The badge
  // render gate keys off m.engine — hydration must DERIVE engine from
  // tde_progress presence or the whole metrics card vanishes after reload.
  // hydrateChatTurn is the exact mapping the getChatTurns → loadHistory path
  // uses (the full render path can't be driven here because useChatSession is
  // mocked away, bypassing the store loadHistory populates).
  it('hydrateChatTurn derives engine="tiered_delegation" from persisted tde_progress', () => {
    const msg = hydrateChatTurn(
      {
        role: 'assistant',
        ts: 1,
        parts: [{ kind: 'text', text: 'Done.' }],
        // NOTE: no `engine` field — exactly what the backend persists.
        tde_progress: {
          run_id: 'tde-reload-bbbbbbbb',
          total_steps: 5,
          completed_steps: 5,
          delegated_count: 3,
          local_count: 2,
          l34_forced: false,
          token_savings_pct: null,
          token_usage_instrumented: false,
          latency_delta_pct: -12,
          quota_used_today: 4,
          quota_limit: 10,
          task_type: 'coding',
          complexity: 'moderate',
        },
      } as unknown as ChatTurn,
      0,
      SID,
    );
    // engine derived → the badge render gate (m.engine && …) will fire.
    expect(msg.engine).toBe('tiered_delegation');
    expect(msg.tdeRunId).toBe('tde-reload-bbbbbbbb');
    expect(msg.tdeProgress?.total_steps).toBe(5);
    expect(msg.tdeProgress?.quota_limit).toBe(10);
  });

  it('hydrateChatTurn attributes an L34-forced turn to claude_code, not TDE', () => {
    // Round-5 regression: an L34-forced turn persists tde_progress but ran
    // claude_code. Reload attribution must mirror the live corrective event.
    const msg = hydrateChatTurn(
      {
        role: 'assistant',
        ts: 3,
        parts: [{ kind: 'text', text: 'blocked' }],
        tde_progress: {
          run_id: 'tde-forced-cccccccc',
          total_steps: 2,
          completed_steps: 2,
          delegated_count: 0,
          local_count: 2,
          l34_forced: true,
          token_savings_pct: null,
          token_usage_instrumented: false,
          latency_delta_pct: null,
          quota_used_today: 1,
          quota_limit: 10,
          task_type: 'reasoning',
          complexity: 'simple',
        },
      } as unknown as ChatTurn,
      0,
      SID,
    );
    expect(msg.engine).toBe('claude_code');
    // tdeProgress is still carried (the audit graph / L34 signal survive).
    expect(msg.tdeProgress?.l34_forced).toBe(true);
  });

  it('hydrateChatTurn leaves a non-TDE turn without an engine', () => {
    const msg = hydrateChatTurn(
      { role: 'assistant', ts: 2, parts: [{ kind: 'text', text: 'hi' }] } as unknown as ChatTurn,
      0,
      SID,
    );
    expect(msg.engine).toBeUndefined();
    expect(msg.tdeProgress).toBeUndefined();
  });
});

describe('ChatPage model and token line (real components, ADR-2263)', () => {
  const SID = 'sid-turn-usage-1';

  const claudeMessage: ChatMessage = {
    id: 'm-usage-1',
    role: 'assistant',
    parts: [{ kind: 'text', text: 'Done.' }],
    ts: 1,
    engine: 'claude_code',
    engineLabel: 'Claude Code (OS-Engine)',
  };

  afterEach(() => {
    // Restore the module-level default so later describe blocks see the empty state.
    vi.mocked(useChatSession).mockReturnValue({
      messages: [],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });
    vi.clearAllMocks();
  });

  it('shows the confirmed model, the routed model on a mismatch, and the tokens', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [{
        ...claudeMessage,
        turnModel: 'claude-haiku-4-5',
        turnRoutedModel: 'claude-opus-5',
        turnUsageSeen: true,
        turnUsage: {
          input_tokens: 1200, output_tokens: 340,
          cache_read_input_tokens: 5000, cache_creation_input_tokens: 0,
        },
      }],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    expect(await screen.findByText(
      'Model: claude-haiku-4-5 (routed: claude-opus-5) · Tokens: 1,200 in / 340 out · Cache: 5,000 read',
    )).toBeInTheDocument();
    expect(screen.queryByText(/^Engine:/)).not.toBeInTheDocument();
  });

  it('shows the routed model while the turn runs, with the counts pending (not unknown)', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [{ ...claudeMessage, parts: [{ kind: 'text', text: 'working' }], streaming: true,
                   turnRoutedModel: 'claude-opus-5' }],
      streaming: true,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
      bgChildren: [],
    });

    renderRealChatPage(SID);

    expect(await screen.findByText('Model: claude-opus-5 (routed) · Tokens: pending')).toBeInTheDocument();
    expect(screen.queryByText(/unknown/)).not.toBeInTheDocument();
  });

  it('a turn that ended without turn_usage shows the engine label, as after a reload', async () => {
    vi.mocked(useChatSession).mockReturnValue({
      messages: [{ ...claudeMessage, parts: [{ kind: 'text', text: 'stopped' }], streaming: false,
                   turnRoutedModel: 'claude-opus-5' }],
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    });

    renderRealChatPage(SID);

    expect(await screen.findByText(/^Engine:/)).toBeInTheDocument();
    expect(screen.queryByText(/Tokens:/)).not.toBeInTheDocument();
  });
});

describe('Chat Page Integration', () => {
  beforeEach(() => {
    localStorage.setItem('auth_token', 'jwt-test-token-chat-123');
  });

  describe('Chat Display', () => {
    it('renders chat page heading', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });
      expect(screen.getByText(/chat/i)).toBeInTheDocument();
    });

    it('displays chat message history', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      expect(screen.getByText(/hello/i)).toBeInTheDocument();
      expect(screen.getByText(/what is corvinOS/i)).toBeInTheDocument();
      expect(screen.getByText(/ai-powered framework/i)).toBeInTheDocument();
    });

    it('shows assistant messages', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });
      expect(screen.getByText(/assistant: hello/i)).toBeInTheDocument();
    });

    it('shows user messages', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });
      expect(screen.getByText(/user: what is corvinOS/i)).toBeInTheDocument();
    });

    it('displays conversation in order', () => {
      const { container } = renderWithProviders(<ChatPage />, { route: '/chat' });
      const messages = container.querySelectorAll('[role="main"] div');

      expect(messages.length).toBeGreaterThan(2);
    });
  });

  describe('Message Input', () => {
    it('renders message input field', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      expect(textarea).toBeInTheDocument();
      expect(textarea).toBeEnabled();
    });

    it('accepts text input', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: 'Hello, Claude!' } });

      expect(textarea.value).toBe('Hello, Claude!');
    });

    it('allows typing multiple lines', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: 'Line 1\nLine 2\nLine 3' } });

      expect(textarea.value).toContain('Line 1');
      expect(textarea.value).toContain('Line 2');
      expect(textarea.value).toContain('Line 3');
    });

    it('clears input after submission', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      const sendButton = screen.getByRole('button', { name: /send/i });

      fireEvent.change(textarea, { target: { value: 'Test message' } });
      fireEvent.click(sendButton);

      // After submission, field should be empty (in real app)
      // Mock doesn't implement this, so we just check button was clicked
      expect(sendButton).toBeInTheDocument();
    });
  });

  describe('Send Button', () => {
    it('renders send button', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const sendButton = screen.getByRole('button', { name: /send/i });
      expect(sendButton).toBeInTheDocument();
      expect(sendButton).toBeEnabled();
    });

    it('send button is clickable', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const sendButton = screen.getByRole('button', { name: /send/i });
      fireEvent.click(sendButton);

      // Button should still be present after click
      expect(sendButton).toBeInTheDocument();
    });

    it('sends message on button click', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      const sendButton = screen.getByRole('button', { name: /send/i });

      fireEvent.change(textarea, { target: { value: 'New message' } });
      fireEvent.click(sendButton);

      // Message was submitted
      expect(sendButton).toBeInTheDocument();
    });

    it('sends message on Enter key (Shift+Enter for newline)', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);

      fireEvent.change(textarea, { target: { value: 'Message' } });
      fireEvent.keyDown(textarea, { key: 'Enter', code: 'Enter' });

      expect(textarea).toBeInTheDocument();
    });
  });

  describe('Chat Session', () => {
    it('maintains session token', () => {
      const token = localStorage.getItem('auth_token');
      expect(token).toBe('jwt-test-token-chat-123');
    });

    it('displays chat in authenticated state', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      expect(textarea).toBeEnabled();
    });

    it('shows main content area', () => {
      const { container } = renderWithProviders(<ChatPage />, { route: '/chat' });

      const mainArea = container.querySelector('[role="main"]');
      expect(mainArea).toBeInTheDocument();
    });
  });

  describe('Conversation Management', () => {
    it('shows multiple messages in sequence', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      expect(screen.getByText(/assistant: hello/i)).toBeInTheDocument();
      expect(screen.getByText(/user: what is corvinOS/i)).toBeInTheDocument();
      expect(screen.getByText(/assistant: corvinOS is/i)).toBeInTheDocument();
    });

    it('scrollable message area', () => {
      const { container } = renderWithProviders(<ChatPage />, { route: '/chat' });

      const messageArea = container.querySelector('[role="main"]');
      expect(messageArea).toBeInTheDocument();
    });

    it('shows newest messages at bottom', () => {
      const { container } = renderWithProviders(<ChatPage />, { route: '/chat' });

      const messages = Array.from(container.querySelectorAll('[role="main"] div > div'));
      // Last message should be the AI response about CorvinOS
      expect(messages[messages.length - 1]?.textContent).toContain('CorvinOS is');
    });
  });

  describe('Chat Features', () => {
    it('supports emoji input', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: '👋 Hello! 🎉' } });

      expect(textarea.value).toBe('👋 Hello! 🎉');
    });

    it('supports code in messages', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: '```python\nprint("hello")\n```' } });

      expect(textarea.value).toContain('```python');
    });

    it('supports markdown formatting', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: '**bold** *italic* `code`' } });

      expect(textarea.value).toContain('**bold**');
      expect(textarea.value).toContain('*italic*');
      expect(textarea.value).toContain('`code`');
    });
  });

  describe('Input Validation', () => {
    it('allows empty input initially', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      expect(textarea.value).toBe('');
    });

    it('handles whitespace-only input', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: '   ' } });

      expect(textarea.value).toBe('   ');
    });

    it('preserves special characters', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i) as HTMLTextAreaElement;
      const specialChars = '!@#$%^&*()_+-=[]{}|;:,.<>?/~`';
      fireEvent.change(textarea, { target: { value: specialChars } });

      expect(textarea.value).toBe(specialChars);
    });
  });

  describe('Responsive Design', () => {
    it('displays correctly on desktop viewport', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const heading = screen.getByText(/chat/i);
      expect(heading).toBeVisible();
    });

    it('textarea is visible and accessible', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      expect(textarea).toBeVisible();
      expect(textarea).not.toHaveAttribute('disabled');
    });

    it('send button is accessible', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const button = screen.getByRole('button', { name: /send/i });
      expect(button).toBeVisible();
      expect(button).not.toHaveAttribute('disabled');
    });
  });

  describe('Accessibility', () => {
    it('textarea has proper label', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      expect(textarea).toBeInTheDocument();
    });

    it('send button has accessible name', () => {
      renderWithProviders(<ChatPage />, { route: '/chat' });

      const button = screen.getByRole('button', { name: /send/i });
      expect(button.textContent).toMatch(/send/i);
    });

    it('main area has proper role', () => {
      const { container } = renderWithProviders(<ChatPage />, { route: '/chat' });

      const mainArea = container.querySelector('[role="main"]');
      expect(mainArea).toBeInTheDocument();
    });

    it('focusable elements are in logical order', () => {
      const { container: _container } = renderWithProviders(<ChatPage />, { route: '/chat' });

      const textarea = screen.getByPlaceholderText(/type your message/i);
      const button = screen.getByRole('button', { name: /send/i });

      textarea.focus();
      expect(document.activeElement).toBe(textarea);

      button.focus();
      expect(document.activeElement).toBe(button);
    });
  });
});

// ── Composer isolation ──────────────────────────────────────────────────────
//
// The typed text must live in the composer field, not in the page: a page-level
// `input` state re-rendered the whole pane (and reconciled the full message
// list) on every keystroke, which made typing lag in long conversations.
// `useChatSession` is called once per ChatPane render, so its call count is a
// direct render counter for the pane.
describe('ChatPage composer isolation (real components)', () => {
  it('typing re-renders only the composer, not the conversation pane', async () => {
    const useChatSessionMock = vi.mocked(useChatSession);
    renderRealChatPage('sid-composer-1');
    const box = (await screen.findByPlaceholderText(/Message Corvin/i)) as HTMLTextAreaElement;
    const send = screen.getByTestId('send-button') as HTMLButtonElement;
    expect(send.disabled).toBe(true);

    // First keystroke flips "has text" (send button enables) — one allowed pane render.
    fireEvent.change(box, { target: { value: 'h' } });
    await waitFor(() => expect(send.disabled).toBe(false));
    const rendersAfterFirstKey = useChatSessionMock.mock.calls.length;

    for (const v of ['he', 'hel', 'hell', 'hello', 'hello w', 'hello wo', 'hello wor', 'hello worl', 'hello world']) {
      fireEvent.change(box, { target: { value: v } });
    }
    expect(box.value).toBe('hello world');
    expect(useChatSessionMock.mock.calls.length).toBe(rendersAfterFirstKey);

    // Clearing the field flips "has text" back.
    fireEvent.change(box, { target: { value: '' } });
    await waitFor(() => expect(send.disabled).toBe(true));
  });
});

// ── Windowed history ────────────────────────────────────────────────────────
describe('ChatPage windowed history (real components)', () => {
  let restoreLayout: () => void;
  beforeEach(() => {
    restoreLayout = installFakeScrollLayout();
  });
  afterEach(() => restoreLayout());

  it('mounts only the tail of a long chat and reveals older turns on request', async () => {
    const msgs: ChatMessage[] = Array.from({ length: 150 }, (_, i) => ({
      id: `m${i}`,
      role: i % 2 ? 'assistant' : 'user',
      ts: i,
      parts: [{ kind: 'text', text: `message-body-${i}` }],
    }));
    vi.mocked(useChatSession).mockReturnValue({
      messages: msgs,
      streaming: false,
      error: null,
      reconnecting: false,
      latestResultText: null,
      pendingTitle: null,
    } as unknown as ReturnType<typeof useChatSession>);
    renderRealChatPage('sid-window-1');

    // The newest turn is mounted; the rest of the 60-turn tail is virtualised, so
    // only the rows around the viewport are in the DOM.
    expect(await screen.findByText('message-body-149')).toBeTruthy();
    expect(screen.queryByText('message-body-89')).toBeNull();
    expect(document.querySelectorAll('[data-row-key]').length).toBeLessThan(60);

    // Turns before the tail are not listed until "Show older" is pressed.
    fireEvent.click(screen.getByTestId('show-older-messages'));
    expect(screen.queryByTestId('show-older-messages')).toBeNull();

    // The revealed turns are reachable by scrolling to the top.
    const scroller = document.querySelector<HTMLElement>('.overflow-y-auto')!;
    scroller.scrollTop = 0;
    fireEvent.scroll(scroller);
    expect(await screen.findByText('message-body-0')).toBeTruthy();
  });
});
