/**
 * The cells of one sheet. Only the rows in view are in the page, and a row is drawn again only when one of its cells
 * or its selection changed, so a sheet of ten thousand rows scrolls and types like a small one.
 */
import * as React from "react";
import * as sh from "@/lib/api/sheets";
import { cn } from "@/lib/utils";

export type Pos = [number, number];
const ROW_H = 24;
const HEAD_H = 22;
const EXTRA = 12; // rows drawn above and below the view
const NO_CELLS: (sh.Cell | undefined)[] = [];

interface RowProps {
  row: number;
  cols: number;
  cells: (sh.Cell | undefined)[];
  /** Selected columns of this row, or null. */
  from: number;
  to: number;
  /** The active column of this row, or 0. */
  active: number;
  top?: number;
  editor: React.ReactNode;
}

const Row = React.memo(function Row({ row, cols, cells, from, to, active, top, editor }: RowProps) {
  const inside = from > 0;
  return (
    <tr style={{ height: ROW_H, ...(top !== undefined ? { position: "sticky", top, zIndex: 10, background: "#fff" } : {}) }}>
      <th data-row={row} className={cn("sticky left-0 z-10 border border-gray-300 bg-gray-100 font-medium", inside && "bg-amber-100")}>{row}</th>
      {Array.from({ length: cols }, (_, j) => {
        const col = j + 1;
        const c = cells[col];
        const selected = inside && col >= from && col <= to;
        const current = col === active;
        return (
          <td key={col} data-cell={sh.cellName(row, col)} aria-selected={selected}
            className={cn("max-w-0 overflow-hidden whitespace-nowrap border border-gray-200 px-1 py-0",
              selected && "bg-amber-50", current && "outline outline-2 -outline-offset-2 outline-amber-500", c?.error && "text-red-600")}
            style={{ height: ROW_H, fontWeight: c?.style?.bold ? 700 : undefined, fontStyle: c?.style?.italic ? "italic" : undefined,
              color: c?.style?.color, background: selected && !current ? undefined : c?.style?.fill,
              textAlign: c?.style?.align ?? (c?.number !== undefined ? "right" : "left") }}>
            {current && editor ? editor : (c?.text ?? "").split("\n", 1)[0]}
          </td>
        );
      })}
    </tr>
  );
}, (a, b) => a.row === b.row && a.cols === b.cols && a.from === b.from && a.to === b.to && a.active === b.active
  && a.top === b.top && a.editor === b.editor
  && (a.cells === b.cells || (a.cells.length === b.cells.length && a.cells.every((c, i) => c === b.cells[i]))));

