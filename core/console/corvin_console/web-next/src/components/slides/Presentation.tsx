/**
 * Presenting a deck from the console.
 *
 * `Presentation` is the presenter's side: full screen on one display, or a presenter view (current and next
 * slide, notes, clock) with an `Audience` window for the second screen. The two talk over a BroadcastChannel.
 * The narration plays in the presenter's window, where the keys are pressed (sound goes to whatever output
 * the computer uses); video plays in the window the audience sees.
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, HelpCircle, Pause, Play, RotateCcw, X } from "lucide-react";
import { isEmbedded } from "@/components/layout";
import * as sl from "@/lib/api/slides";
import { cn } from "@/lib/utils";
import { DeckSlide, stopClips } from "@/components/slides/DeckSlide";
import { KEY_HELP, presentAction, type PresentAction } from "@/components/slides/present-keys";

type Blank = "black" | "white" | null;
type Message =
  | { type: "hello" }
  | { type: "state"; slideId: string; blank: Blank; clock: string }
  | { type: "key"; key: string; shift: boolean }
  | { type: "advance" }
  | { type: "video" }
  | { type: "end" };

const channelName = (deckId: string) => `corvin-slides-present-${deckId}`;
const bar = "rounded-md border border-white/20 px-2 py-1 text-xs hover:border-amber-400 disabled:opacity-30";
const time = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

function useDeck(deckId: string) {
  return useQuery({ queryKey: ["slides", "deck", deckId], queryFn: () => sl.getDeck(deckId), refetchInterval: 10_000 });
}

/** The videos under `root`: start them all, or pause the running ones. */
function toggleVideos(root: HTMLElement | null): void {
  const videos = Array.from(root?.querySelectorAll<HTMLVideoElement>("video[data-slide-video]") ?? []);
  const running = videos.some((v) => !v.paused);
  videos.forEach((v) => {
    if (running) v.pause();
    else void v.play().catch(() => { v.muted = true; void v.play(); });
  });
}

/** One slide, as large as its box allows. A click next to a player moves on. */
function Stage({ deck, slide, blank, onAdvance, muted }: {
  deck: sl.Deck;
  slide: sl.Slide;
  blank: Blank;
  onAdvance?: () => void;
  muted?: boolean;
}) {
  return (
    <div className="relative h-full w-full" data-testid="present-stage" onClick={(e) => {
      if (!(e.target as Element).closest("[data-media]")) onAdvance?.();
    }}>
      {/* keyed by slide: leaving a slide ends its video */}
      <div key={slide.slide_id} className={cn("h-full w-full", muted && "pointer-events-none")}>
        <DeckSlide deckId={deck.deck_id} slide={slide} theme={deck.theme} presenting />
      </div>
      {blank && <div data-testid="present-blank" className={cn("absolute inset-0", blank === "black" ? "bg-black" : "bg-white")} />}
    </div>
  );
}

/** The spoken notes of the current slide. Never starts by itself; a new slide stops it. */
function useNarration(deckId: string, asset: string | undefined) {
  const audio = React.useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = React.useState(false);
  const [at, setAt] = React.useState(0);
  const [length, setLength] = React.useState(0);
  React.useEffect(() => {
    setPlaying(false);
    setAt(0);
    setLength(0);
    audio.current?.pause();
  }, [asset]);
  const seek = (seconds: number) => {
    const el = audio.current;
    if (el && asset) el.currentTime = Math.min(Math.max(seconds, 0), el.duration || 0);
  };
  return {
    asset, playing, at, length, seek,
    toggle: () => {
      const el = audio.current;
      if (!el || !asset) return;
      if (el.paused) void el.play().catch(() => setPlaying(false));
      else el.pause();
    },
    restart: () => {
      seek(0);
      if (asset) void audio.current?.play();
    },
    jump: (delta: number) => seek((audio.current?.currentTime ?? 0) + delta),
    element: (
      <audio ref={audio} data-testid="present-narration" preload="auto" src={asset ? sl.assetUrl(deckId, asset) : undefined}
        onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)} onEnded={() => setPlaying(false)}
        onTimeUpdate={(e) => setAt(e.currentTarget.currentTime)}
        onDurationChange={(e) => setLength(Number.isFinite(e.currentTarget.duration) ? e.currentTarget.duration : 0)} />
    ),
  };
}

