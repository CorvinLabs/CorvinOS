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
  deleteCanvas,
  getCanvas,
  listCanvasSet,
  renameCanvas,
  uploadCanvasAsset,
  type CanvasDoc,
  type CanvasOwnerScope,
} from "@/lib/api/canvas";
import { setOpenCanvasContext } from "@/lib/canvas-context";

interface PanelHandle {
  handle(message: unknown): void;
  hasUnsaved(): boolean;
  settle?(ms?: number): Promise<boolean>;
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
  opId?: string;
  /** canvasFlush: what was not saved when the drawing was left */
  ops?: { op: string; layer: Record<string, unknown> }[];
  id?: string;
  assetId?: string;
  dataB64?: string;
  name?: string;
  mime?: string;
  suggestedName?: string;
  title?: string;
}

/** HTTP status of an API error; undefined when there was no answer at all. */
const statusOf = (e: unknown) => (e as { status?: number } | null)?.status;
const messageOf = (e: unknown) => (e instanceof Error ? e.message : String(e));
const isRefusal = (status?: number) => status !== undefined && status >= 400 && status < 500 && ![401, 408, 429].includes(status);

let mounted: PanelHandle | null = null;
/** Before the open drawing is taken into a document or slide: text still being typed belongs to it, and everything has
 *  to be saved first. False when that did not work. */
export const settleCanvas = async (): Promise<boolean> => (await mounted?.settle?.()) ?? true;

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

