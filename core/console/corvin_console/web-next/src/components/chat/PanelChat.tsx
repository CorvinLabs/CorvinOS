/**
 * The chat side bar of a panel that works on something together with the agent (Paint, Slides):
 * which chat (history), a new one, collapse, and the console chat's own ChatPane with its input bar
 * placed where the page wants it (``composerSlot``).
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, PanelRightClose, PanelRightOpen, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { createChatSession, listChatSessions, type ChatSessionSummary } from "@/lib/api";
import { cn } from "@/lib/utils";
import { ChatPane } from "@/pages/chat";

export function readPref(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}
export function storePref(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    /* private mode: the choice just lasts until the page is left */
  }
}

export function PanelChat({ csrf, open, onToggle, composerSlot, chatTitle, sidKey }: {
  csrf: string;
  open: boolean;
  onToggle: () => void;
  composerSlot: HTMLElement;
  /** Title of the chats this panel starts; also how it finds its earlier one. */
  chatTitle: string;
  /** localStorage key of the chosen chat. */
  sidKey: string;
}) {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["chat", "sessions"], queryFn: ({ signal }) => listChatSessions(signal) });
  const [sid, setSid] = React.useState<string | null>(() => readPref(sidKey));
  const [error, setError] = React.useState<string | null>(null);
  const creating = React.useRef(false);

  const chats: ChatSessionSummary[] = React.useMemo(
    () => (list.data?.sessions ?? []).filter((s) => s.kind !== "side").sort((a, b) => b.last_active_at - a.last_active_at),
    [list.data],
  );
  const current = chats.find((s) => s.sid === sid);

  const choose = (next: string) => {
    storePref(sidKey, next);
    setSid(next);
  };

  const create = React.useCallback(async () => {
    if (creating.current) return;
    creating.current = true;
    try {
      const { session: created } = await createChatSession(csrf, chatTitle);
      await qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
      storePref(sidKey, created.sid);
      setSid(created.sid);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      creating.current = false;
    }
  }, [csrf, qc, chatTitle, sidKey]);

  // First visit, or the remembered chat was deleted: take the last chat of this panel, else start one.
  React.useEffect(() => {
    if (!list.data || current) return;
    const earlier = chats.find((s) => s.title === chatTitle);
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
      {/* Hidden, not unmounted: the input outside this bar belongs to this chat. */}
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
