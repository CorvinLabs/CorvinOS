/**
 * The keys of a presentation: PowerPoint's (and so those of presentation clickers: PageUp/PageDown, ".")
 * plus Enter for the spoken narration.
 */
export type PresentAction =
  | "next" | "previous" | "first" | "last" | "enter" | "voice" | "restart" | "back5" | "forward5"
  | "black" | "white" | "video" | "exit" | "help";

export function presentAction(key: string, shift: boolean): PresentAction | null {
  if (shift && key === "ArrowLeft") return "back5";
  if (shift && key === "ArrowRight") return "forward5";
  switch (key) {
    case "ArrowRight": case "ArrowDown": case "PageDown": case " ": case "n": case "N": return "next";
    case "ArrowLeft": case "ArrowUp": case "PageUp": case "Backspace": return "previous";
    case "Home": return "first";
    case "End": return "last";
    case "Enter": return "enter";
    case "p": case "P": return "voice";
    case "r": case "R": return "restart";
    case "b": case "B": case ".": return "black";
    case "w": case "W": case ",": return "white";
    case "v": case "V": return "video";
    case "Escape": return "exit";
    case "h": case "H": case "?": return "help";
    default: return null;
  }
}

export const KEY_HELP: [string, string][] = [
  ["Enter or P", "Play / pause the narration"],
  ["→  Space  PageDown  click", "Next slide"],
  ["←  Backspace  PageUp", "Previous slide"],
  ["Number, then Enter", "Go to that slide"],
  ["Shift + ← / →", "Narration 5 seconds back / forward"],
  ["R", "Narration from the start"],
  ["V", "Play / pause the video"],
  ["B  or  .", "Black screen"],
  ["W  or  ,", "White screen"],
  ["Home / End", "First / last slide"],
  ["F", "Full screen (audience window)"],
  ["Esc", "End the presentation"],
];