export function CanvasPane({
  ownerScope,
  ownerRef,
  csrf,
  onMaximizeChange,
  initialCanvasId,
}: {
  ownerScope: CanvasOwnerScope;
  ownerRef: string;
  csrf: string;
  /** Open this drawing instead of the one worked on last. */
  initialCanvasId?: string | null;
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
    let retry: ReturnType<typeof setTimeout> | undefined;
    // Counts every opening and closing: an answer that belongs to a drawing left meanwhile is dropped.
    let gen = 0;

    const deliver = (message: unknown) => {
      if (!cancelled && panel) panel.handle(message);
    };
    const publish = (next: CanvasDoc | null, answer: { opId?: string; staleOp?: boolean } = {}) => {
      doc = next;
      setOpenCanvasContext(
        next
          ? { canvasId: next.canvas_id, ownerScope, ownerRef, version: next.version, agentInboxPath: next.agent_inbox_path ?? null }
          : null,
      );
      deliver({ type: "canvasState", canvas: next, ...answer });
    };
    const closeSocket = () => {
      clearTimeout(retry);
      const old = ws;
      ws = null;
      old?.close();
    };
    /** The live feed. A dropped one is dialled again, and what happened meanwhile is read from the document. */
    const openSocket = (canvasId: string, attempt = 0) => {
      closeSocket();
      const mine = gen;
      const sock = new WebSocket(canvasStreamUrl(ownerScope, ownerRef, canvasId));
      ws = sock;
      sock.onmessage = (evt) => {
        try {
          const event = JSON.parse(evt.data as string);
          if (event.type === "op" || event.type === "reload" || event.type === "deleted") deliver({ type: "canvasStreamEvent", event });
          else if (event.type === "ready" && attempt > 0) {
            attempt = 0;
            void onRequest({ type: "canvasRefresh" });
          }
        } catch {
          /* a malformed frame is ignored, never allowed to break the pane */
        }
      };
      sock.onclose = () => {
        if (cancelled || ws !== sock || mine !== gen) return;
        retry = setTimeout(() => {
          if (!cancelled && mine === gen) openSocket(canvasId, attempt + 1);
        }, Math.min(1000 * 2 ** attempt, 15000));
      };
    };
    /** The open drawing no longer exists (deleted in another window). */
    const gone = async () => {
      gen += 1;
      closeSocket();
      publish(null);
      await sendList();
      deliver({ type: "canvasError", for: "canvasOpen", message: "This drawing was deleted." });
    };
    /**
     * What was not saved when a drawing was left or this pane went away. Every op is safe to repeat; a refused one is
     * skipped, one without an answer is tried again for about a minute. Runs on after the pane is gone.
     */
    const flush = async (canvasId: string, ops: { op: string; layer: Record<string, unknown> }[]) => {
      for (const { op, layer } of ops) {
        for (let attempt = 0; attempt < 7; attempt++) {
          try {
            await appendCanvasOp(ownerScope, ownerRef, canvasId, op, layer, 0, csrf);
            break;
          } catch (e) {
            if (isRefusal(statusOf(e))) break;
            await new Promise((r) => setTimeout(r, Math.min(1000 * 2 ** attempt, 15000)));
          }
        }
      }
    };
    const openCanvas = async (canvasId?: string, title?: string) => {
      const mine = ++gen;
      const next = canvasId
        ? await getCanvas(ownerScope, ownerRef, canvasId)
        : await createCanvas(ownerScope, ownerRef, title || "Drawing", csrf);
      if (cancelled || mine !== gen) return;
      publish(next);
      openSocket(next.canvas_id);
    };
    const sendList = async () => {
      const { canvases } = await listCanvasSet(ownerScope, ownerRef);
      deliver({ type: "canvasList", canvases });
    };

    const onRequest = async (req: PanelRequest) => {
      const mine = gen;
      const left = () => cancelled || mine !== gen;
      try {
        switch (req.type) {
          case "canvasList":
            await sendList();
            break;
          case "canvasOpen":
            try {
              await openCanvas(req.canvasId, req.title);
            } catch (e) {
              if (cancelled || gen !== mine + 1) break; // the person has moved on
              closeSocket();
              publish(null);
              await sendList().catch(() => undefined);
              deliver({ type: "canvasError", for: req.type, message: messageOf(e) });
            }
            break;
          case "canvasFlush":
            if (req.canvasId && req.ops) await flush(req.canvasId, req.ops);
            break;
          case "canvasRename":
          case "canvasDelete": {
            if (!req.canvasId) break;
            const isOpen = doc?.canvas_id === req.canvasId;
            if (req.type === "canvasRename") {
              const renamed = await renameCanvas(ownerScope, ownerRef, req.canvasId, req.title || "", csrf);
              if (isOpen && !left()) publish(renamed);
            } else {
              await deleteCanvas(ownerScope, ownerRef, req.canvasId, csrf);
              if (isOpen && !left()) {
                gen += 1;
                closeSocket();
                publish(null);
              }
            }
            await sendList();
            break;
          }
          case "canvasClose":
            gen += 1;
            closeSocket();
            publish(null);
            await sendList();
            break;
          case "canvasRefresh":
            if (doc) {
              const fresh = await getCanvas(ownerScope, ownerRef, doc.canvas_id);
              if (!left()) publish(fresh);
            }
            break;
          case "canvasOp": {
            if (!doc || typeof req.op !== "string" || !req.layer || typeof req.baseVersion !== "number") break;
            try {
              const next = await appendCanvasOp(ownerScope, ownerRef, doc.canvas_id, req.op, req.layer, req.baseVersion, csrf);
              if (!left()) publish(next, { opId: req.opId }); // else: saved, but the person is on another drawing by now
            } catch (e) {
              if (left()) break;
              // 409 = the document moved on (the agent drew, or another tab). Re-read and say so, never a silent overwrite.
              const status = statusOf(e);
              if (status === 404) {
                await gone();
              } else if (status === 409 && doc) {
                const fresh = await getCanvas(ownerScope, ownerRef, doc.canvas_id);
                if (left()) break;
                publish(fresh, { opId: req.opId, staleOp: true });
              } else {
                deliver({ type: "canvasError", for: req.type, opId: req.opId, status, message: messageOf(e) });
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
        } else if (req.type === "canvasRefresh" && statusOf(e) === 404 && !left()) {
          await gone().catch(() => undefined);
        } else if (!left()) {
          // A failed op's 409 re-read ends here too: it carries the op, so the panel tries it again.
          deliver({ type: "canvasError", for: req.type, opId: req.opId, status: statusOf(e), message: messageOf(e) });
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
        mounted = panel;
        setReady(true);
        // Open the chat's existing drawing, or start the first one - the same behaviour as before the panel was shared.
        const { canvases } = await listCanvasSet(ownerScope, ownerRef);
        if (cancelled) return;
        // The one worked on last, not the first ever made: that is where the latest drawing is.
        const latest = [...canvases].sort((a, b) => b.updated_at - a.updated_at)[0];
        try {
          const wanted = canvases.find((c) => c.canvas_id === initialCanvasId);
          await openCanvas((wanted ?? latest)?.canvas_id);
        } catch (e) {
          // This drawing cannot be opened: the others still can.
          deliver({ type: "canvasList", canvases });
          deliver({ type: "canvasError", for: "canvasOpen", message: messageOf(e) });
        }
      } catch (e) {
        if (!cancelled) setError(messageOf(e));
      }
    })();

    const warn = (e: BeforeUnloadEvent) => {
      if (panel?.hasUnsaved()) e.preventDefault();
    };
    window.addEventListener("beforeunload", warn);

    return () => {
      cancelled = true;
      window.removeEventListener("beforeunload", warn);
      closeSocket();
      setOpenCanvasContext(null);
      maximizeRef.current?.(false); // a remounted panel starts restored, so the page must too
      if (mounted === panel) mounted = null;
      if (panel) panel.destroy(); // hands over what is not saved yet (canvasFlush)
      panel = null;
    };
  }, [ownerScope, ownerRef, csrf, initialCanvasId]);

  if (error) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-sm text-destructive">
        Canvas failed to load: {error}
      </div>
    );
  }

  return (
    <div className="relative flex h-full min-h-0 flex-col bg-card/40">
      {!ready && (
        <div className="flex flex-1 items-center justify-center">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      )}
      <div ref={hostRef} className="absolute inset-0 flex flex-col p-2" />
    </div>
  );
}