function NarrationBar({ voice }: { voice: ReturnType<typeof useNarration> }) {
  if (!voice.asset) return <span className="text-xs text-white/50">No narration on this slide</span>;
  return (
    <div className="flex min-w-0 flex-1 items-center gap-2">
      <button className={bar} aria-label={voice.playing ? "Pause narration" : "Play narration"} onClick={voice.toggle}>
        {voice.playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
      </button>
      <button className={bar} aria-label="Narration from the start" onClick={voice.restart}><RotateCcw className="h-4 w-4" /></button>
      <input type="range" aria-label="Narration position" className="min-w-24 flex-1 accent-amber-500"
        min={0} max={voice.length || 1} step={0.1} value={Math.min(voice.at, voice.length || 1)}
        onChange={(e) => voice.seek(Number(e.target.value))} />
      <span className="text-xs tabular-nums text-white/70">{time(voice.at)} / {time(voice.length)}</span>
    </div>
  );
}

function Help({ onClose }: { onClose: () => void }) {
  return (
    <div role="dialog" aria-label="Presentation keys" className="absolute inset-0 z-10 flex items-center justify-center bg-black/80" onClick={onClose}>
      <dl className="grid grid-cols-[auto_auto] gap-x-6 gap-y-1 rounded-lg border border-white/20 bg-black p-6 text-sm text-white">
        {KEY_HELP.map(([key, what]) => (
          <React.Fragment key={key}><dt className="font-semibold text-amber-400">{key}</dt><dd>{what}</dd></React.Fragment>
        ))}
      </dl>
    </div>
  );
}

export function Presentation({ deckId, startSlideId, presenter, onExit }: {
  deckId: string;
  startSlideId: string | null;
  presenter: boolean;
  onExit: (slideId: string | null) => void;
}) {
  const query = useDeck(deckId);
  const deck = query.data;
  const [slideId, setSlideId] = React.useState(startSlideId);
  const [blank, setBlank] = React.useState<Blank>(null);
  const [help, setHelp] = React.useState(false);
  const [typed, setTyped] = React.useState("");
  const [overlay, setOverlay] = React.useState(true);
  const [problem, setProblem] = React.useState<string | null>(null);
  const [started, setStarted] = React.useState(() => Date.now());
  const [now, setNow] = React.useState(() => Date.now());
  const root = React.useRef<HTMLDivElement>(null);
  const audience = React.useRef<Window | null>(null);
  const channel = React.useRef<BroadcastChannel | null>(null);

  const slides = deck?.slides ?? [];
  const index = Math.max(slides.findIndex((s) => s.slide_id === slideId), 0);
  const slide = slides[index];
  const voice = useNarration(deckId, slide?.narration);
  const clock = time((now - started) / 1000);

  const go = (to: number) => {
    const target = slides[Math.min(Math.max(to, 0), slides.length - 1)];
    if (!target) return;
    stopClips();
    setBlank(null);
    setSlideId(target.slide_id);
  };
  const finish = () => {
    stopClips();
    channel.current?.postMessage({ type: "end" } satisfies Message);
    audience.current?.close();
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => undefined);
    onExit(slide?.slide_id ?? null);
  };

  const act = (action: PresentAction) => {
    if (action === "exit") {
      if (help) setHelp(false);
      else finish();
    } else if (action === "enter") {
      if (typed) go(Number(typed) - 1);
      else voice.toggle();
      setTyped("");
    } else if (action === "next") go(index + 1);
    else if (action === "previous") go(index - 1);
    else if (action === "first") go(0);
    else if (action === "last") go(slides.length - 1);
    else if (action === "voice") voice.toggle();
    else if (action === "restart") voice.restart();
    else if (action === "back5") voice.jump(-5);
    else if (action === "forward5") voice.jump(5);
    else if (action === "black" || action === "white") setBlank(blank === action ? null : action);
    else if (action === "help") setHelp(!help);
    else if (action === "video") {
      if (presenter) channel.current?.postMessage({ type: "video" } satisfies Message);
      else toggleVideos(root.current);
    }
  };
  const press = (key: string, shift: boolean): boolean => {
    if (/^[0-9]$/.test(key)) {
      setTyped((t) => (t + key).slice(-3));
      return true;
    }
    const action = presentAction(key, shift);
    if (action) act(action);
    return !!action;
  };
  const pressRef = React.useRef(press);
  pressRef.current = press;
  const actRef = React.useRef(act);
  actRef.current = act;

  React.useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (pressRef.current(e.key, e.shiftKey)) {
        e.preventDefault(); // also keeps a focused button from being "clicked" by Enter or Space
        e.stopPropagation();
      }
    };
    window.addEventListener("keydown", onKey, true);
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      window.clearInterval(tick);
      stopClips();
    };
  }, []);

  // One display: full screen at once; leaving full screen (Esc) ends the presentation.
  React.useEffect(() => {
    if (presenter) return undefined;
    let entered = false;
    void root.current?.requestFullscreen?.().then(() => { entered = true; }).catch(() => undefined);
    const onChange = () => {
      if (entered && !document.fullscreenElement) actRef.current("exit");
    };
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, [presenter]);

  // Presenter view: talk to the audience window.
  const state: Message | null = slide ? { type: "state", slideId: slide.slide_id, blank, clock } : null;
  const stateRef = React.useRef(state);
  stateRef.current = state;
  React.useEffect(() => {
    if (!presenter) return undefined;
    const link = new BroadcastChannel(channelName(deckId));
    channel.current = link;
    link.onmessage = (event: MessageEvent<Message>) => {
      const m = event.data;
      if (m.type === "hello" && stateRef.current) link.postMessage(stateRef.current);
      else if (m.type === "key") pressRef.current(m.key, m.shift);
      else if (m.type === "advance") actRef.current("next");
    };
    return () => {
      link.close();
      channel.current = null;
    };
  }, [presenter, deckId]);
  React.useEffect(() => {
    if (stateRef.current) channel.current?.postMessage(stateRef.current);
  }, [slide?.slide_id, blank, clock]);

  const openAudience = () => {
    setProblem(null);
    if (isEmbedded()) { // a second window of VS Code cannot follow this one
      window.open(`${window.location.pathname}?deck=${encodeURIComponent(deckId)}`, "_blank");
      setProblem("Two screens need a browser: the presentation opens there. Choose Presenter view in it.");
      return;
    }
    const url = `${window.location.pathname}?audience=${encodeURIComponent(deckId)}`;
    const opened = window.open(url, "corvin-slides-audience", "popup,width=960,height=540");
    if (!opened) {
      setProblem("The browser blocked the audience window. Allow pop-ups for this page and try again.");
      return;
    }
    audience.current = opened;
    // Where the browser knows about several screens (and the person allows it), put the window on the other one.
    const screens = (window as unknown as {
      getScreenDetails?: () => Promise<{ screens: Array<{ availLeft: number; availTop: number; availWidth: number; availHeight: number }>; currentScreen: unknown }>;
    }).getScreenDetails;
    void screens?.call(window).then((details) => {
      const other = details.screens.find((s) => s !== details.currentScreen);
      if (other) {
        opened.moveTo(other.availLeft, other.availTop);
        opened.resizeTo(other.availWidth, other.availHeight);
      }
    }).catch(() => undefined);
  };

  // The bar at the bottom shows while the mouse moves or rests on it, then gets out of the way.
  const hideTimer = React.useRef<number>();
  const onBar = React.useRef(false);
  const move = () => {
    setOverlay(true);
    window.clearTimeout(hideTimer.current);
    hideTimer.current = window.setTimeout(() => !onBar.current && setOverlay(false), 3000);
  };
  React.useEffect(() => {
    move();
    return () => window.clearTimeout(hideTimer.current);
  }, []);

  const controls = (
    <>
      <button className={bar} aria-label="Previous slide" disabled={index === 0} onClick={() => go(index - 1)}><ChevronLeft className="h-4 w-4" /></button>
      <span className="text-xs tabular-nums" data-testid="present-counter">{index + 1} / {slides.length}</span>
      <button className={bar} aria-label="Next slide" disabled={index >= slides.length - 1} onClick={() => go(index + 1)}><ChevronRight className="h-4 w-4" /></button>
      <NarrationBar voice={voice} />
      <button className={bar} aria-label="Keys" onClick={() => setHelp(!help)}><HelpCircle className="h-4 w-4" /></button>
      <button className={bar} aria-label="End presentation" onClick={finish}><X className="h-4 w-4" /></button>
    </>
  );

  return (
    <div ref={root} data-testid="presentation" className="fixed inset-0 z-[100] flex flex-col bg-black text-white" onMouseMove={move}>
      {voice.element}
      {!deck || !slide ? (
        <p className="m-auto text-sm text-white/70">{query.error ? (query.error as Error).message : deck ? "This presentation has no slides." : "Loading…"}</p>
      ) : presenter ? (
        <div className="flex min-h-0 flex-1 flex-col gap-3 p-4">
          <div className="flex items-center gap-3 text-sm">
            <span className="font-semibold">{deck.title}</span>
            <button className={cn(bar, "border-amber-400 text-amber-300")} onClick={openAudience}>Open audience window</button>
            <span className="text-xs text-white/60">Move it to the beamer and click it once for full screen.</span>
            <span className="flex-1" />
            <span className="text-2xl tabular-nums" aria-label="Elapsed time">{clock}</span>
            <button className={bar} onClick={() => setStarted(Date.now())}>Reset</button>
            <button className={bar} onClick={() => act("black")}>Black screen</button>
          </div>
          {problem && <p role="alert" className="text-xs text-red-400">{problem}</p>}
          <div className="grid min-h-0 flex-1 grid-cols-[2fr_1fr] gap-3">
            <div className="min-h-0"><Stage deck={deck} slide={slide} blank={blank} onAdvance={() => go(index + 1)} muted /></div>
            <div className="flex min-h-0 flex-col gap-2">
              <div className="text-xs text-white/60">{slides[index + 1] ? "Next" : "Last slide"}</div>
              <div className="aspect-video">
                {slides[index + 1] && <DeckSlide deckId={deckId} slide={slides[index + 1]} theme={deck.theme} presenting />}
              </div>
              <div className="text-xs text-white/60">Notes</div>
              <div data-testid="present-notes" className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap rounded-md border border-white/20 p-3 text-lg leading-relaxed">
                {slide.notes || "—"}
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">{controls}</div>
        </div>
      ) : (
        <>
          <div className="min-h-0 flex-1"><Stage deck={deck} slide={slide} blank={blank} onAdvance={() => go(index + 1)} /></div>
          <div data-testid="present-controls" onMouseEnter={() => { onBar.current = true; }}
            onMouseLeave={() => { onBar.current = false; }} className={cn(
            "absolute inset-x-0 bottom-0 flex items-center gap-2 bg-black/70 px-4 py-2 transition-opacity",
            overlay ? "opacity-100" : "pointer-events-none opacity-0")}>
            {controls}
          </div>
          {voice.asset && !voice.playing && !overlay && (
            <span className="pointer-events-none absolute bottom-3 right-4 rounded bg-black/50 px-2 py-0.5 text-xs text-white/80">Enter ▶</span>
          )}
        </>
      )}
      {typed && <div className="absolute left-4 top-4 rounded bg-black/80 px-3 py-1 text-xl">{typed} ↵</div>}
      {help && <Help onClose={() => setHelp(false)} />}
    </div>
  );
}

