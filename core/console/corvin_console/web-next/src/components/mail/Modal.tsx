/** A native modal dialog: focus trap, Escape and the top layer come with it (also inside a VS Code webview). */
import * as React from "react";
import { cn } from "@/lib/utils";

export function Modal({ label, onClose, className, children }: {
  label: string;
  onClose: () => void;
  className?: string;
  children: React.ReactNode;
}) {
  const box = React.useRef<HTMLDialogElement>(null);
  React.useEffect(() => {
    const dialog = box.current!;
    const before = document.activeElement;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    return () => { if (before instanceof HTMLElement && before.isConnected) before.focus(); };
  }, []);
  return (
    <dialog ref={box} aria-label={label} onCancel={(e) => { e.preventDefault(); onClose(); }} onKeyDown={(e) => e.stopPropagation()}
      className={cn("m-auto max-h-[92vh] w-[calc(100%-2rem)] max-w-lg overflow-auto rounded-lg border border-border bg-background p-4 text-foreground shadow-xl backdrop:bg-black/60", className)}>
      {children}
    </dialog>
  );
}
