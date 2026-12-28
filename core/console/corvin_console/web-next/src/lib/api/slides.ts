/** Client of `/v1/console/slides` (Marketplace plugin `slides`). */
import { api, BASE } from "./client";

export interface SlideElement {
  element_id: string;
  type: "text" | "shape" | "image" | "video" | "audio" | "drawing";
  x: number;
  y: number;
  w: number;
  h: number;
  added_by: "user" | "agent";
  text?: string;
  size?: number;
  bold?: boolean;
  bullets?: boolean;
  color?: string;
  fill?: string;
  shape?: string;
  asset?: string;
  poster?: string;
  layers?: DrawingLayer[];
}
export interface DrawingStroke {
  points: [number, number][];
  color: string;
  width: number;
  shape?: string;
  fill?: boolean;
  fill_color?: string;
  dash?: string;
  opacity?: number;
}
export interface DrawingLayer {
  type: "stroke_group" | "text" | "image";
  strokes?: DrawingStroke[];
  text?: string;
  x?: number;
  y?: number;
  w?: number;
  h?: number;
  style?: { size?: number; color?: string; bold?: boolean };
  asset?: string;
}
export interface Slide {
  slide_id: string;
  title: string;
  notes: string;
  narration?: string;
  elements: SlideElement[];
}
export interface Deck {
  deck_id: string;
  title: string;
  version: number;
  slides: Slide[];
  warnings: string[];
  can_undo: boolean;
  theme?: Theme;
  /** Set when a company .pptx/.potx supplies the design of the export. */
  template?: string;
  /** Only on the answer of an import: what could not be taken over. */
  report?: string[];
}
export type Theme = "light" | "dark" | "paper";
/** Mirrors `THEMES` of the plugin's deck model, for the preview. */
export const THEMES: Record<Theme, { label: string; bg: string; ink: string; accent: string; font: string }> = {
  light: { label: "Light", bg: "#ffffff", ink: "#1c1f2a", accent: "#e89b2c", font: "Calibri, Carlito, sans-serif" },
  dark: { label: "Dark", bg: "#14182a", ink: "#f4f5f8", accent: "#e89b2c", font: "Calibri, Carlito, sans-serif" },
  paper: { label: "Paper", bg: "#f7f1e3", ink: "#2b2a27", accent: "#b4552d", font: "Georgia, serif" },
};

async function postFile(path: string, file: Blob, name: string, csrf: string): Promise<Deck> {
  const form = new FormData();
  form.set("file", file, name);
  const res = await fetch(`${BASE}${path}`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  return res.ok ? ((await res.json()) as Deck) : fail(res);
}
export const importDeck = (file: File, csrf: string) => postFile("/slides/import", file, file.name, csrf);
export const setTemplate = (id: string, file: File, csrf: string) =>
  postFile(`${deckPath(id)}/template`, file, file.name, csrf);
export interface DeckSummary {
  deck_id: string;
  title: string;
  version: number;
  slide_count: number;
}
export type SlideOp = Record<string, unknown> & { op: string };

const enc = encodeURIComponent;
const deckPath = (id: string) => `/slides/decks/${enc(id)}`;

export const listDecks = () => api<{ decks: DeckSummary[] }>("/slides/decks");
export const getDeck = (id: string) => api<Deck>(deckPath(id));
export const createDeck = (title: string, csrf: string) =>
  api<Deck>("/slides/decks", { method: "POST", csrf, body: { title } });
export const deleteDeck = (id: string, csrf: string) => api(deckPath(id), { method: "DELETE", csrf });
export const applyOps = (id: string, ops: SlideOp[], version: number, csrf: string) =>
  api<Deck>(`${deckPath(id)}/ops`, { method: "POST", csrf, body: { ops, base_version: version } });
export const undoDeck = (id: string, csrf: string) => api<Deck>(`${deckPath(id)}/undo`, { method: "POST", csrf });
export const addDrawing = (id: string, slideId: string, canvasId: string, csrf: string) =>
  api<Deck>(`${deckPath(id)}/drawing`, { method: "POST", csrf, body: { slide_id: slideId, canvas_id: canvasId } });
export const narrate = (id: string, slideId: string | null, lang: string, csrf: string) =>
  api<Deck>(`${deckPath(id)}/narrate`, {
    method: "POST", csrf, body: { slide_id: slideId, lang }, timeoutMs: 600_000,
  });
export const assetUrl = (id: string, name: string) => `${BASE}${deckPath(id)}/assets/${enc(name)}`;

async function fail(res: Response): Promise<never> {
  let detail = `HTTP ${res.status}`;
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string") detail = body.detail;
  } catch {
    /* the status is all there is */
  }
  throw new Error(detail);
}

export async function uploadMedia(
  id: string, slideId: string, kind: "image" | "video" | "audio", file: Blob, poster: Blob | null, csrf: string,
): Promise<Deck> {
  const form = new FormData();
  form.set("file", file, "upload");
  form.set("slide_id", slideId);
  form.set("kind", kind);
  if (kind === "audio") {
    for (const [key, value] of Object.entries({ x: 870, y: 450, w: 56, h: 56 })) form.set(key, String(value));
  }
  if (poster) form.set("poster", poster, "poster.png");
  const res = await fetch(`${BASE}${deckPath(id)}/media`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  return res.ok ? ((await res.json()) as Deck) : fail(res);
}

export async function downloadPptx(id: string, title: string): Promise<void> {
  const res = await fetch(`${BASE}${deckPath(id)}/export`, { credentials: "include" });
  if (!res.ok) await fail(res);
  const url = URL.createObjectURL(await res.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = `${title.replace(/[^\p{L}\p{N} ._-]+/gu, "_") || "slides"}.pptx`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

export interface VideoJob { id: string; task: string; status: string }
export const listVideos = () => api<{ jobs: VideoJob[] }>("/video/jobs?limit=50");
export async function fetchVideo(jobId: string): Promise<Blob> {
  const res = await fetch(`${BASE}/video/videos/${enc(jobId)}/download`, { credentials: "include" });
  return res.ok ? res.blob() : fail(res);
}