export function SheetGrid({ sheet, rows, cols, box, focus, editor, scroller, onSelect, onDrag, onEdit, onColumn, onRow, onWidth }: {
  sheet: sh.Sheet;
  rows: number;
  cols: number;
  /** Selected area: first row, first column, last row, last column. */
  box: [number, number, number, number];
  focus: Pos;
  editor: React.ReactNode;
  scroller: React.RefObject<HTMLElement>;
  onSelect: (pos: Pos, extend: boolean) => void;
  onDrag: (pos: Pos) => void;
  onEdit: (pos: Pos) => void;
  onColumn: (col: number) => void;
  onRow: (row: number) => void;
  onWidth: (col: string) => void;
}) {
  const [r1, c1, r2, c2] = box;
  const [view, setView] = React.useState<[number, number]>([0, 60]);
  const byRow = React.useMemo(() => {
    const out = new Map<number, (sh.Cell | undefined)[]>();
    for (const [name, cell] of Object.entries(sheet.cells)) {
      const [r, c] = sh.splitCell(name);
      let list = out.get(r);
      if (!list) out.set(r, list = []);
      list[c] = cell;
    }
    // holes become undefined, so two rows can be compared cell by cell
    for (const [r, list] of out) out.set(r, Array.from(list));
    return out;
  }, [sheet.cells]);

  React.useEffect(() => {
    const el = scroller.current;
    if (!el) return undefined;
    const look = () => {
      const first = Math.floor(el.scrollTop / ROW_H);
      const next: [number, number] = [first, first + Math.ceil((el.clientHeight || 900) / ROW_H)];
      setView((v) => (Math.abs(v[0] - next[0]) < EXTRA / 2 && Math.abs(v[1] - next[1]) < EXTRA / 2 ? v : next));
    };
    look();
    el.addEventListener("scroll", look, { passive: true });
    const size = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(look);
    size?.observe(el);
    return () => { el.removeEventListener("scroll", look); size?.disconnect(); };
  }, [scroller]);

  const frozen = Math.min(sheet.freeze, rows);
  const from = Math.max(frozen + 1, view[0] - EXTRA);
  const to = Math.min(rows, view[1] + EXTRA);
  const cellAt = (e: React.SyntheticEvent): Pos | null => {
    const name = (e.target as Element).closest?.("[data-cell]")?.getAttribute("data-cell");
    return name ? sh.splitCell(name) : null;
  };
  const dragging = React.useRef(false);
  const line = (row: number) => {
    const inside = row >= r1 && row <= r2;
    return <Row key={row} row={row} cols={cols} cells={byRow.get(row) ?? NO_CELLS} from={inside ? c1 : 0} to={inside ? c2 : 0}
      active={row === focus[0] ? focus[1] : 0} top={row <= frozen ? HEAD_H + (row - 1) * ROW_H : undefined}
      editor={row === focus[0] ? editor : null} />;
  };
  const gap = (count: number, key: string) => count > 0 && <tr key={key} aria-hidden style={{ height: count * ROW_H }}><td colSpan={cols + 1} /></tr>;

  return (
    <table className="border-collapse text-xs" style={{ tableLayout: "fixed", width: "max-content" }}
      onPointerDown={(e) => {
        const pos = cellAt(e);
        if (!pos || (e.target as Element).closest("input")) return;
        onSelect(pos, e.shiftKey);
        dragging.current = true;
        window.addEventListener("pointerup", () => { dragging.current = false; }, { once: true });
      }}
      onPointerOver={(e) => {
        const pos = dragging.current ? cellAt(e) : null;
        if (pos) onDrag(pos);
      }}
      onDoubleClick={(e) => {
        const pos = cellAt(e);
        if (pos && !(e.target as Element).closest("input")) onEdit(pos);
      }}
      onClick={(e) => {
        const row = (e.target as Element).closest?.("[data-row]")?.getAttribute("data-row");
        if (row) onRow(Number(row));
      }}>
      <thead>
        <tr style={{ height: HEAD_H }}>
          <th className="sticky left-0 top-0 z-30 w-10 border border-gray-300 bg-gray-100" style={{ height: HEAD_H }} />
          {Array.from({ length: cols }, (_, j) => {
            const col = sh.colName(j + 1);
            const width = sheet.widths[col] ?? 96;
            return (
              <th key={col} title="Double-click to set the width"
                className={cn("sticky top-0 z-20 border border-gray-300 bg-gray-100 font-medium", j + 1 >= c1 && j + 1 <= c2 && "bg-amber-100")}
                style={{ width, minWidth: width, height: HEAD_H }} onClick={() => onColumn(j + 1)} onDoubleClick={() => onWidth(col)}>{col}</th>
            );
          })}
        </tr>
      </thead>
      <tbody>
        {Array.from({ length: frozen }, (_, i) => line(i + 1))}
        {gap(from - frozen - 1, "above")}
        {Array.from({ length: Math.max(to - from + 1, 0) }, (_, i) => line(from + i))}
        {gap(rows - to, "below")}
      </tbody>
    </table>
  );
}

/** Scrolls so that a cell is fully visible, below the header and the frozen rows, right of the row numbers. */
export function reveal(el: HTMLElement | null, sheet: sh.Sheet, [row, col]: Pos): void {
  if (!el) return;
  const top = HEAD_H + (row - 1) * ROW_H;
  const cover = HEAD_H + sheet.freeze * ROW_H;
  if (row > sheet.freeze) {
    if (top < el.scrollTop + cover) el.scrollTop = top - cover;
    else if (top + ROW_H > el.scrollTop + el.clientHeight - 16) el.scrollTop = top + ROW_H - el.clientHeight + 16;
  }
  const widthOf = (c: number) => sheet.widths[sh.colName(c)] ?? 96;
  let left = 40;
  for (let c = 1; c < col; c += 1) left += widthOf(c);
  if (left < el.scrollLeft + 40) el.scrollLeft = left - 40;
  else if (left + widthOf(col) > el.scrollLeft + el.clientWidth - 16) el.scrollLeft = left + widthOf(col) - el.clientWidth + 16;
}
