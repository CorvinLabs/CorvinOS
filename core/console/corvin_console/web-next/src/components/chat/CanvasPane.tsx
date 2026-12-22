/**
 * CanvasPane — the collaborative persistent canvas, always docked large on
 * the right of the chat (ADR-2371 / CONCEPT-0154). User and agent draw on
 * the SAME document: every committed stroke/op is broadcast over the
 * canvas's own WS stream to every other open view, including this one when
 * the agent (or another tab) draws.
 *
 * Scope for this pass: ONE canvas per (ownerScope, ownerRef) — the first one
 * is auto-created on first open. The multi-canvas "slides" rail from an
 * earlier design pass (NOTE-0028 §7) is superseded by this always-visible
 * single-canvas layout per the operator's follow-up instruction (2026-12-22)
 * and is not built here.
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
  type CanvasDoc,
  type CanvasLayer,
  type CanvasOwnerScope,
} from "@/lib/api/canvas";

const STROKE_COLOR = "#f5a524"; // Corvin amber — matches the --viz-* brand token, never --accent for a data mark
const STROKE_WIDTH = 3;
const CANVAS_W = 1400;
const CANVAS_H = 1000;

export function CanvasPane({
  ownerScope,
  ownerRef,
  csrf,
}: {
  ownerScope: CanvasOwnerScope;
  ownerRef: string;
  csrf: string;
}) {
  const [doc, setDoc] = React.useState<CanvasDoc | null>(null);
  const [loadError, setLoadError] = React.useState<string | null>(null);
  const canvasElRef = React.useRef<HTMLCanvasElement | null>(null);
  const drawingRef = React.useRef<{ points: [number, number][] } | null>(null);
  const imageCacheRef = React.useRef<Map<string, HTMLImageElement>>(new Map());
  const wsRef = React.useRef<WebSocket | null>(null);

  // Load (or create) the one canvas for this chat.
  React.useEffect(() => {
    let cancelled = false;
    setDoc(null);
    setLoadError(null);
    (async () => {
      try {
        const { canvases } = await listCanvasSet(ownerScope, ownerRef);
        const existing = canvases[0];
        const resolved = existing ?? (await createCanvas(ownerScope, ownerRef, "Drawing", csrf));
        if (!cancelled) setDoc(resolved);
      } catch (e) {
        if (!cancelled) setLoadError(e instanceof Error ? e.message : String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [ownerScope, ownerRef, csrf]);

  // Live broadcast: another actor's (or this chat's agent's) committed op.
  React.useEffect(() => {
    if (!doc) return;
    const ws = new WebSocket(canvasStreamUrl(ownerScope, ownerRef, doc.canvas_id));
    wsRef.current = ws;
    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data as string);
        if (msg.type !== "op") return;
        setDoc((prev) => {
          if (!prev || prev.canvas_id !== doc.canvas_id) return prev;
          // Another view of THIS doc already applied its own submission via
          // the REST response — a duplicate by layer_id is a no-op, not a
          // double-draw.
          if (prev.layers.some((l) => l.layer_id === msg.layer.layer_id)) return prev;
          return { ...prev, version: msg.version, layers: [...prev.layers, msg.layer] };
        });
      } catch {
        /* malformed/foreign message - ignore, never crash the pane over it */
      }
    };
    return () => {
      ws.close();
      wsRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- re-subscribe only when the canvas_id itself changes
  }, [doc?.canvas_id, ownerScope, ownerRef]);

  const redraw = React.useCallback(() => {
    const el = canvasElRef.current;
    if (!el || !doc) return;
    const ctx = el.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, CANVAS_W, CANVAS_H);
    ctx.fillStyle = "#15191f";
    ctx.fillRect(0, 0, CANVAS_W, CANVAS_H);

    for (const layer of doc.layers) {
      drawLayer(ctx, layer, ownerScope, ownerRef, doc.canvas_id, imageCacheRef.current, redraw);
    }
    const live = drawingRef.current;
    if (live && live.points.length > 1) {
      strokePath(ctx, live.points, STROKE_COLOR, STROKE_WIDTH);
    }
  }, [doc, ownerScope, ownerRef]);

  React.useEffect(() => {
    redraw();
  }, [redraw]);

  const toCanvasPoint = (e: React.PointerEvent<HTMLCanvasElement>): [number, number] => {
    const rect = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - rect.left) / rect.width) * CANVAS_W;
    const y = ((e.clientY - rect.top) / rect.height) * CANVAS_H;
    return [x, y];
  };

  const onPointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!doc) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    drawingRef.current = { points: [toCanvasPoint(e)] };
  };

  const onPointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!drawingRef.current) return;
    drawingRef.current.points.push(toCanvasPoint(e));
    redraw();
  };

  const onPointerUp = async () => {
    const stroke = drawingRef.current;
    drawingRef.current = null;
    if (!doc || !stroke || stroke.points.length < 2) {
      redraw();
      return;
    }
    const layer: Partial<CanvasLayer> = {
      layer_id: cryptoRandomId(),
      type: "stroke_group",
      created_at: Date.now() / 1000,
      strokes: [{ points: stroke.points, color: STROKE_COLOR, width: STROKE_WIDTH }],
    };
    try {
      const updated = await appendCanvasOp(
        ownerScope, ownerRef, doc.canvas_id, "add_stroke_layer", layer, doc.version, csrf,
      );
      setDoc(updated);
    } catch {
      // Most likely a 409 (someone else committed first) — resync to the
      // server's current state rather than silently losing the stroke.
      try {
        const fresh = await getCanvas(ownerScope, ownerRef, doc.canvas_id);
        setDoc(fresh);
      } catch {
        /* transient network error - leave the pane as-is, next op will resync */
      }
    }
  };

  if (loadError) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-sm text-destructive">
        Canvas failed to load: {loadError}
      </div>
    );
  }
  if (!doc) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col bg-card/40">
      <div className="flex items-center justify-between border-b border-border px-3 py-2">
        <span className="text-xs font-medium text-muted-foreground">{doc.title || "Drawing"}</span>
        <span className="text-[10px] text-muted-foreground">v{doc.version}</span>
      </div>
      <div className="min-h-0 flex-1 p-2">
        <canvas
          ref={canvasElRef}
          width={CANVAS_W}
          height={CANVAS_H}
          className="h-full w-full touch-none rounded-md border border-border"
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerLeave={onPointerUp}
        />
      </div>
    </div>
  );
}

