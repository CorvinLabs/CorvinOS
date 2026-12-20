import dockerfile from "highlight.js/lib/languages/dockerfile";
import powershell from "highlight.js/lib/languages/powershell";
import { common, createLowlight } from "lowlight";
import { shell } from "./shell-grammar";

// `shell` in highlight.js is the transcript grammar (colours only after a
// prompt). Models label plain scripts that way, so ours takes the name over.
const { shell: transcript, ...rest } = common;

/** The one language set for Markdown fences, tool cards, diffs and previews. */
export const CODE_LANGUAGES = { ...rest, console: transcript, bash: shell, powershell, dockerfile };

export const lowlight = createLowlight(CODE_LANGUAGES);

const BY_EXTENSION: Record<string, string> = {
  htm: "xml", svg: "xml", vue: "xml", cfg: "ini", conf: "ini", env: "ini",
  psm1: "powershell", psd1: "powershell", pyi: "python", scss: "scss",
};

/** Language for a file path (either slash style), or null to show it plain. */
export function languageForPath(path: string | null | undefined): string | null {
  const name = (path ?? "").split(/[\\/]/).pop()!.toLowerCase();
  if (name === "dockerfile" || name === "makefile") return name;
  const dot = name.lastIndexOf(".");
  if (dot < 0) return null;
  const ext = name.slice(dot + 1);
  const lang = BY_EXTENSION[ext] ?? ext;
  return lang !== "txt" && lowlight.registered(lang) ? lang : null;
}
