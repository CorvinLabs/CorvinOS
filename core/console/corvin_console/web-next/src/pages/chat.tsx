import * as React from "react";
import { createPortal } from "react-dom";
import { ProjectMenu } from "@/pages/projects/chat-menu";
import { classifyDiffLines, diffCounts, DIFF_WITHHELD_TEXT } from "@/lib/diff-lines";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Check,
  CornerDownRight,
  Cpu,
  Download,
  FileText,
  FolderOpen,
  GitGraph,
  Hammer,
  Lightbulb,
  ListChecks,
  Loader2,
  Mic,
  Paperclip,
  PenTool,
  Pencil,
  Plus,
  RotateCcw,
  Send,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  User,
  Volume2,
  VolumeX,
  X,
  BookOpenText,
  FolderUp,
} from "lucide-react";
import { HighlightedCode } from "@/components/highlighted-code";
import { Markdown } from "@/components/markdown";
import { TaskRecapCard } from "@/components/task-recap-card";
import { RecapProvider, useRecapFor, useRecapProvider } from "@/hooks/use-task-recaps";
import { languageForPath } from "@/lib/code-languages";
import { BackgroundActivity } from "@/components/chat/BackgroundActivity";
import { ChatVideo } from "@/components/chat/ChatVideo";
import { MessageRowsBoundary } from "@/components/chat/MessageRowsBoundary";
import { WdatAuditPanel } from "@/components/WdatAuditPanel";
import { DualTrackAuditPanel } from "@/components/DualTrackAuditPanel";
import { TdeAuditGraphPanel } from "@/components/TdeAuditGraphPanel";
import { AudioPlayer } from "@/components/AudioPlayer";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ChatComposerField, type ComposerFieldHandle } from "@/components/chat/ChatComposerField";
import {
  createChatSession,
  createSideChatSession,
  deleteChatSession,
  getChatTurns,
  getProfile,
  listChatSessions,
  updateChatSessionTitle,
  openSessionWorkdir,
  uploadAttachments,
  sendBtwNote,
  claimVoice,
  recapClaimKey,
  ApiError,
  type AttachmentMeta,
  type ChatSessionListResponse,
  type ChatSessionSummary,
  type ChatTurn,
  type VoiceClaim,
} from "@/lib/api";
import { CanvasPane } from "@/components/chat/CanvasPane";
import { canvasHintSuffix, stripCanvasHint } from "@/lib/canvas-context";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { useAuth } from "@/lib/auth";
import { cn, formatDate } from "@/lib/utils";
import { formatPendingTurnUsage, formatTurnUsage, parseTurnUsage } from "@/lib/turn-usage";
import { turnOutcomeIsFailure, turnOutcomeText } from "@/lib/turn-outcome";
import {
  PREF_KEYS,
  setString as setPref,
  usePersistedBool,
} from "@/lib/preferences";
import { useTasksWithLiveUpdates } from "@/hooks/use-tasks-with-live-updates";
import { useChatTaskStatus, type ChatTaskStatus } from "@/hooks/use-chat-task-status";
import { useRefreshOnTaskEnd } from "@/hooks/use-refresh-on-task-end";
import { useAutoPlayTaskSummaries } from "@/hooks/use-auto-play-task-summaries";
import { noteLiveSpoken } from "@/lib/auto-play-task-summaries";
import { PHASE_TEXT, sessionTasksKey, statusLine, taskLabel } from "@/lib/chat-task-status";
import { TaskPanel } from "@/components/task-panel";
import { QuotaWarningBanner } from "@/components/quota-warning-banner";
import { exportTaskAsJSON, Task, deleteTask } from "@/lib/task-db";
import {
  cancelTurn as registryCancel,
  ensureConnected,
  loadHistory,
  refreshHistory,
  registerHistoryReader,
  sendMessage as registrySend,
  addSteerNote,
  updateSteerNote,
  removeSteerNote,
  retrySteerNote,
  subscribeEvents,
  consumePendingTitle,
  closeSession,
  useChatSession,
  type StreamEvent,
  type TdeProgress,
} from "@/lib/chat-registry";
import {
  markStreaming,
  markDone,
  clearStreamState,
  useStreamStates,
} from "@/lib/streaming-state";
import { useVoicePlayback, type VoiceState } from "@/lib/useVoicePlayback";
import { useVoiceCall } from "@/lib/useVoiceCall";
import { VoiceCallBar, VoiceCallButton } from "@/components/chat/VoiceCallControls";
import { ttsFallbackLanguage, ttsLanguageChoice } from "@/lib/tts-language";
import { ChatAvatar } from "@/components/chat/ChatAvatar";
import { DaySeparator } from "@/components/chat/DaySeparator";
import { CHAT_ROLE_MARK, messageTime, messageTimeFull, startsNewDay } from "@/lib/chat-time";
import {
  btwFromTurn,
  btwStateLabel,
  makeSteerMessage,
  needsOperatorAction,
  newClientId,
  settleHydrated,
  stateFromServer,
  stripBtwPrefix,
  type BtwVia,
} from "@/lib/btw-steer";
import { ChatContextSidebar, usePendingCount } from "@/components/chat/ChatContextSidebar";
import { ChatEfficiencyPanel } from "@/components/chat/ChatEfficiencyPanel";
import { GroupConversation } from "@/components/chat/GroupConversation";
import { PeerConversation } from "@/components/chat/PeerConversation";
import { AttachmentChip } from "@/components/chat/AttachmentChip";
import { RecordingOverlay } from "@/components/chat/RecordingOverlay";
import { useAttachmentUpload } from "@/hooks/use-attachment-upload";
import { useFileDrop, supportsDirectoryDrop, MAX_DROPPED_FILES } from "@/hooks/use-file-drop";
import { useVirtualList } from "@/hooks/use-virtual-list";
import { DropOverlay } from "@/components/chat/DropOverlay";
import { PanelRight } from "lucide-react";
import { icon as statusIcon } from "@/lib/status-markers";

/**
 * Detect the language of a text for TTS playback and return a BCP-47 code.
 *
 * Priority:
 *   1. Script-level detection (CJK, Arabic, Hebrew, Cyrillic, Devanagari, …)
 *      — single character is sufficient, no ambiguity.
 *   2. German-specific characters (ä ö ü ß).
 *   3. Word-level scoring for DE vs EN on a 300-char sample.
 *   4. Falls back to `fallback` when the signal is ambiguous (neutral text).
 *
 * Rationale: Claude responds in the user's language, so we detect the
 * response language rather than relying on a static profile setting.
 */
function detectTtsLang(text: string, fallback: string): string {
  if (!text) return fallback;

  // ── Script-level signals (definitive, one character is enough) ──
  // Chinese (Simplified + Traditional), Japanese kanji, Korean Hanja
  if (/[一-鿿㐀-䶿豈-﫿]/.test(text)) {
    // Distinguish Simplified vs Traditional by checking Traditional-only chars
    // (rough heuristic — Traditional uses more strokes in common chars).
    // For TTS purposes "zh" works for both; the model handles the script.
    // If hiragana/katakana is present it's Japanese, not Chinese.
    if (/[぀-ヿ]/.test(text)) return "ja";   // hiragana or katakana
    if (/[가-힯]/.test(text)) return "ko";   // Korean Hangul mixed in
    return "zh";
  }
  if (/[가-힯]/.test(text)) return "ko";     // Korean Hangul only
  if (/[぀-ゟ]/.test(text)) return "ja";     // hiragana
  if (/[゠-ヿ]/.test(text)) return "ja";     // katakana
  if (/[؀-ۿ]/.test(text)) return "ar";     // Arabic
  if (/[֐-׿]/.test(text)) return "he";     // Hebrew
  if (/[Ѐ-ӿ]/.test(text)) return "ru";     // Cyrillic (Russian as default)
  if (/[ऀ-ॿ]/.test(text)) return "hi";     // Devanagari (Hindi as default)

  // ── German-specific Latin characters ────────────────────────────
  if (/[äöüßÄÖÜ]/.test(text)) return "de";

  // ── Word-level scoring for DE vs EN ─────────────────────────────
  const sample = text.slice(0, 300).toLowerCase();
  const deScore = (sample.match(
    /\b(der|die|das|und|ist|ich|sie|wir|nicht|mit|auf|für|von|ein|eine|dem|den|auch|aber|oder|wenn|dann|noch|schon|so|wie|was|wo|warum|dass|damit|durch|nach|vor|beim|vom|zum|zur|haben|sein|werden|können|müssen|sollen|dürfen|wollen|machen|sagen|gehen|kommen|sehen|wissen)\b/g
  ) || []).length;
  const enScore = (sample.match(
    /\b(the|is|are|was|were|have|has|had|will|would|could|should|can|may|might|must|of|in|to|for|on|at|by|with|from|about|into|through|this|that|these|those|it|its|we|our|they|their|you|your|do|does|did|be|been|being|make|go|come|see|know|think|say|get|use)\b/g
  ) || []).length;
  if (deScore > enScore) return "de";
  if (enScore > deScore) return "en";
  return fallback;
}

// MessagePart and ChatMessage are re-exported from chat-registry to share types.
type MessagePart = import("@/lib/chat-registry").MessagePart;
type ChatMessage = import("@/lib/chat-registry").ChatMessage;

// Map one persisted server-side turn to a rendered ChatMessage on reload.
// Exported so the reload/hydration path is unit-testable (round-4 review: the
// inline version was untestable because the getChatTurns → loadHistory → store
// path is bypassed by the test's useChatSession mock).
//
// ADR-0214 k=8: the backend persists tde_progress (snake_case) per TDE turn but
// NOT the live `engine` stream event. The badge render gate keys off
// `m.engine`, so hydration must DERIVE the engine from the persisted turn.
//
// Round-5 refutation: a turn whose L34 prescan FORCED claude_code still
// persists tde_progress (with l34_forced=true, delegated_count=0) — it did NOT
// delegate. Deriving "tiered_delegation" unconditionally would show the rich
// TDE badge on reload while the LIVE path (corrective engine event) shows
// "Engine: claude_code (L34 erzwungen)". So we mirror the live attribution:
// l34_forced → claude_code, else tiered_delegation. (`total_steps` still gates
// the rich badge, so a zero-step quota-denied turn shows nothing either way.)
export function hydrateChatTurn(t: ChatTurn, i: number, sid: string): ChatMessage {
  const tde = t.tde_progress as Record<string, unknown> | undefined;
  const hasTde = !!tde && typeof tde === "object";
  const runId = hasTde ? tde!.run_id : undefined;
  const derivedEngine = hasTde
    ? (tde!.l34_forced === true ? "claude_code" : "tiered_delegation")
    : t.turn_usage ? "claude_code" : undefined;
  // The model/usage line is rebuilt from the persisted turn_usage (ADR-2263), so a
  // reload shows what the live stream showed. Nothing is filled in when it is absent.
  const turnUsageFields = t.turn_usage && !hasTde
    ? {
        turnModel: t.turn_usage.model,
        turnRoutedModel: t.turn_usage.routed_model,
        turnUsage: parseTurnUsage(t.turn_usage.usage),
        turnUsageSeen: true,
      }
    : {};
  const btw = t.role === "user" ? btwFromTurn(t, `h${i}`) : undefined;
  if (btw) {
    const text = (t.parts ?? []).filter((p) => p.kind === "text").map((p) => String(p.text ?? "")).join("");
    return {
      id: `h-${t.ts}-${i}`,
      role: "user",
      ts: t.ts,
      parts: [{ kind: "text", text: stripBtwPrefix(text) }],
      btw,
    };
  }
  return {
    id: `h-${t.ts}-${i}`,
    role: t.role === "system" ? "system" : t.role,
    ts: t.ts,
    ...(hasTde
      ? {
          engine: derivedEngine,
          tdeProgress: t.tde_progress as unknown as TdeProgress,
          ...(typeof runId === "string" ? { tdeRunId: runId } : {}),
        }
      : {}),
    ...(derivedEngine && !hasTde ? { engine: derivedEngine } : {}),
    ...turnUsageFields,
    parts: (t.parts ?? []).map((p): MessagePart => {
      if (p.kind === "text") return { kind: "text", text: String(p.text ?? "") };
      if (p.kind === "artifact") return {
        kind: "artifact",
        name: String(p.name ?? ""),
        path: String(p.path ?? ""),
        mime: String(p.mime ?? "application/octet-stream"),
        size: Number(p.size ?? 0),
        sid,
        ...(p.label ? { label: String(p.label) } : {}),
      };
      return {
        kind: "tool",
        name: String(p.name ?? ""),
        input: (p.input ?? {}) as Record<string, unknown>,
        ...(p.id ? { id: String(p.id) } : {}),
        ...(typeof p.diff === "string" ? { diff: p.diff, diffTruncated: !!p.diff_truncated } : {}),
        ...(p.diff_withheld ? { diffWithheld: String(p.diff_withheld) } : {}),
      };
    }),
  };
}

/** A whole persisted history → messages; a delivered /btw note followed by an
 *  answer is shown as taken into account (CONCEPT-0107). */
export function hydrateChatTurns(turns: ChatTurn[], sid: string): ChatMessage[] {
  return settleHydrated(turns.map((t, i) => hydrateChatTurn(t, i, sid)));
}

// The registry reconciles an attached turn (live_turns.py) with the record when
// it ends; it reads the history through the same hydration as a page load.
registerHistoryReader(async (sid) => {
  const res = await getChatTurns(sid);
  return hydrateChatTurns(res.turns, sid);
});

/** Read the history after a task ended, waiting out the gap between the task
 *  log's "completed" and the persisted answer (chat_runtime records the task
 *  end before it appends the assistant turn): retry while the record still
 *  ends on the user's message. */
async function readHistoryAfterTaskEnd(sid: string): Promise<ChatMessage[]> {
  let msgs: ChatMessage[] = [];
  for (let attempt = 0; attempt < 8; attempt++) {
    const res = await getChatTurns(sid);
    msgs = hydrateChatTurns(res.turns, sid);
    if (msgs.length === 0 || msgs[msgs.length - 1].role !== "user") return msgs;
    await new Promise((r) => setTimeout(r, 1500));
  }
  return msgs;
}

