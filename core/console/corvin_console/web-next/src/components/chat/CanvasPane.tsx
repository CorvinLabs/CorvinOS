/**
 * CanvasPane — the main chat's collaborative canvas, docked on the right (ADR-2371 / CONCEPT-0154).
 *
 * This is the SAME paint program as the VS Code side chat: the vanilla module `canvas-panel.js`
 * (source of truth in Corvin-Marketplace, plugins/buildin/integration/ide_chat/shared/webview/;
 * vendored into public/canvas-panel/ by scripts/sync-canvas-panel.sh, checked by a unit test).
 * This component is only the HOST: it answers the panel's postMessage requests with the console's
 * REST and WebSocket endpoints, the same role vscode/src/sideChat.js plays in the extension.
 *
 * User and agent draw on ONE document: every committed op is broadcast over the canvas's stream and
 * arrives here as canvasStreamEvent, so the agent's strokes build up live in this pane too.
 */
import * as React from "react";
import { Loader2 } from "lucide-react";
import {
  appendCanvasOp,
  canvasAssetUrl,
  canvasStreamUrl,
  createCanvas,
  getCanvas,
  listCanvasSet,
  uploadCanvasAsset,
  type CanvasDoc,
  type CanvasOwnerScope,
} from "@/lib/api/canvas";
import { setOpenCanvasContext } from "@/lib/canvas-context";

interface PanelHandle {
  handle(message: unknown): void;
  destroy(): void;
}
interface CanvasPanelGlobal {
  mount(
    container: HTMLElement,
    opts: { post: (message: PanelRequest) => void; onMaximizeChange?: (on: boolean) => void },
  ): PanelHandle;
}
declare global {
  interface Window {
    CorvinCanvasPanel?: CanvasPanelGlobal;
  }
}
/** Request shapes the panel posts (see the header of canvas-panel.js). */
interface PanelRequest {
  type: string;
  canvasId?: string;
  op?: string;
  layer?: Record<string, unknown>;
  baseVersion?: number;
  id?: string;
  assetId?: string;
  dataB64?: string;
  name?: string;
  mime?: string;
  suggestedName?: string;
}

const PANEL_SRC = `${import.meta.env.BASE_URL}canvas-panel/canvas-panel.js`;
let panelLoad: Promise<void> | null = null;
function loadPanelScript(): Promise<void> {
  if (window.CorvinCanvasPanel) return Promise.resolve();
  if (!panelLoad) {
    panelLoad = new Promise<void>((resolve, reject) => {
      const s = document.createElement("script");
      s.src = PANEL_SRC;
      s.async = true;
      s.onload = () => resolve();
      s.onerror = () => {
        panelLoad = null;
        reject(new Error("canvas panel script failed to load"));
      };
      document.head.append(s);
    });
  }
  return panelLoad;
}

// The panel's own look is defined in canvas-panel.js; these are the console's dark tokens it reads.
const PANEL_THEME = {
  "--cp-bg": "#0f1217",
  "--cp-surface": "#171c23",
  "--cp-fg": "#e8e6e3",
  "--cp-border": "#2a3038",
  "--cp-accent": "#f5a524",
} as React.CSSProperties;

