/** Client of `/v1/console/documents` (Marketplace plugin `documents`). */
import { api, BASE } from "./client";

export type BlockType =
  | "heading" | "paragraph" | "list" | "table" | "image" | "drawing" | "code" | "page_break" | "toc";
export type Align = "left" | "center" | "right" | "justify";
export interface Block {
  block_id: string;
  type: BlockType;
  added_by: "user" | "agent";
  text?: string;
  level?: 1 | 2 | 3;
  align?: Align;
  style?: "normal" | "quote";
  items?: string[];
  ordered?: boolean;
  rows?: string[][];
  header?: boolean;
  /** A table taken from a spreadsheet range; "Refresh linked tables" reads it again. */
  source?: { wb_id: string; sheet_id: string; range: string } | null;
  asset?: string;
  width_mm?: number;
  caption?: string;
}
export interface Settings {
  page: "A4" | "Letter";
  orientation: "portrait" | "landscape";
  margins: "narrow" | "normal" | "wide";
  theme: "corvin" | "plain" | "business";
  header: string;
  footer: string;
  page_numbers: boolean;
}
export interface Doc {
  doc_id: string;
  title: string;
  version: number;
  settings: Settings;
  blocks: Block[];
  warnings: string[];
  words: number;
  can_undo: boolean;
  can_redo: boolean;
  pdf_available: boolean;
  /** Only on the answer of an import: what could not be taken over. */
  report?: string[];
}
export interface DocSummary {
  doc_id: string;
  title: string;
  version: number;
  words: number;
}
export type DocOp = Record<string, unknown> & { op: string };

/** Mirrors `PAGES`, `MARGINS` and `THEMES` of the plugin's model, for the page view. */
export const PAGES = { A4: [210, 297], Letter: [215.9, 279.4] } as const;
export const MARGINS = { narrow: 12.7, normal: 25, wide: 38 } as const;
export const THEMES = {
  corvin: { label: "Corvin", font: "Calibri, Carlito, sans-serif", accent: "#b86e0f", ink: "#1c1f2a", size: 11 },
  plain: { label: "Plain", font: "'Times New Roman', Tinos, serif", accent: "#000000", ink: "#000000", size: 12 },
  business: { label: "Business", font: "Arial, Arimo, sans-serif", accent: "#1f4e79", ink: "#222222", size: 11 },
} as const;

const enc = encodeURIComponent;
const docPath = (id: string) => `/documents/${enc(id)}`;

export const listDocuments = () =>
  api<{ documents: DocSummary[]; templates: { id: string; label: string }[] }>("/documents");
export const getDocument = (id: string) => api<Doc>(docPath(id));
export const createDocument = (title: string, template: string, lang: string, csrf: string) =>
  api<Doc>("/documents", { method: "POST", csrf, body: { title, template, lang } });
export const deleteDocument = (id: string, csrf: string) => api(docPath(id), { method: "DELETE", csrf });
export const applyOps = (id: string, ops: DocOp[], version: number, csrf: string) =>
  api<Doc>(`${docPath(id)}/ops`, { method: "POST", csrf, body: { ops, base_version: version } });
export const undo = (id: string, csrf: string) => api<Doc>(`${docPath(id)}/undo`, { method: "POST", csrf });
export const redo = (id: string, csrf: string) => api<Doc>(`${docPath(id)}/redo`, { method: "POST", csrf });
export const openDrawing = (id: string, blockId: string | null, csrf: string) =>
  api<{ owner_ref: string }>(`${docPath(id)}/drawing/open`, { method: "POST", csrf, body: { block_id: blockId } });
export const putDrawing = (
  id: string, ownerRef: string, canvasId: string, blockId: string | null, after: string | null, csrf: string,
) => api<Doc>(`${docPath(id)}/drawing`, {
  method: "POST", csrf, body: { owner_ref: ownerRef, canvas_id: canvasId, block_id: blockId, after },
});
export const assetUrl = (id: string, name: string) => `${BASE}${docPath(id)}/assets/${enc(name)}`;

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

async function postFile(path: string, file: File, fields: Record<string, string>, csrf: string): Promise<Doc> {
  const form = new FormData();
  form.set("file", file, file.name);
  for (const [key, value] of Object.entries(fields)) form.set(key, value);
  const res = await fetch(`${BASE}${path}`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  return res.ok ? ((await res.json()) as Doc) : fail(res);
}
export const importDocument = (file: File, csrf: string) => postFile("/documents/import", file, {}, csrf);
export const uploadImage = (id: string, file: File, after: string | null, csrf: string) =>
  postFile(`${docPath(id)}/image`, file, after ? { after } : {}, csrf);

export async function fetchExport(id: string, format: "docx" | "pdf" | "md"): Promise<Blob> {
  const res = await fetch(`${BASE}${docPath(id)}/export?format=${format}`, { credentials: "include" });
  if (!res.ok) await fail(res);
  return res.blob();
}

export async function download(id: string, title: string, format: "docx" | "pdf" | "md"): Promise<void> {
  const url = URL.createObjectURL(await fetchExport(id, format));
  const a = document.createElement("a");
  a.href = url;
  a.download = `${title.replace(/[^\p{L}\p{N}_ .-]+/gu, "_").slice(0, 80) || "document"}.${format}`;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}