export function ChatPage() {
  const qc = useQueryClient();
  const { session } = useAuth();

  const list = useQuery({
    queryKey: ["chat", "sessions"],
    queryFn: ({ signal }) => listChatSessions(signal),
    refetchInterval: 30_000,
  });

  const { sid: activeSid, groupId, peerId } = useParams<{ sid?: string; groupId?: string; peerId?: string }>();
  const navigate = useNavigate();
  const [drawerOpen, setDrawerOpen] = React.useState(false);
  const pendingCount = usePendingCount();

  // ADR-2363 side chat, surfaced as a small toggle above the chat window
  // instead of a separate page: it renders through the SAME <ChatPane>, just
  // pointed at a different sid, so it inherits every chat feature (mic,
  // attachments, the canvas pane below) for free rather than duplicating any
  // of it (ADR-2371/CONCEPT-0154, operator instruction 2026-12-22).
  const [viewMode, setViewMode] = React.useState<"main" | "side">("main");
  React.useEffect(() => setViewMode("main"), [activeSid]);
  const sideSession = list.data?.sessions.find(
    (s) => s.kind === "side" && s.parent_sid === activeSid,
  );
  const openSideMut = useMutation({
    mutationFn: async () => createSideChatSession(activeSid!, session!.csrf_token),
    onSuccess: async () => {
      setViewMode("side");
      await qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
    },
  });
  const renderedSid = viewMode === "side" ? sideSession?.sid : activeSid;

  // The canvas is always a large pane docked to the right once opened
  // (operator instruction 2026-12-22) - not a separate panel route.
  const [showCanvas, setShowCanvas] = React.useState(false);
  // Full screen: canvas and chat fill the window (the canvas panel's own maximise button). Layout classes only,
  // so neither the chat nor the drawing is remounted.
  const [canvasFull, setCanvasFull] = React.useState(false);

  // On narrow screens the sidebar is a drawer; picking a conversation closes
  // it — keyed on the navigation, so re-picking the open one closes it too.
  const location = useLocation();
  React.useEffect(() => {
    setDrawerOpen(false);
  }, [location.key]);

  // Auto-redirect to last/first session when landing on /app/chat without a sid.
  React.useEffect(() => {
    if (activeSid || groupId || peerId || !list.data || list.data.sessions.length === 0) return;
    let remembered: string | null = null;
    try {
      remembered = window.localStorage.getItem(PREF_KEYS.lastChatSid);
    } catch {
      /* localStorage may be blocked in private mode */
    }
    const match = remembered ? list.data.sessions.find((s) => s.sid === remembered) : undefined;
    const pick = match ?? list.data.sessions[0];
    navigate(`/app/chat/${pick.sid}`, { replace: true });
  }, [activeSid, groupId, peerId, list.data, navigate]);

  // Persist so the auto-redirect above can restore on next visit.
  React.useEffect(() => {
    if (activeSid) setPref(PREF_KEYS.lastChatSid, activeSid);
  }, [activeSid]);

  const createMut = useMutation({
    mutationFn: async () => createChatSession(session!.csrf_token, ""),
    onSuccess: async ({ session: s }) => {
      navigate(`/app/chat/${s.sid}`);
      await qc.invalidateQueries({ queryKey: ["chat"] });
    },
  });
  const deleteMut = useMutation({
    mutationFn: async (sid: string) => deleteChatSession(sid, session!.csrf_token),
    onSuccess: async (_d, sid) => {
      // Close WS and free registry entry to avoid memory/connection leaks.
      closeSession(sid);
      if (sid === activeSid) navigate("/app/chat", { replace: true });
      await qc.invalidateQueries({ queryKey: ["chat"] });
    },
  });

  // Inline-rename mutation. Optimistic update against the sessions cache so
  // the sidebar + chat header redraw immediately; on error we roll back the
  // cache slice to whatever the server last said. Mirrors the ChatGPT /
  // Claude-Desktop UX: type-and-Enter feels instant, no spinner flicker.
  const renameMut = useMutation({
    mutationFn: async ({ sid, title }: { sid: string; title: string }) =>
      updateChatSessionTitle(sid, title, session!.csrf_token),
    onMutate: async ({ sid, title }) => {
      await qc.cancelQueries({ queryKey: ["chat", "sessions"] });
      const prev = qc.getQueryData<ChatSessionListResponse>(["chat", "sessions"]);
      if (prev) {
        qc.setQueryData<ChatSessionListResponse>(["chat", "sessions"], {
          ...prev,
          sessions: prev.sessions.map((s) =>
            s.sid === sid ? { ...s, title: title.trim().slice(0, 120) } : s,
          ),
        });
      }
      return { prev };
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.prev) qc.setQueryData(["chat", "sessions"], ctx.prev);
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ["chat", "sessions"] }),
  });

  const csrf = session?.csrf_token ?? "";

  const sessionsPanel = (
    <>
      {list.isLoading && <Skeleton className="h-10 w-full" />}
      {list.data && list.data.sessions.length === 0 && (
        <p className="px-3 py-6 text-center text-xs text-muted-foreground">
          No chats yet. Click "New" to start.
        </p>
      )}
      {list.data?.sessions.map((s) => (
        <SessionListItem
          key={s.sid}
          s={s}
          active={s.sid === activeSid}
          onPick={() => navigate(`/app/chat/${s.sid}`)}
          onDelete={() => deleteMut.mutate(s.sid)}
          deleting={deleteMut.isPending && deleteMut.variables === s.sid}
          onRename={(title) => renameMut.mutate({ sid: s.sid, title })}
        />
      ))}
    </>
  );
  const sessionsAction = (
    <Button
      variant="accent"
      size="sm"
      disabled={createMut.isPending}
      onClick={() => createMut.mutate()}
    >
      {createMut.isPending ? (
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
      ) : (
        <Plus className="h-3.5 w-3.5" />
      )}
      New
    </Button>
  );

  const plainChat = !groupId && !peerId && !!activeSid;

  const fullScreen = canvasFull && showCanvas && plainChat;

  return (
    <div
      className={cn(
        "grid grid-cols-1 overflow-hidden",
        fullScreen
          ? "fixed inset-0 z-50 h-screen bg-background md:grid-cols-[minmax(20rem,26rem)_1fr]"
          : cn(
              "-mx-6 -my-8 h-[calc(100vh-3.5rem)]",
              showCanvas && plainChat ? "md:grid-cols-[1fr_1.3fr_20rem]" : "md:grid-cols-[1fr_20rem]",
            ),
      )}
    >
      <h1 className="sr-only">Chat</h1>
      {/* The layout already owns the page's single <main> landmark. */}
      <section aria-label="Chat" className="relative flex min-h-0 flex-col overflow-hidden bg-background">
        {plainChat && (
          // Small icons above the chat window (operator instruction
          // 2026-12-22) - NOT a separate panel route. The side chat renders
          // through the identical <ChatPane> below, just pointed at a
          // different sid, so it has every chat feature automatically.
          <div className="flex items-center gap-1 border-b border-border px-2 py-1">
            <Button
              variant={viewMode === "side" ? "accent" : "ghost"}
              size="sm"
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={openSideMut.isPending}
              aria-pressed={viewMode === "side"}
              aria-label={viewMode === "side" ? "Back to main chat" : "Open side chat (idea board)"}
              onClick={() => {
                if (viewMode === "side") { setViewMode("main"); return; }
                if (sideSession) { setViewMode("side"); return; }
                openSideMut.mutate();
              }}
            >
              {openSideMut.isPending ? (
                <Loader2 className="h-3 w-3 animate-spin" />
              ) : (
                <Lightbulb className="h-3 w-3" />
              )}
              Side chat
            </Button>
            <Button
              variant={showCanvas ? "accent" : "ghost"}
              size="sm"
              className="h-6 gap-1 px-2 text-[11px]"
              aria-pressed={showCanvas}
              aria-label={showCanvas ? "Hide canvas" : "Show canvas"}
              onClick={() => setShowCanvas((v) => !v)}
            >
              <PenTool className="h-3 w-3" />
              Canvas
            </Button>
          </div>
        )}
        {groupId ? (
          <GroupConversation key={`g:${groupId}`} groupId={groupId} csrf={csrf} />
        ) : peerId ? (
          <PeerConversation key={`p:${peerId}`} peerId={peerId} csrf={csrf} />
        ) : renderedSid ? (
          <ChatPane
            key={renderedSid}
            sid={renderedSid}
            session={list.data?.sessions.find((s) => s.sid === renderedSid)}
            onNewChat={() => createMut.mutate()}
          />
        ) : viewMode === "side" ? (
          <div className="flex flex-1 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
          </div>
        ) : (
          <EmptyState onNew={() => createMut.mutate()} pending={createMut.isPending} />
        )}
        <Button
          variant="outline"
          size="sm"
          className="absolute right-3 top-2 z-20 gap-1 md:hidden"
          aria-label="Open chats, peers and agent activity"
          onClick={() => setDrawerOpen(true)}
        >
          <PanelRight className="h-3.5 w-3.5" />
          {pendingCount > 0 && (
            <span className="rounded-full bg-amber-500 px-1.5 text-[10px] font-semibold leading-4 text-white">
              {pendingCount}
            </span>
          )}
        </Button>
      </section>

      {showCanvas && plainChat && activeSid && (
        <section aria-label="Canvas" className="hidden min-h-0 flex-col overflow-hidden border-l border-border md:flex">
          <CanvasPane ownerScope="chat" ownerRef={activeSid} csrf={csrf} onMaximizeChange={setCanvasFull} />
        </section>
      )}

      {drawerOpen && (
        <div className="fixed inset-0 z-30 bg-black/40 md:hidden" aria-hidden onClick={() => setDrawerOpen(false)} />
      )}
      {/* Context sidebar — right side; switchable between sessions, peers and A2A. */}
      <aside
        aria-label="Conversations"
        className={cn(
          "min-h-0 flex-col border-l border-border bg-card",
          "md:static md:bg-card/40",
          fullScreen ? "md:hidden" : "md:flex",
          drawerOpen ? "fixed inset-y-0 right-0 z-40 flex w-80 max-w-[85vw] shadow-xl" : "hidden",
        )}
      >
        <ChatContextSidebar
          csrf={csrf}
          sessionsPanel={sessionsPanel}
          sessionsAction={sessionsAction}
          activeGroupId={groupId}
          activePeerId={peerId}
          initialMode={groupId || peerId ? "peers" : undefined}
        />
      </aside>
    </div>
  );
}

const INDICATOR_TONE: Record<string, { dot: string; bar: string; text: string }> = {
  running: { dot: "bg-emerald-500 animate-pulse", bar: "bg-emerald-500", text: "text-muted-foreground" },
  pending: { dot: "bg-accent animate-pulse", bar: "bg-accent", text: "text-muted-foreground" },
  completed: { dot: "bg-emerald-500", bar: "bg-emerald-500", text: "text-emerald-600 dark:text-emerald-400" },
  failed: { dot: "bg-destructive", bar: "bg-destructive", text: "text-destructive" },
  cancelled: { dot: "bg-muted-foreground", bar: "bg-muted-foreground", text: "text-muted-foreground" },
};

// The task log carries no percentage, so an in-flight task gets an
// indeterminate bar (no aria-valuenow) rather than an invented number.
function ChatTaskIndicator({ status }: { status: ChatTaskStatus }) {
  const task = status.task!;
  const tone = INDICATOR_TONE[status.phase];
  const inFlight = status.phase === "running" || status.phase === "pending";
  const line = statusLine(status, status.nowS);
  const label = taskLabel(task);
  const phaseText = status.phase === "idle" ? "" : PHASE_TEXT[status.phase];
  // A task that has logged nothing for a while may be hung: stop the pulse.
  const dot = status.stale ? "bg-amber-500" : tone.dot;
  return (
    <div className="mt-1 flex min-w-0 flex-col gap-1 text-[11px]" title={`${label}\n${line}`}>
      {/* Announces phase changes only — never the per-second clock. */}
      <span className="sr-only" aria-live="polite">
        {`Task ${phaseText.toLowerCase()}`}
      </span>
      <div className="flex min-w-0 items-center gap-1.5">
        <span className={`h-2 w-2 shrink-0 rounded-full ${dot}`} aria-hidden />
        <span className="truncate text-muted-foreground">{label}</span>
      </div>
      {inFlight && (
        <div className="h-1 w-full overflow-hidden rounded-full bg-secondary" role="progressbar" aria-label="Task in progress">
          <div className={`h-full w-full rounded-full opacity-70 animate-pulse ${tone.bar}`} />
        </div>
      )}
      <span className={`tabular-nums ${tone.text}`}>{line}</span>
    </div>
  );
}

function SessionListItem({
  s,
  active,
  onPick,
  onDelete,
  deleting,
  onRename,
}: {
  s: ChatSessionSummary;
  active: boolean;
  onPick: () => void;
  onDelete: () => void;
  deleting: boolean;
  onRename: (title: string) => void;
}) {
  const [editing, setEditing] = React.useState(false);
  // Track the input value locally while editing so the user can cancel
  // without committing — onRename only fires on Enter or the check button.
  const [draft, setDraft] = React.useState(s.title);
  const inputRef = React.useRef<HTMLInputElement>(null);

  // Check for running tasks in this chat
  const taskStatus = useChatTaskStatus(s.sid);

  // Subscribe to live streaming state — updates whenever any ChatPane
  // starts or stops streaming, even while this item is not the active chat.
  const streamStates = useStreamStates();
  const streamState = streamStates.get(s.sid); // "streaming" | "interrupted" | undefined

  // A turn starting or ending is a task starting or ending: refresh now
  // instead of waiting out the idle poll, or a short turn never shows as running.
  const qc = useQueryClient();
  React.useEffect(() => {
    void qc.invalidateQueries({ queryKey: sessionTasksKey(s.sid) });
  }, [qc, s.sid, streamState]);

  React.useEffect(() => {
    if (editing) {
      setDraft(s.title);
      // Defer focus to the next paint so the input has mounted.
      requestAnimationFrame(() => {
        inputRef.current?.focus();
        inputRef.current?.select();
      });
    }
  }, [editing, s.title]);

  const commit = () => {
    const next = draft.trim();
    // Only call the API when the title actually changed — saves a round-trip
    // and avoids an unnecessary optimistic-update flash on the sidebar.
    if (next !== (s.title ?? "").trim()) {
      onRename(next);
    }
    setEditing(false);
  };

  const cancel = () => {
    setDraft(s.title);
    setEditing(false);
  };

  return (
    <div
      className={cn(
        "group flex items-center justify-between gap-1 rounded-md px-3 py-2 text-sm transition-colors",
        active ? "bg-accent/15 text-foreground" : "hover:bg-muted/60",
      )}
    >
      {editing ? (
        <div className="flex min-w-0 flex-1 items-center gap-1">
          <input
            ref={inputRef}
            type="text"
            maxLength={120}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                commit();
              } else if (e.key === "Escape") {
                e.preventDefault();
                cancel();
              }
            }}
            onBlur={commit}
            placeholder="Untitled chat"
            className="min-w-0 flex-1 rounded-sm border border-accent/40 bg-background px-1.5 py-0.5 text-sm focus:outline-none focus:ring-1 focus:ring-accent"
            aria-label="Rename chat"
          />
          <button
            // Mousedown (not click) so the input's onBlur cannot fire and
            // re-commit before the cancel/commit handler runs.
            onMouseDown={(e) => {
              e.preventDefault();
              commit();
            }}
            className="text-muted-foreground hover:text-accent"
            aria-label="Save title"
          >
            <Check className="h-3.5 w-3.5" />
          </button>
          <button
            onMouseDown={(e) => {
              e.preventDefault();
              cancel();
            }}
            className="text-muted-foreground hover:text-destructive"
            aria-label="Cancel rename"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ) : (
        <>
          <div className="min-w-0 flex-1">
          <button
            onClick={onPick}
            onDoubleClick={() => setEditing(true)}
            className="w-full min-w-0 text-left focus:outline-none"
            title="Click to open · double-click to rename"
          >
            <div className="flex items-center gap-2 truncate">
              <div className="truncate font-medium">
                {s.title || "New Chat"}
              </div>
              {streamState === "streaming" && (
                <span
                  className="h-2 w-2 rounded-full bg-amber-400 animate-pulse shrink-0"
                  title="Claude is responding"
                  aria-label="Chat is streaming a response"
                />
              )}
            </div>
            <div className="flex items-center gap-2 text-[10px] text-muted-foreground">
              <span>{s.turn_count} turn{s.turn_count === 1 ? "" : "s"}</span>
              <span>·</span>
              <span>{formatDate(s.last_active_at)}</span>
            </div>
          </button>
          {/* Outside the <button>: a button's children are presentational, so
              the progressbar role would be dropped and the ticking time would
              rename the button every second. */}
          {taskStatus.task &&
            (taskStatus.phase === "running" ||
              taskStatus.phase === "pending" ||
              // A finished turn in the open chat is already visible as its reply.
              (!active && taskStatus.phase !== "idle")) && (
              <ChatTaskIndicator status={taskStatus} />
            )}
          </div>
          <button
            className="opacity-0 transition-opacity hover:text-accent group-hover:opacity-100"
            onClick={() => setEditing(true)}
            aria-label="Rename session"
          >
            <Pencil className="h-3.5 w-3.5" />
          </button>
          <button
            className="opacity-0 transition-opacity hover:text-destructive group-hover:opacity-100"
            onClick={onDelete}
            disabled={deleting}
            aria-label="Delete session"
          >
            {deleting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Trash2 className="h-3.5 w-3.5" />
            )}
          </button>
        </>
      )}
    </div>
  );
}