export function CanvasPane({
  ownerScope,
  ownerRef,
  csrf,
  onMaximizeChange,
}: {
  ownerScope: CanvasOwnerScope;
  ownerRef: string;
  csrf: string;
  /** The panel's maximise button: the page then gives the canvas and the chat the whole window. */
  onMaximizeChange?: (on: boolean) => void;
}) {
  const hostRef = React.useRef<HTMLDivElement | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [ready, setReady] = React.useState(false);
  const maximizeRef = React.useRef(onMaximizeChange);
  maximizeRef.current = onMaximizeChange;

  React.useEffect(() => {
    let cancelled = false;
    let panel: PanelHandle | null = null;
    let doc: CanvasDoc | null = null;
    let ws: WebSocket | null = null;

    const deliver = (message: unknown) => {
      if (!cancelled && panel) panel.handle(message);
    };
    const publish = (next: CanvasDoc | null) => {
      doc = next;
      setOpenCanvasContext(
        next
          ? { canvasId: next.canvas_id, ownerRef, version: next.version, agentInboxPath: next.agent_inbox_path ?? null }
          : null,
      );
      deliver({ type: "canvasState", canvas: next });
    };
    const closeSocket = () => {
      if (ws) ws.close();
      ws = null;
    };
    const openSocket = (canvasId: string) => {
      closeSocket();
      const sock = new WebSocket(canvasStreamUrl(ownerScope, ownerRef, canvasId));
      ws = sock;
      sock.onmessage = (evt) => {
        try {
          const event = JSON.parse(evt.data as string);
          if (event.type === "op" || event.type === "reload") deliver({ type: "canvasStreamEvent", event });
        } catch {
          /* a malformed frame is ignored, never allowed to break the pane */
        }
      };
    };
    const openCanvas = async (canvasId?: string) => {
      const next = canvasId
        ? await getCanvas(ownerScope, ownerRef, canvasId)
        : await createCanvas(ownerScope, ownerRef, "Drawing", csrf);
      publish(next);
      openSocket(next.canvas_id);
    };
    const sendList = async () => {
      const { canvases } = await listCanvasSet(ownerScope, ownerRef);
      deliver({ type: "canvasList", canvases });
    };

    const onRequest = async (req: PanelRequest) => {
      try {
        switch (req.type) {
          case "canvasList":
            await sendList();
            break;
          case "canvasOpen":
            await openCanvas(req.canvasId);
            break;
          case "canvasClose":
            closeSocket();
            publish(null);
            await sendList();
            break;
          case "canvasRefresh":
            if (doc) publish(await getCanvas(ownerScope, ownerRef, doc.canvas_id));
            break;
          case "canvasOp": {
            if (!doc || typeof req.op !== "string" || !req.layer || typeof req.baseVersion !== "number") break;
            try {
              publish(await appendCanvasOp(ownerScope, ownerRef, doc.canvas_id, req.op, req.layer, req.baseVersion, csrf));
            } catch (e) {
              // 409 = the document moved on (the agent drew, or another tab). Re-read and say so, never a silent overwrite.
              const status = (e as { status?: number }).status;
              if (status === 409 && doc) {
                publish(await getCanvas(ownerScope, ownerRef, doc.canvas_id));
                deliver({ type: "canvasState", canvas: doc, staleOp: true });
              } else {
                deliver({ type: "canvasError", message: e instanceof Error ? e.message : String(e) });
              }
            }
            break;
          }
          case "canvasUploadAsset": {
            if (!doc || !req.id || !req.dataB64) {
              deliver({ type: "canvasAssetResult", id: req.id, ok: false });
              break;
            }
            const bytes = Uint8Array.from(atob(req.dataB64), (c) => c.charCodeAt(0));
            const blob = new Blob([bytes], { type: req.mime || "image/png" });
            const { asset_id } = await uploadCanvasAsset(ownerScope, ownerRef, doc.canvas_id, blob, req.name || "image.png", csrf);
            deliver({ type: "canvasAssetResult", id: req.id, ok: true, assetId: asset_id });
            break;
          }
          case "canvasFetchAsset": {
            if (!doc || !req.assetId) break;
            const res = await fetch(canvasAssetUrl(ownerScope, ownerRef, doc.canvas_id, req.assetId), { credentials: "same-origin" });
            if (!res.ok) throw new Error(`asset fetch failed: HTTP ${res.status}`);
            const buf = new Uint8Array(await res.arrayBuffer());
            let binary = "";
            for (let i = 0; i < buf.length; i += 0x8000) binary += String.fromCharCode(...buf.subarray(i, i + 0x8000));
            deliver({
              type: "canvasAssetFetched", assetId: req.assetId, ok: true,
              mime: res.headers.get("content-type") || "image/png", b64: btoa(binary),
            });
            break;
          }
          case "canvasExportPng": {
            if (!req.dataB64) break;
            const a = document.createElement("a");
            a.href = `data:image/png;base64,${req.dataB64}`;
            a.download = req.suggestedName || "drawing.png";
            document.body.append(a);
            a.click();
            a.remove();
            break;
          }
          default:
            break;
        }
      } catch (e) {
        if (req.type === "canvasFetchAsset" && req.assetId) {
          deliver({ type: "canvasAssetFetched", assetId: req.assetId, ok: false });
        } else if (req.type === "canvasUploadAsset") {
          deliver({ type: "canvasAssetResult", id: req.id, ok: false });
        } else {
          deliver({ type: "canvasError", message: e instanceof Error ? e.message : String(e) });
        }
      }
    };

    (async () => {
      try {
        await loadPanelScript();
        if (cancelled || !hostRef.current || !window.CorvinCanvasPanel) return;
        panel = window.CorvinCanvasPanel.mount(hostRef.current, {
          onMaximizeChange: (on) => maximizeRef.current?.(on),
          post: (req) => {
            void onRequest(req);
          },
        });
        setReady(true);
        // Open the chat's existing drawing, or start the first one - the same behaviour as before the panel was shared.
        const { canvases } = await listCanvasSet(ownerScope, ownerRef);
        if (cancelled) return;
        await openCanvas(canvases[0]?.canvas_id);
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      }
    })();

    return () => {
      cancelled = true;
      closeSocket();
      setOpenCanvasContext(null);
      maximizeRef.current?.(false); // a remounted panel starts restored, so the page must too
      if (panel) panel.destroy();
      panel = null;
    };
  }, [ownerScope, ownerRef, csrf]);

  if (error) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-sm text-destructive">
        Canvas failed to load: {error}
      </div>
    );
  }

  return (
    <div className="relative flex h-full min-h-0 flex-col bg-card/40" style={PANEL_THEME}>
      {!ready && (
        <div className="flex flex-1 items-center justify-center">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      )}
      <div ref={hostRef} className="absolute inset-0 flex flex-col p-2" />
    </div>
  );
}
