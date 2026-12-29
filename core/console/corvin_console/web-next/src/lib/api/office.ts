/** Client of `/v1/console/office`: the storage the office apps share, and what one app takes from another. */
import { api, BASE } from "./client";

export type ItemKind = "doc" | "wb" | "deck" | "drawing" | "file";
export type AppName = "documents" | "sheets" | "slides" | "paint";
export interface Item {
  id: string;
  kind: ItemKind;
  name: string;
  extension: string;
  size: number;
  updated_at: number;
  folder: string | null;
  starred: boolean;
  trashed_at: number | null;
}
export interface Folder { id: string; name: string; parent: string | null }
export interface Listing { items: Item[]; folders: Folder[]; path: { id: string; name: string }[] }
export interface WorkbookParts {
  sheets: { sheet_id: string; name: string; charts: { chart_id: string; title: string }[] }[];
}

export const APP_LABEL: Record<AppName, string> = { documents: "Documents", sheets: "Sheets", slides: "Slides", paint: "Paint" };
export const KIND_LABEL: Record<ItemKind, string> = {
  doc: "Document", wb: "Spreadsheet", deck: "Presentation", drawing: "Drawing", file: "File",
};
const NATIVE: Partial<Record<ItemKind, AppName>> = { doc: "documents", wb: "sheets", deck: "slides", drawing: "paint" };

/** The apps an item can be opened in: its own first, then those it can be converted for. */
export function appsFor(item: Pick<Item, "kind" | "extension">): AppName[] {
  if (item.kind === "doc") return ["documents", "sheets"];
  if (item.kind === "wb") return ["sheets", "paint"];
  if (item.kind !== "file") return [NATIVE[item.kind]!];
  const x = item.extension;
  if (["docx", "dotx", "md", "txt"].includes(x)) return ["documents"];
  if (["xlsx", "xlsm", "csv", "tsv"].includes(x)) return ["sheets"];
  if (["pptx", "potx"].includes(x)) return ["slides"];
  if (["png", "jpg", "jpeg"].includes(x)) return ["paint"];
  return [];
}

export const appPath = (app: AppName, id: string) =>
  `/app/${app}?${{ documents: "doc", sheets: "wb", slides: "deck", paint: "canvas" }[app]}=${encodeURIComponent(id)}`;

const enc = encodeURIComponent;
const itemPath = (id: string) => `/office/items/${enc(id)}`;

export const list = (query: { folder?: string | null; q?: string; kind?: string; view?: string }) => {
  const params = new URLSearchParams(
    Object.entries(query).filter(([, v]) => !!v) as [string, string][]);
  return api<Listing>(`/office/items?${params}`);
};
export const parts = (id: string) => api<WorkbookParts>(`${itemPath(id)}/parts`);
const post = <T = unknown,>(path: string, csrf: string, body?: unknown) => api<T>(path, { method: "POST", csrf, body });
export const createFolder = (name: string, parent: string | null, csrf: string) =>
  post<Folder>("/office/folders", csrf, { name, parent });
export const renameFolder = (id: string, name: string, csrf: string) =>
  api(`/office/folders/${enc(id)}`, { method: "PUT", csrf, body: { name } });
export const removeFolder = (id: string, csrf: string) => api(`/office/folders/${enc(id)}`, { method: "DELETE", csrf });
export const move = (id: string, folder: string | null, csrf: string) => post(`${itemPath(id)}/move`, csrf, { folder });
export const star = (id: string, on: boolean, csrf: string) => post(`${itemPath(id)}/star`, csrf, { on });
export const rename = (id: string, name: string, csrf: string) => post(`${itemPath(id)}/rename`, csrf, { name });
export const trash = (id: string, csrf: string) => post(`${itemPath(id)}/trash`, csrf);
export const restore = (id: string, csrf: string) => post(`${itemPath(id)}/restore`, csrf);
export const deleteForever = (id: string, csrf: string) => api(itemPath(id), { method: "DELETE", csrf });
export const duplicate = (id: string, csrf: string) => post<Item>(`${itemPath(id)}/duplicate`, csrf);
export const openIn = (id: string, app: AppName, csrf: string) =>
  post<{ app: AppName; id: string; item_id: string; created: boolean; report?: string[] }>(`${itemPath(id)}/open`, csrf, { app });
export const insert = (body: {
  source: string; target: string; sheet?: string; range?: string; chart_id?: string; after?: string; slide_id?: string;
  as_picture?: boolean;
}, csrf: string) => post<{ ok: boolean; note?: string | null }>("/office/insert", csrf, body);
export const refreshDocument = (docId: string, csrf: string) =>
  post<{ refreshed: number }>(`/office/documents/${enc(docId)}/refresh`, csrf);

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

export async function upload(file: File, folder: string | null, csrf: string): Promise<Item> {
  const form = new FormData();
  form.set("file", file, file.name);
  if (folder) form.set("folder", folder);
  const res = await fetch(`${BASE}/office/upload`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  return res.ok ? ((await res.json()) as Item) : fail(res);
}

/** Save a server file through the browser, with the name the server gave it. */
export async function saveAs(path: string, fallback: string): Promise<void> {
  const res = await fetch(`${BASE}${path}`, { credentials: "include" });
  if (!res.ok) await fail(res);
  const header = res.headers.get("content-disposition") ?? "";
  const star = /filename\*=utf-8''([^;]+)/i.exec(header)?.[1];
  const plain = /filename="([^"]+)"/i.exec(header)?.[1];
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = star ? decodeURIComponent(star) : plain ?? fallback;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}
export const download = (item: Item, format = "") =>
  saveAs(`${itemPath(item.id)}/download${format ? `?format=${format}` : ""}`, item.name);
