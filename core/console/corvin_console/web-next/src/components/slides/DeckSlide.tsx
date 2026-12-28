/**
 * One slide of a deck as SVG (960x540, the export's coordinate system). With `onSelect` it is the editing
 * canvas: drag to move, drag the corner to resize; the change is reported once, on release.
 * A preview, not a pixel copy: PowerPoint breaks text with its own fonts.
 */
import * as React from "react";
import { assetUrl, THEMES, type Slide, type SlideElement, type Theme } from "@/lib/api/slides";

export const SLIDE_W = 960;
export const SLIDE_H = 540;
const INK = "#1c1f2a";
type Look = (typeof THEMES)[Theme];
const LookContext = React.createContext<Look>(THEMES.light);
/** Presenting: video and audio are real players, and the export's button is not drawn. */
const PresentingContext = React.createContext(false);
const AMBER = "#e89b2c";

type Box = { x: number; y: number; w: number; h: number };

function polygon(shape: string, { x, y, w, h }: Box): string | null {
  const points: Record<string, [number, number][]> = {
    diamond: [[0.5, 0], [1, 0.5], [0.5, 1], [0, 0.5]],
    triangle: [[0.5, 0], [1, 1], [0, 1]],
    hexagon: [[0.25, 0], [0.75, 0], [1, 0.5], [0.75, 1], [0.25, 1], [0, 0.5]],
    star: [[0.5, 0], [0.62, 0.38], [1, 0.38], [0.69, 0.62], [0.81, 1], [0.5, 0.76], [0.19, 1], [0.31, 0.62], [0, 0.38], [0.38, 0.38]],
  };
  return points[shape]?.map(([px, py]) => `${x + px * w},${y + py * h}`).join(" ") ?? null;
}

function Shape({ shape, box, fill, stroke, width, dash, opacity }: {
  shape: string; box: Box; fill: string; stroke: string; width: number; dash?: string; opacity?: number;
}) {
  const style = { fill, stroke, strokeWidth: width, opacity,
    strokeDasharray: dash === "dashed" ? `${width * 4}` : dash === "dotted" ? `${width}` : undefined };
  const { x, y, w, h } = box;
  if (shape === "ellipse") return <ellipse cx={x + w / 2} cy={y + h / 2} rx={w / 2} ry={h / 2} {...style} />;
  const points = polygon(shape, box);
  if (points) return <polygon points={points} {...style} />;
  return <rect x={x} y={y} width={w} height={h} rx={shape === "round-rect" ? 12 : 0} {...style} />;
}

function Line({ x1, y1, x2, y2, arrow, stroke, width }: {
  x1: number; y1: number; x2: number; y2: number; arrow: boolean; stroke: string; width: number;
}) {
  const angle = Math.atan2(y2 - y1, x2 - x1);
  const head = 6 + width * 2;
  const tip = (turn: number) => `${x2 - head * Math.cos(angle + turn)},${y2 - head * Math.sin(angle + turn)}`;
  return (
    <>
      <line x1={x1} y1={y1} x2={x2} y2={y2} stroke={stroke} strokeWidth={width} />
      {arrow && <polygon points={`${x2},${y2} ${tip(0.4)} ${tip(-0.4)}`} fill={stroke} />}
    </>
  );
}

function Lines({ x, y, width, height, text, size, color, bold, bullets, center }: {
  x: number; y: number; width: number; height: number; text: string; size: number; color: string;
  bold?: boolean; bullets?: boolean; center?: boolean;
}) {
  return (
    <foreignObject x={x} y={y} width={Math.max(width, 1)} height={Math.max(height, size * 1.4)}>
      <div style={{ fontSize: size, lineHeight: 1.2, color, fontWeight: bold ? 700 : 400, whiteSpace: "pre-wrap",
        fontFamily: React.useContext(LookContext).font, height: "100%", display: "flex", flexDirection: "column",
        justifyContent: center ? "center" : "flex-start", textAlign: center ? "center" : "left", userSelect: "none" }}>
        {text.split("\n").map((line, i) => <div key={i}>{bullets && line ? `• ${line}` : line || " "}</div>)}
      </div>
    </foreignObject>
  );
}

