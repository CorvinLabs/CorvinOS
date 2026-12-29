/**
 * Sheets — the sidebar page of the Marketplace plugin `sheets`.
 *
 * A spreadsheet the way spreadsheets look (formula bar, grid, sheet tabs, charts) with the agent's chat beside it.
 * Both change the same workbook through audited ops; the page re-reads it every two seconds. Formulas are computed
 * by the plugin on the server.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlignCenter, AlignLeft, AlignRight, Bold, Download, Italic, Loader2, Plus, Redo2, Trash2, Undo2 } from "lucide-react";
import { PanelChat, readPref, storePref } from "@/components/chat/PanelChat";
import { isEmbedded } from "@/components/layout";
import { FilePicker } from "@/components/office/FilePicker";
import { LiveInput } from "@/components/office/LiveInput";
import { reveal, SheetGrid, type Pos } from "@/components/sheets/SheetGrid";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { setOpenSheetContext } from "@/lib/canvas-context";
import * as sh from "@/lib/api/sheets";
import * as office from "@/lib/api/office";
import { askConfirm, askText } from "@/lib/dialogs";
import { fromTsv, toTsv } from "@/lib/tsv";
import { newer, useOpenFile, useSaver } from "@/lib/use-office-file";
import { cn } from "@/lib/utils";

const WB_KEY = "corvin.sheets.wb";
const SID_KEY = "corvin.sheets.chatSid";
const OPEN_KEY = "corvin.sheets.historyOpen";
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";
const icon = "rounded-md border border-border bg-card p-1.5 hover:border-accent disabled:opacity-40";
const MAX_ROWS = 10_000; // the plugin's own limits
const MAX_COLS = 200;

/** What is being typed, and what the cell held when that began. */
interface Edit {
  text: string;
  bar: boolean;
  pos: Pos;
  sheetId: string;
  original: string;
}
/** The last copied cells: pasting the same text back in copies the cells themselves, with formulas and style. */
interface Clip { tsv: string; wbId: string; sheetId: string; range: string; cut: boolean }

