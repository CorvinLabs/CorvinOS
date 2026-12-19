import type { HLJSApi, Language, LanguageFn, Mode } from "highlight.js";

/**
 * Shell grammar that colours what a command line is made of: the command at
 * every command position, options, paths, operators and heredocs. highlight.js'
 * own bash grammar knows a fixed word list only, so `git`, `npm` or `--flag`
 * stay plain while `log` in `git log` is coloured as a builtin.
 *
 * No lookbehind: an engine without it throws when the RegExp is built, which
 * would take the whole bundle down.
 */
const KEYWORDS = ["if", "then", "else", "elif", "fi", "for", "while", "until", "in", "do", "done", "case", "esac", "function", "select"];
/** Keywords directly followed by a command. */
const LEADING = "if|then|else|elif|while|until|do";
/** Commands whose first plain argument is itself a command. */
const WRAPPERS = "sudo|xargs|exec|nohup|time|command";

const COMMAND = new RegExp(`(?!(?:${KEYWORDS.join("|")})(?![\\w./-]))[A-Za-z_.~][\\w.+~/-]*(?![\\w.+~/=()\\\\-])`);
const WRAPPER = new RegExp(`(?:${WRAPPERS})(?![\\w./=-])`);
const START = /^(?:\$ )?|&&|\|\|?|;|&(?!>)/;
const WS = /[ \t]*/;
const GAP = /[ \t]+/;

export const shell: LanguageFn = (hljs: HLJSApi): Language => {
  const VAR: Mode = {
    className: "variable",
    variants: [{ begin: /\$(?:[A-Za-z_]\w*|[\d#@*?$!-])/ }, { begin: /\$\{/, end: /\}/, contains: ["self"] }],
  };
  const SUBST: Mode = {
    variants: [
      { begin: [/\$\(/, WS, COMMAND], beginScope: { 3: "title.function" }, end: /\)/ },
      { begin: /\$\(/, end: /\)/ },
    ],
  };
  const GROUP: Mode = {
    variants: [
      { begin: [/\(/, WS, COMMAND], beginScope: { 3: "title.function" }, end: /\)/ },
      { begin: /\(/, end: /\)/ },
    ],
  };
  const ARITHMETIC: Mode = { begin: /\$?\(\(/, end: /\)\)/, contains: [hljs.NUMBER_MODE, VAR] };
  // Rules that can start anywhere bound their first run ({0,80}): unbounded, a
  // long blob is rescanned in full at every offset (quadratic).
  const inside: (Mode | "self")[] = [
    { match: /\\\r?\n[ \t]*(?:[\w./~][^\s"'$`;|&<>()\\]*)?/ },
    hljs.SHEBANG(),
    { match: [/^|[ \t;]/, /#.*$/], scope: { 2: "comment" } as unknown as string },
    { match: /<<</, scope: "operator" },
    hljs.END_SAME_AS_BEGIN({
      className: "string",
      begin: /<<-?[ \t]*["']?([A-Za-z_]\w*)["']?/,
      end: /^[ \t]*([A-Za-z_]\w*)[ \t]*$/,
    }),
    {
      match: [START, WS, WRAPPER, GAP, COMMAND],
      scope: { 1: "operator", 3: "title.function", 5: "title.function" } as unknown as string,
    },
    {
      match: [START, WS, /[A-Za-z_]\w*/, /=/, /[^\s"'$`();|&<>]*/, GAP, COMMAND],
      scope: { 1: "operator", 3: "variable", 4: "operator", 5: "string", 7: "title.function" } as unknown as string,
    },
    { match: [START, WS, COMMAND], scope: { 1: "operator", 3: "title.function" } as unknown as string },
    {
      match: [new RegExp(`\\b(?:${LEADING})\\b`), GAP, COMMAND],
      scope: { 1: "keyword", 3: "title.function" } as unknown as string,
    },
    { match: [/[ \t]/, /--?[A-Za-z][\w-]*/], scope: { 2: "option" } as unknown as string },
    { match: [/[A-Za-z_]\w{0,80}/, /=/], scope: { 1: "variable", 2: "operator" } as unknown as string },
    ARITHMETIC,
    { className: "string", begin: /"/, end: /"/, contains: [hljs.BACKSLASH_ESCAPE, ARITHMETIC, SUBST, VAR] },
    { className: "string", begin: /'/, end: /'/ },
    { match: /\\[^\r\n]/ },
    SUBST,
    GROUP,
    VAR,
    { className: "string", match: /https?:\/\/[^\s"'<>|;)]+/ },
    { className: "string", match: /[\w.@~*-]{0,80}(?:\/[\w.@*+~-]+)+\/?/ },
    { className: "operator", match: /\d?(?:>>?|<)(?:&\d)?|&>>?/ },
  ];
  SUBST.contains = inside as Mode[];
  GROUP.contains = inside as Mode[];
  return {
    name: "Shell",
    aliases: ["sh", "zsh", "shell", "shellscript"],
    keywords: { keyword: KEYWORDS, literal: ["true", "false"] },
    contains: inside as Mode[],
  };
};
