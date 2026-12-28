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
          <PanelChat csrf={session.csrf_token} open={open} onToggle={toggle} composerSlot={composerSlot}
            chatTitle={CHAT_TITLE} sidKey={SID_KEY} />
        )}
      </section>
    </div>
  );
}