export function SheetsPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [sheetId, setSheetId] = React.useState<string | null>(null);
  const [anchor, setAnchor] = React.useState<Pos>([1, 1]);
  const [focus, setFocus] = React.useState<Pos>([1, 1]);
  const [edit, setEditState] = React.useState<Edit | null>(null);
  // Also held in a ref: leaving a cell reports twice (Enter, then blur) and must be saved once.
  const editing = React.useRef(edit);
  const setEdit = (next: Edit | null) => {
    editing.current = next;
    setEditState(next);
  };
  const [report, setReport] = React.useState<string[] | null>(null);
  const [newTitle, setNewTitle] = React.useState("");
  const [template, setTemplate] = React.useState("blank");
  const [lang, setLang] = React.useState(() => readPref("corvin.sheets.lang") ?? "en");
  const [picking, setPicking] = React.useState(false);
  const [chatOpen, setChatOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);
  const grid = React.useRef<HTMLDivElement>(null);
  const scroller = React.useRef<HTMLDivElement>(null);
  const bar = React.useRef<HTMLInputElement>(null);
  const clip = React.useRef<Clip | null>(null);

  const list = useQuery({ queryKey: ["sheets", "list"], queryFn: sh.listWorkbooks, refetchInterval: 5000 });
  const known = React.useMemo(() => (list.isFetchedAfterMount && list.data ? list.data.workbooks.map((w) => w.wb_id) : null),
    [list.data, list.isFetchedAfterMount]);
  const [missing, setMissing] = React.useState<unknown>(null);
  const [wbId, setWbId] = useOpenFile("wb", WB_KEY, known, missing);
  const keyOf = (id: string) => ["sheets", "wb", id];
  const query = useQuery({
    queryKey: keyOf(wbId ?? ""), enabled: !!wbId, refetchInterval: 2000,
    queryFn: async () => newer(qc.getQueryData<sh.Workbook>(keyOf(wbId!)), await sh.getWorkbook(wbId!)),
  });
  React.useEffect(() => setMissing(query.error), [query.error]);
  const wb = wbId ? query.data : undefined;
  const sheet = wb?.sheets.find((s) => s.sheet_id === sheetId) ?? wb?.sheets[0];
  const { run, busy, error, setError } = useSaver<sh.Workbook>((w) => keyOf(w.wb_id), ["sheets", "list"]);

  // Another file: start at the top, with nothing half typed.
  React.useEffect(() => {
    setSheetId(null);
    setAnchor([1, 1]);
    setFocus([1, 1]);
    setEdit(null);
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollLeft = 0;
  }, [wbId]);

  const [r1, r2] = [Math.min(anchor[0], focus[0]), Math.max(anchor[0], focus[0])];
  const [c1, c2] = [Math.min(anchor[1], focus[1]), Math.max(anchor[1], focus[1])];
  const current = sh.cellName(focus[0], focus[1]);
  const area = r1 === r2 && c1 === c2 ? current : `${sh.cellName(r1, c1)}:${sh.cellName(r2, c2)}`;
  const cell = sheet?.cells[current];

  React.useEffect(() => {
    setOpenSheetContext(wb && sheet ? { wbId: wb.wb_id, version: wb.version, sheet: sheet.name, selection: area } : null);
    return () => setOpenSheetContext(null);
  }, [wb, sheet, area]);

  const cells = sheet?.cells;
  const used = React.useMemo(() => {
    let rows = 0;
    let cols = 0;
    for (const name of Object.keys(cells ?? {})) {
      const [r, c] = sh.splitCell(name);
      rows = Math.max(rows, r);
      cols = Math.max(cols, c);
    }
    return { rows, cols };
  }, [cells]);
  const rows = Math.min(Math.max(used.rows + 15, focus[0] + 5, 30), MAX_ROWS);
  const cols = Math.min(Math.max(used.cols + 3, focus[1] + 2, 10), MAX_COLS);

  const apply = (...ops: sh.SheetOp[]) => {
    const { wb_id, version } = wb!;
    return run("Saving", () => sh.applyOps(wb_id, ops, version, csrf));
  };
  const on = (op: Record<string, unknown> & { op: string }) => void apply({ sheet: sheet!.sheet_id, ...op });

  const goTo = (pos: Pos, extend = false) => {
    const next: Pos = [Math.max(1, Math.min(pos[0], MAX_ROWS)), Math.max(1, Math.min(pos[1], MAX_COLS))];
    setFocus(next);
    if (!extend) setAnchor(next);
    requestAnimationFrame(() => { if (sheet) reveal(scroller.current, sheet, next); });
  };
  const move = (dr: number, dc: number, extend = false) => goTo([focus[0] + dr, focus[1] + dc], extend);

  const startEdit = (text: string | null, inBar = false, pos: Pos = focus) => {
    const original = sh.inputOf(sheet?.cells[sh.cellName(pos[0], pos[1])]);
    setEdit({ text: text ?? original, bar: inBar, pos, sheetId: sheet!.sheet_id, original });
  };
  /** Save what was typed. The grid takes the keyboard back only after Enter, Tab or Escape: after a click elsewhere
   *  (the chat, a chart's title) the next words belong there. */
  const commit = (step: Pos | null = null) => {
    const typed = editing.current;
    if (!typed) return;
    const home = wb?.sheets.find((s) => s.sheet_id === typed.sheetId);
    const name = sh.cellName(typed.pos[0], typed.pos[1]);
    const now = sh.inputOf(home?.cells[name]);
    if (home && typed.text !== typed.original && now !== typed.original && now !== typed.text) {
      // Somebody else changed this very cell, or rows moved: never write over it unseen.
      setError(`${name} changed while you typed; it now holds "${now || "nothing"}". Press Enter to write your text over it, or Escape to keep it.`);
      setEdit({ ...typed, original: now });
      return;
    }
    setEdit(null);
    if (home && typed.text !== typed.original) {
      void apply({ op: "set_cells", sheet: home.sheet_id, cells: { [name]: typed.text } }).then((ok) => {
        if (ok !== undefined || editing.current) return;
        setSheetId(typed.sheetId); // not saved: the text stays, ready to be corrected
        setAnchor(typed.pos);
        setFocus(typed.pos);
        setEdit(typed);
      });
    }
    if (step) {
      move(step[0], step[1]);
      grid.current?.focus({ preventScroll: true });
    }
  };
  const cancelEdit = () => { setEdit(null); setError(null); grid.current?.focus({ preventScroll: true }); };
  const editorKeys = (e: React.KeyboardEvent) => {
    e.stopPropagation();
    if (e.nativeEvent.isComposing) return; // Enter ends a word of an input method, not the cell
    if (e.key === "Enter") { e.preventDefault(); commit([e.shiftKey ? -1 : 1, 0]); }
    else if (e.key === "Tab") { e.preventDefault(); commit([0, e.shiftKey ? -1 : 1]); }
    else if (e.key === "Escape") { e.preventDefault(); cancelEdit(); }
  };
  const select = (pos: Pos, extend: boolean) => {
    if (editing.current) commit();
    if (editing.current) return; // a question is open for that cell
    setFocus(pos);
    if (!extend) setAnchor(pos);
  };

  const onKey = (e: React.KeyboardEvent) => {
    const mod = e.ctrlKey || e.metaKey;
    const key = e.key.toLowerCase();
    if (!sheet || (editing.current && (mod || e.key.length !== 1))) return;
    const arrows: Record<string, Pos> = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
    const page = Math.max(Math.floor((scroller.current?.clientHeight ?? 480) / 24) - 2, 1);
    if (e.nativeEvent.isComposing || e.key === "Process" || e.key === "Dead") { startEdit(null); return; }
    if (arrows[e.key]) { e.preventDefault(); move(arrows[e.key][0], arrows[e.key][1], e.shiftKey); }
    else if (e.key === "PageDown" || e.key === "PageUp") { e.preventDefault(); move(e.key === "PageDown" ? page : -page, 0, e.shiftKey); }
    else if (e.key === "Home") { e.preventDefault(); goTo([mod ? 1 : focus[0], 1], e.shiftKey); }
    else if (e.key === "End") { e.preventDefault(); goTo([mod ? Math.max(used.rows, 1) : focus[0], Math.max(used.cols, 1)], e.shiftKey); }
    else if (e.key === "Tab") { e.preventDefault(); move(0, e.shiftKey ? -1 : 1); }
    else if (e.key === "Enter" || e.key === "F2") { e.preventDefault(); startEdit(null); }
    else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); on({ op: "clear", range: area }); }
    else if (e.key === "Escape") clip.current = null;
    else if (mod && key === "b") { e.preventDefault(); style({ bold: !cell?.style?.bold }); }
    else if (mod && key === "i") { e.preventDefault(); style({ italic: !cell?.style?.italic }); }
    else if (mod && key === "z") { e.preventDefault(); step(e.shiftKey ? sh.redo : sh.undo); }
    else if (mod && key === "y") { e.preventDefault(); step(sh.redo); }
    else if (mod && key === "a") { e.preventDefault(); setAnchor([1, 1]); setFocus([Math.max(used.rows, 1), Math.max(used.cols, 1)]); }
    else if (!mod && !e.altKey && e.key.length === 1) {
      e.preventDefault();
      // Keys typed before the editor has appeared are collected, not lost.
      if (editing.current) setEdit({ ...editing.current, text: editing.current.text + e.key });
      else startEdit(e.key);
    }
  };
  const style = (value: Record<string, unknown>) => on({ op: "set_style", range: area, style: value });
  const step = (fn: typeof sh.undo) => {
    commit();
    const id = wb!.wb_id;
    void run("Restoring", () => fn(id, csrf));
  };

  const onCopy = (e: React.ClipboardEvent, cut: boolean) => {
    if (editing.current || !sheet || !wb) return;
    e.preventDefault();
    const lastRow = Math.min(r2, Math.max(used.rows, r1));
    const lastCol = Math.min(c2, Math.max(used.cols, c1));
    // What the cells show, as other programs expect it; pasting here copies the cells themselves.
    const tsv = toTsv(Array.from({ length: lastRow - r1 + 1 }, (_, i) =>
      Array.from({ length: lastCol - c1 + 1 }, (__, j) => sheet.cells[sh.cellName(r1 + i, c1 + j)]?.text ?? "")));
    e.clipboardData.setData("text/plain", tsv);
    clip.current = { tsv, wbId: wb.wb_id, sheetId: sheet.sheet_id, range: `${sh.cellName(r1, c1)}:${sh.cellName(lastRow, lastCol)}`, cut };
  };
  const onPaste = (e: React.ClipboardEvent) => {
    if (editing.current || !sheet || !wb) return;
    const text = e.clipboardData.getData("text/plain").replace(/\r\n?/g, "\n");
    if (!text && !clip.current) return;
    e.preventDefault();
    const own = clip.current;
    const at = sh.cellName(r1, c1);
    if (own && own.tsv === text && own.wbId === wb.wb_id && wb.sheets.some((s) => s.sheet_id === own.sheetId)) {
      on({ op: "copy_range", from_sheet: own.sheetId, range: own.range, to: area, move: own.cut });
      if (own.cut) clip.current = null;
      const [from, to] = own.range.split(":").map(sh.splitCell);
      if (area === current) { setAnchor([r1, c1]); setFocus([r1 + to[0] - from[0], c1 + to[1] - from[1]]); }
      return;
    }
    const block = fromTsv(text);
    on({ op: "set_rows", at, rows: block });
    setAnchor([r1, c1]);
    setFocus([r1 + block.length - 1, c1 + Math.max(...block.map((r) => r.length)) - 1]);
  };

  const create = async () => {
    const title = newTitle.trim() || "Untitled spreadsheet";
    const next = await run("Creating", () => sh.createWorkbook(title, template, lang, csrf));
    if (next && next !== true) { setNewTitle(""); setWbId(next.wb_id); }
  };
  const fromStorage = (item: office.Item) => {
    setPicking(false);
    void run("Opening", async () => {
      const made = await office.openIn(item.id, "sheets", csrf);
      setWbId(made.id);
      setReport(made.report ?? null);
    });
  };
  const summary = React.useMemo(() => {
    let count = 0;
    let sum = 0;
    for (const [name, x] of Object.entries(cells ?? {})) {
      if (typeof x.number !== "number") continue;
      const [r, c] = sh.splitCell(name);
      if (r >= r1 && r <= r2 && c >= c1 && c <= c2) { count += 1; sum += x.number; }
    }
    const shown = (n: number) => n.toLocaleString("en-US", { maximumFractionDigits: 6 });
    return count ? `Count ${count} · Sum ${shown(sum)} · Average ${shown(sum / count)}` : "";
  }, [cells, r1, r2, c1, c2]);
  const addChart = (type: string) => {
    let range = area;
    if (r1 === r2 || c1 === c2) {
      if (used.rows < 2 || used.cols < 2) { setError("Select a header row, a label column and the numbers first."); return; }
      range = `A1:${sh.cellName(used.rows, used.cols)}`;
    }
    on({ op: "add_chart", type, range, title: "" });
  };

  return (
    <div className={cn("flex flex-col overflow-hidden lg:flex-row",
      isEmbedded() ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]")}>
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2">
          <h1 className="text-sm font-semibold">Sheets</h1>
          <select aria-label="Spreadsheet" className={cn(field, "max-w-56")} value={wb?.wb_id ?? ""} onChange={(e) => { commit(); setWbId(e.target.value); }}>
            {!list.data?.workbooks.length && <option value="">No spreadsheet yet</option>}
            {list.data?.workbooks.map((w) => <option key={w.wb_id} value={w.wb_id}>{w.title}</option>)}
          </select>
          <form className="flex gap-1" onSubmit={(e) => { e.preventDefault(); void create(); }}>
            <input aria-label="New spreadsheet title" placeholder="New spreadsheet…" className={field} value={newTitle} maxLength={200} onChange={(e) => setNewTitle(e.target.value)} />
            <select aria-label="Template" className={field} value={template} onChange={(e) => setTemplate(e.target.value)}>
              {list.data?.templates.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
            </select>
            <select aria-label="Template language" className={field} value={lang} onChange={(e) => { storePref("corvin.sheets.lang", e.target.value); setLang(e.target.value); }}>
              <option value="en">EN</option><option value="de">DE</option>
            </select>
            <Button type="submit" size="sm" variant="accent" className="h-7 px-2 text-xs">Create</Button>
          </form>
          <label className={cn(field, "cursor-pointer hover:border-accent")}>
            Open .xlsx / .csv
            <input type="file" accept=".xlsx,.xlsm,.csv,.tsv" className="sr-only" aria-label="Open spreadsheet file"
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) void run("Opening", () => sh.importWorkbook(file, csrf)).then((next) => {
                  if (next && next !== true) { setWbId(next.wb_id); setReport(next.report ?? []); }
                });
              }} />
          </label>
          <button className={cn(field, "hover:border-accent")} onClick={() => setPicking(true)}>From Storage…</button>
          <span className="flex-1" />
          {busy && <span className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />{busy}</span>}
          {wb && sheet && (
            <>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => {
                void askConfirm(`Move "${wb.title}" to the trash?`, { detail: "You can restore it from Storage.", ok: "Move to trash" }).then((yes) => yes && run("Deleting", async () => {
                  await sh.trashWorkbook(wb.wb_id, csrf);
                  setWbId(known?.find((id) => id !== wb.wb_id) ?? null);
                }));
              }}><Trash2 className="mr-1 h-3.5 w-3.5" />Delete</Button>
              {(["xlsx", "csv"] as const).map((format) => (
                <Button key={format} size="sm" variant={format === "xlsx" ? "accent" : "ghost"} className="h-7 px-2 text-xs"
                  onClick={() => { commit(); void run("Exporting", async () => { await office.saveAs(sh.exportPath(wb.wb_id, format, sheet.sheet_id), `${wb.title}.${format}`); }); }}>
                  <Download className="mr-1 h-3.5 w-3.5" />.{format}
                </Button>
              ))}
            </>
          )}
        </header>
        {(error || query.error || list.error) && (
          <p role="alert" className="border-b border-border px-3 py-1 text-xs text-destructive">{error ?? ((query.error ?? list.error) as Error).message}</p>
        )}
        {report && (
          <div role="status" className="flex items-start gap-2 border-b border-border px-3 py-1 text-xs">
            <span className="flex-1">{report.length ? `Opened. Not taken over: ${report.join(", ")}.` : "Opened. Everything was taken over."}</span>
            <button className={field} onClick={() => setReport(null)}>Dismiss</button>
          </div>
        )}

        {!wb || !sheet ? (
          <p className="m-auto max-w-sm p-6 text-center text-sm text-muted-foreground">
            Name a spreadsheet above, choose a template and press Create, open a file, or ask the agent on the right.
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-1.5 border-b border-border px-3 py-1.5" role="toolbar" aria-label="Formatting">
              <button className={icon} title="Undo (Ctrl+Z)" aria-label="Undo" disabled={!wb.can_undo} onClick={() => step(sh.undo)}><Undo2 className="h-3.5 w-3.5" /></button>
              <button className={icon} title="Redo (Ctrl+Y)" aria-label="Redo" disabled={!wb.can_redo} onClick={() => step(sh.redo)}><Redo2 className="h-3.5 w-3.5" /></button>
              <button className={cn(icon, cell?.style?.bold && "border-accent")} title="Bold" aria-label="Bold" onClick={() => style({ bold: !cell?.style?.bold })}><Bold className="h-3.5 w-3.5" /></button>
              <button className={cn(icon, cell?.style?.italic && "border-accent")} title="Italic" aria-label="Italic" onClick={() => style({ italic: !cell?.style?.italic })}><Italic className="h-3.5 w-3.5" /></button>
              <label className="flex items-center gap-1 text-xs">Text <input type="color" aria-label="Text colour" value={cell?.style?.color ?? "#000000"} onChange={(e) => style({ color: e.target.value })} className="h-6 w-7" /></label>
              <label className="flex items-center gap-1 text-xs">Fill <input type="color" aria-label="Fill colour" value={cell?.style?.fill ?? "#ffffff"} onChange={(e) => style({ fill: e.target.value === "#ffffff" ? null : e.target.value })} className="h-6 w-7" /></label>
              {([["left", AlignLeft], ["center", AlignCenter], ["right", AlignRight]] as const).map(([align, Icon]) => (
                <button key={align} className={cn(icon, cell?.style?.align === align && "border-accent")} title={`Align ${align}`} aria-label={`Align ${align}`} onClick={() => style({ align })}><Icon className="h-3.5 w-3.5" /></button>
              ))}
              <select aria-label="Number format" className={field}
                value={cell?.style?.format === "currency" ? `currency:${cell.style.symbol ?? "€"}` : cell?.style?.format ?? "general"}
                onChange={(e) => {
                  const [format, symbol] = e.target.value.split(":");
                  style(symbol ? { format, symbol } : { format });
                }}>
                <option value="general">General</option><option value="number">1,234.00</option><option value="integer">1,234</option>
                <option value="currency:€">Currency €</option><option value="currency:$">Currency $</option><option value="currency:£">Currency £</option>
                <option value="percent">Percent</option><option value="date">Date</option><option value="datetime">Date and time</option><option value="time">Time</option>
              </select>
              <select aria-label="Rows and columns" className={field} value="" onChange={(e) => {
                const what = e.target.value;
                if (what === "ri") on({ op: "insert_rows", at: r1, count: r2 - r1 + 1 });
                else if (what === "rd") on({ op: "delete_rows", at: r1, count: r2 - r1 + 1 });
                else if (what === "ci") on({ op: "insert_cols", at: c1, count: c2 - c1 + 1 });
                else if (what === "cd") on({ op: "delete_cols", at: c1, count: c2 - c1 + 1 });
                else if (what === "asc" || what === "desc") {
                  const range = r1 === r2 ? `A${sheet.freeze + 1}:${sh.cellName(Math.max(used.rows, sheet.freeze + 1), Math.max(used.cols, 1))}` : area;
                  on({ op: "sort", range, column: sh.colName(focus[1]), descending: what === "desc" });
                } else if (what === "freeze") on({ op: "freeze", rows: sheet.freeze ? 0 : 1 });
              }}>
                <option value="" disabled>Rows & columns…</option>
                <option value="ri">Insert rows above</option><option value="rd">Delete rows</option>
                <option value="ci">Insert columns left</option><option value="cd">Delete columns</option>
                <option value="asc">Sort A → Z</option><option value="desc">Sort Z → A</option>
                <option value="freeze">{sheet.freeze ? "Unfreeze header" : "Freeze header row"}</option>
              </select>
              <select aria-label="Insert chart" className={field} value="" onChange={(e) => addChart(e.target.value)}>
                <option value="" disabled>Chart…</option>
                <option value="bar">Bar chart</option><option value="line">Line chart</option><option value="pie">Pie chart</option>
              </select>
            </div>
            <div className="flex items-center gap-2 border-b border-border px-3 py-1">
              <span className="w-24 text-xs font-semibold" data-testid="selection">{area}</span>
              <span className="text-xs italic text-muted-foreground">fx</span>
              <input ref={bar} aria-label="Formula bar" className={cn(field, "flex-1 font-mono")}
                value={edit ? edit.text : sh.inputOf(cell)}
                onFocus={() => (editing.current ? setEdit({ ...editing.current, bar: true }) : startEdit(null, true))}
                onChange={(e) => (editing.current ? setEdit({ ...editing.current, text: e.target.value, bar: true }) : startEdit(e.target.value, true))}
                onBlur={() => commit()} onKeyDown={editorKeys} />
            </div>

            <div ref={scroller} className="min-h-0 flex-1 overflow-auto bg-white text-gray-900">
              <div ref={grid} tabIndex={0} aria-label="Grid" className="w-max min-w-full outline-none" onKeyDown={onKey}
                onCopy={(e) => onCopy(e, false)} onCut={(e) => onCopy(e, true)} onPaste={onPaste}>
                <SheetGrid key={sheet.sheet_id} sheet={sheet} rows={rows} cols={cols} box={[r1, c1, r2, c2]} focus={focus} scroller={scroller}
                  onSelect={select} onDrag={setFocus}
                  onEdit={(pos) => { if (!editing.current) startEdit(null, false, pos); }}
                  onColumn={(col) => { commit(); setAnchor([1, col]); setFocus([Math.max(used.rows, 1), col]); }}
                  onRow={(row) => { commit(); setAnchor([row, 1]); setFocus([row, Math.max(used.cols, 1)]); }}
                  onWidth={(col) => void askText(`Width of column ${col} in pixels (30 to 600)`, String(sheet.widths[col] ?? 96)).then((text) => {
                    const width = Math.round(Number(text));
                    if (text && width >= 30 && width <= 600) on({ op: "set_width", column: col, width });
                    else if (text) setError("A column is 30 to 600 pixels wide.");
                  })}
                  editor={edit && !edit.bar ? (
                    <input autoFocus aria-label="Cell editor" value={edit.text} className="w-full bg-white font-mono outline-none"
                      onChange={(e) => setEdit({ ...edit, text: e.target.value })}
                      onFocus={(e) => e.target.setSelectionRange(e.target.value.length, e.target.value.length)}
                      // Going on in the formula bar is the same edit.
                      onBlur={(e) => { if (e.relatedTarget !== bar.current) commit(); }} onKeyDown={editorKeys} />
                  ) : null} />
              </div>
              {sheet.charts.length > 0 && (
                <section aria-label="Charts" className="flex flex-wrap gap-3 p-3">
                  {sheet.charts.map((chart) => (
                    <figure key={chart.chart_id} className="w-full max-w-md rounded border border-gray-300 p-2">
                      <img src={sh.chartUrl(wb.wb_id, chart.chart_id, wb.version)} alt={chart.title || `${chart.type} chart of ${chart.range}`} className="w-full" />
                      <figcaption className="flex items-center gap-2 text-[11px] text-gray-600">
                        <LiveInput aria-label="Chart title" value={chart.title} placeholder="Chart title" maxLength={200} className="min-w-0 flex-1 rounded border border-gray-300 bg-white px-1 text-gray-900"
                          onSave={(title) => apply({ op: "update_chart", chart_id: chart.chart_id, title })} />
                        <span>{chart.range}</span>
                        <button className="underline" onClick={() => void apply({ op: "remove_chart", chart_id: chart.chart_id })}>Remove</button>
                      </figcaption>
                    </figure>
                  ))}
                </section>
              )}
            </div>

            <div className="flex items-center gap-1 border-t border-border px-2 py-1">
              {wb.sheets.map((s) => (
                <button key={s.sheet_id} aria-current={s === sheet} title="Double-click to rename"
                  className={cn("rounded px-2 py-0.5 text-xs", s === sheet ? "bg-accent/20 text-accent" : "hover:bg-muted")}
                  onClick={() => { commit(); if (editing.current) return; setSheetId(s.sheet_id); setAnchor([1, 1]); setFocus([1, 1]); }}
                  onDoubleClick={() => {
                    void askText("Sheet name", s.name, { maxLength: 31 }).then((name) => {
                      if (name && name !== s.name) void apply({ op: "rename_sheet", sheet: s.sheet_id, name });
                    });
                  }}>{s.name}</button>
              ))}
              <button className={icon} aria-label="Add sheet" onClick={() => void apply({ op: "add_sheet" })}><Plus className="h-3 w-3" /></button>
              {wb.sheets.length > 1 && (
                <button className={icon} aria-label="Delete sheet" onClick={() => {
                  void askConfirm(`Delete the sheet "${sheet.name}"?`, { ok: "Delete" }).then((yes) => { if (yes) { setSheetId(null); on({ op: "delete_sheet" }); } });
                }}><Trash2 className="h-3 w-3" /></button>
              )}
              {wb.warnings.length > 0 && <span className="truncate text-[11px] text-destructive">{wb.warnings[0]}</span>}
              <span className="ml-auto text-[11px] text-muted-foreground">
                {r1 === r2 && c1 === c2 ? "Type to edit · =SUM(A1:A5) for formulas" : summary}
              </span>
            </div>
          </>
        )}
        {picking && (
          <FilePicker title="Open from Storage" onClose={() => setPicking(false)} onPick={(p) => fromStorage(p.item)}
            accept={(i) => i.kind !== "drawing" && i.kind !== "deck" && office.appsFor(i).includes("sheets")} />
        )}
        <div ref={setComposerSlot} data-testid="sheets-composer" className="shrink-0 border-t border-border" />
      </div>
      <section aria-label="Chat" className={cn(
        "flex min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:border-l lg:border-t-0",
        chatOpen ? "h-[35%] lg:h-full lg:w-[clamp(18rem,22vw,26rem)]" : "lg:h-full lg:w-11",
      )}>
        {session && composerSlot && (
          <PanelChat csrf={session.csrf_token} open={chatOpen} composerSlot={composerSlot} chatTitle="Sheets" sidKey={SID_KEY}
            onToggle={() => { storePref(OPEN_KEY, chatOpen ? "0" : "1"); setChatOpen(!chatOpen); }} />
        )}
      </section>
    </div>
  );
}
