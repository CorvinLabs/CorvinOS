/**
 * canvas-context — which canvas the main chat currently has open, so the agent can be
 * told about it with the next message (ADR-2371 / CONCEPT-0154).
 *
 * The side chat (VS Code) does the same thing in canvasHintSuffix(); the wording here is kept
 * identical so the agent reads both surfaces the same way. CanvasPane writes the entry, the
 * composer reads it at send time. Module state, not React state: the composer must read the
 * value synchronously when it sends, without a re-render in between.
 */

export interface OpenCanvasContext {
  ownerScope?: "chat" | "project";
  canvasId: string;
  ownerRef: string;
  version: number;
  agentInboxPath: string | null;
}

let current: OpenCanvasContext | null = null;

export function setOpenCanvasContext(ctx: OpenCanvasContext | null): void {
  current = ctx;
}

/** The deck the Slides panel shows, so the agent works on the one the person is looking at. */
export interface OpenSlidesContext {
  deckId: string;
  version: number;
  slideId: string | null;
}

let slides: OpenSlidesContext | null = null;

export function setOpenSlidesContext(ctx: OpenSlidesContext | null): void {
  slides = ctx;
}

function slidesHintSuffix(): string {
  if (!slides) return "";
  return (
    `\n\n[Slides open: deck_id=${slides.deckId}, base_version=${slides.version}, ` +
    `current_slide_id=${slides.slideId ?? "none"}. Use assistant.slides_deck to read (show) and change (apply) ` +
    `this deck; the person sees each change at once.]`
  );
}

export function getOpenCanvasContext(): OpenCanvasContext | null {
  return current;
}

/** Appended to an outgoing message while a canvas or a deck is open; empty string otherwise. */
export function canvasHintSuffix(): string {
  if (!current || !current.agentInboxPath) return slidesHintSuffix();
  return (
    `\n\n[Canvas open: inbox_path=${current.agentInboxPath}, base_version=${current.version}, ` +
    `owner_scope=${current.ownerScope ?? "chat"}, owner_ref=${current.ownerRef}, canvas_id=${current.canvasId}. ` +
    `Use assistant.canvas_draw (and assistant.canvas_import_image first for a new image) to draw on it - ` +
    `several separate calls, one stroke or shape each, roughly in the order you would actually draw it ` +
    `(outline first, then details), so the person watching sees it build up instead of appearing all at once. ` +
    `Set layer.group="turn-${Date.now().toString(36)}" on every layer you add in this reply, so it shows as one layer group.]`
  );
}

/** The hint is for the agent: the chat shows only what the person wrote (also for reloaded history). */
export function stripCanvasHint(text: string): string {
  return text.replace(/\n\n\[(?:Canvas open: inbox_path=|Slides open: deck_id=)[^\n]*\]\s*$/, "");
}
