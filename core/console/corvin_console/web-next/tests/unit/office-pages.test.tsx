/** The office pages' findings of the review of 2026-12-29: nothing typed may be lost, scrambled or land elsewhere. */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ session: { csrf_token: "c" } }) }));
vi.mock("@/components/chat/PanelChat", () => ({
  PanelChat: () => <textarea aria-label="Chat message" />, readPref: () => null, storePref: () => undefined,
}));
vi.mock("@/components/layout", () => ({ isEmbedded: () => true }));

import { Inline } from "@/components/documents/Inline";
import { mergeRows } from "@/components/documents/BlockView";
import { LiveInput } from "@/components/office/LiveInput";
import type { Block } from "@/lib/api/documents";
import type { Cell, Workbook } from "@/lib/api/sheets";
import { askConfirm, askText } from "@/lib/dialogs";
import { fromTsv, toTsv } from "@/lib/tsv";
import { newer } from "@/lib/use-office-file";
import { withPending } from "@/pages/documents";
import { SheetsPage } from "@/pages/sheets";

const html = (text: string) => renderToStaticMarkup(<Inline text={text} />);

describe("inline markup (the same rules as inline.py of the Documents plugin)", () => {
  it.each(["5*3*2 = 30", "Name: ____________ Date: ____", "snake_case_name and a_b", "2 * 3 * 4", "a ~~ b", "[x](y)"])(
    "leaves %s as it is", (text) => expect(html(text)).toBe(text));
  it("formats, nests and escapes", () => {
    expect(html("a **b** *c* ***d*** __e__ ~~f~~")).toBe("a <strong>b</strong> <em>c</em> <strong><em>d</em></strong> <u>e</u> <s>f</s>");
    expect(html(String.raw`\*\*no\*\* \_\_init\_\_`)).toBe("**no** __init__");
    expect(html("[Wiki](https://x.org/Berlin_(city))!")).toContain('title="https://x.org/Berlin_(city)"');
  });
});

describe("clipboard table text", () => {
  it("survives breaks, tabs and quotes in cells", () => {
    const rows = [["a\nb", 'say "hi"', "x\ty"], ["", "2", ""]];
    expect(fromTsv(toTsv(rows))).toEqual(rows);
  });
  it("reads what other programs write", () => {
    expect(fromTsv("a\tb\r\nc\td\r\n")).toEqual([["a", "b"], ["c", "d"]]);
    expect(fromTsv('5" pipe\tx')).toEqual([['5" pipe', "x"]]);
    expect(fromTsv('"5" pipe\tx')).toEqual([['"5" pipe', "x"]]);
  });
});

describe("unconfirmed document changes", () => {
  const block = (id: string, text = id): Block => ({ block_id: id, type: "paragraph", text, added_by: "user" });
  it("keeps the order of fast typing, whatever the server has seen so far", () => {
    const pending = ["b", "c", "d"].map((id, i) => ({ key: id, id, kind: "add" as const, after: ["a", "b", "c"][i], block: block(id) }));
    const ids = (blocks: Block[]) => withPending(blocks, pending).map((b) => b.block_id);
    expect(ids([block("a"), block("z")])).toEqual(["a", "b", "c", "d", "z"]);
    expect(ids([block("a"), block("b"), block("z")])).toEqual(["a", "b", "c", "d", "z"]);
  });
  it("never goes back to an older answer", () => {
    expect(newer({ version: 3 }, { version: 2 })).toEqual({ version: 3 });
    expect(newer(undefined, { version: 2 })).toEqual({ version: 2 });
  });
  it("puts the agent's cells and the typed ones together", () => {
    expect(mergeRows([["a", "b"]], [["mine", "b"]], [["a", "theirs"], ["new", ""]])).toEqual([["mine", "theirs"], ["new", ""]]);
  });
});

describe("LiveInput", () => {
  it("keeps typing through a server change, saves once, keeps a text that failed, saves when it disappears", async () => {
    const save = vi.fn().mockResolvedValue(undefined);
    const view = render(<LiveInput aria-label="f" value="one" onSave={save} />);
    const input = screen.getByLabelText<HTMLInputElement>("f");
    act(() => input.focus());
    fireEvent.change(input, { target: { value: "typed" } });
    view.rerender(<LiveInput aria-label="f" value="two" onSave={save} />);
    expect(input.value).toBe("typed");
    await act(async () => { fireEvent.blur(input); });
    expect(save).toHaveBeenCalledTimes(1);
    expect(input.value).toBe("typed");
    view.unmount();
    expect(save).toHaveBeenLastCalledWith("typed");
  });
});

describe("questions inside the page", () => {
  it("answers with the text, with null on cancel, and splits the explanation off", async () => {
    const text = askText("Name", "old");
    const field = screen.getByLabelText<HTMLInputElement>("Name", { selector: "input" });
    field.value = "  new ";
    fireEvent.submit(field.form!);
    await expect(text).resolves.toBe("new");
    const sure = askConfirm('Delete "a? b"? It can be restored.', { ok: "Delete" });
    expect(screen.getByText("It can be restored.")).toBeTruthy();
    fireEvent.click(screen.getByText("Cancel"));
    await expect(sure).resolves.toBe(false);
    expect(document.querySelector("dialog")).toBeNull();
  });
});

