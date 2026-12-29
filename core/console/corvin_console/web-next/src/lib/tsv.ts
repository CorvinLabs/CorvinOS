/** The table text spreadsheets put on the clipboard: tabs between cells, quotes around cells with breaks or tabs. */

export const toTsv = (rows: string[][]): string =>
  rows.map((row) => row.map((c) => (/[\t\n\r"]/.test(c) ? `"${c.replace(/"/g, '""')}"` : c)).join("\t")).join("\n");

export function fromTsv(text: string): string[][] {
  const rows: string[][] = [[]];
  const src = text.replace(/\r\n?/g, "\n");
  let i = 0;
  while (i <= src.length) {
    let cell = "";
    const end = src[i] === '"' ? closing(src, i) : -1;
    if (end > 0) {
      cell = src.slice(i + 1, end).replace(/""/g, '"');
      i = end + 1;
    } else {
      while (i < src.length && src[i] !== "\t" && src[i] !== "\n") cell += src[i++];
    }
    rows[rows.length - 1].push(cell);
    if (i >= src.length) break;
    if (src[i] === "\n") {
      if (i === src.length - 1) break; // the last line's own end
      rows.push([]);
    }
    i += 1;
  }
  return rows;
}

/** The quote that ends a quoted cell, when a tab, a line end or the end follows it; else the quote is plain text. */
function closing(src: string, start: number): number {
  let i = start + 1;
  while (i < src.length) {
    if (src[i] === '"') {
      if (src[i + 1] === '"') { i += 2; continue; }
      return i + 1 === src.length || src[i + 1] === "\t" || src[i + 1] === "\n" ? i : -1;
    }
    i += 1;
  }
  return -1;
}