function Drawing({ deckId, element }: { deckId: string; element: SlideElement }) {
  const layers = element.layers ?? [];
  const points: [number, number][] = layers.flatMap((layer) => {
    if (layer.type === "stroke_group") return (layer.strokes ?? []).flatMap((s) => s.points);
    const size = layer.style?.size ?? 20;
    const lines = (layer.text || " ").split("\n");
    const w = layer.w || Math.max(...lines.map((l) => l.length)) * size * 0.6;
    const h = layer.h || size * 1.4 * lines.length;
    const x = layer.x ?? 0;
    const y = layer.y ?? 0;
    return [[x, y], [x + w, y + h]] as [number, number][];
  });
  if (!points.length) return null;
  const left = Math.min(...points.map((p) => p[0]));
  const top = Math.min(...points.map((p) => p[1]));
  const scale = Math.min(
    element.w / Math.max(Math.max(...points.map((p) => p[0])) - left, 1),
    element.h / Math.max(Math.max(...points.map((p) => p[1])) - top, 1),
  );
  return (
    <g transform={`translate(${element.x} ${element.y}) scale(${scale}) translate(${-left} ${-top})`}>
      <rect x={left} y={top} width={element.w / scale} height={element.h / scale} fill="transparent" />
      {layers.map((layer, i) => {
        if (layer.type === "image" && layer.asset) {
          return <image key={i} href={assetUrl(deckId, layer.asset)} x={layer.x} y={layer.y} width={layer.w} height={layer.h} />;
        }
        if (layer.type === "text") {
          const size = layer.style?.size ?? 20;
          return <Lines key={i} x={layer.x ?? 0} y={layer.y ?? 0} width={(layer.text ?? "").length * size * 0.65 + 20}
            height={size * 1.4} text={layer.text ?? ""} size={size} color={layer.style?.color ?? INK} bold={layer.style?.bold} />;
        }
        return (layer.strokes ?? []).map((s, j) => {
          const first = s.points[0];
          const last = s.points[s.points.length - 1];
          if (!first) return null;
          if (s.shape === "line" || s.shape === "arrow") {
            return <Line key={`${i}-${j}`} x1={first[0]} y1={first[1]} x2={last[0]} y2={last[1]}
              arrow={s.shape === "arrow"} stroke={s.color} width={s.width} />;
          }
          if (s.shape) {
            const box = { x: Math.min(first[0], last[0]), y: Math.min(first[1], last[1]),
              w: Math.abs(last[0] - first[0]), h: Math.abs(last[1] - first[1]) };
            return <Shape key={`${i}-${j}`} shape={s.shape} box={box} fill={s.fill ? s.fill_color ?? s.color : "none"}
              stroke={s.color} width={s.width} dash={s.dash} opacity={s.opacity} />;
          }
          return <polyline key={`${i}-${j}`} points={s.points.map((p) => p.join(",")).join(" ")} fill="none"
            stroke={s.color} strokeWidth={s.width} opacity={s.opacity} strokeLinecap="round" strokeLinejoin="round" />;
        });
      })}
    </g>
  );
}

const clips = new Map<string, HTMLAudioElement>();
/** Start or stop a slide's audio element (presentation only). */
function toggleClip(url: string): void {
  const clip = clips.get(url) ?? new Audio(url);
  clips.set(url, clip);
  if (clip.paused) void clip.play();
  else clip.pause();
}
export function stopClips(): void {
  clips.forEach((clip) => clip.pause());
}

function Content({ deckId, element: e }: { deckId: string; element: SlideElement }) {
  const presenting = React.useContext(PresentingContext);
  const look = React.useContext(LookContext);
  const box = { x: e.x, y: e.y, w: e.w, h: e.h };
  if (e.type === "text") {
    return (
      <>
        <rect {...{ x: e.x, y: e.y, width: e.w, height: e.h }} fill="transparent" />
        <Lines x={e.x} y={e.y} width={e.w} height={e.h} text={e.text ?? ""} size={e.size ?? 24}
          color={e.color ?? look.ink} bold={e.bold} bullets={e.bullets} />
      </>
    );
  }
  if (e.type === "shape" && (e.shape === "line" || e.shape === "arrow")) {
    return (
      <>
        <line x1={e.x} y1={e.y} x2={e.x + e.w} y2={e.y + e.h} stroke="transparent" strokeWidth={14} />
        <Line x1={e.x} y1={e.y} x2={e.x + e.w} y2={e.y + e.h} arrow={e.shape === "arrow"} stroke={e.color ?? look.ink} width={2} />
      </>
    );
  }
  if (e.type === "shape") {
    return (
      <>
        <Shape shape={e.shape ?? "rect"} box={box} fill={e.fill ?? look.accent} stroke={look.ink} width={1.5} />
        {e.text && <Lines x={e.x} y={e.y} width={e.w} height={e.h} text={e.text} size={e.size ?? 20} color={e.color ?? INK} center />}
      </>
    );
  }
  if (e.type === "image" && e.asset) {
    return <image href={assetUrl(deckId, e.asset)} x={e.x} y={e.y} width={e.w} height={e.h} preserveAspectRatio="none" />;
  }
  if (e.type === "drawing") return <Drawing deckId={deckId} element={e} />;
  if (presenting && e.asset && e.type === "video") {
    return (
      <foreignObject x={e.x} y={e.y} width={e.w} height={e.h} data-media="true">
        <video data-slide-video controls playsInline preload="auto" className="h-full w-full bg-black"
          src={assetUrl(deckId, e.asset)} poster={e.poster ? assetUrl(deckId, e.poster) : undefined} />
      </foreignObject>
    );
  }
  const video = e.type === "video";
  return (
    <>
      <rect x={e.x} y={e.y} width={e.w} height={e.h} rx={6} fill="#14182a" />
      {video && e.poster && <image href={assetUrl(deckId, e.poster)} x={e.x} y={e.y} width={e.w} height={e.h} />}
      <text x={e.x + e.w / 2} y={e.y + e.h / 2 + 10} textAnchor="middle" fontSize={Math.min(34, e.h * 0.6)} fill={AMBER}>
        {video ? "▶" : "♪"}
      </text>
    </>
  );
}