function cryptoRandomId(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) return crypto.randomUUID().replace(/-/g, "");
  return Math.random().toString(16).slice(2) + Date.now().toString(16);
}

function strokePath(ctx: CanvasRenderingContext2D, points: [number, number][], color: string, width: number) {
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.beginPath();
  ctx.moveTo(points[0][0], points[0][1]);
  for (const [x, y] of points.slice(1)) ctx.lineTo(x, y);
  ctx.stroke();
}

function drawLayer(
  ctx: CanvasRenderingContext2D,
  layer: CanvasLayer,
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  imageCache: Map<string, HTMLImageElement>,
  onLoaded: () => void,
) {
  if (layer.type === "stroke_group") {
    for (const s of layer.strokes) {
      if (s.points.length > 1) strokePath(ctx, s.points, s.color || STROKE_COLOR, s.width || STROKE_WIDTH);
    }
    return;
  }
  if (layer.type === "text") {
    ctx.fillStyle = "#e8e6e3";
    ctx.font = layer.font || "16px sans-serif";
    ctx.fillText(layer.text, layer.x, layer.y);
    return;
  }
  if (layer.type === "image" && layer.asset_ref) {
    let img = imageCache.get(layer.asset_ref);
    if (!img) {
      img = new Image();
      img.src = canvasAssetUrl(ownerScope, ownerRef, canvasId, layer.asset_ref);
      img.onload = onLoaded;
      imageCache.set(layer.asset_ref, img);
    }
    if (img.complete && img.naturalWidth > 0) {
      ctx.drawImage(img, layer.x, layer.y, layer.w || img.naturalWidth, layer.h || img.naturalHeight);
    }
  }
}
