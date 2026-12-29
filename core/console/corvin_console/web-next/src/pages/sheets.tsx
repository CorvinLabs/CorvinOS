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
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { setOpenSheetContext } from "@/lib/canvas-context";
import * as sh from "@/lib/api/sheets";
import * as office from "@/lib/api/office";
import { cn } from "@/lib/utils";

const WB_KEY = "corvin.sheets.wb";
const SID_KEY = "corvin.sheets.chatSid";
const OPEN_KEY = "corvin.sheets.historyOpen";
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";
const icon = "rounded-md border border-border bg-card p-1.5 hover:border-accent disabled:opacity-40";
const MAX_ROWS_SHOWN = 500;
const MAX_COLS_SHOWN = 60;
type Pos = [number, number];

export function SheetsPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [wbId, setWbId] = React.useState<string | null>(() => new URLSearchParams(window.location.search).get("wb") ?? readPref(WB_KEY));
  const [sheetId, setSheetId] = React.useState<string | null>(null);
  const [anchor, setAnchor] = React.useState<Pos>([1, 1]);
  const [focus, setFocus] = React.useState<Pos>([1, 1]);
  const [edit, setEditState] = React.useState<{ text: string; bar: boolean } | null>(null);
  // Also held in a ref: leaving a cell reports twice (Enter, then blur) and must be saved once.
  const editing = React.useRef(edit);
  const setEdit = (next: { text: string; bar: boolean } | null) => {
    editing.current = next;
    setEditState(next);
  };
  const [busy, setBusy] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [report, setReport] = React.useState<string[] | null>(null);
  const [newTitle, setNewTitle] = React.useState("");
  const [template, setTemplate] = React.useState("blank");
  const [lang, setLang] = React.useState(() => readPref("corvin.sheets.lang") ?? "en");
  const [picking, setPicking] = React.useState(false);
  const [chatOpen, setChatOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);
  const grid = React.useRef<HTMLDivElement>(null);
  const dragging = React.useRef(false);

  const list = useQuery({ queryKey: ["sheets", "list"], queryFn: sh.listWorkbooks, refetchInterval: 5000 });
  const query = useQuery({
    queryKey: ["sheets", "wb", wbId], queryFn: () => sh.getWorkbook(wbId!), enabled: !!wbId, refetchInterval: 2000,
  });
  const wb = wbId ? query.data : undefined;
  const sheet = wb?.sheets.find((s) => s.sheet_id === sheetId) ?? wb?.sheets[0];

  const openWorkbook = (id: string | null) => {
    storePref(WB_KEY, id ?? "");
    setWbId(id || null);
    setSheetId(null);
    setAnchor([1, 1]);
    setFocus([1, 1]);
    setEdit(null);
  };
  React.useEffect(() => {
    const all = list.data?.workbooks;
    if (all && !all.some((w) => w.wb_id === wbId)) openWorkbook(all[0]?.wb_id ?? null);
    else if (wbId) storePref(WB_KEY, wbId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only when the list changes
  }, [list.data]);

  const [r1, r2] = [Math.min(anchor[0], focus[0]), Math.max(anchor[0], focus[0])];
  const [c1, c2] = [Math.min(anchor[1], focus[1]), Math.max(anchor[1], focus[1])];
  const current = sh.cellName(focus[0], focus[1]);
  const area = r1 === r2 && c1 === c2 ? current : `${sh.cellName(r1, c1)}:${sh.cellName(r2, c2)}`;
  const cell = sheet?.cells[current];

  React.useEffect(() => {
    setOpenSheetContext(wb && sheet ? { wbId: wb.wb_id, version: wb.version, sheet: sheet.name, selection: area } : null);
    return () => setOpenSheetContext(null);
  }, [wb, sheet, area]);

  const used = React.useMemo(() => {
    let rows = 0;
    let cols = 0;
    for (const name of Object.keys(sheet?.cells ?? {})) {
      const [r, c] = sh.splitCell(name);
      rows = Math.max(rows, r);
      cols = Math.max(cols, c);
    }
    return { rows, cols };
  }, [sheet]);
  const rows = Math.min(Math.max(used.rows + 15, focus[0] + 5, 30), MAX_ROWS_SHOWN);
  const cols = Math.min(Math.max(used.cols + 3, focus[1] + 2, 10), MAX_COLS_SHOWN);

  const run = async (label: string, work: () => Promise<sh.Workbook | void>) => {
    setBusy(label);
    setError(null);
    try {
      const next = await work();
      if (next) qc.setQueryData(["sheets", "wb", next.wb_id], next);
      await qc.invalidateQueries({ queryKey: ["sheets", "list"] });
      return next || undefined;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return undefined;
    } finally {
      setBusy(null);
    }
  };
  // One after the other: a cell that is left and the button that was pressed are two changes.
  const queue = React.useRef<Promise<unknown>>(Promise.resolve());
  const apply = (...ops: sh.SheetOp[]) => {
    const id = wb!.wb_id;
    const version = wb!.version;
    const next = queue.current.then(() => run("Saving", () => sh.applyOps(id, ops, version, csrf)));
    queue.current = next;
    return next;
  };
  const on = (op: Record<string, unknown> & { op: string }) => void apply({ sheet: sheet!.sheet_id, ...op });

  const move = (dr: number, dc: number, extend = false) => {
    const next: Pos = [Math.max(1, Math.min(focus[0] + dr, MAX_ROWS_SHOWN)), Math.max(1, Math.min(focus[1] + dc, MAX_COLS_SHOWN))];
    setFocus(next);
    if (!extend) setAnchor(next);
    requestAnimationFrame(() => grid.current?.querySelector(`[data-cell="${sh.cellName(next[0], next[1])}"]`)?.scrollIntoView({ block: "nearest", inline: "nearest" }));
  };
  const commit = (down = 0, right = 0) => {
    const typed = editing.current;
    if (!typed) return;
    setEdit(null);
    if (sheet && typed.text !== sh.inputOf(cell)) on({ op: "set_cells", cells: { [current]: typed.text } });
    if (down || right) move(down, right);
    grid.current?.focus();
  };
  const select = (pos: Pos, extend: boolean) => {
    if (edit) commit();
    setFocus(pos);
    if (!extend) setAnchor(pos);
  };

  const onKey = (e: React.KeyboardEvent) => {
    const mod = e.ctrlKey || e.metaKey;
    if (!sheet || (edit && (mod || e.key.length !== 1))) return;
    const arrows: Record<string, Pos> = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
    if (arrows[e.key]) { e.preventDefault(); move(arrows[e.key][0], arrows[e.key][1], e.shiftKey); }
    else if (e.key === "Tab") { e.preventDefault(); move(0, e.shiftKey ? -1 : 1); }
    else if (e.key === "Enter" || e.key === "F2") { e.preventDefault(); setEdit({ text: sh.inputOf(cell), bar: false }); }
    else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); on({ op: "clear", range: area }); }
    else if (mod && e.key.toLowerCase() === "b") { e.preventDefault(); style({ bold: !cell?.style?.bold }); }
    else if (mod && e.key.toLowerCase() === "i") { e.preventDefault(); style({ italic: !cell?.style?.italic }); }
    else if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); step(sh.undo); }
    else if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); step(sh.redo); }
    else if (!mod && !e.altKey && e.key.length === 1) {
      e.preventDefault();
      // Keys typed before the editor has appeared are collected, not lost.
      setEdit({ text: (editing.current?.text ?? "") + e.key, bar: false });
    }
  };
  const style = (value: Record<string, unknown>) => on({ op: "set_style", range: area, style: value });
  const step = (fn: typeof sh.undo) => void run("Restoring", () => fn(wb!.wb_id, csrf));

  const tsv = () => Array.from({ length: r2 - r1 + 1 }, (_, i) =>
    Array.from({ length: c2 - c1 + 1 }, (_, j) => sh.inputOf(sheet?.cells[sh.cellName(r1 + i, c1 + j)])).join("\t")).join("\n");
  const onCopy = (e: React.ClipboardEvent, cut: boolean) => {
    if (edit || !sheet) return;
    e.preventDefault();
    e.clipboardData.setData("text/plain", tsv());
    if (cut) on({ op: "clear", range: area });
  };
  const onPaste = (e: React.ClipboardEvent) => {
    if (edit || !sheet) return;
    const text = e.clipboardData.getData("text/plain");
    if (!text) return;
    e.preventDefault();
    const block = text.replace(/\r/g, "").replace(/\n$/, "").split("\n").map((line) => line.split("\t"));
    on({ op: "set_rows", at: sh.cellName(r1, c1), rows: block });
    setAnchor([r1, c1]);
    setFocus([r1 + block.length - 1, c1 + Math.max(...block.map((r) => r.length)) - 1]);
  };

  const create = async () => {
    const title = newTitle.trim() || "Untitled spreadsheet";
    const next = await run("Creating", () => sh.createWorkbook(title, template, lang, csrf));
    if (next) { setNewTitle(""); openWorkbook(next.wb_id); }
  };
  const fromStorage = (item: office.Item) => {
    setPicking(false);
    void run("Opening", async () => {
      const made = await office.openIn(item.id, "sheets", csrf);
      openWorkbook(made.id);
      setReport(made.report ?? null);
    });
  };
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
          <select aria-label="Spreadsheet" className={cn(field, "max-w-56")} value={wb?.wb_id ?? ""} onChange={(e) => openWorkbook(e.target.value)}>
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
                  if (next) { openWorkbook(next.wb_id); setReport(next.report ?? []); }
                });
              }} />
          </label>
          <button className={cn(field, "hover:border-accent")} onClick={() => setPicking(true)}>From Storage…</button>
          <span className="flex-1" />
          {busy && <span className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />{busy}</span>}
          {wb && sheet && (
            <>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => {
                if (window.confirm(`Move "${wb.title}" to the trash?`)) void run("Deleting", async () => { await sh.trashWorkbook(wb.wb_id, csrf); openWorkbook(null); });
              }}><Trash2 className="mr-1 h-3.5 w-3.5" />Delete</Button>
              {(["xlsx", "csv"] as const).map((format) => (
                <Button key={format} size="sm" variant={format === "xlsx" ? "accent" : "ghost"} className="h-7 px-2 text-xs"
                  onClick={() => void run("Exporting", async () => { await queue.current; await office.saveAs(sh.exportPath(wb.wb_id, format, sheet.sheet_id), `${wb.title}.${format}`); })}>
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
              <select aria-label="Number format" className={field} value={cell?.style?.format ?? "general"} onChange={(e) => style({ format: e.target.value })}>
                <option value="general">General</option><option value="number">1,234.00</option><option value="integer">1,234</option>
                <option value="currency">Currency €</option><option value="percent">Percent</option><option value="date">Date</option>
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
              <input aria-label="Formula bar" className={cn(field, "flex-1 font-mono")}
                value={edit ? edit.text : sh.inputOf(cell)}
                onFocus={() => setEdit({ text: edit?.text ?? sh.inputOf(cell), bar: true })}
                onChange={(e) => setEdit({ text: e.target.value, bar: true })}
                onBlur={() => edit?.bar && commit()}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); commit(1, 0); } if (e.key === "Escape") { setEdit(null); grid.current?.focus(); } }} />
            </div>

            <div ref={grid} tabIndex={0} aria-label="Grid" className="min-h-0 flex-1 overflow-auto bg-white text-gray-900 outline-none"
              onKeyDown={onKey} onCopy={(e) => onCopy(e, false)} onCut={(e) => onCopy(e, true)} onPaste={onPaste}
              onPointerUp={() => { dragging.current = false; }} onPointerLeave={() => { dragging.current = false; }}>
              <table className="border-collapse text-xs" style={{ tableLayout: "fixed", width: "max-content" }}>
                <thead>
                  <tr>
                    <th className="sticky left-0 top-0 z-30 w-10 border border-gray-300 bg-gray-100" />
                    {Array.from({ length: cols }, (_, j) => {
                      const col = sh.colName(j + 1);
                      return (
                        <th key={col} className={cn("sticky top-0 z-20 border border-gray-300 bg-gray-100 font-medium", j + 1 >= c1 && j + 1 <= c2 && "bg-amber-100")}
                          style={{ width: sheet.widths[col] ?? 96, minWidth: sheet.widths[col] ?? 96 }}
                          onClick={() => { setAnchor([1, j + 1]); setFocus([Math.max(used.rows, 1), j + 1]); }}
                          onDoubleClick={() => {
                            const width = Number(window.prompt(`Width of column ${col} in pixels`, String(sheet.widths[col] ?? 96)));
                            if (width >= 30 && width <= 600) on({ op: "set_width", column: col, width });
                          }}>{col}</th>
                      );
                    })}
                  </tr>
                </thead>
                <tbody>
                  {Array.from({ length: rows }, (_, i) => {
                    const row = i + 1;
                    const frozen = row <= sheet.freeze;
                    return (
                      <tr key={row} style={frozen ? { position: "sticky", top: 22 + i * 24, zIndex: 10, background: "#fff" } : undefined}>
                        <th className={cn("sticky left-0 z-10 border border-gray-300 bg-gray-100 font-medium", row >= r1 && row <= r2 && "bg-amber-100")}
                          onClick={() => { setAnchor([row, 1]); setFocus([row, Math.max(used.cols, 1)]); }}>{row}</th>
                        {Array.from({ length: cols }, (_, j) => {
                          const col = j + 1;
                          const name = sh.cellName(row, col);
                          const c = sheet.cells[name];
                          const selected = row >= r1 && row <= r2 && col >= c1 && col <= c2;
                          const active = row === focus[0] && col === focus[1];
                          return (
                            <td key={name} data-cell={name} aria-selected={selected}
                              className={cn("h-6 max-w-0 overflow-hidden whitespace-nowrap border border-gray-200 px-1",
                                selected && "bg-amber-50", active && "outline outline-2 -outline-offset-2 outline-amber-500", c?.error && "text-red-600")}
                              style={{ fontWeight: c?.style?.bold ? 700 : undefined, fontStyle: c?.style?.italic ? "italic" : undefined,
                                color: c?.style?.color, background: selected && !active ? undefined : c?.style?.fill,
                                textAlign: c?.style?.align ?? (c?.number ? "right" : "left") }}
                              onPointerDown={(e) => { select([row, col], e.shiftKey); dragging.current = true; }}
                              onPointerEnter={() => dragging.current && setFocus([row, col])}
                              onDoubleClick={() => setEdit({ text: sh.inputOf(c), bar: false })}>
                              {active && edit && !edit.bar ? (
                                <input autoFocus aria-label="Cell editor" value={edit.text} className="w-full bg-white font-mono outline-none"
                                  onChange={(e) => setEdit({ text: e.target.value, bar: false })}
                                  onFocus={(e) => e.target.setSelectionRange(e.target.value.length, e.target.value.length)}
                                  onBlur={() => commit()} onPointerDown={(e) => e.stopPropagation()}
                                  onKeyDown={(e) => {
                                    e.stopPropagation();
                                    if (e.key === "Enter") { e.preventDefault(); commit(1, 0); }
                                    else if (e.key === "Tab") { e.preventDefault(); commit(0, e.shiftKey ? -1 : 1); }
                                    else if (e.key === "Escape") { setEdit(null); grid.current?.focus(); }
                                  }} />
                              ) : c?.text ?? ""}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              {used.rows > MAX_ROWS_SHOWN && <p className="p-2 text-xs text-gray-500">The grid shows the first {MAX_ROWS_SHOWN} rows; the file keeps all of them.</p>}
              {sheet.charts.length > 0 && (
                <section aria-label="Charts" className="flex flex-wrap gap-3 p-3">
                  {sheet.charts.map((chart) => (
                    <figure key={chart.chart_id} className="w-full max-w-md rounded border border-gray-300 p-2">
                      <img src={sh.chartUrl(wb.wb_id, chart.chart_id, wb.version)} alt={chart.title || `${chart.type} chart of ${chart.range}`} className="w-full" />
                      <figcaption className="flex items-center gap-2 text-[11px] text-gray-600">
                        <input aria-label="Chart title" defaultValue={chart.title} placeholder="Chart title" className="min-w-0 flex-1 rounded border border-gray-300 px-1"
                          onBlur={(e) => e.target.value !== chart.title && void apply({ op: "update_chart", chart_id: chart.chart_id, title: e.target.value })} />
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
                  onClick={() => { if (edit) commit(); setSheetId(s.sheet_id); setAnchor([1, 1]); setFocus([1, 1]); }}
                  onDoubleClick={() => {
                    const name = window.prompt("Sheet name", s.name)?.trim();
                    if (name && name !== s.name) void apply({ op: "rename_sheet", sheet: s.sheet_id, name });
                  }}>{s.name}</button>
              ))}
              <button className={icon} aria-label="Add sheet" onClick={() => void apply({ op: "add_sheet" })}><Plus className="h-3 w-3" /></button>
              {wb.sheets.length > 1 && (
                <button className={icon} aria-label="Delete sheet" onClick={() => {
                  if (window.confirm(`Delete the sheet "${sheet.name}"?`)) { setSheetId(null); on({ op: "delete_sheet" }); }
                }}><Trash2 className="h-3 w-3" /></button>
              )}
              {wb.warnings.length > 0 && <span className="truncate text-[11px] text-destructive">{wb.warnings[0]}</span>}
              <span className="ml-auto text-[11px] text-muted-foreground">
                {r1 === r2 && c1 === c2 ? "Type to edit · =SUM(A1:A5) for formulas" : (() => {
                  const numbers: number[] = [];
                  for (let r = r1; r <= r2; r += 1) for (let c = c1; c <= c2; c += 1) {
                    const x = sheet.cells[sh.cellName(r, c)];
                    if (x?.number) numbers.push(Number(String(x.v ?? x.text).replace(/[^0-9.\-]/g, "")));
                  }
                  return numbers.length ? `Count ${numbers.length} · Sum ${Math.round(numbers.reduce((a, b) => a + b, 0) * 100) / 100}` : "";
                })()}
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
