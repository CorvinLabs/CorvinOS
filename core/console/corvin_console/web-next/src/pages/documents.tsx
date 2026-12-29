/**
 * Documents — the sidebar page of the Marketplace plugin `documents`.
 *
 * A word processor that looks the way word processors look (toolbar, outline, page) with the agent's chat beside
 * it. Both change the same document through audited ops; the page re-reads it every two seconds, so what the
 * agent writes appears while it works. Export is a real .docx, or a PDF made by LibreOffice.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlignCenter, AlignJustify, AlignLeft, AlignRight, ArrowDown, ArrowUp, Bold, Copy, Download, Eye, Italic, Link2,
  Loader2, Pencil, Redo2, Trash2, Underline, Undo2,
} from "lucide-react";
import { CanvasPane, settleCanvas } from "@/components/chat/CanvasPane";
import { PanelChat, readPref, storePref } from "@/components/chat/PanelChat";
import { BlockView, Editor, TableEditor, textStyle } from "@/components/documents/BlockView";
import { FilePicker, type Picked } from "@/components/office/FilePicker";
import { LiveInput } from "@/components/office/LiveInput";
import * as office from "@/lib/api/office";
import { isEmbedded } from "@/components/layout";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { getOpenCanvasContext, setOpenDocumentContext } from "@/lib/canvas-context";
import * as docs from "@/lib/api/documents";
import { askConfirm } from "@/lib/dialogs";
import { newer, useOpenFile, useSaver } from "@/lib/use-office-file";
import { cn } from "@/lib/utils";

const DOC_KEY = "corvin.documents.doc";
const SID_KEY = "corvin.documents.chatSid";
const OPEN_KEY = "corvin.documents.historyOpen";
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";
const icon = "rounded-md border border-border bg-card p-1.5 hover:border-accent disabled:opacity-40";
const newBlockId = () => crypto.randomUUID().replace(/-/g, "").slice(0, 8);

/** What is being typed: an existing block, or a new one that exists once it has words. */
interface Draft {
  /** One typing session: it is saved once, however often the editor reports that it was left. */
  key: string;
  blockId: string | null;
  after: string | null;
  text: string;
  original: string;
}

const editableText = (b: docs.Block) => (b.type === "list" ? (b.items ?? []).join("\n") : b.text ?? "");
/** Changes the server has not confirmed yet, shown at once so that fast typing keeps its order. */
type Pending = { key: string; id: string } & (
  | { kind: "add"; after: string | null; block: docs.Block } | { kind: "update"; fields: Partial<docs.Block> } | { kind: "remove" });

export function withPending(blocks: docs.Block[], pending: Pending[]): docs.Block[] {
  let out = blocks;
  for (const p of pending) {
    const at = out.findIndex((b) => b.block_id === p.id);
    if (p.kind === "add") {
      if (at >= 0) continue;
      const before = out.findIndex((b) => b.block_id === p.after);
      out = [...out];
      out.splice(before < 0 ? out.length : before + 1, 0, p.block);
    } else if (at >= 0) {
      out = p.kind === "remove" ? out.filter((b) => b.block_id !== p.id) : out.map((b, i) => (i === at ? { ...b, ...p.fields } : b));
    }
  }
  return out;
}

const isTextual = (b: docs.Block) => ["heading", "paragraph", "code", "list"].includes(b.type);

