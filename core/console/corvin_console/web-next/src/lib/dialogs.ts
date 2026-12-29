/**
 * Questions inside the page. `window.prompt` and `window.confirm` do nothing in an embedded page (a VS Code window, a
 * sandboxed frame): the button behind them looked dead there. The native <dialog> brings focus trap, Escape and the
 * top layer.
 */
const button = "rounded-md border px-3 py-1 text-xs";

function ask<T>(title: string, detail: string | undefined, okLabel: string, field: HTMLInputElement | null, value: () => T, none: T, only = false): Promise<T> {
  return new Promise((resolve) => {
    const before = document.activeElement;
    const box = document.createElement("dialog");
    box.setAttribute("aria-label", title);
    box.className = "m-auto w-full max-w-sm rounded-lg border border-border bg-background p-4 text-foreground shadow-xl backdrop:bg-black/60";
    const form = document.createElement("form");
    form.className = "flex flex-col gap-3";
    const head = document.createElement("h2");
    head.className = "text-sm font-semibold";
    head.textContent = title;
    form.append(head);
    if (detail) {
      const text = document.createElement("p");
      text.className = "whitespace-pre-line text-xs text-muted-foreground";
      text.textContent = detail;
      form.append(text);
    }
    if (field) form.append(field);
    const row = document.createElement("div");
    row.className = "flex justify-end gap-2";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = `${button} border-border hover:border-accent`;
    cancel.textContent = "Cancel";
    const ok = document.createElement("button");
    ok.type = "submit";
    ok.className = `${button} border-accent bg-accent text-accent-foreground`;
    ok.textContent = okLabel;
    row.append(...(only ? [ok] : [cancel, ok]));
    form.append(row);
    box.append(form);

    let done = false;
    const finish = (result: T) => {
      if (done) return;
      done = true;
      box.remove();
      if (before instanceof HTMLElement && before.isConnected) before.focus();
      resolve(result);
    };
    // Keys typed here belong to the question, not to the page's shortcuts.
    box.addEventListener("keydown", (e) => e.stopPropagation());
    form.addEventListener("submit", (e) => { e.preventDefault(); finish(value()); });
    cancel.addEventListener("click", () => finish(none));
    box.addEventListener("cancel", (e) => { e.preventDefault(); finish(none); });
    // In full screen only what is inside the full-screen element is visible.
    (document.fullscreenElement ?? document.body).append(box);
    if (typeof box.showModal === "function") box.showModal();
    else box.setAttribute("open", "");
    if (field) field.select();
    else ok.focus();
  });
}

/** Yes or no. What follows the question in the same text becomes its explanation. */
export function askConfirm(question: string, options: { detail?: string; ok?: string } = {}): Promise<boolean> {
  const end = question.lastIndexOf("? ");
  const [title, more] = end > 0 ? [question.slice(0, end + 1), question.slice(end + 2)] : [question, undefined];
  return ask(title, options.detail ?? more, options.ok ?? "OK", null, () => true, false);
}

/** Something the person has to read before going on. */
export const tell = (title: string, detail?: string): Promise<boolean> => ask(title, detail, "OK", null, () => true, true, true);

/** One line of text, trimmed; null when cancelled. */
export function askText(title: string, initial = "", options: { detail?: string; ok?: string; maxLength?: number } = {}): Promise<string | null> {
  const field = document.createElement("input");
  field.setAttribute("aria-label", title);
  field.value = initial;
  field.maxLength = options.maxLength ?? 200;
  field.className = "rounded-md border border-border bg-card px-2 py-1 text-sm";
  return ask<string | null>(title, options.detail, options.ok ?? "OK", field, () => field.value.trim(), null);
}
