import * as React from "react";
import { lowlight } from "@/lib/code-languages";
import { cn } from "@/lib/utils";
import "@/theme/syntax.css";

/** Longer text is shown plain: tokenising it would block the chat. */
export const MAX_HIGHLIGHT_CHARS = 50_000;

type Nodes = ReturnType<typeof lowlight.highlight>["children"];

// Tokens become React elements, never an HTML string: tool input is untrusted.
function toReact(nodes: Nodes): React.ReactNode[] {
  return nodes.map((n, i) => {
    if (n.type === "text") return n.value;
    if (n.type !== "element") return null;
    const cls = n.properties.className;
    return (
      <span key={i} className={Array.isArray(cls) ? cls.join(" ") : undefined}>
        {toReact(n.children as Nodes)}
      </span>
    );
  });
}

/** Inline `<code>` with VS Code colours; the caller supplies the `<pre>` or line. */
export const HighlightedCode = React.memo(function HighlightedCode({
  code,
  language,
  className,
  ...rest
}: { code: string; language: string | null } & Omit<React.HTMLAttributes<HTMLElement>, "children">) {
  const body = React.useMemo(() => {
    if (!language || code.length > MAX_HIGHLIGHT_CHARS || !lowlight.registered(language)) return code;
    return toReact(lowlight.highlight(language, code).children);
  }, [code, language]);
  return (
    <code className={cn("hljs font-mono", language && `language-${language}`, className)} {...rest}>
      {body}
    </code>
  );
});