export function DeckSlide({ deckId, slide, theme = "light", presenting = false, selected, onSelect, onMove }: {
  deckId: string;
  slide: Slide;
  theme?: Theme;
  presenting?: boolean;
  selected?: string | null;
  onSelect?: (id: string | null) => void;
  onMove?: (id: string, box: Box) => void;
}) {
  const look = THEMES[theme];
  const svg = React.useRef<SVGSVGElement>(null);
  const [drag, setDrag] = React.useState<{ id: string; resize: boolean; from: { x: number; y: number }; box: Box; now: Box } | null>(null);

  const point = (event: React.PointerEvent) => {
    const matrix = svg.current?.getScreenCTM();
    if (!matrix) return { x: 0, y: 0 };
    const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
    return { x: p.x, y: p.y };
  };
  const start = (event: React.PointerEvent, e: SlideElement, resize: boolean) => {
    if (!onSelect) return;
    event.stopPropagation();
    (svg.current?.parentElement as HTMLElement | null)?.focus();
    onSelect(e.element_id);
    svg.current?.setPointerCapture(event.pointerId);
    const box = { x: e.x, y: e.y, w: e.w, h: e.h };
    setDrag({ id: e.element_id, resize, from: point(event), box, now: box });
  };
  const move = (event: React.PointerEvent) => {
    if (!drag) return;
    const p = point(event);
    const dx = Math.round(p.x - drag.from.x);
    const dy = Math.round(p.y - drag.from.y);
    setDrag({ ...drag, now: drag.resize
      ? { ...drag.box, w: Math.max(drag.box.w + dx, 0), h: Math.max(drag.box.h + dy, 0) }
      : { ...drag.box, x: drag.box.x + dx, y: drag.box.y + dy } });
  };
  const end = () => {
    if (!drag) return;
    if (drag.now !== drag.box && JSON.stringify(drag.now) !== JSON.stringify(drag.box)) onMove?.(drag.id, drag.now);
    setDrag(null);
  };

  return (
    <PresentingContext.Provider value={presenting}>
    <LookContext.Provider value={look}>
    <svg ref={svg} viewBox={`0 0 ${SLIDE_W} ${SLIDE_H}`} className="block h-full w-full" style={{ touchAction: "none" }}
      onPointerDown={() => onSelect?.(null)} onPointerMove={move} onPointerUp={end} onPointerCancel={() => setDrag(null)}>
      <rect width={SLIDE_W} height={SLIDE_H} fill={look.bg} />
      {slide.title && <Lines x={48} y={24} width={864} height={72} text={slide.title} size={32} color={look.ink} bold center />}
      {slide.elements.map((stored) => {
        const e = drag?.id === stored.element_id ? { ...stored, ...drag.now } : stored;
        return (
          <g key={e.element_id} data-testid={`element-${e.type}`} style={{ cursor: onSelect ? "move" : undefined }}
            data-media={presenting && (e.type === "video" || e.type === "audio") ? "true" : undefined}
            onClick={presenting && e.type === "audio" && e.asset ? () => toggleClip(assetUrl(deckId, e.asset!)) : undefined}
            onPointerDown={(ev) => start(ev, stored, false)}>
            <Content deckId={deckId} element={e} />
            {onSelect && selected === e.element_id && (
              <>
                <rect x={e.x - 4} y={e.y - 4} width={e.w + 8} height={e.h + 8} fill="none" stroke="#2f7cf6"
                  strokeWidth={2} strokeDasharray="6 4" />
                <rect data-testid="resize-handle" x={e.x + e.w - 5} y={e.y + e.h - 5} width={14} height={14} fill="#2f7cf6"
                  style={{ cursor: "nwse-resize" }} onPointerDown={(ev) => start(ev, stored, true)} />
              </>
            )}
          </g>
        );
      })}
      {slide.narration && !presenting && (
        // the speaker symbol of the exported file (bottom right); playing in the panel is the control below the slide
        <g data-testid="slide-player">
          <rect x={896} y={456} width={48} height={48} fill={AMBER} />
          <path d="M906 473h7l9-8v30l-9-8h-7z" fill="#ffffff" />
          <path d="M927 473q6 7 0 14M932 468q11 12 0 24" fill="none" stroke="#ffffff" strokeWidth={3} />
        </g>
      )}
    </svg>
    </LookContext.Provider>
    </PresentingContext.Provider>
  );
}
