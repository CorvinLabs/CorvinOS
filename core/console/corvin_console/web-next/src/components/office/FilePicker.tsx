/** "From Storage…": pick any file of the office suite, and for a spreadsheet the range or chart to take. */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import * as office from "@/lib/api/office";
import { cn } from "@/lib/utils";

export interface Picked {
  item: office.Item;
  sheet?: string;
  range?: string;
  chartId?: string;
  asPicture?: boolean;
}
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";

export function FilePicker({ title, accept, ranges, onPick, onClose }: {
  title: string;
  accept: (item: office.Item) => boolean;
  /** Ask which range or chart of a spreadsheet (insert), instead of taking the whole file. */
  ranges?: boolean;
  onPick: (picked: Picked) => void;
  onClose: () => void;
}) {
  const [q, setQ] = React.useState("");
  const [chosen, setChosen] = React.useState<office.Item | null>(null);
  const [sheet, setSheet] = React.useState("");
  const [range, setRange] = React.useState("");
  const [what, setWhat] = React.useState("table");
  const list = useQuery({ queryKey: ["office", "picker", q], queryFn: () => office.list({ view: "all", q }) });
  const parts = useQuery({
    queryKey: ["office", "parts", chosen?.id], queryFn: () => office.parts(chosen!.id),
    enabled: !!ranges && chosen?.kind === "wb",
  });
  const items = (list.data?.items ?? []).filter(accept);
  const charts = parts.data?.sheets.flatMap((s) => s.charts.map((c) => ({ ...c, sheet: s.name }))) ?? [];

  const take = () => {
    if (!chosen) return;
    if (ranges && chosen.kind === "wb") {
      if (what === "table" || what === "picture") {
        onPick({ item: chosen, sheet: sheet || undefined, range: range.trim() || undefined, asPicture: what === "picture" });
      } else onPick({ item: chosen, chartId: what });
    } else onPick({ item: chosen });
  };

  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/60 p-4" onKeyDown={(e) => e.key === "Escape" && onClose()}>
      <div role="dialog" aria-label={title} className="flex max-h-full w-full max-w-lg flex-col gap-2 rounded-lg border border-border bg-background p-4 shadow-xl">
        <h2 className="text-sm font-semibold">{title}</h2>
        <input autoFocus aria-label="Search files" placeholder="Search…" className={field} value={q} onChange={(e) => setQ(e.target.value)} />
        <ul className="min-h-24 flex-1 overflow-auto rounded-md border border-border">
          {!items.length && <li className="p-3 text-xs text-muted-foreground">{list.isLoading ? "Loading…" : "No matching file in the storage."}</li>}
          {items.map((i) => (
            <li key={i.id}>
              <button aria-pressed={chosen?.id === i.id} onClick={() => { setChosen(i); setWhat("table"); setSheet(""); }}
                onDoubleClick={() => { if (!(ranges && i.kind === "wb")) onPick({ item: i }); }}
                className={cn("flex w-full justify-between gap-3 px-3 py-1.5 text-left text-xs hover:bg-muted", chosen?.id === i.id && "bg-muted")}>
                <span className="truncate">{i.name}</span>
                <span className="shrink-0 text-muted-foreground">{office.KIND_LABEL[i.kind]} · .{i.extension}</span>
              </button>
            </li>
          ))}
        </ul>
        {ranges && chosen?.kind === "wb" && (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <select aria-label="What to insert" className={field} value={what} onChange={(e) => setWhat(e.target.value)}>
              <option value="table">Range as table</option>
              <option value="picture">Range as picture</option>
              {charts.map((c) => <option key={c.chart_id} value={c.chart_id}>Chart: {c.title} ({c.sheet})</option>)}
            </select>
            {(what === "table" || what === "picture") && (
              <>
                <select aria-label="Sheet" className={field} value={sheet} onChange={(e) => setSheet(e.target.value)}>
                  {parts.data?.sheets.map((s) => <option key={s.sheet_id} value={s.sheet_id}>{s.name}</option>)}
                </select>
                <input aria-label="Range" placeholder="Range, e.g. A1:D5 (empty: all)" className={cn(field, "w-56")} value={range} onChange={(e) => setRange(e.target.value)} />
              </>
            )}
          </div>
        )}
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={onClose}>Cancel</Button>
          <Button size="sm" variant="accent" className="h-7 px-2 text-xs" disabled={!chosen} onClick={take}>Choose</Button>
        </div>
      </div>
    </div>
  );
}
