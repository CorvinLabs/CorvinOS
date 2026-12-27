/**
 * Paint — the sidebar page of the Marketplace plugin `paint`.
 *
 * Route and sidebar entry come from the capability manifest while the plugin is installed and enabled
 * (COMPONENTS_BY_NAME in panels/registry.tsx) and leave with it. The page is the shared paint program on
 * its own set of drawings; it has no chat, so drawing together with the agent happens in a chat's canvas.
 */
import * as React from "react";
import { CanvasPane } from "@/components/chat/CanvasPane";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

export function PaintPage() {
  const { session } = useAuth();
  const [full, setFull] = React.useState(false);

  return (
    <div className={cn("overflow-hidden", full ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]")}>
      <h1 className="sr-only">Paint</h1>
      {session && (
        <CanvasPane ownerScope="project" ownerRef="paint" csrf={session.csrf_token} onMaximizeChange={setFull} />
      )}
    </div>
  );
}
