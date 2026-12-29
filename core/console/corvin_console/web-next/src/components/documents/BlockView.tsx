/** One block of a document on the page: shown as it will look, edited in place when clicked. */
import * as React from "react";
import * as docs from "@/lib/api/documents";
import { Inline } from "./Inline";

const HEADING_SIZE = { 1: 17, 2: 14, 3: 12 } as const;
const control = "rounded border border-gray-300 bg-white px-1.5 py-0.5 text-gray-800";

export interface PageStyle {
  accent: string;
  ink: string;
}

/** A textarea as tall as its text, so editing does not move the page around. */
export const Editor = React.forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(
  function Editor({ value, style, ...props }, ref) {
    const own = React.useRef<HTMLTextAreaElement>(null);
    React.useImperativeHandle(ref, () => own.current!);
    React.useLayoutEffect(() => {
      const el = own.current;
      if (!el) return;
      el.style.height = "0";
      el.style.height = `${el.scrollHeight}px`;
    }, [value]);
    return (
      <textarea ref={own} value={value} rows={1} autoFocus
        className="w-full resize-none overflow-hidden rounded-sm border-0 bg-amber-50 p-0 outline-none ring-1 ring-amber-400"
        style={{ font: "inherit", color: "inherit", textAlign: "inherit", ...style }} {...props} />
    );
  });

export function textStyle(block: docs.Block, look: PageStyle): React.CSSProperties {
  if (block.type === "heading") {
    const level = block.level ?? 1;
    return {
      fontSize: `${HEADING_SIZE[level]}pt`, fontWeight: 700, lineHeight: 1.25, textAlign: block.align,
      color: level === 3 ? look.ink : look.accent, marginTop: level === 1 ? "10pt" : "7pt",
    };
  }
  if (block.type === "code") {
    return { fontFamily: "monospace", fontSize: "9pt", background: "#f2f2f2", padding: "4pt 8pt", whiteSpace: "pre-wrap" };
  }
  if (block.style === "quote") return { fontStyle: "italic", textAlign: block.align ?? "center", padding: "0 24pt" };
  return { textAlign: block.align };
}

export function ListView({ block }: { block: docs.Block }) {
  let number = 0;
  let sub = 0;
  return (
    <div>
      {(block.items ?? []).map((item, i) => {
        const nested = item.startsWith("  ");
        if (nested) sub += 1;
        else { number += 1; sub = 0; }
        const mark = block.ordered ? `${nested ? String.fromCharCode(96 + ((sub - 1) % 26) + 1) : number}.` : nested ? "◦" : "•";
        return (
          <div key={i} className="flex gap-2" style={{ paddingLeft: nested ? "36pt" : "14pt" }}>
            <span className="shrink-0" style={{ minWidth: "12pt" }}>{mark}</span>
            <span><Inline text={item.trim()} /></span>
          </div>
        );
      })}
    </div>
  );
}

/** `mine` on top of `theirs`: cells typed here win, everything else follows the server. */
export function mergeRows(base: string[][], mine: string[][], theirs: string[][]): string[][] {
  if (JSON.stringify(base) === JSON.stringify(mine)) return theirs;
  if (mine.length !== base.length || mine[0].length !== base[0].length) return mine; // the shape was changed here
  return theirs.map((row, i) => row.map((c, j) => (mine[i]?.[j] !== undefined && mine[i][j] !== base[i]?.[j] ? mine[i][j] : c)));
}

