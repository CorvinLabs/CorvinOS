/** A small drawing surface inside the composer: draw, then put the sketch into the mail as a picture. */
import * as React from "react";
import { Button } from "@/components/ui/button";
import { Modal } from "./Modal";
import { cn } from "@/lib/utils";

const COLORS = ["#111827", "#dc2626", "#ea8a00", "#16a34a", "#2563eb", "#7c3aed"];
const W = 900, H = 500;

export function SketchPad({ onInsert, onClose }: { onInsert: (file: File) => void; onClose: () => void }) {
  const canvas = React.useRef<HTMLCanvasElement>(null);
  const last = React.useRef<[number, number] | null>(null);
  const [color, setColor] = React.useState(COLORS[0]);
  const [width, setWidth] = React.useState(4);
  const [dirty, setDirty] = React.useState(false);

  const clear = React.useCallback(() => {
    const ctx = canvas.current?.getContext("2d");
    if (!ctx) return;
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, W, H);
    setDirty(false);
  }, []);
  React.useEffect(clear, [clear]);

  const point = (e: React.PointerEvent): [number, number] => {
    const box = canvas.current!.getBoundingClientRect();
    return [((e.clientX - box.left) * W) / box.width, ((e.clientY - box.top) * H) / box.height];
  };
  const draw = (from: [number, number], to: [number, number]) => {
    const ctx = canvas.current!.getContext("2d")!;
    ctx.strokeStyle = color;
    ctx.lineWidth = color === "#ffffff" ? width * 5 : width;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(...from);
    ctx.lineTo(...to);
    ctx.stroke();
    setDirty(true);
  };

  return (
    <Modal label="Draw a sketch" onClose={onClose} className="max-w-3xl">
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <strong className="mr-2 text-sm">Draw</strong>
          {COLORS.map((c) => (
            <button key={c} aria-label={`Colour ${c}`} aria-pressed={color === c} onClick={() => setColor(c)}
              style={{ background: c }} className={cn("h-6 w-6 rounded-full border border-border", color === c && "ring-2 ring-accent")} />
          ))}
          <button aria-pressed={color === "#ffffff"} onClick={() => setColor("#ffffff")}
            className={cn("rounded border border-border px-2 py-1", color === "#ffffff" && "ring-2 ring-accent")}>Eraser</button>
          <select aria-label="Line width" className="rounded border border-border bg-card px-2 py-1" value={width} onChange={(e) => setWidth(Number(e.target.value))}>
            <option value={2}>Thin</option><option value={4}>Medium</option><option value={10}>Thick</option>
          </select>
          <button className="rounded border border-border px-2 py-1" onClick={clear}>Clear</button>
        </div>
        <canvas ref={canvas} width={W} height={H} data-testid="sketch" className="w-full touch-none rounded border border-border"
          onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); last.current = point(e); draw(last.current, [last.current[0] + 0.1, last.current[1]]); }}
          onPointerMove={(e) => { if (!last.current) return; const next = point(e); draw(last.current, next); last.current = next; }}
          onPointerUp={() => { last.current = null; }} />
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={onClose}>Cancel</Button>
          <Button size="sm" variant="accent" className="h-7 px-2 text-xs" disabled={!dirty}
            onClick={() => canvas.current?.toBlob((blob) => blob && onInsert(new File([blob], "sketch.png", { type: "image/png" })), "image/png")}>
            Insert into mail
          </Button>
        </div>
      </div>
    </Modal>
  );
}
