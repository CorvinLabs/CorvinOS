/**
 * Paint — the sidebar page of the Marketplace plugin `paint`.
 *
 * Route and sidebar entry come from the capability manifest while the plugin is installed and enabled
 * (COMPONENTS_BY_NAME in panels/registry.tsx) and leave with it.
 *
 * Drawing on top, the chat input right under it, the chat history in a collapsible right side bar. The chat
 * is the console chat's own ChatPane (microphone, attachments, slash commands, voice) with its input bar
 * placed under the drawing, so every message carries the open drawing and the agent paints on it together
 * with the person. Collapsing the history only hides it; the chat stays connected.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, PanelRightClose, PanelRightOpen, Plus } from "lucide-react";
import { CanvasPane } from "@/components/chat/CanvasPane";
import { Button } from "@/components/ui/button";
import { createChatSession, listChatSessions, type ChatSessionSummary } from "@/lib/api";
import { isEmbedded } from "@/components/layout";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";
import { ChatPane } from "@/pages/chat";

const SID_KEY = "corvin.paint.chatSid";
const OPEN_KEY = "corvin.paint.historyOpen";
const CHAT_TITLE = "Paint";

function readPref(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}
function storePref(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    /* private mode: the choice just lasts until the page is left */
  }
}

export function PaintPage() {
  const { session } = useAuth();
  const [full, setFull] = React.useState(false);
  const [open, setOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);
  const toggle = () => {
    storePref(OPEN_KEY, open ? "0" : "1");
    setOpen(!open);
  };

  return (
    <div
      className={cn(
        "flex flex-col overflow-hidden lg:flex-row",
        // Embedded in a VS Code window there is no header and another padding: fill that window exactly, or the
        // console's own offsets overflow it and add scroll bars.
        full || isEmbedded() ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]",
      )}
    >
      <h1 className="sr-only">Paint</h1>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <section
          aria-label="Canvas"
          // Compact on purpose: a narrow layer list and icon-only file buttons leave the room to the drawing.
          className="min-h-0 flex-1 [&_.canvas-layers]:!w-36 [&_.canvas-image_span]:hidden [&_.canvas-save_span]:hidden [&_.canvas-close_span]:hidden 2xl:[&_.canvas-layers]:!w-52"
        >
          {session && (
            <CanvasPane ownerScope="project" ownerRef="paint" csrf={session.csrf_token} onMaximizeChange={setFull} />
          )}
        </section>
        <div ref={setComposerSlot} data-testid="paint-composer" className="shrink-0 border-t border-border" />
      </div>
      <section
        aria-label="Chat"
        className={cn(
          "flex min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:border-l lg:border-t-0",
          open ? "h-[40%] lg:h-full lg:w-[clamp(20rem,26vw,28rem)]" : "lg:h-full lg:w-11",
        )}
      >
        {session && composerSlot && (
          <PaintChat csrf={session.csrf_token} open={open} onToggle={toggle} composerSlot={composerSlot} />
        )}
      </section>
    </div>
  );
}

/** The side bar: which chat (history), a new one, collapse, and the chat itself. */
function PaintChat({ csrf, open, onToggle, composerSlot }: {
  csrf: string;
  open: boolean;
  onToggle: () => void;
  composerSlot: HTMLElement;
}) {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["chat", "sessions"], queryFn: ({ signal }) => listChatSessions(signal) });
  const [sid, setSid] = React.useState<string | null>(() => readPref(SID_KEY));
  const [error, setError] = React.useState<string | null>(null);
  const creating = React.useRef(false);

  const chats: ChatSessionSummary[] = React.useMemo(
    () => (list.data?.sessions ?? []).filter((s) => s.kind !== "side").sort((a, b) => b.last_active_at - a.last_active_at),
    [list.data],
  );
  const current = chats.find((s) => s.sid === sid);

  const choose = (next: string) => {
    storePref(SID_KEY, next);
    setSid(next);
  };

  const create = React.useCallback(async () => {
    if (creating.current) return;
    creating.current = true;
    try {
      const { session: created } = await createChatSession(csrf, CHAT_TITLE);
      await qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
      storePref(SID_KEY, created.sid);
      setSid(created.sid);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      creating.current = false;
    }
  }, [csrf, qc]);

  // First visit, or the remembered chat was deleted: take the last Paint chat, else start one.
  React.useEffect(() => {
    if (!list.data || current) return;
    const earlier = chats.find((s) => s.title === CHAT_TITLE);
    if (earlier) choose(earlier.sid);
    else void create();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only when the list or the choice changes
  }, [list.data, sid]);

  return (
    <>
      <div className={cn("flex items-center gap-2 border-b border-border px-2 py-1", !open && "lg:flex-col lg:border-b-0 lg:px-1")}>
        <Button
          variant="ghost"
          size="sm"
          className="h-7 w-7 shrink-0 p-0"
          aria-label={open ? "Collapse chat history" : "Expand chat history"}
          title={open ? "Collapse chat history" : "Expand chat history"}
          aria-expanded={open}
          onClick={onToggle}
        >
          {open ? <PanelRightClose className="h-4 w-4" /> : <PanelRightOpen className="h-4 w-4" />}
        </Button>
        {open && (
          <>
            <select
              aria-label="Chat history"
              className="h-7 min-w-0 flex-1 rounded-md border border-border bg-card px-2 text-xs"
              value={current?.sid ?? ""}
              onChange={(e) => choose(e.target.value)}
            >
              {chats.map((s) => (
                <option key={s.sid} value={s.sid}>
                  {(s.title || "Untitled") + ` · ${s.turn_count} turns`}
                </option>
              ))}
            </select>
            <Button variant="accent" size="sm" className="h-7 gap-1 px-2 text-xs" onClick={() => void create()}>
              <Plus className="h-3.5 w-3.5" />
              New
            </Button>
          </>
        )}
      </div>
      {error && open && <p className="px-3 py-2 text-xs text-destructive">{error}</p>}
      {/* Hidden, not unmounted: the input under the drawing belongs to this chat. */}
      <div className={cn("flex min-h-0 flex-1 flex-col", !open && "hidden")}>
        {current ? (
          <ChatPane key={current.sid} sid={current.sid} session={current} onNewChat={() => void create()} composerSlot={composerSlot} />
        ) : (
          <div className="flex flex-1 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
          </div>
        )}
      </div>
    </>
  );
}
