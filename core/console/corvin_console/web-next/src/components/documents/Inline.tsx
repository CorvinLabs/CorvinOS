/**
 * The inline markup of the document model, shown formatted. The same grammar as `inline.py` of the Documents plugin,
 * which makes the .docx: both are held to one table of examples (tests/unit/inline-markup.test.tsx).
 */
import * as React from "react";

const WORD = String.raw`[\p{L}\p{N}_]`;
const PATTERN = [
  String.raw`\\(?<esc>[\\*_~\x60\[\]])`,
  String.raw`\x60(?<c>[^\x60\n]+)\x60`,
  String.raw`(?<!\*)\*\*\*(?![\s*])(?<bi>[^*]+?)(?<![\s\\])\*\*\*(?!\*)`,
  String.raw`(?<!\*)\*\*(?![\s*])(?<b>.+?)(?<![\s\\])\*\*(?!\*)`,
  String.raw`(?<!${WORD})__(?![\s_])(?<u>.+?)(?<![\s_\\])__(?!${WORD})`,
  String.raw`(?<!~)~~(?![\s~])(?<s>.+?)(?<![\s~\\])~~(?!~)`,
  String.raw`\[(?<label>(?:\\.|[^\]\\])+)\]\((?<url>(?:https?:\/\/|mailto:)(?:[^()\s]|\([^()\s]*\))+)\)`,
  String.raw`(?<!${WORD}|\*)\*(?![\s*])(?<i>[^*]*?[^*\s\\])\*(?!${WORD}|\*)`,
].join("|");

export function Inline({ text }: { text: string }): React.ReactElement {
  const out: React.ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(new RegExp(PATTERN, "gsu"))) {
    if (m.index! > at) out.push(text.slice(at, m.index));
    const key = out.length;
    const g = m.groups!;
    if (g.esc !== undefined) out.push(g.esc);
    else if (g.c !== undefined) out.push(<code key={key} style={{ fontFamily: "monospace" }}>{g.c}</code>);
    else if (g.bi !== undefined) out.push(<strong key={key}><em><Inline text={g.bi} /></em></strong>);
    else if (g.b !== undefined) out.push(<strong key={key}><Inline text={g.b} /></strong>);
    else if (g.u !== undefined) out.push(<u key={key}><Inline text={g.u} /></u>);
    else if (g.s !== undefined) out.push(<s key={key}><Inline text={g.s} /></s>);
    else if (g.label !== undefined) {
      // Shown as a link, not followed: a click edits the text.
      out.push(<span key={key} title={g.url} style={{ color: "#1f5fbf", textDecoration: "underline" }}><Inline text={g.label} /></span>);
    } else out.push(<em key={key}><Inline text={g.i} /></em>);
    at = m.index! + m[0].length;
  }
  if (at < text.length) out.push(text.slice(at));
  return <>{out}</>;
}