export function TableEditor({ block, onChange }: { block: docs.Block; onChange: (fields: Record<string, unknown>) => void }) {
  const [held, setHeld] = React.useState({ rows: block.rows ?? [[""]], base: block.rows ?? [[""]] });
  // The agent changed the table meanwhile: its cells come in, the ones typed here stay.
  if (block.rows && block.rows !== held.base) setHeld({ rows: mergeRows(held.base, held.rows, block.rows), base: block.rows });
  const rows = held.rows;
  const setRows = (next: string[][]) => setHeld((h) => ({ ...h, rows: next }));
  const push = (next: string[][]) => { setRows(next); onChange({ rows: next }); };
  return (
    <div onBlur={(e) => !e.currentTarget.contains(e.relatedTarget) && JSON.stringify(rows) !== JSON.stringify(block.rows) && onChange({ rows })}>
      <table className="w-full table-fixed border-collapse">
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {row.map((cell, j) => (
                <td key={j} className="border border-gray-400 p-0">
                  <input aria-label={`Cell ${i + 1}, ${j + 1}`} autoFocus={i === 0 && j === 0} value={cell}
                    className="w-full bg-amber-50 px-1 py-0.5 outline-none" style={{ fontWeight: i === 0 && block.header ? 700 : undefined }}
                    onChange={(e) => setRows(rows.map((r, a) => r.map((c, b) => (a === i && b === j ? e.target.value : c))))} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-1 flex flex-wrap gap-1 text-[10px]">
        <button className={control} onClick={() => push([...rows, rows[0].map(() => "")])}>Add row</button>
        <button className={control} onClick={() => push(rows.map((r) => [...r, ""]))} disabled={rows[0].length >= 20}>Add column</button>
        <button className={control} onClick={() => push(rows.slice(0, -1))} disabled={rows.length < 2}>Remove last row</button>
        <button className={control} onClick={() => push(rows.map((r) => r.slice(0, -1)))} disabled={rows[0].length < 2}>Remove last column</button>
        <label className={control}>
          <input type="checkbox" checked={!!block.header} onChange={(e) => onChange({ rows, header: e.target.checked })} /> Header row
        </label>
      </div>
    </div>
  );
}

export function BlockView({ block, docId, blocks, look }: {
  block: docs.Block; docId: string; blocks: docs.Block[]; look: PageStyle;
}) {
  switch (block.type) {
    case "heading":
      return <div style={textStyle(block, look)}>{block.text ? <Inline text={block.text} /> : " "}</div>;
    case "paragraph":
      return <div className="whitespace-pre-wrap" style={textStyle(block, look)}>{block.text ? <Inline text={block.text} /> : " "}</div>;
    case "code":
      return <div style={textStyle(block, look)}>{block.text || " "}</div>;
    case "list":
      return <ListView block={block} />;
    case "table":
      return (
        <table className="w-full table-fixed border-collapse">
          <tbody>
            {(block.rows ?? []).map((row, i) => (
              <tr key={i} style={i === 0 && block.header ? { fontWeight: 700, background: `${look.accent}26` } : undefined}>
                {row.map((cell, j) => <td key={j} className="border border-gray-400 px-1 align-top"><Inline text={cell} /></td>)}
              </tr>
            ))}
          </tbody>
        </table>
      );
    case "image":
    case "drawing": {
      const align = block.align ?? "center";
      return (
        <figure style={{ textAlign: align === "justify" ? "left" : align }}>
          <img src={docs.assetUrl(docId, block.asset!)} alt={block.caption || block.type} data-testid={`block-${block.type}-picture`}
            style={{ width: `${block.width_mm}mm`, maxWidth: "100%", display: "inline-block" }} />
          {block.caption && <figcaption style={{ fontSize: "9pt", color: look.accent }}><Inline text={block.caption} /></figcaption>}
        </figure>
      );
    }
    case "page_break":
      return <div className="border-t-2 border-dashed border-gray-300 text-center text-[10px] text-gray-400">Page break</div>;
    case "toc": {
      const headings = blocks.filter((b) => b.type === "heading" && b.text?.trim());
      return (
        <div data-testid="toc">
          {headings.length ? headings.map((h) => (
            <div key={h.block_id} style={{ paddingLeft: `${((h.level ?? 1) - 1) * 14}pt` }}><Inline text={h.text!} /></div>
          )) : <span className="text-gray-400">Table of contents (no headings yet)</span>}
        </div>
      );
    }
  }
}