export function DocumentsPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [selected, setSelected] = React.useState<string | null>(null);
  const [draft, setDraft] = React.useState<Draft | null>(null);
  const [pending, setPending] = React.useState<Pending[]>([]);
  /** The agent rewrote the text somebody was changing: both are kept until the person has chosen. */
  const [conflict, setConflict] = React.useState<Draft | null>(null);
  /** Typed texts that could not be saved. */
  const [unsaved, setUnsaved] = React.useState<Draft[]>([]);
  const [report, setReport] = React.useState<string[] | null>(null);
  const [newTitle, setNewTitle] = React.useState("");
  const [template, setTemplate] = React.useState("blank");
  const [lang, setLang] = React.useState(() => readPref("corvin.documents.lang") ?? "en");
  const [drawing, setDrawing] = React.useState<{ ownerRef: string; blockId: string | null; after: string | null } | null>(null);
  const [panel, setPanel] = React.useState<"layout" | "find" | null>(null);
  const [find, setFind] = React.useState("");
  const [replace, setReplace] = React.useState("");
  const [preview, setPreview] = React.useState<string | null>(null);
  const [chatOpen, setChatOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);
  const editor = React.useRef<HTMLTextAreaElement>(null);
  const insertAfter = React.useRef<string | null>(null);
  const [note, setNote] = React.useState<string | null>(null);
  const [picking, setPicking] = React.useState<"insert" | "open" | null>(null);

  const list = useQuery({ queryKey: ["documents", "list"], queryFn: docs.listDocuments, refetchInterval: 5000 });
  const known = React.useMemo(() => (list.isFetchedAfterMount && list.data ? list.data.documents.map((d) => d.doc_id) : null),
    [list.data, list.isFetchedAfterMount]);
  const [missing, setMissing] = React.useState<unknown>(null);
  const [docId, openDoc] = useOpenFile("doc", DOC_KEY, known, missing);
  const keyOf = (id: string) => ["documents", "doc", id];
  const query = useQuery({
    queryKey: keyOf(docId ?? ""), enabled: !!docId, refetchInterval: 2000,
    queryFn: async () => newer(qc.getQueryData<docs.Doc>(keyOf(docId!)), await docs.getDocument(docId!)),
  });
  React.useEffect(() => setMissing(query.error), [query.error]);
  const stored = docId ? query.data : undefined;
  const doc = React.useMemo(() => stored && { ...stored, blocks: withPending(stored.blocks, pending) }, [stored, pending]);
  const block = doc?.blocks.find((b) => b.block_id === selected);
  const { run, busy, error, setError } = useSaver<docs.Doc>((d) => keyOf(d.doc_id), ["documents", "list"]);

  React.useEffect(() => {
    setSelected(null);
    setDraft(null);
    setPreview(null);
    setPending([]);
    setConflict(null);
    setUnsaved([]);
  }, [docId]);

  React.useEffect(() => {
    setOpenDocumentContext(doc ? { docId: doc.doc_id, version: doc.version, blockId: selected } : null);
    return () => setOpenDocumentContext(null);
  }, [doc, selected]);

  React.useEffect(() => () => { if (preview) URL.revokeObjectURL(preview); }, [preview]);

  const apply = (...ops: docs.DocOp[]) => {
    const { doc_id, version } = stored!;
    return run("Saving", () => docs.applyOps(doc_id, ops, version, csrf));
  };
  /** Saves one typed text: visible at once, kept for another try when the server refuses it. */
  const send = (p: Pending, op: docs.DocOp, d: Draft) => {
    setPending((all) => [...all, p]);
    void apply(op).then((ok) => {
      setPending((all) => all.filter((x) => x.key !== p.key));
      if (ok === undefined) setUnsaved((all) => [...all, { ...d, key: newBlockId() }]);
    });
  };

  /** Save what was typed. An emptied block goes away; an empty new one never existed. Returns the block's id. */
  const saved = React.useRef(new Set<string>());
  const commit = (d: Draft | null = draft, force = false): string | null => {
    if (!d || !doc) return null;
    if (saved.current.has(d.key)) return d.blockId;
    saved.current.add(d.key);
    setDraft(null);
    if (d.text === d.original) return d.blockId;
    const current = doc.blocks.find((b) => b.block_id === d.blockId);
    if (!current) {
      if (!d.text.trim()) return null;
      const id = d.blockId ?? newBlockId();
      const after = doc.blocks.some((b) => b.block_id === d.after) ? d.after : null;
      send({ key: d.key, id, kind: "add", after, block: { block_id: id, type: "paragraph", text: d.text, added_by: "user" } },
        { op: "add_block", block_id: id, after: after ?? undefined, block: { type: "paragraph", text: d.text } }, { ...d, blockId: id });
      return id;
    }
    if (!force && editableText(current) !== d.original) {
      setConflict({ ...d, key: newBlockId() });
      return d.blockId;
    }
    const id = current.block_id;
    if (!d.text.trim() && current.type !== "heading") {
      send({ key: d.key, id, kind: "remove" }, { op: "remove_block", block_id: id }, d);
    } else {
      const fields = current.type === "list" ? { items: d.text.split("\n").filter((line) => line.trim()) } : { text: d.text };
      send({ key: d.key, id, kind: "update", fields }, { op: "update_block", block_id: id, fields }, d);
    }
    return id;
  };
  /** Ends typing; where something inserted now belongs: after the text just written, else after the chosen block. */
  const place = (): string | null => {
    const d = draft;
    return commit() ?? d?.after ?? selected;
  };

  const edit = (b: docs.Block) => {
    if (draft && draft.blockId !== b.block_id) commit();
    setSelected(b.block_id);
    if (isTextual(b)) setDraft({ key: newBlockId(), blockId: b.block_id, after: null, text: editableText(b), original: editableText(b) });
    else setDraft(null);
  };
  const writeAfter = (after: string | null) => {
    commit();
    setSelected(null);
    setDraft({ key: newBlockId(), blockId: null, after, text: "", original: "" });
  };
  const leave = () => { const id = commit(); if (id && !selected) setSelected(id); };

  const onKey = (e: React.KeyboardEvent<HTMLTextAreaElement>, b: docs.Block | undefined) => {
    if (!draft || e.nativeEvent.isComposing) return; // Enter ends a word of an input method, not the paragraph
    const mod = e.ctrlKey || e.metaKey;
    const mark = mod && { b: "**", i: "*", u: "__" }[e.key.toLowerCase()];
    if (mark) {
      e.preventDefault();
      wrap(mark, mark);
    } else if (e.key === "Escape") {
      setDraft(null);
    } else if (e.key === "Enter" && !e.shiftKey && b?.type !== "list" && b?.type !== "code") {
      // Enter ends the paragraph and starts the next one, as in a word processor.
      e.preventDefault();
      const d = draft;
      if (!b && !d.text.trim()) return;
      const id = d.blockId ?? newBlockId();
      commit({ ...d, blockId: id });
      setSelected(null);
      setDraft({ key: newBlockId(), blockId: null, after: b || d.text.trim() ? id : d.after, text: "", original: "" });
    }
  };

  const wrap = (before: string, after: string) => {
    const el = editor.current;
    if (!el || !draft) {
      setError("Click into a text and select the words first.");
      return;
    }
    const [from, to] = [el.selectionStart, el.selectionEnd];
    const chosen = draft.text.slice(from, to) || "text";
    setDraft({ ...draft, text: draft.text.slice(0, from) + before + chosen + after + draft.text.slice(to) });
    requestAnimationFrame(() => {
      editor.current?.focus();
      editor.current?.setSelectionRange(from + before.length, from + before.length + chosen.length);
    });
  };

  const addBlock = (value: Record<string, unknown>) => {
    const id = newBlockId();
    const after = place();
    setSelected(id);
    void apply({ op: "add_block", block_id: id, after: after ?? undefined, block: value });
  };

  const kind = !block ? (draft ? "p" : "") : block.type === "heading" ? `h${block.level}` : block.type === "list"
    ? (block.ordered ? "ol" : "ul") : block.style === "quote" ? "quote" : block.type === "paragraph" ? "p" : "";
  const setKind = (value: string) => {
    const id = draft ? commit() : block?.block_id;
    if (!id) return;
    setSelected(id);
    const target: Record<string, unknown> = value.startsWith("h") ? { type: "heading", level: Number(value[1]) }
      : value === "ul" || value === "ol" ? { type: "list", ordered: value === "ol" }
      : { type: "paragraph", style: value === "quote" ? "quote" : "normal" };
    void apply({ op: "convert_block", block_id: id, ...target });
  };

  const openPaint = async (blockId: string | null, after: string | null) => {
    try {
      const { owner_ref } = await docs.openDrawing(doc!.doc_id, blockId, csrf);
      setDrawing({ ownerRef: owner_ref, blockId, after });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  const takeDrawing = async () => {
    if (!drawing || !stored) return;
    if (!(await settleCanvas())) { setError("The drawing could not be saved completely; try again."); return; }
    const canvas = getOpenCanvasContext();
    if (!canvas) { setError("Draw something first."); return; }
    const next = await run("Taking over the drawing", () =>
      docs.putDrawing(stored.doc_id, drawing.ownerRef, canvas.canvasId, drawing.blockId, drawing.after, csrf));
    if (next) setDrawing(null);
  };

  const create = async () => {
    commit();
    const title = newTitle.trim() || "Untitled document";
    const next = await run("Creating", () => docs.createDocument(title, template, lang, csrf));
    if (next && next !== true) {
      setNewTitle("");
      openDoc(next.doc_id);
    }
  };

  const fromStorage = (p: Picked) => {
    const mode = picking;
    setPicking(null);
    const after = insertAfter.current;
    void run(mode === "open" ? "Opening" : "Inserting", async () => {
      if (mode === "open") {
        const made = await office.openIn(p.item.id, "documents", csrf);
        openDoc(made.id);
        setReport(made.report ?? null);
        return;
      }
      const done = await office.insert({
        source: p.item.id, target: `doc:${stored!.doc_id}`, sheet: p.sheet, range: p.range, chart_id: p.chartId,
        as_picture: p.asPicture, after: after ?? undefined,
      }, csrf);
      setNote(done.note ?? null);
      return docs.getDocument(stored!.doc_id);
    });
  };
  const linked = doc?.blocks.some((b) => !!b.source) ?? false;
  const refreshLinks = () => void run("Reading the linked ranges", async () => {
    await office.refreshDocument(doc!.doc_id, csrf);
    return docs.getDocument(doc!.doc_id);
  });

  const togglePreview = () => {
    commit();
    if (preview) { setPreview(null); return; }
    void run("Making the preview", async () => {
        setPreview(URL.createObjectURL(await docs.fetchExport(doc!.doc_id, "pdf")));
    });
  };

  const settings = doc?.settings;
  const look = docs.THEMES[settings?.theme ?? "corvin"];
  const sheet = settings ? docs.PAGES[settings.page] : docs.PAGES.A4;
  const [width, height] = settings?.orientation === "landscape" ? [sheet[1], sheet[0]] : sheet;
  const margin = docs.MARGINS[settings?.margins ?? "normal"];
  const set = (value: Partial<docs.Settings>) => void apply({ op: "set_settings", settings: value });
  const headings = doc?.blocks.filter((b) => b.type === "heading") ?? [];
  const index = doc && block ? doc.blocks.indexOf(block) : -1;

  const draftEditor = (b: docs.Block | undefined) => (
    <div style={b ? (b.type === "list" ? { paddingLeft: "14pt" } : textStyle(b, look)) : undefined}>
      <Editor key={draft!.key} ref={editor} aria-label={b ? "Block text" : "New paragraph"} value={draft!.text}
        placeholder={b?.type === "list" ? "One item per line; two spaces in front indent it" : "Write…"}
        onChange={(e) => setDraft({ ...draft!, text: e.target.value })}
        onBlur={leave} onKeyDown={(e) => onKey(e, b)} />
    </div>
  );
  /** Buttons that act on the text being typed must not take the focus away from it. */
  const keep = (e: React.MouseEvent) => e.preventDefault();

  return (
    <div className={cn("flex flex-col overflow-hidden lg:flex-row",
      isEmbedded() ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]")}>
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2">
          <h1 className="text-sm font-semibold">Documents</h1>
          <select aria-label="Document" className={cn(field, "max-w-56")} value={doc?.doc_id ?? ""}
            onChange={(e) => { commit(); openDoc(e.target.value); }}>
            {!list.data?.documents.length && <option value="">No document yet</option>}
            {list.data?.documents.map((d) => <option key={d.doc_id} value={d.doc_id}>{d.title}</option>)}
          </select>
          <form className="flex gap-1" onSubmit={(e) => { e.preventDefault(); void create(); }}>
            <input aria-label="New document title" placeholder="New document…" className={field} value={newTitle}
              maxLength={200} onChange={(e) => setNewTitle(e.target.value)} />
            <select aria-label="Template" className={field} value={template} onChange={(e) => setTemplate(e.target.value)}>
              {list.data?.templates.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
            </select>
            <select aria-label="Template language" className={field} value={lang}
              onChange={(e) => { storePref("corvin.documents.lang", e.target.value); setLang(e.target.value); }}>
              <option value="en">EN</option><option value="de">DE</option>
            </select>
            <Button type="submit" size="sm" variant="accent" className="h-7 px-2 text-xs">Create</Button>
          </form>
          <label className={cn(field, "cursor-pointer hover:border-accent")}>
            Open .docx
            <input type="file" accept=".docx,.dotx" className="sr-only" aria-label="Open document file"
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) {
                  void run("Opening", () => docs.importDocument(file, csrf)).then((next) => {
                    if (next && next !== true) {
                      openDoc(next.doc_id);
                      setReport(next.report ?? []);
                    }
                  });
                }
              }} />
          </label>
          <button className={cn(field, "hover:border-accent")} onClick={() => { commit(); setPicking("open"); }}>Open from Storage…</button>
          <span className="flex-1" />
          {busy &&<span className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />{busy}</span>}
          {doc && (
            <>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={!doc.pdf_available}
                title={doc.pdf_available ? "The pages as they will be printed" : "Needs LibreOffice on this host"}
                onClick={togglePreview}>
                {preview ? <><Pencil className="mr-1 h-3.5 w-3.5" />Edit</> : <><Eye className="mr-1 h-3.5 w-3.5" />Print preview</>}
              </Button>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => {
                void askConfirm(`Move "${doc.title}" to the trash?`, { detail: "You can restore it from Storage.", ok: "Move to trash" }).then((yes) => yes && run("Deleting", async () => {
                  await docs.deleteDocument(doc.doc_id, csrf);
                  openDoc(known?.find((id) => id !== doc.doc_id) ?? null);
                }));
              }}><Trash2 className="mr-1 h-3.5 w-3.5" />Delete</Button>
              {(["docx", "pdf", "md"] as const).map((format) => (
                <Button key={format} size="sm" variant={format === "docx" ? "accent" : "ghost"} className="h-7 px-2 text-xs"
                  disabled={format === "pdf" && !doc.pdf_available}
                  onClick={() => { commit(); void run("Exporting", async () => { await docs.download(doc.doc_id, doc.title, format); }); }}>
                  <Download className="mr-1 h-3.5 w-3.5" />.{format}
                </Button>
              ))}
            </>
          )}
        </header>

        {(error || query.error || list.error) && (
          <p role="alert" className="border-b border-border px-3 py-1 text-xs text-destructive">
            {error ?? ((query.error ?? list.error) as Error).message}
          </p>
        )}
        {conflict && doc && (
          <div role="alert" className="flex flex-wrap items-center gap-2 border-b border-border bg-amber-500/10 px-3 py-1 text-xs">
            <span className="min-w-0 flex-1 truncate">The agent changed this text while you were writing. Yours: “{conflict.text}”</span>
            <button className={field} onClick={() => { commit(conflict, true); setConflict(null); }}>Use my text</button>
            <button className={field} onClick={() => setConflict(null)}>Keep the agent’s</button>
          </div>
        )}
        {unsaved.length > 0 && (
          <div role="alert" className="flex flex-wrap items-center gap-2 border-b border-border bg-destructive/10 px-3 py-1 text-xs">
            <span className="min-w-0 flex-1 truncate">Not saved: “{unsaved[0].text}”</span>
            <button className={field} onClick={() => {
              const d = unsaved[0];
              setUnsaved((all) => all.slice(1));
              commit();
              commit(d, true);
            }}>Save again</button>
            <button className={field} onClick={() => setUnsaved((all) => all.slice(1))}>Discard</button>
          </div>
        )}
        {note && (
          <div role="status" className="flex items-center gap-2 border-b border-border px-3 py-1 text-xs">
            <span className="flex-1">Inserted; {note}.</span>
            <button className={field} onClick={() => setNote(null)}>Dismiss</button>
          </div>
        )}
        {report && (
          <div role="status" className="flex items-start gap-2 border-b border-border px-3 py-1 text-xs">
            <span className="flex-1">
              {report.length ? `Opened. Not taken over: ${report.join(", ")}.` : "Opened. Everything was taken over."}
              {" "}The design is replaced by the chosen theme.
            </span>
            <button className={field} onClick={() => setReport(null)}>Dismiss</button>
          </div>
        )}

        {!doc ? (
          <p className="m-auto max-w-sm p-6 text-center text-sm text-muted-foreground">
            Name a document above, choose a template and press Create, or ask the agent on the right to write one.
          </p>
        ) : preview ? (
          <>
            {!isEmbedded() && (
              <a href={preview} target="_blank" rel="noreferrer" className="px-3 py-1 text-xs underline">
                Open the preview in a new tab
              </a>
            )}
            <iframe title="Print preview" src={preview} className="min-h-0 w-full flex-1 bg-white" />
          </>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-1.5 border-b border-border px-3 py-1.5" role="toolbar" aria-label="Formatting">
              <button className={icon} title="Undo" aria-label="Undo" disabled={!doc.can_undo && !(draft && draft.text !== draft.original)} onMouseDown={keep}
                onClick={() => { commit(); void run("Undoing", () => docs.undo(doc.doc_id, csrf)); }}><Undo2 className="h-3.5 w-3.5" /></button>
              <button className={icon} title="Redo" aria-label="Redo" disabled={!doc.can_redo} onMouseDown={keep}
                onClick={() => { commit(); void run("Redoing", () => docs.redo(doc.doc_id, csrf)); }}><Redo2 className="h-3.5 w-3.5" /></button>
              <select aria-label="Paragraph style" className={field} value={kind} disabled={!kind} onChange={(e) => setKind(e.target.value)}>
                {!kind && <option value="">Style</option>}
                <option value="p">Text</option><option value="h1">Heading 1</option><option value="h2">Heading 2</option>
                <option value="h3">Heading 3</option><option value="quote">Quote</option>
                <option value="ul">Bulleted list</option><option value="ol">Numbered list</option>
              </select>
              <button className={icon} title="Bold (Ctrl+B)" aria-label="Bold" onMouseDown={keep} onClick={() => wrap("**", "**")}><Bold className="h-3.5 w-3.5" /></button>
              <button className={icon} title="Italic (Ctrl+I)" aria-label="Italic" onMouseDown={keep} onClick={() => wrap("*", "*")}><Italic className="h-3.5 w-3.5" /></button>
              <button className={icon} title="Underline (Ctrl+U)" aria-label="Underline" onMouseDown={keep} onClick={() => wrap("__", "__")}><Underline className="h-3.5 w-3.5" /></button>
              <button className={icon} title="Link" aria-label="Link" onMouseDown={keep} onClick={() => wrap("[", "](https://)")}><Link2 className="h-3.5 w-3.5" /></button>
              {([["left", AlignLeft], ["center", AlignCenter], ["right", AlignRight], ["justify", AlignJustify]] as const).map(([align, Icon]) => (
                <button key={align} className={cn(icon, block?.align === align && "border-accent")} title={`Align ${align}`}
                  aria-label={`Align ${align}`} disabled={!block || !["heading", "paragraph", "image", "drawing"].includes(block.type)}
                  onMouseDown={keep} onClick={() => block && void apply({ op: "update_block", block_id: block.block_id, fields: { align } })}>
                  <Icon className="h-3.5 w-3.5" />
                </button>
              ))}
              <span className="mx-1 h-5 w-px bg-border" />
              <select aria-label="Insert" className={field} value="" onChange={(e) => {
                const what = e.target.value;
                if (what === "h") addBlock({ type: "heading", level: 2, text: "Heading" });
                else if (what === "ul" || what === "ol") addBlock({ type: "list", ordered: what === "ol", items: ["Item"] });
                else if (what === "table") addBlock({ type: "table", header: true, rows: [["Column 1", "Column 2"], ["", ""]] });
                else if (what === "code") addBlock({ type: "code", text: "code" });
                else if (what === "page_break" || what === "toc") addBlock({ type: what });
                else if (what === "drawing") void openPaint(null, place());
              }}>
                <option value="" disabled>Insert…</option>
                <option value="h">Heading</option><option value="ul">Bulleted list</option><option value="ol">Numbered list</option>
                <option value="table">Table</option><option value="drawing">Drawing (Paint)</option><option value="code">Code</option>
                <option value="page_break">Page break</option><option value="toc">Table of contents</option>
              </select>
              <label className={cn(field, "cursor-pointer hover:border-accent")}>
                Picture
                <input type="file" accept="image/png,image/jpeg" className="sr-only" aria-label="Upload picture"
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    e.target.value = "";
                    if (file) {
                      const after = place();
                      void run("Adding picture", () => docs.uploadImage(doc.doc_id, file, after, csrf));
                    }
                  }} />
              </label>
              <button className={cn(field, "hover:border-accent")} title="Spreadsheet ranges and charts, drawings and pictures"
                onClick={() => { insertAfter.current = place(); setPicking("insert"); }}>From Storage…</button>
              {linked && (
                <button className={cn(field, "hover:border-accent")} title="Read the linked tables again from their spreadsheets"
                  onClick={refreshLinks}>Refresh linked tables</button>
              )}
              <button className={cn(field, panel === "layout" && "border-accent")} onClick={() => setPanel(panel === "layout" ? null : "layout")}>Page setup</button>
              <button className={cn(field, panel === "find" && "border-accent")} onClick={() => setPanel(panel === "find" ? null : "find")}>Find & replace</button>
              {block && (
                <span className="flex items-center gap-1">
                  <span className="mx-1 h-5 w-px bg-border" />
                  <button className={icon} title="Move up" aria-label="Move block up" disabled={index <= 0} onMouseDown={keep}
                    onClick={() => void apply({ op: "move_block", block_id: block.block_id, index: index - 1 })}><ArrowUp className="h-3.5 w-3.5" /></button>
                  <button className={icon} title="Move down" aria-label="Move block down" disabled={index >= doc.blocks.length - 1} onMouseDown={keep}
                    onClick={() => void apply({ op: "move_block", block_id: block.block_id, index: index + 1 })}><ArrowDown className="h-3.5 w-3.5" /></button>
                  <button className={icon} title="Duplicate" aria-label="Duplicate block" onMouseDown={keep}
                    onClick={() => void apply({ op: "duplicate_block", block_id: block.block_id })}><Copy className="h-3.5 w-3.5" /></button>
                  <button className={icon} title="Delete block" aria-label="Delete block" onMouseDown={keep}
                    onClick={() => { setDraft(null); setSelected(null); void apply({ op: "remove_block", block_id: block.block_id }); }}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </span>
              )}
              {block && (block.type === "image" || block.type === "drawing") && (
                <span key={block.block_id} className="flex items-center gap-1 text-xs">
                  <label>Width (mm){" "}
                    <LiveInput type="number" aria-label="Picture width" className={cn(field, "w-20")} min={10} max={400} value={String(Math.round(block.width_mm ?? 120))}
                      onSave={(text) => { const w = Number(text); if (w >= 10 && w <= 400) return apply({ op: "update_block", block_id: block.block_id, fields: { width_mm: w } }); }} />
                  </label>
                  <LiveInput aria-label="Caption" placeholder="Caption" className={field} value={block.caption ?? ""}
                    onSave={(caption) => apply({ op: "update_block", block_id: block.block_id, fields: { caption } })} />
                  {block.type === "drawing" && <button className={field} onClick={() => void openPaint(block.block_id, null)}>Edit in Paint</button>}
                </span>
              )}
            </div>

            {panel === "layout" && settings && (
              <div className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-1.5 text-xs">
                <select aria-label="Page size" className={field} value={settings.page} onChange={(e) => set({ page: e.target.value as docs.Settings["page"] })}>
                  <option>A4</option><option>Letter</option>
                </select>
                <select aria-label="Orientation" className={field} value={settings.orientation} onChange={(e) => set({ orientation: e.target.value as docs.Settings["orientation"] })}>
                  <option value="portrait">Portrait</option><option value="landscape">Landscape</option>
                </select>
                <select aria-label="Margins" className={field} value={settings.margins} onChange={(e) => set({ margins: e.target.value as docs.Settings["margins"] })}>
                  <option value="narrow">Narrow margins</option><option value="normal">Normal margins</option><option value="wide">Wide margins</option>
                </select>
                <select aria-label="Theme" className={field} value={settings.theme} onChange={(e) => set({ theme: e.target.value as docs.Settings["theme"] })}>
                  {Object.entries(docs.THEMES).map(([v, t]) => <option key={v} value={v}>{t.label}</option>)}
                </select>
                <LiveInput aria-label="Header text" placeholder="Header" className={field} value={settings.header} maxLength={300}
                  onSave={(header) => apply({ op: "set_settings", settings: { header } })} />
                <LiveInput aria-label="Footer text" placeholder="Footer" className={field} value={settings.footer} maxLength={300}
                  onSave={(footer) => apply({ op: "set_settings", settings: { footer } })} />
                <label><input type="checkbox" checked={settings.page_numbers} onChange={(e) => set({ page_numbers: e.target.checked })} /> Page numbers</label>
              </div>
            )}
            {panel === "find" && (
              <form className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-1.5 text-xs"
                onSubmit={(e) => { e.preventDefault(); if (find) void apply({ op: "replace_text", find, replace }); }}>
                <input aria-label="Find" placeholder="Find" className={field} value={find} onChange={(e) => setFind(e.target.value)} />
                <input aria-label="Replace with" placeholder="Replace with" className={field} value={replace} onChange={(e) => setReplace(e.target.value)} />
                <Button type="submit" size="sm" variant="accent" className="h-7 px-2 text-xs" disabled={!find}>Replace all</Button>
              </form>
            )}

            <div className="flex min-h-0 flex-1">
              <nav aria-label="Outline" className="hidden w-44 shrink-0 overflow-auto border-r border-border p-2 text-xs xl:block">
                <p className="mb-1 font-semibold">Outline</p>
                {!headings.length && <p className="text-muted-foreground">Headings appear here.</p>}
                {headings.map((h) => (
                  <button key={h.block_id} className="block w-full truncate py-0.5 text-left hover:text-accent"
                    style={{ paddingLeft: `${((h.level ?? 1) - 1) * 10}px` }}
                    onClick={() => { setSelected(h.block_id); document.getElementById(`block-${h.block_id}`)?.scrollIntoView({ block: "center" }); }}>
                    {h.text || "(empty)"}
                  </button>
                ))}
              </nav>
              <div className="min-w-0 flex-1 overflow-auto bg-muted/40 p-4">
                <article aria-label="Page" className="mx-auto shadow-lg" style={{
                  width: `${width}mm`, maxWidth: "100%", minHeight: `${height}mm`, padding: `${margin}mm`,
                  background: "#fff", color: look.ink, fontFamily: look.font, fontSize: `${look.size}pt`, lineHeight: 1.35,
                }} onClick={(e) => e.target === e.currentTarget && writeAfter(doc.blocks[doc.blocks.length - 1]?.block_id ?? null)}>
                  {settings?.header && <p className="mb-3 text-gray-400">{settings.header}</p>}
                  {doc.blocks.map((b) => (
                    <React.Fragment key={b.block_id}>
                      <div id={`block-${b.block_id}`} data-testid={`block-${b.type}`} aria-current={b.block_id === selected}
                        className={cn("mb-[6pt] cursor-text rounded-sm outline-offset-2", b.block_id === selected ? "outline outline-1 outline-amber-400" : "hover:outline hover:outline-1 hover:outline-gray-300")}
                        onClick={() => draft?.blockId !== b.block_id && edit(b)}>
                        {draft?.blockId === b.block_id ? draftEditor(b)
                          : b.type === "table" && b.block_id === selected
                            ? <TableEditor block={b} onChange={(fields) => void apply({ op: "update_block", block_id: b.block_id, fields })} />
                            : <BlockView block={b} docId={doc.doc_id} blocks={doc.blocks} look={look} />}
                      </div>
                      {draft && !doc.blocks.some((x) => x.block_id === draft.blockId) && draft.after === b.block_id && draftEditor(undefined)}
                    </React.Fragment>
                  ))}
                  {draft && !doc.blocks.some((x) => x.block_id === draft.blockId) && !doc.blocks.some((x) => x.block_id === draft.after) && draftEditor(undefined)}
                  <button className="mt-2 block w-full py-2 text-left text-gray-400 hover:text-gray-600"
                    onClick={() => writeAfter(doc.blocks[doc.blocks.length - 1]?.block_id ?? null)}>
                    Click to write…
                  </button>
                  {(settings?.footer || settings?.page_numbers) && (
                    <p className="mt-6 text-center text-gray-400">{[settings.footer, settings.page_numbers ? "page number" : ""].filter(Boolean).join(" · ")}</p>
                  )}
                </article>
              </div>
            </div>
            <footer className="flex gap-4 border-t border-border px-3 py-1 text-[11px] text-muted-foreground">
              <span data-testid="word-count">{doc.words} words</span>
              {doc.warnings.length > 0 && <span className="truncate" title={doc.warnings.join("\n")}>{doc.warnings.length} hint(s): {doc.warnings[0]}</span>}
              <span className="ml-auto">Enter: new paragraph · Shift+Enter: line break</span>
            </footer>
          </>
        )}

        {picking && (
          <FilePicker title={picking === "open" ? "Open from Storage" : "Insert from Storage"} ranges={picking === "insert"}
            onClose={() => setPicking(null)} onPick={fromStorage}
            accept={(i) => picking === "open"
              ? (i.kind === "doc" || (i.kind === "file" && office.appsFor(i).includes("documents")))
              : (i.kind === "wb" || i.kind === "drawing" || (i.kind === "file" && ["png", "jpg", "jpeg"].includes(i.extension)))} />
        )}
        {drawing && session && (
          <div role="dialog" aria-label="Drawing" className="absolute inset-0 z-40 flex flex-col bg-background">
            <div className="flex items-center gap-2 border-b border-border px-3 py-2 text-xs">
              <span className="flex-1">Draw here, or ask the agent to draw. The picture is taken into the document.
                {error && <span role="alert" className="ml-2 text-destructive">{error}</span>}</span>
              <Button size="sm" variant="accent" className="h-7 px-2 text-xs" onClick={() => void takeDrawing()}>
                {drawing.blockId ? "Update drawing" : "Insert into document"}
              </Button>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => setDrawing(null)}>Cancel</Button>
            </div>
            <div className="min-h-0 flex-1">
              <CanvasPane key={drawing.ownerRef} ownerScope="project" ownerRef={drawing.ownerRef} csrf={session.csrf_token} />
            </div>
          </div>
        )}
        <div ref={setComposerSlot} data-testid="documents-composer" className="shrink-0 border-t border-border" />
      </div>
      <section aria-label="Chat" className={cn(
        "flex min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:border-l lg:border-t-0",
        chatOpen ? "h-[35%] lg:h-full lg:w-[clamp(18rem,22vw,26rem)]" : "lg:h-full lg:w-11",
      )}>
        {session && composerSlot && (
          <PanelChat csrf={session.csrf_token} open={chatOpen} composerSlot={composerSlot} chatTitle="Documents" sidKey={SID_KEY}
            onToggle={() => { storePref(OPEN_KEY, chatOpen ? "0" : "1"); setChatOpen(!chatOpen); }} />
        )}
      </section>
    </div>
  );
}