function EmptyState({ onNew, pending }: { onNew: () => void; pending: boolean }) {
  return (
    <div className="flex flex-1 items-center justify-center">
      <Card className="max-w-md border-dashed">
        <CardContent className="space-y-3 py-10 text-center">
          <h2 className="font-serif text-xl">Pick a chat — or start a new one.</h2>
          <p className="text-sm text-muted-foreground">
            Each chat is its own working directory. Sessions persist across browser refreshes;
            <span className="font-mono"> --continue</span> resumes claude across turns.
          </p>
          <Button variant="accent" onClick={onNew} disabled={pending}>
            {pending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Plus className="h-4 w-4" />}
            New chat
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}

// ADR-0214 — display labels for the per-turn agentic-compute badge
// (stamped by the `engine` stream event; see chat-registry.ts).
const AGENTIC_ENGINE_LABELS: Record<string, string> = {
  claude_code:       "Claude Code (OS-Engine)",
  acs:               "ACS (Agentic Compute Fan-out)",
  tiered_delegation: "TDE (Tiered Delegation Engine)",
};

// ── Slash commands ────────────────────────────────────────────────────────
// Shared with PeerConversation.tsx and GroupConversation.tsx — see
// components/chat/SlashCommandPalette.tsx.

// History shown initially, revealed per "Show older" click, and the most that
// can ever be listed. The rows themselves are virtualised (see ChatMessageRows),
// so this caps the scrollable history, not the mounted DOM.
const HISTORY_WINDOW = 60;
const HISTORY_WINDOW_STEP = 100;
const HISTORY_CAP = 1000;

export function ChatPane({
  sid,
  session: meta,
  onNewChat,
  composerSlot,
}: {
  sid: string;
  session?: ChatSessionSummary;
  /** `/new` in the composer: open a fresh chat (the current one keeps running). */
  onNewChat?: () => void;
  /** Place the input bar elsewhere on the page (Paint: under the drawing). It stays this chat's own composer
   * with everything it can do; `null` while the slot element is not there yet. */
  composerSlot?: HTMLElement | null;
}) {
  const detached = composerSlot !== undefined;
  const { session: auth, refresh: refreshAuth } = useAuth();
  const csrf = auth!.csrf_token;
  const qc = useQueryClient();
  // Messages and streaming state come from the persistent registry instead of
  // local state. The registry keeps WS connections alive across chat switches
  // so streaming continues in the background.
  const chatSession = useChatSession(sid);
  const messages = chatSession.messages;
  const streaming = chatSession.streaming;
  // CONCEPT-0107: a running reply can be steered until its first answer
  // closes the CLI's input; it may keep streaming after that (annotation,
  // background children), but a note could no longer reach it.
  const steerOpen = chatSession.steerOpen;
  const bgOpen = chatSession.bgOpen;

  // The typed text is owned by <ChatComposerField> (keystrokes must not
  // re-render this pane); we only mirror "has text" for the send button.
  const composerRef = React.useRef<ComposerFieldHandle>(null);
  const [composerHasText, setComposerHasText] = React.useState(false);
  const [cccEntityHint, setCccEntityHint] = React.useState<string | null>(null);
  const setInput = React.useCallback(
    (next: string | ((prev: string) => string)) => composerRef.current?.setValue(next),
    [],
  );
  const {
    pendingAttachments, uploading, uploadError, addFiles,
    removeAttachment, clearAttachments, fileInputRef, onFileInputChange,
  } = useAttachmentUpload<AttachmentMeta>({
    uploadFn: (files) => uploadAttachments(sid, files, csrf),
    disabled: streaming,
  });
  const [dropTruncated, setDropTruncated] = React.useState<number | null>(null);
  const folderInputRef = React.useRef<HTMLInputElement>(null);
  const { isDragging: paneDragging, dropHandlers: paneDropHandlers } = useFileDrop(
    (files) => { setDropTruncated(null); void addFiles(files); },
    { disabled: streaming || uploading, onTruncated: setDropTruncated },
  );
  const [persistedTasks, setPersistedTasks] = React.useState<Task[]>([]);
  const [cccActions, setCccActions] = React.useState<StreamEvent[]>([]);
  // Reset CCC action cards when the session changes.
  React.useEffect(() => { setCccActions([]); }, [sid]);
  const [auditOpen, setAuditOpen] = React.useState(false);
  const [auditTab, setAuditTab] = React.useState<"single" | "dual-track" | "tde-graph">("single");
  // display:none resets the hidden list's scroll position; return to the
  // newest message when it becomes visible again.
  React.useEffect(() => {
    if (auditOpen) return;
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [auditOpen]);
  const [workdirInfo, setWorkdirInfo] = React.useState<{ path: string; opened: boolean; error?: string } | null>(null);
  // Voice-out is on by default — the operator can flip it off via the
  // toggle in the chat header, the choice is then session-local.
  // Voice-out default ON; the choice persists across page reloads.
  const [voiceOut, setVoiceOut] = usePersistedBool(PREF_KEYS.voiceOut, true);
  const [recording, setRecording] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const { voiceState, playTts, playFull, playSessionSummary, playAudioUrl, playBlocked, stopVoice } = useVoicePlayback(csrf, (msg) =>
    setError(msg),
  );
  // Last completed TTS text + detected language — used for the replay button.
  const [lastTts, setLastTts] = React.useState<{ text: string; lang: string } | null>(null);
  const scrollRef = React.useRef<HTMLDivElement>(null);
  // Whether the view should keep following new content to the bottom. Written
  // by the scroll tracker in useVirtualList (throttled to one read per frame),
  // never from a per-token path.
  const stickToBottom = React.useRef(true);

  // Read TTS language from the operator's profile (display_language).
  // Falls back to the BROWSER language (navigator.language), not a hard "en":
  // on the very first reply the profile query may not have resolved yet, and a
  // neutral-text reply would otherwise be mis-spoken in English before the
  // profile loads. detectTtsLang still auto-detects the response language per
  // turn, so this fallback only matters for language-neutral text.
  const profileQ = useQuery({
    queryKey: ["profile"],
    queryFn: ({ signal }) => getProfile(signal),
    staleTime: 5 * 60_000,
    retry: 0,
  });
  // Stable chat_key derived from sid — avoids a queryKey flip when the
  // sessions list resolves later and meta.chat_key becomes available.
  // The web bridge always uses "web:<sid>" as the chat_key.
  const chatKey = `web:${sid}`;
  // TRUE when the operator explicitly picked a language in Settings → Profile.
  // Then it WINS over per-reply text detection (maintainer decision 2026-07-20):
  // detection used to override it, so a Deutsch profile still got English voice
  // — and a single CJK character anywhere in the reply (a quoted string, a code
  // sample) flipped detectTtsLang to "zh" and spoke the whole answer in Chinese.
  // Only the OPERATOR's pin counts (lib/tts-language.ts): the installer's locale
  // seed is a default, and treating it as a pin spoke German answers with the
  // English voice on every seeded `en` install (round 2, 2026-10-21).
  const ttsLangPinned: boolean = React.useMemo(
    () => Boolean(ttsLanguageChoice(profileQ.data?.profile).pin),
    [profileQ.data],
  );
  // Profile display_language as the spoken language when pinned; otherwise the
  // fallback detectTtsLang uses when its own signal is ambiguous.
  const ttsLang: string = React.useMemo(() => {
    // Pin or seed → that language; profile not loaded yet / unset → the
    // browser's own UI language (the user's actual language) instead of a hard
    // "en", base subtag only ("de-DE" → "de"). Mirrors the backend OS-locale
    // fallback tier so the console and the bridge agree on an unseeded box.
    const nav = (typeof navigator !== "undefined" && navigator.language) || "";
    return ttsFallbackLanguage(profileQ.data?.profile, nav);
  }, [profileQ.data]);

  // Explicit click on a message's "Voice summary" button (VoiceSummaryFooter).
  // An explicit click opts into failure feedback (notifyOnEmpty), unlike the
  // silent automatic turn voice. The result is archived by /voice/tts and then
  // shows up as THIS message's real player via the live "voice" event, which
  // carries msgId back (it used to attach to the newest message instead).
  const playMessageSummary = React.useCallback(
    (text: string, msgId: string) => {
      playTts(text, detectTtsLang(text, ttsLang), sid, { notifyOnEmpty: true, msgId }).catch(() => {});
    },
    [playTts, ttsLang, sid],
  );

  // The WebSocket onmessage handler is bound once per `sid` mount.
  // Without refs, any state that changes afterwards (the user clicks
  // the Voice toggle, the profile loads a different display_language)
  // would be invisible to the captured handler — the classic
  // stale-closure trap. We mirror the two state values we read from
  // inside `ws.onmessage → handleEvent` into refs so the captured
  // handler always sees the current value.
  const voiceOutRef = React.useRef(voiceOut);
  // Voice call: while it is on, it speaks the answers instead of the turn voice.
  const call = useVoiceCall(sid, {
    onDelegate: (text) => sendUserRef.current(text),
    onError: (message) => setError(message),
  });
  const callAnnouncedRef = React.useRef(false);
  const ttsLangRef = React.useRef(ttsLang);
  const ttsLangPinnedRef = React.useRef(ttsLangPinned);
  React.useEffect(() => {
    voiceOutRef.current = voiceOut;
  }, [voiceOut]);
  React.useEffect(() => {
    ttsLangRef.current = ttsLang;
  }, [ttsLang]);
  // Own effect with its OWN dep: the profile query resolves AFTER mount, so
  // piggy-backing this on [voiceOut] would leave the ref stale (pinned=false)
  // until the user happened to toggle voice — the exact stale-closure trap the
  // comment above describes.
  React.useEffect(() => {
    ttsLangPinnedRef.current = ttsLangPinned;
  }, [ttsLangPinned]);

  // ADR-0194 annotation fallback: a result event flagged annotation_pending
  // holds TTS back for the final (annotated) result the server guarantees will
  // follow — but that guarantee only holds while the WebSocket lives. On a WS
  // drop (uvicorn restart 1012, network blip) the final event is simply gone
  // and chat-registry does not replay events, so the turn stayed silent
  // forever. pendingSpeakRef remembers the held-back text so exactly one of
  // three fallback paths can still speak it: a done event without a final
  // result, the registry's streaming flag going false (WS close/error), or a
  // ~25 s safety timer (server annotation takes at most ~16 s).
  // fallbackSpokenRef prevents the inverse bug: if the fallback fired (timer)
  // and the final result then trickles in late, speaking it again would
  // double-speak the turn. firePendingSpeakRef lets effects outside the
  // per-sid subscription (which owns playTts's closure) trigger the fallback.
  const pendingSpeakRef = React.useRef<{
    text: string;
    lang: string;
    /** The turn this text belongs to and whether this tab sent it (one owner per spoken turn). */
    claim?: VoiceClaim;
    timer: ReturnType<typeof setTimeout>;
  } | null>(null);
  // The live-turn id this tab started (`turn_started` goes to the sending socket only). A result
  // of any other turn was sent by another client of the chat — the IDE chat, a second tab — and
  // the console lets the sender speak it while it is connected (voice_claims.py, ADR-2349).
  const ownTurnIdRef = React.useRef<string | null>(null);
  const fallbackSpokenRef = React.useRef(false);
  const firePendingSpeakRef = React.useRef<() => void>(() => {});

  // Stable callbacks for useTasksWithLiveUpdates.
  // These MUST be wrapped in useCallback — inline arrow functions would create
  // a new reference on every render, causing an infinite reload loop in the
  // hook's useEffect and a constant SSE reconnect storm.
  const handleTasksLoaded = React.useCallback((tasks: Task[]) => {
    setPersistedTasks(tasks);
    console.log(`[Task-Updates] Loaded ${tasks.length} persisted tasks for chat ${sid}`);
  }, [sid]);

  const handleTaskUpdated = React.useCallback((task: Task) => {
    // Upsert: update if already in list, add if new (e.g. task created while
    // the pane was already mounted and not yet in the initial IDB load).
    setPersistedTasks((prev) => {
      const exists = prev.some((t) => t.task_id === task.task_id);
      if (exists) return prev.map((t) => (t.task_id === task.task_id ? task : t));
      return [...prev, task];
    });
  }, []);

  const handleTaskError = React.useCallback((error: Error) => {
    console.warn(`[Task-Updates] Error:`, error.message);
  }, []);

  // Task live updates: load + stream + persist across chat switches
  const { isConnected: tasksConnected, isPolling: tasksPolling } =
    useTasksWithLiveUpdates({
      chatKey: chatKey,
      sessionId: sid,
      onTasksLoaded: handleTasksLoaded,
      onTaskUpdated: handleTaskUpdated,
      onError: handleTaskError,
    });

  // Sync streaming state to the global external store so the sidebar shows
  // a live indicator for this chat even when viewing another chat.
  //
  // On mount:  clear any stale "interrupted" state left from a prior visit.
  // While live: keep the store updated as streaming starts/stops normally.
  // On unmount: if we were still streaming when the user switched away,
  //             downgrade to "interrupted" so the sidebar shows a warning dot.
  //             The existing streamingRef (used for push-to-talk) tells us
  //             the state at cleanup time without a stale closure.
  // On mount: check if this chat was mid-stream when the user last left,
  // then clear the global + sessionStorage flags.
  React.useEffect(() => {
    clearStreamState(sid);
    return () => {
      // The WS registry keeps the connection alive across unmounts — streaming
      // continues in the background even when the user switches chats.
      // If still streaming on unmount, keep the yellow sidebar dot so the user
      // can see the other session is still generating (streamingRef is current
      // because it is updated by its own effect on every render).
      if (streamingRef.current) {
        markStreaming(sid);
      } else {
        clearStreamState(sid);
      }
    };
  }, [sid]);

  // Keep global streaming store in sync with the sidebar live indicator.
  React.useEffect(() => {
    if (streaming) {
      markStreaming(sid);
    } else {
      markDone(sid);
    }
  }, [sid, streaming]);

  // A task that outlives a reload finishes on the server; pull its answer in
  // when the task log says it ended (no-op while this tab is streaming).
  useRefreshOnTaskEnd(
    sid,
    streaming,
    React.useCallback(async () => {
      refreshHistory(sid, await readHistoryAfterTaskEnd(sid));
    }, [sid]),
  );

  // Voice on: read out the recap of a task that finished while this chat was
  // not being listened to (another chat, a reload). Waits for silence — it never
  // cuts a live reply off — and skips what the live voice already said.
  const recaps = useRecapProvider(sid, messages, { streaming, voiceOn: voiceOut });
  useAutoPlayTaskSummaries(sid, {
    enabled: voiceOut && call.phase === "off",
    idle: voiceState === "idle" && !streaming,
    // One client of the chat plays a recap (the console inside the IDE and a browser tab are
    // separate browsers with separate "heard" lists): the server hands it to the first to ask.
    play: (summary) => {
      const url = summary.audio_url;
      if (!url) return;
      void claimVoice(sid, recapClaimKey(summary.task_id), csrf).then((granted) => {
        if (granted) void playAudioUrl(url);
      });
    },
  });

  // ── Session setup: connect WS + load history ──────────────────────────────
  // The registry keeps the WS alive across unmounts (chat switches), so
  // streaming continues in the background. On remount we just re-subscribe;
  // history is only loaded once per session (registry guards duplicate loads).
  React.useEffect(() => {
    setError(null);

    // Connect (no-op if already open).
    ensureConnected(sid);

    // Load server-side history into the registry — only applied on first visit.
    let cancelled = false;
    getChatTurns(sid)
      .then((res) => {
        if (cancelled) return;
        const hydrated: ChatMessage[] = hydrateChatTurns(res.turns, sid);
        loadHistory(sid, hydrated);
      })
      .catch(() => { /* empty chat on first visit — expected */ });

    // Speak the text held back by an annotation_pending result (see the
    // pendingSpeakRef comment above for the three trigger paths). Clears the
    // ref FIRST, so the paths can never stack into a double-speak.
    const firePendingSpeak = () => {
      const pending = pendingSpeakRef.current;
      if (!pending) return;
      clearTimeout(pending.timer);
      pendingSpeakRef.current = null;
      if (voiceOutRef.current && !call.isActive()) {
        // Remember that this turn was already spoken so a final result that
        // still trickles in late (timer fired early) is not spoken twice.
        fallbackSpokenRef.current = true;
        noteLiveSpoken(sid);
        playTts(pending.text, pending.lang, sid, { claim: pending.claim }).catch(() => { /* surface in playTts */ });
      }
    };
    firePendingSpeakRef.current = firePendingSpeak;

    // Subscribe to raw stream events for TTS and React Query title updates.
    // These side-effects only apply while this ChatPane is mounted (i.e. the
    // user is actually looking at this chat).
    const unsubEvents = subscribeEvents(sid, (evt: StreamEvent) => {
      if (evt.type === "turn_started" && evt.turn_id) ownTurnIdRef.current = evt.turn_id;
      // ADR-2236: an interim result (a wake-up while background tasks still run) is
      // progress. Speaking it would read out every update and replay the last one.
      if (evt.type === "result" && evt.text && !evt.interim) {
        // On a call the first result is spoken at once; the annotated follow-up is not repeated.
        if (call.isActive()) {
          if (!callAnnouncedRef.current) call.announce(evt.text);
          callAnnouncedRef.current = !!evt.annotation_pending;
          setLastTts({ text: evt.text, lang: ttsLangRef.current });
          return;
        }
        // Language Priority (ADR-0643 — Language Priority Resolver):
        //   1. Profile Setting (display_language) — CANONICAL when pinned
        //   2. Input/Response Detection — auto-detect when profile not set
        // If profile.display_language is set in Settings → Profile, TTS ALWAYS
        // speaks that language, regardless of Claude's response language.
        // (Maintainer decision 2026-07-20: profile is source of truth for TTS.)
        const lang = ttsLangPinnedRef.current
          ? ttsLangRef.current  // ← Profile is CANONICAL
          : detectTtsLang(evt.text, ttsLangRef.current);  // ← Fallback: auto-detect
        // An annotated turn emits TWO result events (the plain reply, then the
        // one carrying the LERN-ZUGABE/metaphor annex). Speaking both cost two
        // FULL server-side syntheses per turn: superseding the playback does
        // not stop the synthesis, and the route is a sync `def` so aborting the
        // request would not either — it also archived an orphan audio file.
        // The server flags the non-final event and guarantees a final one
        // follows — but only for as long as the socket lives, so instead of
        // waiting unconditionally we ARM the client-side fallback above.
        // ONLY update lastTts when we have the FINAL result event (annotation_pending === false),
        // to ensure the Voice TTS speaks from the complete, final output—not an intermediate version.
        const claim: VoiceClaim | undefined = evt.turn_id
          ? { turnId: evt.turn_id, origin: evt.turn_id === ownTurnIdRef.current }
          : undefined;
        if (evt.annotation_pending) {
          if (pendingSpeakRef.current) clearTimeout(pendingSpeakRef.current.timer);
          fallbackSpokenRef.current = false;
          pendingSpeakRef.current = {
            text: evt.text,
            lang,
            claim,
            // ~25 s safety net: server-side annotation takes at most ~16 s, so
            // well past that the final event is not coming on this socket.
            timer: setTimeout(firePendingSpeak, 25_000),
          };
        } else {
          // Final result: disarm the fallback and speak normally — unless the
          // fallback already spoke this turn (its timer beat a slow final
          // event), in which case speaking again would double-speak the turn.
          if (pendingSpeakRef.current) {
            clearTimeout(pendingSpeakRef.current.timer);
            pendingSpeakRef.current = null;
          }
          const alreadySpoken = fallbackSpokenRef.current;
          fallbackSpokenRef.current = false;
          // Update lastTts ONLY for the final result event (annotation_pending === false)
          // so the replay button and voice synthesis always use the complete, annotated output.
          setLastTts({ text: evt.text, lang });
          if (voiceOutRef.current && !alreadySpoken) {
            // The reply is spoken live: its task recap would repeat it.
            noteLiveSpoken(sid);
            playTts(evt.text, lang, sid, { claim }).catch(() => { /* surface in playTts */ });
          }
        }
      }
      if (evt.type === "done") {
        // A done without a final result means the server broke its "a final
        // result follows" guarantee (e.g. the annotator crashed) — speak the
        // plain reply now instead of leaving the turn silent. No-op when the
        // final result already arrived (the ref is empty by then).
        firePendingSpeak();
      }
      if (evt.type === "session_title" && evt.title) {
        qc.setQueryData(["chat", "sessions"], (old: { sessions: ChatSessionSummary[] } | undefined) => {
          if (!old) return old;
          return {
            ...old,
            sessions: old.sessions.map((s) => (s.sid === sid ? { ...s, title: evt.title! } : s)),
          };
        });
        consumePendingTitle(sid);
      }
      if (evt.type === "error") {
        setError(evt.message ?? "error");
      }
      if (evt.type === "ccc_action" && evt.action_id) {
        setCccActions((prev) => {
          if (prev.some((e) => e.action_id === evt.action_id)) return prev;
          return [...prev, evt];
        });
      }
      // "engine_progress" needs no handling here: chat-registry's applyEvent
      // stamps tdeProgress/tdeRunId onto the live ChatMessage (reducer case),
      // and history hydration above maps the backend-persisted tde_progress
      // for reloads (ADR-0214 k=8, adversarial review 2026-07-24).
    });

    return () => {
      cancelled = true;
      unsubEvents();
      // Disarm the annotation fallback SILENTLY: after unmount there is no
      // playback UI left to own (or stop) the audio, so the timer must not
      // fire a speak into a chat the user has navigated away from.
      if (pendingSpeakRef.current) {
        clearTimeout(pendingSpeakRef.current.timer);
        pendingSpeakRef.current = null;
      }
      firePendingSpeakRef.current = () => {};
      // DO NOT close the WS here — the registry keeps it alive for background
      // streaming. The WS is only closed on explicit chat deletion (closeSession).
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sid]);

  // Annotation-fallback trigger (b): the registry flips `streaming` to false
  // on EVERY terminal path — done event, WS close, WS error — but only the
  // done path delivers an event we can hook. If the socket dropped while a
  // final result was still pending, this is the moment we know it will never
  // arrive (chat-registry does not replay events), so release the held text.
  // Explicit cancel disarms the ref BEFORE the flag flips (see cancelTurn),
  // and the normal path cleared it when the final result arrived — in both
  // cases this is a no-op.
  React.useEffect(() => {
    if (streaming) {
      // A NEW turn can never be "already spoken". Without this reset, a turn
      // whose fallback fired (WS drop) left fallbackSpokenRef=true standing,
      // and the NEXT turn — if unannotated, i.e. only ONE final result with
      // annotation_pending falsy — had its single result swallowed as
      // "alreadySpoken": the whole turn stayed silent. The flag's only job is
      // to dedupe WITHIN one turn (fallback fired, late final result trickles
      // in); it must never outlive the turn it was set in.
      fallbackSpokenRef.current = false;
      return;
    }
    firePendingSpeakRef.current();
  }, [streaming]);

  // ── Sync terminal errors from registry state ───────────────────────────────
  // Only TERMINAL errors (session expired / not found) surface as a destructive
  // banner. Transient reconnects (server restart 1012, network blip) are NOT
  // errors — they use the calm `reconnectingVisible` notice below instead, so
  // the command-centre no longer flashes a scary "Connection error" after a task.
  React.useEffect(() => {
    setError(chatSession.error ?? null);
  }, [chatSession.error]);

  // ── Calm, grace-delayed reconnect notice ───────────────────────────────────
  // Reveal a low-key "Reconnecting…" notice only if the reconnect is still in
  // progress after a 1 s grace, so a fast recovery (a quick uvicorn restart)
  // doesn't flash anything at all. Auto-hides the instant the socket re-opens.
  const [reconnectingVisible, setReconnectingVisible] = React.useState(false);
  React.useEffect(() => {
    if (!chatSession.reconnecting) {
      setReconnectingVisible(false);
      return;
    }
    const t = setTimeout(() => setReconnectingVisible(true), 1000);
    return () => clearTimeout(t);
  }, [chatSession.reconnecting]);

  // ── Stick to the bottom ────────────────────────────────────────────────────
  // stickToBottom is written only by the throttled scroll tracker inside
  // useVirtualList (within 64px of the end = sticky). The list pins itself to
  // the end on every commit while it is set, so streaming follows the reply
  // without this pane re-rendering per token.

  // Sending a message is an explicit signal the user wants to follow the
  // conversation again, even if they'd scrolled up to read history.
  const scrollToBottomOnSend = React.useCallback(() => {
    stickToBottom.current = true;
  }, []);


  // ── /btw steering (CONCEPT-0107) ──────────────────────────────────────────
  // While a reply streams, whatever the operator submits — typed (Enter / the
  // send button) or spoken (hold Space / mic) — steers that running turn. A
  // leading `/btw ` is still accepted, never required. The note becomes a
  // message in the history right away, before the running answer, and its
  // chip says what actually happened to it. Its text is never lost: it lives
  // in the bubble, and a refused / undelivered / failed note offers Edit and
  // resend.
  const deliverSteer = async (text: string, via: BtwVia, clientId: string) => {
    try {
      const res = await sendBtwNote(sid, text, csrf, { via, clientId });
      updateSteerNote(sid, clientId, stateFromServer(res.status), res.reason);
    } catch (err) {
      updateSteerNote(sid, clientId, "failed", err instanceof ApiError ? err.message : undefined);
    }
  };

  const sendSteer = (raw: string, via: BtwVia) => {
    const text = stripBtwPrefix(raw);
    if (!text) {
      setError("Type a note to steer the running reply, or /stop to end it");
      return;
    }
    if (text.length > 4000) {
      setError("A note can be at most 4000 characters");
      return;
    }
    const clientId = newClientId();
    addSteerNote(sid, makeSteerMessage(text, via, clientId, Date.now() / 1000));
    scrollToBottomOnSend();
    setError(null);
    if (via === "text") setInput("");   // the text now lives in the BTW bubble
    void deliverSteer(text, via, clientId);
  };

  // ── Send user message via registry ─────────────────────────────────────────
  const sendUser = (raw: string) => {
    let text = raw;
    const hasAttachments = pendingAttachments.length > 0;
    if (!text.trim() && !hasAttachments) return;
    // A message sent while files are still uploading would go out without
    // them and drag them into the NEXT message instead.
    if (uploading) {
      setError("Wait for the attachments to finish uploading");
      return;
    }
    const trimmed = text.trim();
    // `/new` is a client action: it creates a session, it is never sent to the model.
    if (onNewChat && !hasAttachments && /^\/new\s*$/i.test(trimmed)) {
      setInput("");
      onNewChat();
      return;
    }
    if (streaming) {
      if (/^\/(stop|cancel|halt)\s*$/i.test(trimmed)) {
        setInput("");
        cancelTurn();
        return;
      }
      if (!trimmed) {
        setError("Attachments go out with the next message — wait for the reply");
        return;
      }
      if (!steerOpen) {
        // Keep the text where it is: nothing can reach this reply any more.
        setError("This reply can no longer be steered — send your message when it has finished");
        return;
      }
      sendSteer(text, "text");
      return;
    }
    // No reply running: a `/btw` note is simply the next message.
    if (/^\/btw(\s|$)/i.test(trimmed)) {
      text = stripBtwPrefix(trimmed);
      if (!text && !hasAttachments) return;
    }
    const hasText = text.trim().length > 0;

    let fullText = text;
    if (hasAttachments) {
      const lines = pendingAttachments.map(
        (a) => `- ${a.path} (${(a.size / 1024).toFixed(1)} KB, ${a.mime})`,
      );
      const header = [
        "[Files in the session workdir — read them with the Read or Bash tool]",
        ...lines,
      ].join("\n");
      fullText = hasText ? `${header}\n\n${text}` : header;
    }

    // With a canvas open the agent gets its identity (inbox path + version) so it can draw on it together with the person.
    const result = registrySend(sid, fullText + canvasHintSuffix());
    if (!result) {
      // WS not open — trigger reconnect and reveal the calm notice so the user
      // knows to retry in a moment (no scary error wording).
      ensureConnected(sid);
      setReconnectingVisible(true);
      return;
    }
    scrollToBottomOnSend();
    setError(null);
    setInput("");
    clearAttachments();
  };

  // A BTW bubble's own buttons: put the text back into the composer, or send
  // it again (as a note while a reply runs, else as a normal message).
  const onBtwAction = (clientId: string, action: "edit" | "resend") => {
    const m = messages.find((x) => x.btw?.clientId === clientId);
    if (!m?.btw) return;
    const text = m.parts.map((p) => (p.kind === "text" ? p.text : "")).join("");
    if (action === "resend" && m.btw.state === "failed") {
      // Same note, same id: if the first request did land, the server answers
      // with its first outcome instead of injecting the note twice.
      retrySteerNote(sid, clientId);
      void deliverSteer(text, m.btw.via, clientId);
      return;
    }
    if (action === "resend" && streaming && !steerOpen) {
      setError("This reply can no longer be steered — the note is in the composer, send it when the reply has finished");
      action = "edit";
    }
    removeSteerNote(sid, clientId);
    if (action === "edit") {
      setInput((prev) => (prev.trim() ? `${prev} ${text}` : text));
      return;
    }
    if (streaming) {
      sendSteer(text, m.btw.via);
    } else if (!registrySend(sid, text)) {
      ensureConnected(sid);
      setReconnectingVisible(true);
      addSteerNote(sid, m);          // keep it until the socket is back
    } else {
      scrollToBottomOnSend();
    }
  };
  const onBtwActionRef = React.useRef(onBtwAction);
  React.useEffect(() => { onBtwActionRef.current = onBtwAction; });
  const btwAction = React.useCallback(
    (clientId: string, action: "edit" | "resend") => onBtwActionRef.current(clientId, action), []);

  // Voice while a reply streams: the transcript is sent as a note after a
  // short undo window — speech has no review step, and the note reaches an
  // agent that may be running tools. Esc (or ✕) puts it in the composer instead.
  const VOICE_STEER_UNDO_MS = 1500;
  const [voiceSteer, setVoiceSteer] = React.useState<string | null>(null);
  const voiceSteerRef = React.useRef<{ text: string; timer: ReturnType<typeof setTimeout> } | null>(null);
  const sendSteerRef = React.useRef(sendSteer);
  React.useEffect(() => { sendSteerRef.current = sendSteer; });
  const settleVoiceSteer = React.useCallback((how: "send" | "cancel") => {
    const pending = voiceSteerRef.current;
    if (!pending) return;
    clearTimeout(pending.timer);
    voiceSteerRef.current = null;
    setVoiceSteer(null);
    if (how === "send" && streamingRef.current && steerOpenRef.current) {
      sendSteerRef.current(pending.text, "voice");
    } else {
      // Cancelled, or the reply finished meanwhile: never send by itself.
      composerRef.current?.setValue((prev) => (prev.trim() ? `${prev} ${pending.text}` : pending.text));
    }
  }, []);
  const onVoiceCommit = React.useCallback((spoken: string) => {
    const t = spoken.trim();
    if (!t) return;
    const prev = voiceSteerRef.current;
    if (prev) clearTimeout(prev.timer);
    const text = prev ? `${prev.text} ${t}` : t;
    voiceSteerRef.current = { text, timer: setTimeout(() => settleVoiceSteer("send"), VOICE_STEER_UNDO_MS) };
    setVoiceSteer(text);
  }, [settleVoiceSteer]);
  const steerOpenRef = React.useRef(steerOpen);
  React.useEffect(() => { steerOpenRef.current = steerOpen; }, [steerOpen]);
  const commitVoiceOnRelease = React.useCallback(
    () => streamingRef.current && steerOpenRef.current, []);
  React.useEffect(() => {
    if (voiceSteer === null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      settleVoiceSteer("cancel");
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [voiceSteer, settleVoiceSteer]);
  React.useEffect(() => () => {
    // Leaving the chat inside the undo window: the operator did not cancel,
    // so the note goes out now — the composer it would return to is gone.
    const pending = voiceSteerRef.current;
    if (!pending) return;
    clearTimeout(pending.timer);
    voiceSteerRef.current = null;
    sendSteerRef.current(pending.text, "voice");
  }, []);

  // ── Cancel a running engine turn via registry ────────────────────────────────
  const cancelTurn = () => {
    // A cancelled turn must not speak its half-finished reply: disarm the
    // annotation fallback BEFORE registryCancel flips streaming to false,
    // or the streaming-effect above would fire it.
    if (pendingSpeakRef.current) {
      clearTimeout(pendingSpeakRef.current.timer);
      pendingSpeakRef.current = null;
    }
    registryCancel(sid);
  };

  const handleOpenWorkdir = React.useCallback(async () => {
    try {
      // `opened` used to be silently discarded here, so the banner looked
      // identical whether the OS file manager genuinely launched or the
      // server-side reveal failed -- a Windows install where explorer.exe
      // never actually opened had no way to tell the two apart from the UI.
      const { path, opened } = await openSessionWorkdir(sid, csrf, true);
      setWorkdirInfo({ path, opened });
      // Auto-dismiss after 8 s so the banner doesn't linger forever.
      setTimeout(() => setWorkdirInfo(null), 8_000);
    } catch {
      // A request-level failure (network error, expired session, CSRF
      // rejection) — distinct from the server answering with opened=false.
      // Regression: this used to overload the same `path` field the success
      // path uses for a real filesystem path, so the banner showed a
      // nonsensical duplicated sentence and "Copy" copied the error text
      // instead of a usable path.
      setWorkdirInfo({ path: "", opened: false, error: "Could not reach the server to open the artifacts folder." });
      setTimeout(() => setWorkdirInfo(null), 4_000);
    }
  }, [sid, csrf]);

  // ── Voice input ───────────────────────────────────────────────────────────
  // ONE push-to-talk implementation: the `useVoiceInput` hook inside
  // <ComposerBase> (Space-hold, mic button, Web Speech → MediaRecorder
  // fallback). ChatPane used to carry a second, private copy with its own
  // window-level Space listener; two live SpeechRecognition instances evict
  // each other (Chrome allows one), so a hold produced start/abort loops and
  // no transcript ever reached the composer. ChatPane only mirrors the
  // `recording` flag (via onRecordingChange) for the placeholder, overlay and
  // global-Enter guard, and stops through the composer handle.
  const stopRecording = React.useCallback(() => composerRef.current?.stopRecording(), []);

  // Refs read by the global-Enter handler below.
  const recordingRef = React.useRef(false);
  const streamingRef = React.useRef(streaming);
  const sendUserRef = React.useRef(sendUser);
  const submitFromComposer = React.useCallback((text: string) => sendUserRef.current(text), []);
  React.useEffect(() => { recordingRef.current = recording; }, [recording]);
  React.useEffect(() => { streamingRef.current = streaming; }, [streaming]);
  React.useEffect(() => { sendUserRef.current = sendUser; });

  React.useEffect(() => {
    // Elements where Enter has a native role we must not override — same
    // list as Space, plus ALL textareas (the main composer already sends
    // on Enter via its own onKeyDown; any other textarea on the page, e.g.
    // inside a dialog, keeps its normal newline/submit behaviour).
    const isNativeEnterTarget = (el: EventTarget | null): boolean => {
      if (!(el instanceof HTMLElement)) return false;
      const tag = el.tagName.toLowerCase();
      if (tag === "input" || tag === "select" || tag === "textarea") return true;
      if (el.isContentEditable) return true;
      if (tag === "button" || tag === "a") return true;
      return false;
    };

    // Global "Enter sends" — so a reply can be sent without first clicking
    // into the composer (e.g. right after push-to-talk, or while reading
    // the transcript). Skips native targets above so it never hijacks
    // Enter inside some other field/dialog elsewhere on the page.
    const onGlobalEnter = (e: KeyboardEvent) => {
      if (e.key !== "Enter" || e.repeat || e.shiftKey || e.metaKey || e.ctrlKey || e.altKey) return;
      // Ignore IME composition (CJK candidate confirmation) and any Enter a
      // menu/dialog/other handler already acted on — otherwise the global
      // send hijacks Enter meant for another control.
      if (e.isComposing || (e as KeyboardEvent & { keyCode?: number }).keyCode === 229) return;
      if (e.defaultPrevented) return;
      if (isNativeEnterTarget(e.target)) return;
      // While a reply streams Enter still sends — the note steers it.
      if (recordingRef.current) return;
      e.preventDefault();
      composerRef.current?.closePalette();
      sendUserRef.current(composerRef.current?.getValue() ?? "");
    };

    window.addEventListener("keydown", onGlobalEnter);
    return () => {
      window.removeEventListener("keydown", onGlobalEnter);
    };
  }, []);

  // Stable callback + memoised list: a keystroke re-renders this whole page,
  // and an inline closure per bubble defeated MessageBubble's React.memo, so
  // every key re-rendered (and re-parsed the markdown of) the full history.
  const viewTdeGraph = React.useCallback(() => {
    setAuditTab("tde-graph");
    setAuditOpen(true);
  }, []);
  // Which part of the history is listed. The start index is PINNED when the
  // history first arrives and moves only when the reader asks for older turns;
  // a "last N" slice would drop the oldest row on every new message and shift
  // the page under a reader scrolled up. The list never holds more than
  // HISTORY_CAP messages, and ChatMessageRows mounts only the visible ones.
  const windowStartRef = React.useRef<number | null>(null);
  const [, bumpWindow] = React.useReducer((n: number) => n + 1, 0);
  if (messages.length === 0) windowStartRef.current = null;
  else if (windowStartRef.current === null) {
    windowStartRef.current = Math.max(0, messages.length - HISTORY_WINDOW);
  }
  const capStart = Math.max(0, messages.length - HISTORY_CAP);
  const windowStart = Math.min(Math.max(windowStartRef.current ?? 0, capStart), messages.length);
  const hiddenCount = windowStart - capStart;
  const showOlder = React.useCallback(() => {
    stickToBottom.current = false;
    windowStartRef.current = Math.max(0, (windowStartRef.current ?? 0) - HISTORY_WINDOW_STEP);
    bumpWindow();
  }, []);

  const handleVoiceToggle = React.useCallback(() => {
    const next = !voiceOutRef.current;
    setVoiceOut(next);
    if (!next) stopVoice();
  }, [setVoiceOut, stopVoice]);

  const placeComposer = (node: React.ReactElement) =>
    !detached ? node : composerSlot ? createPortal(node, composerSlot) : null;

  return (
    <div
      className="relative flex min-h-0 flex-1 flex-col"
      data-testid="chat-dropzone"
      {...paneDropHandlers}
    >
      <DropOverlay active={paneDragging} folders={supportsDirectoryDrop} />
      <header
        className={cn("flex items-center gap-3 border-b border-border px-4 py-3", detached && "flex-wrap gap-y-1 px-2 py-2")}
        data-testid="chat-header"
      >
        <ChatAvatar label="Corvin" icon={Sparkles} />
        <div className="min-w-0 flex-1">
          <div className="truncate font-serif text-lg font-light leading-tight">{meta?.title || "New Chat"}</div>
          <div className="truncate text-[11px] text-muted-foreground">
            web:{sid.slice(0, 10)} · {meta?.turn_count ?? 0} turns
          </div>
        </div>
        <div className={cn("flex items-center gap-2", detached && "flex-wrap gap-1")}>
          {!detached && <ProjectMenu sid={sid} streaming={streaming} />}
          {streaming && bgOpen > 0 && (
            <span
              className="rounded-full border border-border px-2 py-0.5 text-[11px] text-muted-foreground"
              role="status"
              data-testid="bg-children-chip"
            >
              {statusIcon("running")} {bgOpen} background {bgOpen === 1 ? "task" : "tasks"} running
            </span>
          )}
          {voiceOut && voiceState !== "idle" && (
            <VoicePlaybackChip
              state={voiceState}
              lang={lastTts?.lang ?? ttsLang}
              onStop={stopVoice}
              onPlayBlocked={playBlocked}
            />
          )}
          {/* Replay last response — visible when voice is on, idle, and we have a result */}
          {voiceOut && voiceState === "idle" && !streaming && lastTts && (
            <Button
              variant="ghost"
              size="sm"
              className="text-foreground"
              // notifyOnEmpty: this is an explicit click — a 204 (no TTS/LLM
              // backend) answered with pure silence reads as a dead button.
              // The automatic turn voice keeps its silent-degradation contract.
              onClick={() => playTts(lastTts.text, lastTts.lang, sid, { notifyOnEmpty: true }).catch(() => {})}
              title={`Replay last response (${lastTts.lang.toUpperCase()})`}
              aria-label="Replay last response"
            >
              <RotateCcw className="h-4 w-4" />
            </Button>
          )}
          {/* Read the WHOLE answer aloud (ADR-0194 Phase 3) — the automatic voice is
              a ≤400-char summary by construction, so a long reply is never fully
              spoken. Segments stream in: the first is audible while the rest render. */}
          {voiceOut && voiceState === "idle" && !streaming && lastTts && (
            <Button
              variant="ghost"
              size="sm"
              className="text-foreground"
              onClick={() => playFull(lastTts.text, lastTts.lang, sid).catch(() => {})}
              title={`Read the full answer aloud (${lastTts.lang.toUpperCase()})`}
              aria-label="Read the full answer aloud"
            >
              <BookOpenText className="h-4 w-4" />
            </Button>
          )}
          {/* Spoken recap of the WHOLE session (goal / method / current state) —
              not one turn. Available once there's actual history to recap.
              Deliberately NOT idempotent: every press re-runs the summarizer
              with a fresh framing angle, so pressing it again gives back
              different wording on purpose (user-requested). */}
          {voiceOut && voiceState === "idle" && !streaming && (meta?.turn_count ?? 0) > 0 && (
            <Button
              variant="ghost"
              size="sm"
              className="text-foreground"
              onClick={() => playSessionSummary(sid, lastTts?.lang ?? ttsLang).catch(() => {})}
              title="Recap the whole session so far (goal, method, current state)"
              aria-label="Recap the whole session"
            >
              <ListChecks className="h-4 w-4" />
            </Button>
          )}
          <Button
            variant={auditOpen ? "accent" : "ghost"}
            size="sm"
            onClick={() => setAuditOpen((v) => !v)}
            title="Audit Trail"
            aria-pressed={auditOpen}
            data-testid="chat-audit-toggle"
          >
            <ShieldCheck className="h-4 w-4" />
            Audit
          </Button>
          <Button
            variant={voiceOut ? "accent" : "ghost"}
            size="sm"
            onClick={handleVoiceToggle}
            title={voiceOut ? "Disable voice output" : "Enable voice output"}
          >
            {voiceOut ? <Volume2 className="h-4 w-4" /> : <VolumeX className="h-4 w-4" />}
            Voice {voiceOut ? "on" : "off"}
          </Button>
          <Button
            variant="ghost"
            size="icon"
            onClick={handleOpenWorkdir}
            title="Open session artifacts folder"
          >
            <FolderOpen className="h-4 w-4" />
          </Button>
        </div>
      </header>

      {/* Artifacts workdir path banner — auto-dismissed after 8 s. When the
          server couldn't actually launch the OS file manager (opened=false),
          say so explicitly instead of showing a banner indistinguishable
          from the success case — that silence is what hid this bug on
          Windows installs where explorer.exe never actually opened. */}
      {workdirInfo && (
        <div className="flex items-center gap-2 border-b border-amber-400/30 bg-amber-50/60 px-4 py-1.5 text-xs text-amber-800 dark:bg-amber-950/30 dark:text-amber-300">
          <FolderOpen className="h-3.5 w-3.5 shrink-0" />
          {workdirInfo.error ? (
            <span className="shrink-0 font-semibold">{workdirInfo.error}</span>
          ) : workdirInfo.opened ? (
            <span className="shrink-0">Opened in file manager:</span>
          ) : (
            <span className="shrink-0 font-semibold">Could not open file manager — copy path manually:</span>
          )}
          {!workdirInfo.error && (
            <>
              <span className="font-mono truncate flex-1">{workdirInfo.path}</span>
              <button
                onClick={() => { void navigator.clipboard.writeText(workdirInfo.path); }}
                className="rounded px-1.5 py-0.5 hover:bg-amber-200/60 dark:hover:bg-amber-800/40"
                title="Copy path"
              >
                Copy
              </button>
            </>
          )}
          <button onClick={() => setWorkdirInfo(null)} title="Dismiss">
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      <QuotaWarningBanner />

      {/* Calm reconnect notice — shown only after a 1 s grace while the WS is
          re-establishing (e.g. after an operator deploy). Non-destructive
          styling: the command-centre is recovering, not broken. */}
      {reconnectingVisible && !error && (
        <div className="flex items-center gap-2 border-b border-amber-400/30 bg-amber-50/60 px-4 py-1.5 text-xs text-amber-800 dark:bg-amber-950/30 dark:text-amber-300">
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
          <span>Reconnecting to the console…</span>
        </div>
      )}

      {/* Audit Trail panel — replaces message list when open */}
      {auditOpen && (
        <div className="flex flex-col flex-1 min-h-0 border-b border-border">
          {/* tab bar */}
          <div className="flex items-center gap-0 border-b border-border bg-muted/30 flex-shrink-0">
            <button
              onClick={() => setAuditTab("single")}
              className={`px-3 py-1.5 text-[10px] font-semibold border-b-2 transition-colors ${
                auditTab === "single"
                  ? "border-indigo-500 text-indigo-600 dark:text-indigo-400 bg-indigo-500/10"
                  : "border-transparent text-muted-foreground hover:text-foreground"
              }`}
            >
              Single-Chain
            </button>
            <button
              onClick={() => setAuditTab("dual-track")}
              className={`px-3 py-1.5 text-[10px] font-semibold border-b-2 transition-colors ${
                auditTab === "dual-track"
                  ? "border-orange-500 text-orange-600 dark:text-orange-400 bg-orange-500/10"
                  : "border-transparent text-muted-foreground hover:text-foreground"
              }`}
            >
              Dual-Track
            </button>
            <button
              onClick={() => setAuditTab("tde-graph")}
              className={`px-3 py-1.5 text-[10px] font-semibold border-b-2 transition-colors ${
                auditTab === "tde-graph"
                  ? "border-sky-500 text-sky-600 dark:text-sky-400 bg-sky-500/10"
                  : "border-transparent text-muted-foreground hover:text-foreground"
              }`}
            >
              TDE Graph
            </button>
            <button
              onClick={() => setAuditOpen(false)}
              className="ml-auto mr-2 rounded p-1 text-muted-foreground hover:text-foreground"
              title="Close audit trail"
              aria-label="Close audit trail"
              data-testid="chat-audit-close"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          {/* panel body */}
          <div className="flex-1 min-h-0">
            {auditTab === "single" ? (
              <WdatAuditPanel sid={sid} />
            ) : auditTab === "dual-track" ? (
              <DualTrackAuditPanel sid={sid} />
            ) : (
              <TdeAuditGraphPanel sid={sid} />
            )}
          </div>
        </div>
      )}

      {!auditOpen && <ChatEfficiencyPanel sid={sid} streaming={streaming} />}

      <div
        ref={scrollRef}
        className={cn(
          "relative min-h-0 overflow-y-auto bg-[radial-gradient(ellipse_at_top,hsl(var(--accent)/0.06),transparent_60%)] px-4 py-5 md:px-6",
          auditOpen ? "hidden" : "flex-1",
        )}
      >
        {recording && <RecordingOverlay onStop={stopRecording} />}
        <div className="mx-auto flex w-full max-w-4xl flex-col space-y-4">
          {persistedTasks.length > 0 && (
            <>
              {/* Task update status indicator */}
              <div className="text-xs text-muted-foreground mb-2">
                {tasksConnected ? (
                  <span className="inline-flex items-center gap-1">
                    <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
                    Live updates active
                  </span>
                ) : tasksPolling ? (
                  <span className="inline-flex items-center gap-1">
                    <span className="w-2 h-2 rounded-full bg-amber-500 animate-pulse" />
                    Polling for updates
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1">
                    <span className="w-2 h-2 rounded-full bg-muted-foreground/50" />
                    Task updates paused (offline)
                  </span>
                )}
              </div>
            </>
          )}
          {persistedTasks.length > 0 && (
            <TaskPanel
              tasks={persistedTasks}
              onDeleteTask={async (taskId) => {
                await deleteTask(taskId);
                setPersistedTasks((prev) =>
                  prev.filter((t) => t.task_id !== taskId)
                );
              }}
              onExportTask={async (taskId) => {
                const json = await exportTaskAsJSON(taskId);
                if (json) {
                  const blob = new Blob([json], {
                    type: "application/json",
                  });
                  const url = URL.createObjectURL(blob);
                  const a = document.createElement("a");
                  a.href = url;
                  a.download = `task-${taskId}.json`;
                  a.click();
                  URL.revokeObjectURL(url);
                }
              }}
            />
          )}
          {messages.length === 0 && (detached
            ? <p className="text-center text-xs text-muted-foreground">No messages yet. Write below the drawing.</p>
            : <EmptyChat onTry={(t) => setInput(t)} />)}
          {capStart > 0 && hiddenCount === 0 && (
            <p className="text-center text-xs text-muted-foreground py-1" data-testid="history-cap-note">
              {capStart} older message{capStart === 1 ? "" : "s"} are not listed in this view.
            </p>
          )}
          {hiddenCount > 0 && (
            <div className="flex justify-center py-1">
              <Button
                variant="ghost"
                size="sm"
                onClick={showOlder}
                data-testid="show-older-messages"
              >
                Show older messages ({hiddenCount} hidden)
              </Button>
            </div>
          )}
          <RecapProvider value={recaps}>
          <ChatMessageRows
            sid={sid}
            messages={messages}
            windowStart={windowStart}
            scrollRef={scrollRef}
            stickRef={stickToBottom}
            onViewTdeGraph={viewTdeGraph}
            onBtwAction={btwAction}
            onPlaySummary={playMessageSummary}
          />
          </RecapProvider>
          {/* CCC M5 — entity action cards inline below messages */}
          {cccActions.length > 0 && (
            <div className="flex flex-col gap-1 pt-1">
              {cccActions.map((evt) => (
                <CCCActionCard key={evt.action_id} evt={evt} />
              ))}
            </div>
          )}
          {error && (
            <p className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              {error}
            </p>
          )}
        </div>
      </div>

      {placeComposer(<footer className={cn("px-4 py-3 md:px-6", detached && "px-2 py-2 md:px-2")}>
        {/* The history may be collapsed: an error must still be seen next to the input. */}
        {detached && error && <p className="mb-1 text-xs text-destructive">{error}</p>}
        {streaming && chatSession.bgChildren.length > 0 && (
          <BackgroundActivity children={chatSession.bgChildren} receivedAt={chatSession.bgChildrenAt} />
        )}
        <div className="mx-auto w-full max-w-4xl space-y-1.5 rounded-2xl" data-testid="composer-dropzone">
          {/* Hidden file input */}
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept=".txt,.csv,.md,.json,.yaml,.yml,.toml,.pdf,.xlsx,.xls,.png,.jpg,.jpeg,.gif,.webp,.svg,.py,.js,.ts,.html,.css,.sql"
            className="sr-only"
            aria-label="Attach files"
            onChange={onFileInputChange}
            data-testid="file-input"
          />
          {/* Hidden folder input — webkitdirectory is Chromium/Firefox-only
              (no Safari support); the button next to Attach is only rendered
              when the browser advertises it. */}
          <input
            ref={folderInputRef}
            type="file"
            multiple
            // @ts-expect-error -- webkitdirectory has no TS lib.dom typing
            webkitdirectory=""
            directory=""
            className="sr-only"
            aria-label="Attach a folder"
            onChange={(e) => {
              const files = Array.from(e.target.files ?? []).slice(0, MAX_DROPPED_FILES);
              if (e.target.files && e.target.files.length > MAX_DROPPED_FILES) setDropTruncated(MAX_DROPPED_FILES);
              e.target.value = "";
              if (files.length > 0) void addFiles(files);
            }}
            data-testid="folder-input"
          />
          {/* Pending-attachment chips */}
          {pendingAttachments.length > 0 && (
            <div className="flex flex-wrap gap-1.5" data-testid="attachment-preview-bar">
              {pendingAttachments.map((a, i) => (
                <AttachmentChip
                  key={`${a.path}-${i}`}
                  attachment={a}
                  onRemove={() => removeAttachment(i)}
                />
              ))}
            </div>
          )}
          {/* Upload error */}
          {uploadError && (
            <p className="text-xs text-destructive" data-testid="upload-error">{uploadError}</p>
          )}
          {dropTruncated != null && (
            <p className="text-xs text-amber-600 dark:text-amber-400" data-testid="drop-truncated-notice">
              Only the first {dropTruncated} files were attached — drop fewer at once for the rest.
            </p>
          )}
          {/* CCC M6 — entity hint (shown when NLP detects a domain keyword) */}
          {cccEntityHint && (
            <p className="text-[10px] text-muted-foreground/70">
              Detected as <span className="font-semibold text-accent-foreground">{cccEntityHint}</span> — the matching tab updates once sent
            </p>
          )}
          {voiceSteer !== null && (
            <div
              className="flex items-center gap-2 rounded-md border border-accent/40 bg-accent/10 px-2 py-1 text-xs"
              data-testid="voice-steer-undo"
              role="status"
            >
              <Mic className="h-3.5 w-3.5 shrink-0 text-accent" aria-hidden />
              <span className="min-w-0 flex-1 truncate">
                Sending as BTW: <span className="font-medium">“{voiceSteer}”</span> — Esc to cancel
              </span>
              <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => settleVoiceSteer("send")}>
                Send now
              </Button>
              <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => settleVoiceSteer("cancel")}
                aria-label="Cancel and edit" data-testid="voice-steer-cancel">
                <X className="h-3.5 w-3.5" />
              </Button>
            </div>
          )}
          <VoiceCallBar phase={call.phase} muted={call.muted} heard={call.heard}
            onMute={call.toggleMute} onStop={call.stop} />
          {/* Main input row — one pill card, same shape across the three
              conversation surfaces (session, group, peer) so they share
              one input language (originally matched to the now-deleted
              Agent Hub relay composer). */}
          <div className={cn(detached && "flex items-center gap-2")}>
          {/* Placed under the drawing, the project choice sits beside the input, as in the IDE's chat. */}
          {detached && <ProjectMenu sid={sid} streaming={streaming} placement="above" />}
          <div className="chat-composer-pill flex min-w-0 flex-1 items-end gap-2 rounded-2xl border border-border bg-card px-2 py-1.5 shadow-sm transition-colors focus-within:border-accent/50 focus-within:ring-2 focus-within:ring-accent/15">
            <Button
              variant="ghost"
              size="icon"
              className="h-8 w-8 shrink-0 text-muted-foreground"
              onClick={() => fileInputRef.current?.click()}
              disabled={streaming || uploading}
              title="Attach files (CSV, PDF, images, …)"
              data-testid="attach-button"
            >
              {uploading
                ? <Loader2 className="h-4 w-4 animate-spin" />
                : <Paperclip className="h-4 w-4" />
              }
            </Button>
            {supportsDirectoryDrop && (
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8 shrink-0 text-muted-foreground"
                onClick={() => folderInputRef.current?.click()}
                disabled={streaming || uploading}
                title="Attach a folder"
                data-testid="attach-folder-button"
              >
                <FolderUp className="h-4 w-4" />
              </Button>
            )}
            <ChatComposerField
              ref={composerRef}
              placeholder={recording
                ? streaming
                  ? "Listening — release Space to steer the reply"
                  : "Listening — release Space to stop"
                : streaming
                  ? steerOpen
                    ? "Reply streaming — type or hold Space to steer it · /stop ends it"
                    : "Reply finishing — it can no longer be steered · /stop ends it"
                  : "Message Corvin… (hold Space to speak)"}
              disabled={false}
              csrf={csrf}
              commitVoiceOnRelease={commitVoiceOnRelease}
              onVoiceCommit={onVoiceCommit}
              onRecordingChange={setRecording}
              onVoiceError={setError}
              onAuthExpired={refreshAuth}
              onSubmit={submitFromComposer}
              onHasTextChange={setComposerHasText}
              onEntityHintChange={setCccEntityHint}
            />
            <VoiceCallButton active={call.phase !== "off"} onStop={call.stop}
              onStart={() => { stopVoice(); void call.start(); }} />
            {streaming && steerOpen && composerHasText && (
              <Button
                variant="accent"
                size="icon"
                className="h-8 w-8 shrink-0 rounded-full"
                onClick={() => sendUser(composerRef.current?.getValue() ?? "")}
                title="Steer the running reply with this note (Enter)"
                data-testid="steer-button"
              >
                <Send className="h-4 w-4" />
              </Button>
            )}
            {streaming ? (
              <Button
                variant="destructive"
                size="icon"
                className="h-8 w-8 shrink-0 rounded-full"
                onClick={cancelTurn}
                title="Stop generation"
              >
                <Square className="h-4 w-4" />
              </Button>
            ) : (
              <Button
                variant="accent"
                size="icon"
                className="h-8 w-8 shrink-0 rounded-full"
                onClick={() => sendUser(composerRef.current?.getValue() ?? "")}
                disabled={uploading || (!composerHasText && pendingAttachments.length === 0)}
                title="Send (Enter · Shift+Enter for newline)"
                data-testid="send-button"
              >
                <Send className="h-4 w-4" />
              </Button>
            )}
          </div>
          </div>
        </div>
      </footer>)}
    </div>
  );
}

function VoicePlaybackChip({
  state,
  lang,
  onStop,
  onPlayBlocked,
}: {
  state: VoiceState;
  lang: string;
  onStop: () => void;
  onPlayBlocked: () => void;
}) {
  if (state === "idle") return null;
  if (state === "loading") {
    // A button, not a passive div: a long synthesis (e.g. the session recap
    // re-running the summarizer) otherwise traps the user with no way out.
    // stopVoice() supersedes AND aborts the in-flight fetch — client-side
    // only: a synthesis already running in the server threadpool completes
    // and releases its slot on its own schedule regardless.
    return (
      <button
        onClick={onStop}
        className="flex items-center gap-2 rounded-full bg-muted/60 px-3 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
        title="Cancel — stop loading this audio"
      >
        <Loader2 className="h-3 w-3 animate-spin" />
        Loading audio…
        <Square className="h-3 w-3" />
      </button>
    );
  }
  if (state === "blocked") {
    return (
      <button
        onClick={onPlayBlocked}
        className="flex animate-pulse items-center gap-1.5 rounded-full bg-amber-500/15 px-3 py-1 text-xs text-amber-700 hover:bg-amber-500/25 dark:text-amber-300"
      >
        <Volume2 className="h-3 w-3" />
        Tap to play
      </button>
    );
  }
  // playing
  return (
    <button
      onClick={onStop}
      className="flex items-center gap-1.5 rounded-full bg-accent/15 px-3 py-1 text-xs text-foreground hover:bg-accent/25"
      title="Stop playback"
    >
      <SpeakingPulse />
      Speaking · {lang.toUpperCase()}
      <Square className="h-3 w-3" />
    </button>
  );
}

// ── CCC M5 — entity action card ──────────────────────────────────────────────

// In-app navigation targets. NOTE: <BrowserRouter basename="/console"> means
// navigate() args are relative to that basename — they must NOT repeat the
// "/console" prefix or they resolve to /console/console/* and hit the NotFound
// catch-all. Every live route lives under /app/* (see App.tsx). There is no
// dedicated tasks route; ATS tasks surface on the dashboard and in-chat panels.
const CCC_ENTITY_LINKS: Record<string, string> = {
  ats_task:        "/app/dashboard",
  workflow:        "/app/workflows",
  forge_tool:      "/app/forge",
  skill:           "/app/skills",
  audit_query:     "/app/compliance",
  erasure_request: "/app/compliance",
  vault_entry:     "/app/compliance",
  worker_engine:   "/app/models?tab=routing",
  rag_source:      "/app/rag",
  a2a_session:     "/app/models?tab=routing",
};

const CCC_STATUS_COLORS: Record<string, string> = {
  created:         "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30",
  queued:          "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30",
  error:           "bg-destructive/10 text-destructive border-destructive/30",
  not_implemented: "bg-muted text-muted-foreground border-muted-foreground/30",
};

function CCCActionCard({ evt }: { evt: StreamEvent }) {
  const navigate = useNavigate();
  const entityType = evt.entity_type ?? "unknown";
  const status     = evt.status     ?? "queued";
  const link       = CCC_ENTITY_LINKS[entityType];
  const colorClass = CCC_STATUS_COLORS[status] ?? CCC_STATUS_COLORS.queued;

  return (
    <div
      className={cn(
        "flex items-center gap-2 rounded-md border px-3 py-1.5 text-xs",
        colorClass,
      )}
    >
      <span className="font-mono font-semibold">{entityType}</span>
      <span className="opacity-60">·</span>
      <span className="capitalize">{status}</span>
      {evt.entity_id && (
        <>
          <span className="opacity-60">·</span>
          <span className="font-mono opacity-70 truncate max-w-[12ch]">{evt.entity_id}</span>
        </>
      )}
      {evt.message && (
        <>
          <span className="opacity-60">·</span>
          <span className="opacity-80 truncate max-w-[24ch]">{evt.message}</span>
        </>
      )}
      {link && (
        <button
          onClick={() => navigate(link)}
          className="ml-auto shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium underline underline-offset-2 hover:opacity-80"
        >
          →
        </button>
      )}
    </div>
  );
}

function SpeakingPulse() {
  return (
    <span className="inline-flex items-end gap-[2px]" aria-hidden>
      <span className="h-2 w-[3px] animate-[pulse_1s_ease-in-out_infinite] rounded-sm bg-accent [animation-delay:-0.3s]" />
      <span className="h-3 w-[3px] animate-[pulse_1s_ease-in-out_infinite] rounded-sm bg-accent [animation-delay:-0.1s]" />
      <span className="h-2 w-[3px] animate-[pulse_1s_ease-in-out_infinite] rounded-sm bg-accent" />
    </span>
  );
}

/** CONCEPT-0107: a /btw steering note — compact, labelled, with a state chip
 *  that says what happened to it, and actions when it needs the operator. */
function BtwBubble({ m, onAction }: {
  m: ChatMessage;
  onAction: (clientId: string, action: "edit" | "resend") => void;
}) {
  const b = m.btw!;
  const text = m.parts.map((p) => (p.kind === "text" ? p.text : "")).join("");
  const tone =
    b.state === "answered" || b.state === "injected" ? "text-emerald-700 dark:text-emerald-400"
    : b.state === "sending" || b.state === "queued" ? "text-muted-foreground"
    : "text-amber-700 dark:text-amber-400";
  return (
    <div className="flex justify-end" data-testid="btw-bubble" data-btw-state={b.state} data-btw-via={b.via}
      data-btw-reason={b.reason ?? ""}>
      <div className="flex max-w-[75%] flex-col items-end">
        <div className="w-fit max-w-full rounded-2xl rounded-tr-md border border-dashed border-accent/50 bg-accent/5 px-3 py-2 text-sm">
          <div className="mb-0.5 flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-accent">
            {b.via === "voice" ? <Mic className="h-3 w-3" aria-hidden /> : <CornerDownRight className="h-3 w-3" aria-hidden />}
            BTW
          </div>
          <p className="whitespace-pre-wrap leading-relaxed">{text}</p>
        </div>
        <div className={cn("mt-1 flex items-center gap-2 px-1 text-[11px]", tone)}>
          {(b.state === "sending" || b.state === "queued") && <Loader2 className="h-3 w-3 animate-spin" aria-hidden />}
          <span data-testid="btw-state-label">{btwStateLabel(b)}</span>
          {needsOperatorAction(b.state) && (
            <>
              <button type="button" className="underline-offset-2 hover:underline"
                onClick={() => onAction(b.clientId, "resend")} data-testid="btw-resend">
                {b.state === "undelivered" ? "Send as new message" : "Send again"}
              </button>
              <button type="button" className="underline-offset-2 hover:underline"
                onClick={() => onAction(b.clientId, "edit")} data-testid="btw-edit">
                Edit
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

/** One message with its day separator and the gap below it. The separator is
 *  decided against the predecessor's timestamp, not the whole list, so a row
 *  depends only on its own message and that message's neighbour. Memoised on
 *  the message object: a streaming delta re-renders only the row it changed. */
const MessageRow = React.memo(function MessageRow({
  m,
  prevTs,
  rowRef,
  onViewTdeGraph,
  onBtwAction,
  onPlaySummary,
}: {
  m: ChatMessage;
  prevTs: number | undefined;
  rowRef: (node: HTMLElement | null) => void;
  onViewTdeGraph: () => void;
  onBtwAction: (clientId: string, action: "edit" | "resend") => void;
  onPlaySummary: (text: string, msgId: string) => void;
}) {
  const newDay = prevTs === undefined || startsNewDay([prevTs, m.ts], 1);
  return (
    <div ref={rowRef} data-row-key={m.id} className="pb-4">
      {newDay && <DaySeparator ts={m.ts} nowS={Math.floor(Date.now() / 1000)} />}
      <MessageBubble m={m} onViewTdeGraph={onViewTdeGraph} onBtwAction={onBtwAction} onPlaySummary={onPlaySummary} />
    </div>
  );
});

/** The windowed message list. It owns the scroll-driven window state, so a
 *  scroll step re-renders this list and nothing above it in ChatPane. */
type MessageRowsProps = {
  messages: readonly ChatMessage[];
  windowStart: number;
  scrollRef: React.RefObject<HTMLElement>;
  stickRef: React.MutableRefObject<boolean>;
  onViewTdeGraph: () => void;
  onBtwAction: (clientId: string, action: "edit" | "resend") => void;
  onPlaySummary: (text: string, msgId: string) => void;
};

/** What the plain fallback list mounts: enough to read and answer, small enough to never lag. */
const PLAIN_FALLBACK_TAIL = 60;
const noRowRef = () => undefined;

/** The list when the windowed one failed: the newest messages, mounted all at once. */
function PlainMessageRows({
  messages,
  windowStart,
  onViewTdeGraph,
  onBtwAction,
  onPlaySummary,
}: MessageRowsProps) {
  const from = Math.max(windowStart, messages.length - PLAIN_FALLBACK_TAIL);
  return (
    <div className="flex flex-col" data-testid="chat-message-rows-plain">
      {messages.slice(from).map((m, j) => (
        <MessageRow
          key={m.id}
          m={m}
          prevTs={from + j > 0 ? messages[from + j - 1].ts : undefined}
          rowRef={noRowRef}
          onViewTdeGraph={onViewTdeGraph}
          onBtwAction={onBtwAction}
          onPlaySummary={onPlaySummary}
        />
      ))}
    </div>
  );
}

/** The message list: windowed, and degrading to the plain list if the window logic ever throws. */
function ChatMessageRows(props: MessageRowsProps & { sid: string }) {
  return (
    <MessageRowsBoundary resetKey={props.sid} fallback={<PlainMessageRows {...props} />}>
      <VirtualMessageRows {...props} />
    </MessageRowsBoundary>
  );
}

function VirtualMessageRows({
  messages,
  windowStart,
  scrollRef,
  stickRef,
  onViewTdeGraph,
  onBtwAction,
  onPlaySummary,
}: MessageRowsProps) {
  const listRef = React.useRef<HTMLDivElement>(null);
  const visible = messages.slice(windowStart);
  const keys = visible.map((m) => m.id);
  const { start, end, padTop, padBottom, measure } = useVirtualList({
    scrollRef,
    listRef,
    keys,
    stickRef,
  });
  return (
    <div ref={listRef} className="flex flex-col" data-testid="chat-message-rows">
      <div aria-hidden style={{ height: padTop }} />
      {visible.slice(start, end).map((m, j) => {
        const i = start + j;
        const prevTs = i > 0 ? visible[i - 1].ts : windowStart > 0 ? messages[windowStart - 1].ts : undefined;
        return (
          <MessageRow
            key={m.id}
            m={m}
            prevTs={prevTs}
            rowRef={measure(m.id)}
            onViewTdeGraph={onViewTdeGraph}
            onBtwAction={onBtwAction}
            onPlaySummary={onPlaySummary}
          />
        );
      })}
      <div aria-hidden style={{ height: padBottom }} />
    </div>
  );
}

const MessageBubble = React.memo(function MessageBubble({
  m,
  onViewTdeGraph,
  onBtwAction,
  onPlaySummary,
}: {
  m: ChatMessage;
  onViewTdeGraph: () => void;
  onBtwAction: (clientId: string, action: "edit" | "resend") => void;
  onPlaySummary: (text: string, msgId: string) => void;
}) {
  if (m.btw) return <BtwBubble m={m} onAction={onBtwAction} />;
  const isUser = m.role === "user";
  return (
    <div className={cn("flex gap-3", isUser ? "justify-end" : "justify-start")}>
      {!isUser && <div className="mt-5"><ChatAvatar label="Corvin" icon={Sparkles} /></div>}
      <div className={cn("flex min-w-0 max-w-[85%] flex-col", isUser ? "items-end" : "items-start")}>
        <div className="mb-1 flex items-center gap-1.5 px-1 text-[11px] text-muted-foreground">
          <span aria-hidden data-testid="chat-role-mark" className="text-sm leading-none">
            {CHAT_ROLE_MARK[isUser ? "user" : "assistant"]}
          </span>
          <span className="font-medium text-foreground/80" data-testid="chat-role">{isUser ? "You" : "Corvin"}</span>
          <span aria-hidden>·</span>
          <time dateTime={new Date(m.ts * 1000).toISOString()} title={messageTimeFull(m.ts)}
            data-testid="chat-message-time" className="cursor-help tabular-nums">
            {messageTime(m.ts)}
          </time>
        </div>
        <div
          className={cn(
            "w-fit max-w-full rounded-2xl px-4 py-3 text-sm leading-relaxed",
            isUser
              ? "rounded-tr-md bg-accent/15 text-foreground"
              : "rounded-tl-md border border-border bg-card text-card-foreground shadow-sm",
          )}
        >
        {m.parts.length === 0 && m.streaming && (
          <span className="inline-flex items-center gap-1 text-muted-foreground">
            <span className="inline-block h-2 w-2 animate-pulse rounded-full bg-accent" />
            thinking…
          </span>
        )}
        {m.parts.map((p, i) =>
          p.kind === "text" ? (
            <div key={i} className="break-words">
              {isUser ? (
                <p className="whitespace-pre-wrap leading-relaxed">{stripCanvasHint(p.text)}</p>
              ) : (
                <Markdown text={p.text} compact />
              )}
              {m.streaming && i === m.parts.length - 1 && (
                <span className="ml-0.5 inline-block h-3 w-1 animate-pulse bg-accent align-middle" />
              )}
            </div>
          ) : p.kind === "artifact" ? (
            <ArtifactCard key={i} artifact={p} />
          ) : p.kind === "notice" ? (
            /* An in-band runtime message about this turn (quota fallback,
             * engine degrade, artifact-list truncation) — deliberately styled
             * apart from the model's answer so it cannot be read as one.
             * Backend emitted these since ADR-0201; nothing rendered them
             * until 2026-07-28, which made every "announced, never silent"
             * degrade silent in the only place the user looks. */
            <p
              key={i}
              data-notice={p.subtype}
              className="mt-1 rounded-md border border-border bg-muted/50 px-2 py-1 text-xs text-muted-foreground"
            >
              {p.text}
            </p>
          ) : (
            <ToolUseCard key={i} part={p} />
          ),
        )}
        {m.error && (
          <p className="mt-2 rounded-md border border-destructive/30 bg-destructive/10 px-2 py-1 text-xs text-destructive">
            {m.error}
          </p>
        )}
        {/* T-0250: how the turn ended (`cut` / `process_died`) — the same banner shape as a
            failed turn; `ok` renders nothing. Text comes from the closed enum in turn-outcome.ts. */}
        {!isUser && turnOutcomeText(m.outcome) && (
          <p
            data-turn-outcome={m.outcome}
            className={cn(
              "mt-2 rounded-md border px-2 py-1 text-xs",
              turnOutcomeIsFailure(m.outcome)
                ? "border-destructive/30 bg-destructive/10 text-destructive"
                : "border-border bg-muted/50 text-muted-foreground",
            )}
          >
            {turnOutcomeText(m.outcome)}
          </p>
        )}
        {!isUser && m.engine && (
          m.engine === "tiered_delegation" && m.tdeProgress && m.tdeProgress.total_steps > 0 ? (
            <TdeInlineBadge progress={m.tdeProgress} onViewGraph={onViewTdeGraph} />
          ) : (
            /* ADR-0214: agentic-compute badge — which engine produced this turn.
             * Also the fallback for TDE turns without step data yet (engine_progress
             * never fires when the run has zero steps). */
            <p className="mt-2 flex items-center gap-1 text-[11px] text-muted-foreground">
              <Cpu className="h-3 w-3" aria-hidden />
              <span>
                {m.engine === "claude_code" && m.turnUsageSeen
                  ? formatTurnUsage(m.turnModel, m.turnUsage, m.turnRoutedModel)
                  // Running, turn_usage not here yet: pending, not "unknown". A turn
                  // that ENDS without turn_usage (cancelled, failed) falls back to the
                  // engine label - the same line a reload shows for it.
                  : m.engine === "claude_code" && m.streaming
                    ? formatPendingTurnUsage(m.turnRoutedModel)
                    : `Engine: ${AGENTIC_ENGINE_LABELS[m.engine] ?? m.engineLabel ?? m.engine}`}
              </span>
            </p>
          )
        )}
        {!isUser && <VoiceSummaryFooter m={m} onPlay={onPlaySummary} />}
        </div>
      </div>
      {isUser && <div className="mt-5"><ChatAvatar label="You" icon={User} /></div>}
    </div>
  );
});

/** Message text a finished assistant turn would be summarised from. */
export function voiceSummarySource(m: ChatMessage): string {
  return m.parts
    .flatMap((p) => (p.kind === "text" ? [p.text] : []))
    .join("\n\n")
    .trim();
}

/** True when the turn already carries its archived voice player (ADR-0194). */
export function hasVoiceArtifact(m: ChatMessage): boolean {
  return m.parts.some(
    (p) => p.kind === "artifact" && p.mime.startsWith("audio/") && (p.label ?? "").startsWith("voice"),
  );
}

/**
 * Always-present replay affordance at the END of every finished assistant
 * message. The archived voice player only exists once /voice/tts ran for the
 * turn, i.e. only when voice output was on and synthesis succeeded — so a
 * turn spoken never, or while voice was off, had nothing to replay. When no
 * player is attached this renders one button that synthesises the summary on
 * demand through the same /voice/tts path (which archives it and pushes the
 * live "voice" event naming THIS message by id, after which the real player replaces
 * this button on this message — so playback is never duplicated and never lands on
 * another message). With nothing to summarise it says so.
 */
export function VoiceSummaryFooter({ m, onPlay }: { m: ChatMessage; onPlay: (text: string, msgId: string) => void }) {
  // Hooks first: the early returns below must not change the hook order.
  const recap = useRecapFor(m.id);
  if (m.streaming || m.btw) return null;
  if (hasVoiceArtifact(m)) return null;
  // The task's own voice summary (text + player), or the note that it is being made.
  if (recap) return <TaskRecapCard entry={recap} />;
  const source = voiceSummarySource(m);
  if (!source) {
    if (m.parts.length === 0 && !m.error) return null;
    return (
      <p data-testid="voice-summary-unavailable" className="mt-2 text-[11px] text-muted-foreground">
        <VolumeX className="mr-1 inline h-3 w-3" aria-hidden />
        No voice summary available for this message.
      </p>
    );
  }
  return (
    <button
      type="button"
      data-testid="voice-summary-play"
      onClick={() => onPlay(source, m.id)}
      className="mt-2 flex items-center gap-1.5 rounded-full bg-muted/60 px-3 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
      title="Play the voice summary of this message"
      aria-label="Play voice summary"
    >
      <Volume2 className="h-3 w-3" aria-hidden />
      Voice summary
    </button>
  );
}

/**
 * TdeInlineBadge — ADR-0214/0216 rich per-turn badge for turns that ran
 * through the Tiered Delegation Engine. Replaces the generic "Engine: X"
 * line with step/delegation/gate/latency detail and a link into the
 * Audit panel's "TDE Graph" tab for the per-step routing rationale.
 *
 * Honesty contract (ADR-0215): token_savings_pct is structurally always
 * null (no real token-usage instrumentation exists yet) — this must never
 * render as "0%" or any number, only as an explicit "not instrumented"
 * label, so the badge cannot be misread as a measured saving.
 */
function TdeInlineBadge({
  progress,
  onViewGraph,
}: {
  progress: TdeProgress;
  onViewGraph: () => void;
}) {
  const hasLatency =
    progress.latency_delta_pct !== null && progress.latency_delta_pct !== undefined;
  const latencyLabel = hasLatency
    ? `${progress.latency_delta_pct! > 0 ? "+" : ""}${progress.latency_delta_pct!.toFixed(0)}%`
    : null;
  const tokenSavingsInstrumented =
    Boolean(progress.token_usage_instrumented) &&
    progress.token_savings_pct !== null &&
    progress.token_savings_pct !== undefined;
  const hasQuota =
    progress.quota_limit !== null &&
    progress.quota_limit !== undefined &&
    progress.quota_used_today !== undefined;
  const hasClassification = Boolean(progress.task_type || progress.complexity);

  return (
    <div className="mt-2 flex flex-col gap-1 rounded-lg border border-sky-900/40 bg-sky-950/10 px-2 py-1.5 text-[11px] text-muted-foreground">
      <div className="flex items-center gap-1 font-medium text-sky-400">
        <GitGraph className="h-3 w-3" aria-hidden />
        <span>TDE (Tiered Delegation Engine)</span>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span>
          Steps: {progress.completed_steps}/{progress.total_steps}
        </span>
        <span>
          Delegated: {progress.delegated_count} · Local: {progress.local_count}
        </span>
        <span className={progress.l34_forced ? "text-amber-400" : undefined}>
          L34 gate: {progress.l34_forced ? "forced" : "clear"}
        </span>
        {hasLatency && <span>Latency Δ: {latencyLabel} (measured)</span>}
        <span className="italic text-muted-foreground/70">
          Token savings:{" "}
          {tokenSavingsInstrumented
            ? `${progress.token_savings_pct!.toFixed(0)}%`
            : "not instrumented"}
        </span>
        {hasClassification && (
          <span>
            {progress.task_type ?? "task"}
            {progress.complexity ? ` · ${progress.complexity}` : ""}
          </span>
        )}
        {hasQuota && (
          <span>
            Quota: {progress.quota_used_today}/{progress.quota_limit} today
          </span>
        )}
      </div>
      <button
        type="button"
        onClick={onViewGraph}
        className="self-start text-sky-400 transition-colors hover:text-sky-300 hover:underline"
      >
        View graph →
      </button>
    </div>
  );
}

function ArtifactCard({ artifact }: { artifact: Extract<MessagePart, { kind: "artifact" }> }) {
  const filePath = artifact.path || artifact.name;
  const url = `/v1/console/chat/sessions/${artifact.sid}/workdir/${filePath.split("/").map(encodeURIComponent).join("/")}`;
  const kb = (artifact.size / 1024).toFixed(1);

  const mime = artifact.mime || "";
  const ext = artifact.name.split(".").pop()?.toLowerCase() || "";
  const isImage = mime.startsWith("image/") && !mime.includes("svg");
  const isSvg = mime === "image/svg+xml" || ext === "svg";
  const isHtml = mime === "text/html" || ext === "html";
  const isPdf = mime === "application/pdf" || ext === "pdf";
  const isAudio = mime.startsWith("audio/") ||
    ["mp3", "wav", "ogg", "oga", "m4a", "flac", "aac", "opus", "weba"].includes(ext);
  const isVideo = mime.startsWith("video/") ||
    ["mp4", "webm", "mov", "mkv", "m4v", "ogv"].includes(ext);
  const isJson = (mime === "application/json" || ext === "json") && !isAudio && !isVideo;
  const isText = (mime.startsWith("text/") || ext === "txt" || ext === "md" || ext === "csv" || ext === "sql")
    && !isHtml && !isAudio && !isVideo;

  const [content, setContent] = React.useState<string | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [fetchFailed, setFetchFailed] = React.useState(false);

  React.useEffect(() => {
    if ((isJson || isText) && !content && !fetchFailed) {
      const controller = new AbortController();
      setLoading(true);
      fetch(url, { signal: controller.signal })
        .then(r => r.text())
        .then(text => {
          const safeText = text.slice(0, 200_000);
          try {
            if (isJson) {
              setContent(JSON.stringify(JSON.parse(safeText), null, 2).slice(0, 10000));
            } else {
              setContent(safeText.slice(0, 10000));
            }
          } catch {
            setContent(safeText.slice(0, 10000));
          }
          setLoading(false);
        })
        .catch(err => {
          if ((err as Error).name === "AbortError") return;
          console.error("Failed to fetch artifact content:", err);
          setFetchFailed(true);
          setLoading(false);
        });
      return () => controller.abort();
    }
  }, [isJson, isText, url, content, fetchFailed]);

  return (
    <div className="my-3 overflow-hidden rounded-lg border border-border/60 bg-card/40">
      {/* Image Rendering */}
      {isImage && (
        <img
          src={url}
          alt={artifact.name}
          className="max-h-[32rem] w-full object-contain bg-black/20"
          loading="lazy"
        />
      )}

      {/* SVG Rendering */}
      {isSvg && (
        <div className="overflow-auto bg-white/5 max-h-[400px]">
          <img
            src={url}
            alt={artifact.name}
            className="w-full min-h-[300px]"
            style={{ minWidth: "100%" }}
          />
        </div>
      )}

      {/* HTML Dashboard/Report */}
      {isHtml && (
        <iframe
          src={url}
          className="w-full border-0"
          style={{ minHeight: "600px" }}
          sandbox="allow-scripts"
          title={artifact.name}
        />
      )}

      {/* PDF Rendering */}
      {isPdf && (
        <iframe
          src={`${url}#toolbar=0&navpanes=0`}
          className="w-full border-0"
          style={{ minHeight: "600px" }}
          sandbox="allow-same-origin"
          title={artifact.name}
        />
      )}

      {/* Audio playback */}
      {isAudio && <AudioPlayer src={url} />}

      {/* Video playback */}
      {isVideo && <ChatVideo src={url} name={artifact.name} />}

      {/* JSON/Text Content Preview */}
      {(isJson || isText) && (
        <div className="bg-black/30 border-t border-border/40">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin mr-2" />
              Loading…
            </div>
          ) : content ? (
            <pre className="overflow-auto max-h-[400px] p-4 font-mono text-xs leading-relaxed text-foreground/80 whitespace-pre-wrap break-words">
              <HighlightedCode code={content} language={isJson ? "json" : languageForPath(artifact.name)} />
              {content.length >= 10000 && (
                <div className="text-amber-600 dark:text-amber-400 mt-2">… (truncated, download for full content)</div>
              )}
            </pre>
          ) : (
            <div className="p-4 text-muted-foreground text-sm">Could not load preview</div>
          )}
        </div>
      )}

      {/* File Header with Download */}
      <div className="flex items-center gap-2 px-3 py-2 text-xs text-muted-foreground bg-muted/40 border-t border-border/40">
        <FileText className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0 flex-1 truncate font-mono font-medium">{artifact.name}</span>
        {artifact.label && (
          <span className={
            "shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide " +
            (artifact.label === "Graph"   ? "bg-purple-500/15 text-purple-700 dark:text-purple-400" :
             artifact.label === "live"    ? "bg-accent/15 text-accent-foreground/90" :
             artifact.label === "compute" ? "bg-orange-500/15 text-orange-700 dark:text-orange-400" :
                                            "bg-muted text-muted-foreground")
          }>
            {artifact.label}
          </span>
        )}
        <span className="shrink-0 text-xs opacity-70">{kb} KB</span>
        <a
          href={url}
          download={artifact.name}
          className="shrink-0 rounded p-1 hover:bg-accent/20 hover:text-accent transition-colors"
          title="Download file"
        >
          <Download className="h-3.5 w-3.5" />
        </a>
      </div>
    </div>
  );
}

export function ToolUseCard({ part }: { part: Extract<MessagePart, { kind: "tool" }> }) {
  const { name, input } = part;
  const [open, setOpen] = React.useState(false);
  // Format the most-likely-interesting field on a single line if possible
  // (e.g. Read tool's "file_path" or Bash tool's "command").
  const summary = React.useMemo(() => {
    for (const key of ["command", "file_path", "path", "url", "query", "pattern"]) {
      if (typeof input[key] === "string") return { key, value: input[key] as string };
    }
    return null;
  }, [input]);
  const command = typeof input.command === "string" ? input.command : null;
  const shellLanguage = /powershell|pwsh/i.test(name) ? "powershell" : "bash";
  // The command is shown on its own, with real line breaks instead of "\n".
  const otherInput = React.useMemo(() => {
    if (command === null) return input;
    return Object.fromEntries(Object.entries(input).filter(([k]) => k !== "command"));
  }, [input, command]);
  return (
    <div className="my-2 rounded-md border border-border/60 bg-muted/30">
      <button
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-start gap-2 px-2.5 py-1.5 text-left text-[11px] focus:outline-none"
      >
        <Hammer className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent" />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="font-mono font-medium">{name}</span>
            <span className="text-[10px] text-muted-foreground">
              {Object.keys(input).length} param{Object.keys(input).length === 1 ? "" : "s"}
            </span>
          </div>
          {summary && (
            <div className="truncate font-mono text-[10.5px] text-muted-foreground">
              {summary.key}:{" "}
              {/* One visible line, so only its start is tokenised. */}
              <HighlightedCode
                code={summary.value.slice(0, 400)}
                language={summary.key === "command" ? shellLanguage : null}
              />
            </div>
          )}
        </div>
      </button>
      {(part.diff !== undefined || part.diffWithheld) && <ToolDiff part={part} />}
      {open && (
        <>
          {command !== null && (
            <pre className="max-h-80 overflow-auto border-t border-border/60 bg-card px-3 py-2 text-[11px] leading-relaxed">
              <HighlightedCode data-testid="tool-command" code={command} language={shellLanguage} />
            </pre>
          )}
          {(command === null || Object.keys(otherInput).length > 0) && (
            <pre className="max-h-60 overflow-auto border-t border-border/60 bg-card px-3 py-2 text-[10.5px] leading-relaxed">
              <HighlightedCode data-testid="tool-input" code={JSON.stringify(otherInput, null, 2)} language="json" />
            </pre>
          )}
        </>
      )}
    </div>
  );
}

/** ADR-2241: the change Claude Code made, red/green, with a "Show changes"
 *  checkbox above it — checked by default, per card. */
function ToolDiff({ part }: { part: Extract<MessagePart, { kind: "tool" }> }) {
  const [show, setShow] = React.useState(true);
  const lines = React.useMemo(() => {
    let language = languageForPath(typeof part.input.file_path === "string" ? part.input.file_path : null);
    return classifyDiffLines(part.diff ?? "").map((l) => {
      // A Bash card's hunks name their file: "@@ path -1,2 +1,2 @@".
      const file = l.kind === "hunk" ? /^@@ (.+?) -\d/.exec(l.text) : null;
      if (file) language = languageForPath(file[1]);
      return { ...l, language };
    });
  }, [part.diff, part.input.file_path]);
  const { added, removed } = diffCounts(lines);
  if (part.diffWithheld) {
    return (
      <p data-testid="tool-diff-withheld" className="border-t border-border/60 px-3 py-1.5 text-[10.5px] italic text-muted-foreground">
        {DIFF_WITHHELD_TEXT[part.diffWithheld] ?? "Diff hidden."}
      </p>
    );
  }
  return (
    <div data-testid="tool-diff" className="border-t border-border/60 px-3 py-1.5">
      <label className="flex cursor-pointer items-center gap-2 text-[10.5px] text-muted-foreground">
        <input type="checkbox" checked={show} onChange={(e) => setShow(e.target.checked)} className="rounded" />
        <span>Show changes</span>
        <span className="font-mono text-diff-add">+{added}</span>
        <span className="font-mono text-diff-del">&minus;{removed}</span>
      </label>
      {show && (
        <pre className="mt-1.5 max-h-80 overflow-auto rounded border border-border/40 bg-background/60 py-1 font-mono text-[11px] leading-relaxed">
          {lines.map((l, idx) => (
            <div
              key={idx}
              data-diff={l.kind}
              className={cn(
                "whitespace-pre px-2",
                l.kind === "add" && "bg-diff-add/10 text-diff-add",
                l.kind === "del" && "bg-diff-del/10 text-diff-del",
                l.kind === "hunk" && "text-muted-foreground",
              )}
            >
              {l.kind === "hunk" || !l.language ? l.text : (
                <>
                  {l.text.slice(0, 1)}
                  <HighlightedCode code={l.text.slice(1)} language={l.language} />
                </>
              )}
            </div>
          ))}
          {part.diffTruncated && (
            <div className="px-2 text-muted-foreground">… diff shortened</div>
          )}
        </pre>
      )}
    </div>
  );
}

function EmptyChat({ onTry }: { onTry: (text: string) => void }) {
  // label: what the card shows (inviting, plain language).
  // prompt: what actually lands in the input box on click (may be a slash
  // command) — kept separate so a card can read like a friendly suggestion
  // while still triggering the real feature underneath.
  //
  // The 4th card used to be "Which files were last changed under
  // core/console/?" — a CorvinOS-maintainer question that only makes sense
  // against the CorvinOS repo itself. Against every real install (a user's
  // own working directory, not this source tree) it produced a confusing
  // "no such folder, is this even a git repo?" reply — the opposite of
  // "simple and inviting". Replaced with a one-click way to try the plugin
  // builder: `/plugin-builder` degrades gracefully (a friendly "enable it in
  // Settings → Features" message) when the plugin_builder_enabled flag is
  // off, and starts the real interview when it's on — either way a better
  // first experience than a broken path lookup.
  const samples: { label: string; prompt: string }[] = [
    { label: "What is the probability of rain in Berlin tomorrow?",
      prompt: "What is the probability of rain in Berlin tomorrow?" },
    { label: "Write me a short Python function that filters prime numbers up to n.",
      prompt: "Write me a short Python function that filters prime numbers up to n." },
    { label: "How do I add a new messaging channel?",
      prompt: "How do I add a new messaging channel?" },
    { label: "Help me build a custom plugin",
      prompt: "/plugin-builder" },
  ];
  return (
    <div className="flex flex-col items-center gap-6 py-16 text-center">
      <Sparkles className="h-10 w-10 text-accent" />
      <div className="space-y-2">
        <h2 className="font-serif text-2xl font-light tracking-tight">
          What's on your mind today?
        </h2>
        <p className="text-sm text-muted-foreground">
          Type something, hold the mic — or try one of these cards.
        </p>
      </div>
      <div className="grid w-full max-w-2xl gap-2 sm:grid-cols-2">
        {samples.map(({ label, prompt }) => (
          <button
            key={label}
            onClick={() => onTry(prompt)}
            className="rounded-lg border border-border/60 bg-card/40 px-3 py-2.5 text-left text-sm text-muted-foreground transition-colors hover:border-accent/40 hover:bg-card hover:text-foreground"
          >
            {label}
          </button>
        ))}
      </div>
      <p className="text-[11px] text-muted-foreground">
        <kbd className="rounded bg-muted px-1.5 py-0.5 font-mono">⌘+Enter</kbd> to send ·
        Hold <kbd className="rounded bg-muted px-1.5 py-0.5 font-mono">Space</kbd> (or tap the mic) to speak
      </p>
    </div>
  );
}
