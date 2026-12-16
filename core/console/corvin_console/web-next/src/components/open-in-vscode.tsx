import { FileCode2 } from "lucide-react";
import { cn } from "@/lib/utils";

/**
 * "Open in VS Code" for one knowledge entity. `href` comes only from `@/lib/ide-link` (null = no link: not an entity this console
 * can name). The browser hands the `vscode://` URI to the operating system; the CorvinOS Chat extension only navigates.
 */
export function OpenInVsCode({ href, className }: { href: string | null; className?: string }) {
  if (!href) return null;
  return (
    <a href={href} data-testid="open-in-vscode"
      title="Opens this entry in VS Code (needs the CorvinOS Chat extension). The editor only shows it - nothing is run or changed."
      className={cn("inline-flex items-center gap-1 text-xs text-accent underline-offset-2 hover:underline", className)}>
      <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />Open in VS Code
    </a>
  );
}
