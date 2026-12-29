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
import { CanvasPane } from "@/components/chat/CanvasPane";
import { PanelChat, readPref, storePref } from "@/components/chat/PanelChat";
import { FilePicker, type Picked } from "@/components/office/FilePicker";
import * as office from "@/lib/api/office";
import { isEmbedded } from "@/components/layout";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

const SID_KEY = "corvin.paint.chatSid";
const OPEN_KEY = "corvin.paint.historyOpen";
const CHAT_TITLE = "Paint";

export function PaintPage() {
  const { session } = useAuth();
  const [full, setFull] = React.useState(false);
  const [open, setOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);
  const toggle = () => {
    storePref(OPEN_KEY, open ? "0" : "1");
    setOpen(!open);
  };
  // The drawing a link from the Storage asks for; a picture taken from the storage opens as a new one.
  const [canvasId, setCanvasId] = React.useState(() => new URLSearchParams(window.location.search).get("canvas"));
  const [picking, setPicking] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  // The link is used once: coming back or reloading opens the drawing worked on last.
  React.useEffect(() => {
    if (window.location.search.includes("canvas=")) window.history.replaceState(window.history.state, "", window.location.pathname);
  }, []);
  const fromStorage = (p: Picked) => {
    setPicking(false);
    setError(null);
    office.openIn(p.item.id, "paint", session!.csrf_token)
      .then((made) => setCanvasId(made.id))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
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
        <div className="flex shrink-0 items-center gap-2 border-b border-border px-3 py-1 text-xs">
          <button className="rounded-md border border-border bg-card px-2 py-0.5 hover:border-accent" onClick={() => setPicking(true)}>From Storage…</button>
          <span className="text-muted-foreground">Drawings appear in the Storage by themselves.</span>
          {error && <span role="alert" className="text-destructive">{error}</span>}
        </div>
        {picking && (
          <FilePicker title="Open a picture or chart in Paint" onClose={() => setPicking(false)} onPick={fromStorage}
            accept={(i) => i.kind === "drawing" || office.appsFor(i).includes("paint")} />
        )}
        <section
          aria-label="Canvas"
          // Compact on purpose: a narrow layer list and icon-only file buttons leave the room to the drawing.
          className="min-h-0 flex-1 [&_.canvas-layers]:!w-36 [&_.canvas-image_span]:hidden [&_.canvas-save_span]:hidden [&_.canvas-close_span]:hidden 2xl:[&_.canvas-layers]:!w-52"
        >
          {session && (
            <CanvasPane key={canvasId ?? "latest"} ownerScope="project" ownerRef="paint" csrf={session.csrf_token}
              onMaximizeChange={setFull} initialCanvasId={canvasId} />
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
          <PanelChat csrf={session.csrf_token} open={open} onToggle={toggle} composerSlot={composerSlot}
            chatTitle={CHAT_TITLE} sidKey={SID_KEY} />
        )}
      </section>
    </div>
  );
}
