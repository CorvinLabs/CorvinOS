/**
 * Slides — the sidebar page of the Marketplace plugin `slides`.
 *
 * A slide editor that looks the way slide editors look (ribbon, thumbnails, canvas, notes) with the agent's
 * chat beside it. Both change the same deck through audited ops; the page re-reads it every two seconds, so
 * what the agent does appears while it works. Export is a real .pptx.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, Download, Loader2, MonitorPlay, Play, Plus, Trash2, Undo2, Volume2 } from "lucide-react";
import { CanvasPane, settleCanvas } from "@/components/chat/CanvasPane";
import { PanelChat, readPref, storePref } from "@/components/chat/PanelChat";
import { isEmbedded } from "@/components/layout";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { getOpenCanvasContext, setOpenSlidesContext } from "@/lib/canvas-context";
import * as sl from "@/lib/api/slides";
import * as office from "@/lib/api/office";
import { FilePicker, type Picked } from "@/components/office/FilePicker";
import { LiveInput } from "@/components/office/LiveInput";
import { askConfirm } from "@/lib/dialogs";
import { newer, useOpenFile, useSaver } from "@/lib/use-office-file";
import { cn } from "@/lib/utils";
import { DeckSlide, SLIDE_H, SLIDE_W } from "@/components/slides/DeckSlide";
import { Audience, Presentation } from "@/components/slides/Presentation";

const DECK_KEY = "corvin.slides.deck";
const SID_KEY = "corvin.slides.chatSid";
const OPEN_KEY = "corvin.slides.historyOpen";
const TABS = ["Home", "Insert", "Design", "Show"] as const;
const SHAPES: [string, string][] = [
  ["rect", "Rectangle"], ["round-rect", "Rounded"], ["ellipse", "Ellipse"], ["diamond", "Diamond"],
  ["triangle", "Triangle"], ["star", "Star"], ["hexagon", "Hexagon"], ["line", "Line"], ["arrow", "Arrow"],
];
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";

/** A still from the video, so the slide shows a picture before it is played. */
async function posterOf(video: Blob): Promise<Blob | null> {
  const url = URL.createObjectURL(video);
  try {
    const el = document.createElement("video");
    el.muted = true;
    el.preload = "auto";
    el.src = url;
    await new Promise<void>((resolve, reject) => {
      el.onloadeddata = () => resolve();
      el.onerror = () => reject(new Error("unreadable video"));
      setTimeout(() => reject(new Error("timeout")), 10_000);
    });
    const canvas = document.createElement("canvas");
    canvas.width = el.videoWidth;
    canvas.height = el.videoHeight;
    canvas.getContext("2d")?.drawImage(el, 0, 0);
    return await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
  } catch {
    return null; // the export then uses the default poster
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** The editor, or the presentation in its place: while presenting, the editor and its chat (which listens for
 *  Enter and Space) are not mounted. `?audience=<deck>` is the window the second screen shows. */
export function SlidesPage() {
  const [show, setShow] = React.useState<{ deckId: string; slideId: string | null; presenter: boolean } | null>(null);
  const [back, setBack] = React.useState<string | null>(null);
  const audience = new URLSearchParams(window.location.search).get("audience");
  if (audience) return <Audience deckId={audience} />;
  if (show) {
    return <Presentation deckId={show.deckId} startSlideId={show.slideId} presenter={show.presenter}
      onExit={(slideId) => { setBack(slideId); setShow(null); }} />;
  }
  return <SlidesEditor startSlideId={back} onPresent={setShow} />;
}

function SlidesEditor({ startSlideId, onPresent }: {
  startSlideId: string | null;
  onPresent: (show: { deckId: string; slideId: string | null; presenter: boolean }) => void;
}) {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [slideId, setSlideId] = React.useState<string | null>(startSlideId);
  const [selected, setSelected] = React.useState<string | null>(null);
  const [tab, setTab] = React.useState<(typeof TABS)[number]>("Home");
  const [drawing, setDrawing] = React.useState(false);
  const [newTitle, setNewTitle] = React.useState("");
  const [report, setReport] = React.useState<string[] | null>(null);
  const [lang, setLang] = React.useState(() => readPref("corvin.slides.lang") ?? "en");
  const [chatOpen, setChatOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);

  const decks = useQuery({ queryKey: ["slides", "decks"], queryFn: sl.listDecks, refetchInterval: 5000 });
  const known = React.useMemo(() => (decks.isFetchedAfterMount && decks.data ? decks.data.decks.map((d) => d.deck_id) : null),
    [decks.data, decks.isFetchedAfterMount]);
  const [missing, setMissing] = React.useState<unknown>(null);
  const [deckId, openDeck] = useOpenFile("deck", DECK_KEY, known, missing);
  const keyOf = (id: string) => ["slides", "deck", id];
  const deckQuery = useQuery({
    queryKey: keyOf(deckId ?? ""), enabled: !!deckId, refetchInterval: 2000,
    queryFn: async () => newer(qc.getQueryData<sl.Deck>(keyOf(deckId!)), await sl.getDeck(deckId!)),
  });
  React.useEffect(() => setMissing(deckQuery.error), [deckQuery.error]);
  const { run, busy, error, setError } = useSaver<sl.Deck>((d) => keyOf(d.deck_id), ["slides", "decks"]);
  const deck = deckId ? deckQuery.data : undefined;
  const slide = deck?.slides.find((s) => s.slide_id === slideId) ?? deck?.slides[0];
  const element = slide?.elements.find((e) => e.element_id === selected);

  // Another deck: its first slide. (Coming back from the show keeps the slide that was shown.)
  const shownDeck = React.useRef(deckId);
  React.useEffect(() => {
    if (shownDeck.current === deckId) return;
    shownDeck.current = deckId;
    setSlideId(null);
    setSelected(null);
  }, [deckId]);

  React.useEffect(() => {
    setOpenSlidesContext(deck ? { deckId: deck.deck_id, version: deck.version, slideId: slide?.slide_id ?? null } : null);
    return () => setOpenSlidesContext(null);
  }, [deck, slide?.slide_id]);

  const apply = (...ops: sl.SlideOp[]) => {
    const { deck_id, version } = deck!;
    return run("Saving", () => sl.applyOps(deck_id, ops, version, csrf));
  };

  const create = async () => {
    const title = newTitle.trim() || "Untitled presentation";
    const next = await run("Creating", async () => {
      const made = await sl.createDeck(title, csrf);
      return sl.applyOps(made.deck_id, [{ op: "add_slide", title }], made.version, csrf);
    });
    if (next && next !== true) {
      setNewTitle("");
      openDeck(next.deck_id);
    }
  };

  const addElement = (value: Record<string, unknown>) =>
    slide && apply({ op: "add_element", slide_id: slide.slide_id, element: value });
  const addSlide = async () => {
    const id = crypto.randomUUID().replace(/-/g, "").slice(0, 8);
    await apply({ op: "add_slide", slide_id: id, after: slide?.slide_id, title: "New slide" });
    setSlideId(id);
  };
  const remove = () => {
    if (element) {
      setSelected(null);
      void apply({ op: "remove_element", element_id: element.element_id });
    }
  };

  const upload = (kind: "image" | "video" | "audio", file: Blob | undefined) =>
    file && slide && run(`Adding ${kind}`, async () =>
      sl.uploadMedia(deck!.deck_id, slide.slide_id, kind, file, kind === "video" ? await posterOf(file) : null, csrf));

  const insertDrawing = async () => {
    if (!(await settleCanvas())) { setError("The drawing could not be saved completely; try again."); return; }
    const canvas = getOpenCanvasContext();
    if (!canvas || !slide) {
      setError("Draw something first.");
      return;
    }
    const next = await run("Inserting drawing", () => sl.addDrawing(deck!.deck_id, slide.slide_id, canvas.canvasId, csrf));
    if (next) setDrawing(false);
  };

  const [picking, setPicking] = React.useState(false);
  const fromStorage = (p: Picked) => {
    setPicking(false);
    if (!deck || !slide) return;
    void run("Inserting", async () => {
      await office.insert({
        source: p.item.id, target: `deck:${deck.deck_id}`, sheet: p.sheet, range: p.range, chart_id: p.chartId,
        slide_id: slide.slide_id,
      }, csrf);
      return sl.getDeck(deck.deck_id);
    });
  };

  const present = (presenter: boolean) => {
    if (deck?.slides.length) onPresent({ deckId: deck.deck_id, slideId: slide?.slide_id ?? null, presenter });
  };
  React.useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "F5" && deck?.slides.length) { // as in PowerPoint: F5 from the start, Shift+F5 from here
        e.preventDefault();
        onPresent({ deckId: deck.deck_id, slideId: e.shiftKey ? slide?.slide_id ?? null : deck.slides[0].slide_id, presenter: false });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [deck, slide?.slide_id, onPresent]);

  const index = deck && slide ? deck.slides.indexOf(slide) : 0;
  const pick = (label: string, accept: string, kind: "image" | "video" | "audio") => (
    <label className={cn(field, "cursor-pointer hover:border-accent")}>
      {label}
      <input type="file" accept={accept} className="sr-only" aria-label={`Upload ${kind}`}
        onChange={(e) => {
          void upload(kind, e.target.files?.[0]);
          e.target.value = "";
        }} />
    </label>
  );

  return (
    <div className={cn("flex flex-col overflow-hidden lg:flex-row",
      isEmbedded() ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]")}>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2">
          <h1 className="text-sm font-semibold">Slides</h1>
          <select aria-label="Presentation" className={cn(field, "max-w-56")} value={deck?.deck_id ?? ""}
            onChange={(e) => openDeck(e.target.value)}>
            {!decks.data?.decks.length && <option value="">No presentation yet</option>}
            {decks.data?.decks.map((d) => <option key={d.deck_id} value={d.deck_id}>{d.title}</option>)}
          </select>
          <form className="flex gap-1" onSubmit={(e) => { e.preventDefault(); void create(); }}>
            <input aria-label="New presentation title" placeholder="New presentation…" className={field}
              value={newTitle} maxLength={200} onChange={(e) => setNewTitle(e.target.value)} />
            <Button type="submit" size="sm" variant="accent" className="h-7 px-2 text-xs">Create</Button>
          </form>
          <label className={cn(field, "cursor-pointer hover:border-accent")}>
            Open .pptx
            <input type="file" accept=".pptx,.potx" className="sr-only" aria-label="Open presentation file"
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) {
                  void run("Opening", () => sl.importDeck(file, csrf)).then((next) => {
                    if (next && next !== true) {
                      openDeck(next.deck_id);
                      setReport(next.report ?? []);
                    }
                  });
                }
              }} />
          </label>
          <span className="flex-1" />
          {busy &&<span className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />{busy}</span>}
          {deck && (
            <>
              <Button size="sm" variant="accent" className="h-7 px-2 text-xs" disabled={!deck.slides.length}
                title="Full screen from the current slide (F5: from the start)" onClick={() => present(false)}>
                <Play className="mr-1 h-3.5 w-3.5" />Present
              </Button>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={!deck.slides.length}
                title="Notes and clock here, the slide in a window for the beamer" onClick={() => present(true)}>
                <MonitorPlay className="mr-1 h-3.5 w-3.5" />Presenter view
              </Button>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={!deck.can_undo}
                onClick={() => void run("Undoing", () => sl.undoDeck(deck.deck_id, csrf))}>
                <Undo2 className="mr-1 h-3.5 w-3.5" />Undo
              </Button>
              <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => {
                void askConfirm(`Move "${deck.title}" to the trash?`, { detail: "You can restore it from Storage.", ok: "Move to trash" }).then((yes) => yes && run("Deleting", async () => {
                  await sl.deleteDeck(deck.deck_id, csrf);
                  openDeck(known?.find((id) => id !== deck.deck_id) ?? null);
                }));
              }}><Trash2 className="mr-1 h-3.5 w-3.5" />Delete</Button>
              <Button size="sm" variant="accent" className="h-7 px-2 text-xs" disabled={!deck.slides.length}
                onClick={() => void run("Exporting", () => sl.downloadPptx(deck.deck_id, deck.title))}>
                <Download className="mr-1 h-3.5 w-3.5" />Download .pptx
              </Button>
            </>
          )}
        </header>
        {(error || deckQuery.error) && (
          <p role="alert" className="border-b border-border px-3 py-1 text-xs text-destructive">
            {error ?? (deckQuery.error as Error).message}
          </p>
        )}
        {decks.error && <p role="alert" className="px-3 py-2 text-xs text-destructive">{(decks.error as Error).message}</p>}
        {report && (
          <div role="status" className="flex items-start gap-2 border-b border-border px-3 py-1 text-xs">
            <span className="flex-1">
              {report.length ? `Opened. Not taken over: ${report.join(", ")}.` : "Opened. Everything was taken over."}
              {" "}Animations are never taken over.
            </span>
            <button className={field} onClick={() => setReport(null)}>Dismiss</button>
          </div>
        )}

        {!deck ? (
          <p className="m-auto max-w-sm p-6 text-center text-sm text-muted-foreground">
            Name a presentation above and press Create, or ask the agent on the right to build one.
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-1.5">
              <div role="tablist" className="mr-2 flex gap-1">
                {TABS.map((t) => (
                  <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}
                    className={cn("border-b-2 px-2 py-1 text-xs", tab === t ? "border-accent text-accent" : "border-transparent")}>
                    {t}
                  </button>
                ))}
              </div>
              {tab === "Home" && (
                <>
                  <button className={field} onClick={() => void addSlide()}><Plus className="mr-1 inline h-3 w-3" />New slide</button>
                  <button className={field} disabled={!slide} onClick={() => slide && void apply({ op: "duplicate_slide", slide_id: slide.slide_id })}>
                    <Copy className="mr-1 inline h-3 w-3" />Duplicate
                  </button>
                  <button className={field} disabled={!slide || index === 0}
                    onClick={() => slide && void apply({ op: "move_slide", slide_id: slide.slide_id, index: index - 1 })}>Move up</button>
                  <button className={field} disabled={!slide || index >= deck.slides.length - 1}
                    onClick={() => slide && void apply({ op: "move_slide", slide_id: slide.slide_id, index: index + 1 })}>Move down</button>
                  <button className={field} disabled={!slide} onClick={() => {
                    if (slide) void apply({ op: "remove_slide", slide_id: slide.slide_id });
                  }}>Delete slide</button>
                </>
              )}
              {tab === "Insert" && slide && (
                <>
                  <button className={field} onClick={() => void addElement({ type: "text", text: "New text", x: 120, y: 200, w: 500, h: 60, size: 28 })}>Text box</button>
                  <select aria-label="Insert shape" className={field} value="" onChange={(e) => {
                    const shape = e.target.value;
                    const flat = shape === "line" || shape === "arrow";
                    void addElement({ type: "shape", shape, x: 380, y: 300, w: 200, h: flat ? 0 : 120 });
                  }}>
                    <option value="" disabled>Shape…</option>
                    {SHAPES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                  </select>
                  <button className={field} onClick={() => setDrawing(true)}>Drawing (Paint)</button>
                  <button className={field} title="Spreadsheet ranges and charts, drawings and pictures"
                    onClick={() => setPicking(true)}>From Storage…</button>
                  {pick("Image", "image/png,image/jpeg", "image")}
                  {pick("Video", "video/mp4", "video")}
                  {pick("Audio", "audio/mpeg,audio/wav", "audio")}
                  <VideoPicker onPick={(job) => void run("Fetching video", async () => {
                    const video = await sl.fetchVideo(job);
                    return sl.uploadMedia(deck.deck_id, slide.slide_id, "video", video, await posterOf(video), csrf);
                  })} />
                </>
              )}
              {tab === "Design" && (
                <>
                  <label className="text-xs">Theme{" "}
                    <select aria-label="Theme" className={field} value={deck.template ? "" : deck.theme ?? "light"}
                      onChange={(e) => void apply({ op: "set_theme", theme: e.target.value })}>
                      {deck.template && <option value="">From template</option>}
                      {Object.entries(sl.THEMES).map(([v, t]) => <option key={v} value={v}>{t.label}</option>)}
                    </select>
                  </label>
                  <label className={cn(field, "cursor-pointer hover:border-accent")}>
                    Use a design template (.pptx/.potx)
                    <input type="file" accept=".pptx,.potx" className="sr-only" aria-label="Upload design template"
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        e.target.value = "";
                        if (file) void run("Reading template", () => sl.setTemplate(deck.deck_id, file, csrf));
                      }} />
                  </label>
                  {deck.template && (
                    <>
                      <button className={field} onClick={() => void apply({ op: "remove_template" })}>Remove template</button>
                      <span className="text-xs text-muted-foreground">The downloaded file uses the template’s design; this preview does not show it.</span>
                    </>
                  )}
                </>
              )}
              {tab === "Show" && (
                <>
                  <button className={field} disabled={index === 0} onClick={() => setSlideId(deck.slides[index - 1].slide_id)}>Previous</button>
                  <button className={field} disabled={index >= deck.slides.length - 1} onClick={() => setSlideId(deck.slides[index + 1].slide_id)}>Next</button>
                  <label className="text-xs">Voice language{" "}
                    <select className={field} value={lang} onChange={(e) => { storePref("corvin.slides.lang", e.target.value); setLang(e.target.value); }}>
                      <option value="en">English</option><option value="de">German</option>
                    </select>
                  </label>
                  <button className={field} disabled={!deck.slides.some((s) => s.notes.trim()) || !!busy}
                    onClick={() => void run("Speaking all notes", () => sl.narrate(deck.deck_id, null, lang, csrf))}>Speak all notes</button>
                </>
              )}
              {element && (
                <ElementFields key={element.element_id} element={element}
                  onChange={(fields) => apply({ op: "update_element", element_id: element.element_id, fields })}
                  onRemove={remove} />
              )}
            </div>

            <div className="flex min-h-0 flex-1">
              <nav aria-label="Slides" className="w-36 shrink-0 space-y-2 overflow-auto border-r border-border p-2">
                {deck.slides.map((s, i) => (
                  <button key={s.slide_id} aria-label={`Slide ${i + 1}: ${s.title || "untitled"}`}
                    aria-current={s === slide} className="flex w-full gap-1 text-[10px]"
                    onClick={() => { setSlideId(s.slide_id); setSelected(null); }}>
                    <span>{i + 1}</span>
                    <span className={cn("block flex-1 overflow-hidden rounded border-2", s === slide ? "border-accent" : "border-border")}>
                      <DeckSlide deckId={deck.deck_id} slide={s} theme={deck.theme} />
                    </span>
                  </button>
                ))}
              </nav>
              <div className="flex min-w-0 flex-1 flex-col gap-2 p-3">
                {slide ? (
                  <>
                    <LiveInput key={`t:${slide.slide_id}`} aria-label="Slide title" className={cn(field, "font-semibold")}
                      value={slide.title} placeholder="Slide title" maxLength={200}
                      onSave={(title) => apply({ op: "update_slide", slide_id: slide.slide_id, title })} />
                    <div className="min-h-0 flex-1" tabIndex={0} aria-label="Slide canvas"
                      onKeyDown={(e) => (e.key === "Delete" || e.key === "Backspace") && remove()}>
                      <DeckSlide deckId={deck.deck_id} slide={slide} theme={deck.theme} selected={selected} onSelect={setSelected}
                        onMove={(id, fields) => void apply({ op: "update_element", element_id: id, fields })} />
                    </div>
                    <LiveInput multiline key={`n:${slide.slide_id}`} aria-label="Speaker notes" rows={3} maxLength={5000}
                      className={cn(field, "resize-y")} value={slide.notes}
                      placeholder="Speaker notes — this is what “Speak” reads aloud"
                      onSave={(notes) => apply({ op: "update_slide", slide_id: slide.slide_id, notes })} />
                    <div className="flex items-center gap-2">
                      <button className={field} disabled={!slide.notes.trim() || !!busy}
                        onClick={() => void run("Speaking", () => sl.narrate(deck.deck_id, slide.slide_id, lang, csrf))}>
                        <Volume2 className="mr-1 inline h-3 w-3" />Speak
                      </button>
                      {slide.narration && (
                        <audio controls className="h-8 flex-1" aria-label="Narration" src={sl.assetUrl(deck.deck_id, slide.narration)} />
                      )}
                    </div>
                  </>
                ) : (
                  <p className="m-auto text-sm text-muted-foreground">No slide yet. Press “New slide”.</p>
                )}
                {deck.warnings.length > 0 && (
                  <details className="text-xs text-amber-500">
                    <summary>{deck.warnings.length} layout warning(s)</summary>
                    {deck.warnings.map((w) => <div key={w}>{w}</div>)}
                  </details>
                )}
              </div>
            </div>
          </>
        )}
        <div ref={setComposerSlot} className="shrink-0 border-t border-border" />
      </div>

      <section aria-label="Chat" className={cn(
        "flex min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:border-l lg:border-t-0",
        chatOpen ? "h-[35%] lg:h-full lg:w-[clamp(18rem,24vw,26rem)]" : "lg:h-full lg:w-11")}>
        {session && composerSlot && (
          <PanelChat csrf={csrf} open={chatOpen} composerSlot={composerSlot} chatTitle="Slides" sidKey={SID_KEY}
            onToggle={() => { storePref(OPEN_KEY, chatOpen ? "0" : "1"); setChatOpen(!chatOpen); }} />
        )}
      </section>

      {picking && (
        <FilePicker title="Insert from Storage" ranges onClose={() => setPicking(false)} onPick={fromStorage}
          accept={(i) => i.kind === "wb" || i.kind === "drawing" || (i.kind === "file" && ["png", "jpg", "jpeg"].includes(i.extension))} />
      )}
      {drawing && deck && (
        <div role="dialog" aria-label="Drawing" className="fixed inset-6 z-50 flex flex-col rounded-lg border border-border bg-background shadow-2xl">
          <div className="flex items-center gap-2 border-b border-border px-3 py-2">
            <span className="text-sm font-semibold">Draw with Paint</span>
            <span className="flex-1" />
            <Button size="sm" variant="ghost" onClick={() => setDrawing(false)}>Cancel</Button>
            <Button size="sm" variant="accent" disabled={!!busy} onClick={() => void insertDrawing()}>Insert into slide</Button>
          </div>
          {error && <p role="alert" className="px-3 py-1 text-xs text-destructive">{error}</p>}
          <div className="min-h-0 flex-1" style={{ aspectRatio: `${SLIDE_W}/${SLIDE_H}` }}>
            <CanvasPane ownerScope="project" ownerRef={`slides-${deck.deck_id}`} csrf={csrf} />
          </div>
        </div>
      )}
    </div>
  );
}