describe("Sheets page", () => {
  let book: Workbook;
  let ops: Record<string, unknown>[];
  let refuse = false;
  const cells = (values: Record<string, Cell>) => { book = { ...book, version: book.version + 1, sheets: [{ ...book.sheets[0], cells: values }] }; };

  beforeEach(() => {
    ops = [];
    refuse = false;
    book = { wb_id: "w1", title: "B", version: 1, warnings: [], can_undo: true, can_redo: false, sheets: [
      { sheet_id: "s1", name: "S", widths: {}, freeze: 0, cells: { A1: { v: 1, text: "1", number: 1 }, A2: { v: 0.123456, text: "0.12", number: 0.123456 }, A3: { v: 0, text: "0", number: 0 } },
        charts: [{ chart_id: "c", type: "bar", range: "A1:B3", title: "T" }] }] };
    vi.stubGlobal("ResizeObserver", undefined);
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
      if (String(url).endsWith("/sheets")) return answer({ workbooks: [{ wb_id: "w1", title: "B" }], templates: [] });
      if (init?.method === "POST") {
        if (refuse) return answer({ detail: "no" }, 400);
        ops.push(...(JSON.parse(String(init.body)) as { ops: Record<string, unknown>[] }).ops);
        book = { ...book, version: book.version + 1 };
      }
      return answer(book);
    }));
  });
  afterEach(() => vi.unstubAllGlobals());

  const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const open = async () => {
    const qc = client();
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={["/app/sheets?wb=w1"]}><SheetsPage /></MemoryRouter></QueryClientProvider>);
    await waitFor(() => expect(document.querySelector('[data-cell="A1"]')).toBeTruthy());
    return { qc, grid: screen.getByLabelText("Grid"), cell: (name: string) => document.querySelector(`[data-cell="${name}"]`)! };
  };
  const type = (grid: HTMLElement, text: string) => {
    fireEvent.keyDown(grid, { key: text[0] });
    const editor = screen.getByLabelText<HTMLInputElement>("Cell editor");
    fireEvent.change(editor, { target: { value: text } });
    return editor;
  };

  it("does not take the keyboard back when somebody goes on in the chat", async () => {
    const { grid } = await open();
    act(() => grid.focus());
    const editor = type(grid, "42");
    const chat = screen.queryByLabelText<HTMLElement>("Chat message") ?? screen.getByLabelText<HTMLElement>("New spreadsheet title");
    await act(async () => { chat.focus(); });
    expect(editor.isConnected).toBe(false);
    expect(document.activeElement).toBe(chat);
    await waitFor(() => expect(ops).toEqual([{ op: "set_cells", sheet: "s1", cells: { A1: "42" } }]));
  });

  it("keys in a chart title never reach the cells", async () => {
    await open();
    fireEvent.keyDown(screen.getByLabelText("Chart title"), { key: "Backspace" });
    fireEvent.keyDown(screen.getByLabelText("Chart title"), { key: "x" });
    expect(ops).toEqual([]);
    expect(screen.queryByLabelText("Cell editor")).toBeNull();
  });

  it("keeps a text the server refused, and asks before writing over somebody else's change", async () => {
    const { grid, qc } = await open();
    refuse = true;
    fireEvent.keyDown(type(grid, "x"), { key: "Enter" });
    await waitFor(() => expect(screen.getByLabelText<HTMLInputElement>("Cell editor").value).toBe("x"));
    refuse = false;
    cells({ A1: { v: "agent", text: "agent" } });
    await act(async () => { await qc.invalidateQueries(); });
    await waitFor(() => expect(qc.getQueryData<Workbook>(["sheets", "wb", "w1"])?.sheets[0].cells.A1.v).toBe("agent"));
    fireEvent.keyDown(screen.getByLabelText("Cell editor"), { key: "Enter" });
    expect(screen.getByRole("alert").textContent).toContain("agent");
    expect(ops).toEqual([]);
    fireEvent.keyDown(screen.getByLabelText("Cell editor"), { key: "Enter" });
    await waitFor(() => expect(ops).toHaveLength(1));
  });

  it("sums the values, not what rounding shows, and Enter of an input method does not leave the cell", async () => {
    const { grid, cell } = await open();
    fireEvent.pointerDown(cell("A3"), { shiftKey: true });
    expect(screen.getByText(/Count 3 · Sum 1.123456/)).toBeTruthy();
    fireEvent.pointerDown(cell("A1"));
    const editor = type(grid, "に");
    fireEvent.keyDown(editor, { key: "Enter", isComposing: true });
    expect(editor.isConnected).toBe(true);
  });
});
