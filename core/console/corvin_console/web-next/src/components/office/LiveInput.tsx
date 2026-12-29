/**
 * A field of a file that the agent may change at the same time: it shows the server's value, and while somebody types
 * in it, what they type. Saved when it is left; a failed save keeps the text.
 */
import * as React from "react";

type Base = Omit<React.InputHTMLAttributes<HTMLInputElement> & React.TextareaHTMLAttributes<HTMLTextAreaElement>,
  "value" | "defaultValue" | "onChange" | "onBlur" | "onFocus" | "onKeyDown">;

export function LiveInput({ value, onSave, multiline, ...props }: Base & {
  value: string;
  /** Resolves to undefined when the save failed. */
  onSave: (text: string) => Promise<unknown> | void;
  multiline?: boolean;
}) {
  const [text, setText] = React.useState<string | null>(null);
  const typed = React.useRef<string | null>(null);
  const own = React.useRef<HTMLElement | null>(null);
  const save = React.useRef(onSave);
  save.current = onSave;
  const put = (next: string | null) => { typed.current = next; setText(next); };

  const leave = async () => {
    const mine = typed.current;
    if (mine === null) return;
    if (mine !== value) {
      const result = save.current(mine);
      typed.current = null; // saved once, also when the field goes away now
      if (result && (await result) === undefined) { typed.current = mine; return; }
    }
    if (document.activeElement !== own.current || typed.current === null) put(null);
  };
  // F5 starts the show, a click selects something else: the field can disappear without ever being left.
  React.useEffect(() => () => { if (typed.current !== null) void save.current(typed.current); }, []);

  const shared = {
    ...props,
    value: text ?? value,
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
      if (e.target.value === value) put(null);
      else put(e.target.value);
    },
    onBlur: () => void leave(),
    onKeyDown: (e: React.KeyboardEvent<HTMLElement>) => {
      if (e.nativeEvent.isComposing) return;
      if (e.key === "Enter" && !multiline) { e.preventDefault(); e.currentTarget.blur(); }
      else if (e.key === "Escape" && typed.current !== null) { e.stopPropagation(); put(null); }
    },
  };
  return multiline
    ? <textarea {...shared} ref={(el) => { own.current = el; }} />
    : <input {...shared} ref={(el) => { own.current = el; }} />;
}