/** Finished CorvinTV videos; nothing is shown when that plugin is not there. */
function VideoPicker({ onPick }: { onPick: (jobId: string) => void }) {
  const videos = useQuery({ queryKey: ["slides", "videos"], queryFn: sl.listVideos, retry: false });
  const done = videos.data?.jobs.filter((j) => j.status === "completed") ?? [];
  if (videos.isError) return <span className="text-xs text-muted-foreground">CorvinTV is off</span>;
  if (!done.length) return null;
  return (
    <select aria-label="Insert CorvinTV video" className={cn(field, "max-w-48")} value="" onChange={(e) => onPick(e.target.value)}>
      <option value="" disabled>From CorvinTV…</option>
      {done.map((j) => <option key={j.id} value={j.id}>{j.task.slice(0, 60)}</option>)}
    </select>
  );
}

function ElementFields({ element, onChange, onRemove }: {
  element: sl.SlideElement;
  onChange: (fields: Record<string, unknown>) => Promise<unknown>;
  onRemove: () => void;
}) {
  const textual = element.type === "text" || (element.type === "shape" && !["line", "arrow"].includes(element.shape ?? ""));
  const size = element.size ?? (element.type === "text" ? 24 : 20);
  return (
    <div className="flex w-full flex-wrap items-center gap-2" aria-label="Selected element">
      {textual && (
        <>
          <LiveInput multiline aria-label="Element text" rows={2} className={cn(field, "min-w-64 flex-1")} value={element.text ?? ""}
            onSave={(text) => onChange({ text })} />
          <LiveInput aria-label="Font size" type="number" min={1} max={400} className={cn(field, "w-16")} value={String(size)}
            onSave={(text) => { const n = Number(text); if (n >= 1 && n <= 400) return onChange({ size: n }); }} />
          <LiveInput aria-label="Text colour" type="color" value={element.color ?? "#1c1f2a"} onSave={(color) => onChange({ color })} />
        </>
      )}
      {element.type === "text" && (
        <label className="text-xs"><input type="checkbox" checked={!!element.bullets} onChange={(e) => void onChange({ bullets: e.target.checked })} /> Bullets</label>
      )}
      {element.type === "shape" && textual && (
        <>
          <LiveInput aria-label="Fill colour" type="color" value={element.fill && element.fill !== "none" ? element.fill : "#e89b2c"}
            onSave={(fill) => onChange({ fill })} />
          <label className="text-xs"><input type="checkbox" checked={element.fill === "none"}
            onChange={(e) => void onChange({ fill: e.target.checked ? "none" : "#e89b2c" })} /> No fill</label>
        </>
      )}
      <button className={field} onClick={onRemove}>Delete element</button>
    </div>
  );
}
