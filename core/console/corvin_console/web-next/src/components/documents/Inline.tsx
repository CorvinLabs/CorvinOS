/** The inline markup of the document model, shown formatted (mirrors `spans` in the plugin's export). */
import * as React from "react";

const PATTERN =
  /(\*\*([\s\S]+?)\*\*)|(__([\s\S]+?)__)|(~~([\s\S]+?)~~)|(`([^`]+)`)|(\[([^\]]+)\]\(((?:https?:\/\/|mailto:)[^)\s]+)\))|(\*([^*\s](?:[^*]*[^*\s])?)\*)/;

export function Inline({ text }: { text: string }): React.ReactElement {
  const out: React.ReactNode[] = [];
  let rest = text;
  while (rest) {
    const m = PATTERN.exec(rest);
    if (!m) break;
    if (m.index) out.push(rest.slice(0, m.index));
    const key = out.length;
    if (m[2] !== undefined) out.push(<strong key={key}><Inline text={m[2]} /></strong>);
    else if (m[4] !== undefined) out.push(<u key={key}><Inline text={m[4]} /></u>);
    else if (m[6] !== undefined) out.push(<s key={key}><Inline text={m[6]} /></s>);
    else if (m[8] !== undefined) out.push(<code key={key} style={{ fontFamily: "monospace" }}>{m[8]}</code>);
    else if (m[10] !== undefined) {
      // Shown as a link, not followed: a click edits the text.
      out.push(<span key={key} title={m[11]} style={{ color: "#1f5fbf", textDecoration: "underline" }}><Inline text={m[10]} /></span>);
    } else out.push(<em key={key}><Inline text={m[13]!} /></em>);
    rest = rest.slice(m.index + m[0].length);
  }
  out.push(rest);
  return <>{out}</>;
}
