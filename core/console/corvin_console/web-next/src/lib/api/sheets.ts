/** Client of `/v1/console/sheets` (Marketplace plugin `sheets`). */
import { api, BASE } from "./client";

export interface CellStyle {
  bold?: boolean;
  italic?: boolean;
  color?: string;
  fill?: string;
  align?: "left" | "center" | "right";
  format?: "general" | "number" | "integer" | "currency" | "percent" | "date" | "datetime" | "time";
  symbol?: "€" | "$" | "£";
}
export interface Cell {
  v?: string | number | boolean;
  f?: string;
  text?: string;
  /** The value of a cell that shows a number; `text` may round it. */
  number?: number;
  /** What to edit, where the stored value reads badly (a date is stored as a day number). */
  input?: string;
  error?: boolean;
  style?: CellStyle;
  by?: "user" | "agent";
}
export interface Chart { chart_id: string; type: "bar" | "line" | "pie"; range: string; title: string }
export interface Sheet {
  sheet_id: string;
  name: string;
  cells: Record<string, Cell>;
  widths: Record<string, number>;
  freeze: number;
  charts: Chart[];
}
export interface Workbook {
  wb_id: string;
  title: string;
  version: number;
  sheets: Sheet[];
  warnings: string[];
  can_undo: boolean;
  can_redo: boolean;
  report?: string[];
}
export type SheetOp = Record<string, unknown> & { op: string };

const enc = encodeURIComponent;
const wbPath = (id: string) => `/sheets/${enc(id)}`;

export const listWorkbooks = () =>
  api<{ workbooks: { wb_id: string; title: string }[]; templates: { id: string; label: string }[] }>("/sheets");
export const getWorkbook = (id: string) => api<Workbook>(wbPath(id));
export const createWorkbook = (title: string, template: string, lang: string, csrf: string) =>
  api<Workbook>("/sheets", { method: "POST", csrf, body: { title, template, lang } });
export const trashWorkbook = (id: string, csrf: string) => api(wbPath(id), { method: "DELETE", csrf });
export const applyOps = (id: string, ops: SheetOp[], version: number, csrf: string) =>
  api<Workbook>(`${wbPath(id)}/ops`, { method: "POST", csrf, body: { ops, base_version: version } });
export const undo = (id: string, csrf: string) => api<Workbook>(`${wbPath(id)}/undo`, { method: "POST", csrf });
export const redo = (id: string, csrf: string) => api<Workbook>(`${wbPath(id)}/redo`, { method: "POST", csrf });
export const chartUrl = (id: string, chartId: string, version: number) =>
  `${BASE}${wbPath(id)}/charts/${enc(chartId)}?v=${version}`;
export const exportPath = (id: string, format: "xlsx" | "csv", sheet: string) =>
  `${wbPath(id)}/export?format=${format}&sheet=${enc(sheet)}`;

export async function importWorkbook(file: File, csrf: string): Promise<Workbook> {
  const form = new FormData();
  form.set("file", file, file.name);
  const res = await fetch(`${BASE}/sheets/import`, {
    method: "POST", credentials: "include", headers: { "X-CSRF-Token": csrf }, body: form,
  });
  if (res.ok) return (await res.json()) as Workbook;
  const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
  throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`);
}

/** `B3` from column 2, row 3, and back. */
export const colName = (n: number): string => (n > 26 ? colName(Math.floor((n - 1) / 26)) : "") + String.fromCharCode(65 + ((n - 1) % 26));
export const cellName = (row: number, col: number) => `${colName(col)}${row}`;
export function splitCell(name: string): [number, number] {
  const m = /^([A-Z]+)(\d+)$/.exec(name);
  if (!m) return [1, 1];
  return [Number(m[2]), [...m[1]].reduce((n, c) => n * 26 + c.charCodeAt(0) - 64, 0)];
}
/** What the formula bar shows for a cell: the formula, or the value as typed. */
export const inputOf = (cell: Cell | undefined): string =>
  cell?.f !== undefined ? `=${cell.f}` : cell?.input !== undefined ? cell.input : cell?.v === undefined ? "" : typeof cell.v === "boolean" ? String(cell.v).toUpperCase() : String(cell.v);