/** The window the audience sees: only the slide. Its keys go to the presenter, so a clicker works here too. */
export function Audience({ deckId }: { deckId: string }) {
  const { data: deck } = useDeck(deckId);
  const [state, setState] = React.useState<Extract<Message, { type: "state" }> | null>(null);
  const [full, setFull] = React.useState(() => !!document.fullscreenElement);
  const [touched, setTouched] = React.useState(false);
  const root = React.useRef<HTMLDivElement>(null);
  const channel = React.useRef<BroadcastChannel | null>(null);
  const fullscreen = () => {
    setTouched(true);
    void root.current?.requestFullscreen?.().catch(() => undefined);
  };

  React.useEffect(() => {
    const link = new BroadcastChannel(channelName(deckId));
    channel.current = link;
    link.onmessage = (event: MessageEvent<Message>) => {
      const m = event.data;
      if (m.type === "state") setState(m);
      else if (m.type === "video") toggleVideos(root.current);
      else if (m.type === "end") window.close();
    };
    link.postMessage({ type: "hello" } satisfies Message);
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey || e.key === "Escape") return; // Esc only leaves full screen here
      e.preventDefault();
      e.stopPropagation();
      if (e.key === "f" || e.key === "F") fullscreen();
      else link.postMessage({ type: "key", key: e.key, shift: e.shiftKey } satisfies Message);
    };
    const onFull = () => setFull(!!document.fullscreenElement);
    window.addEventListener("keydown", onKey, true);
    document.addEventListener("fullscreenchange", onFull);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      document.removeEventListener("fullscreenchange", onFull);
      link.close();
    };
  }, [deckId]);

  const slide = deck?.slides.find((s) => s.slide_id === state?.slideId) ?? deck?.slides[0];
  return (
    <div ref={root} data-testid="audience" className={cn("fixed inset-0 z-[100] bg-black", full && "cursor-none")}
      onClickCapture={() => { if (!document.fullscreenElement && !touched) fullscreen(); }}>
      {deck && slide && (
        <Stage deck={deck} slide={slide} blank={state?.blank ?? null}
          onAdvance={() => channel.current?.postMessage({ type: "advance" } satisfies Message)} />
      )}
      {!full && !touched && (
        <p className="pointer-events-none absolute inset-x-0 bottom-6 text-center text-sm text-white">
          <span className="rounded bg-black/80 px-3 py-1">Move this window to the beamer, then click for full screen</span>
        </p>
      )}
    </div>
  );
}
