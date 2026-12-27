/**
 * Paint — the sidebar page of the Marketplace plugin `paint`.
 *
 * Route and sidebar entry come from the capability manifest while the plugin is installed and enabled
 * (COMPONENTS_BY_NAME in panels/registry.tsx) and leave with it.
 *
 * Canvas and chat share the window: side by side on a wide screen, the chat underneath on a narrow one.
 * The chat is the console chat's own ChatPane (microphone, attachments, slash commands, voice), so
 * every message carries the open drawing and the agent paints on it together with the person.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, Plus } from "lucide-react";
import { CanvasPane } from "@/components/chat/CanvasPane";
import { Button } from "@/components/ui/button";
import { createChatSession, listChatSessions, type ChatSessionSummary } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";
import { ChatPane } from "@/pages/chat";

const SID_KEY = "corvin.paint.chatSid";
const CHAT_TITLE = "Paint";

function readSid(): string | null {
  try {
    return window.localStorage.getItem(SID_KEY);
  } catch {
    return null;
  }
}
function storeSid(sid: string): void {
  try {
    window.localStorage.setItem(SID_KEY, sid);
  } catch {
    /* private mode: the choice just lasts until the page is left */
  }
}

export function PaintPage() {
  const { session } = useAuth();
  const [full, setFull] = React.useState(false);

  return (
    <div
      className={cn(
        "flex flex-col overflow-hidden lg:flex-row",
        full ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]",
      )}
    >
      <h1 className="sr-only">Paint</h1>
      <section
        aria-label="Canvas"
        // A narrower layer list on smaller screens leaves the width to the drawing.
        className="min-h-0 min-w-0 flex-1 [&_.canvas-layers]:!w-36 2xl:[&_.canvas-layers]:!w-52"
      >
        {session && (
          <CanvasPane ownerScope="project" ownerRef="paint" csrf={session.csrf_token} onMaximizeChange={setFull} />
        )}
      </section>
      <section
        aria-label="Chat"
        className="flex h-[45%] min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:h-full lg:w-[clamp(22rem,28vw,30rem)] lg:border-l lg:border-t-0"
      >
        {session && <PaintChat csrf={session.csrf_token} />}
      </section>
    </div>
  );
}

/** The chat column: which chat (history), a new one, and the chat itself. */
function PaintChat({ csrf }: { csrf: string }) {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["chat", "sessions"], queryFn: ({ signal }) => listChatSessions(signal) });
  const [sid, setSid] = React.useState<string | null>(readSid);
  const [error, setError] = React.useState<string | null>(null);
  const creating = React.useRef(false);

  const chats: ChatSessionSummary[] = React.useMemo(
    () => (list.data?.sessions ?? []).filter((s) => s.kind !== "side").sort((a, b) => b.last_active_at - a.last_active_at),
    [list.data],
  );
  const current = chats.find((s) => s.sid === sid);

  const choose = (next: string) => {
    storeSid(next);
    setSid(next);
  };

  const create = React.useCallback(async () => {
    if (creating.current) return;
    creating.current = true;
    try {
      const { session: created } = await createChatSession(csrf, CHAT_TITLE);
      await qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
      storeSid(created.sid);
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
      <div className="flex items-center gap-2 border-b border-border px-2 py-1">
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
      </div>
      {error && <p className="px-3 py-2 text-xs text-destructive">{error}</p>}
      {current ? (
        <ChatPane key={current.sid} sid={current.sid} session={current} onNewChat={() => void create()} />
      ) : (
        <div className="flex flex-1 items-center justify-center">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      )}
    </>
  );
}
