/**
 * "Open in VS Code" links (Corvin-Knowledge ADR-2353 decision 6, grammar ADR-2351).
 *
 * The console builds a deep link into the CorvinOS Chat extension and hands it to the browser; it calls nothing on the IDE. The
 * extension's URI handler (Corvin-Marketplace `ide_chat/vscode/src/kbnav.js::handleUri`) accepts exactly
 * `vscode://corvinos.corvinos-chat/open?ref=<entity reference>[&project=<id>]` - path `/open`, no other key, `ref` at most 2 048
 * characters and an ENTITY reference only (an id, `kb:<uid>` or `corvin://kb/<project>/...`); a path, `repo:` path, symbol or
 * commit is refused there.
 *
 * This module emits a strict subset of that: `ref` is `kb:<ULID>` (preferred - a uid is unambiguous across knowledge bases) or a
 * bare entity id, taken from a structured field of the entity the page shows (its uid / id, a card's `external_ref`), never from
 * model output or rendered text. Anything else yields null, and the caller renders no link. No other IDE scheme is generated.
 */

/** `<publisher>.<name>` of the CorvinOS Chat extension (its package.json) - VS Code routes `vscode://<this>/...` to it. */
export const VSCODE_EXTENSION_AUTHORITY = "corvinos.corvinos-chat";
/** The only path the extension's handler serves. */
export const VSCODE_OPEN_PATH = "/open";
/** The only query keys the handler accepts (it refuses a link carrying any other). */
export const IDE_LINK_KEYS = ["ref", "project"] as const;
/** The handler's `URI_REF_MAX`. */
export const IDE_REF_MAX = 2048;

/** A uid as the engine writes it (kb_lib.ULID_RE, Crockford base32). */
const ULID_RE = /^[0-9A-HJKMNP-TV-Z]{26}$/;
/** An entity id of the reference grammar (kb-refs.js ID_SRC). */
const ENTITY_ID_RE = /^(?:(?:ADR|CONCEPT|IDEA|PLAN|REVIEW|NOTE)-\d{3,5}|[TE]-\d{3,5}|I-\d{2,3})$/;
/** A project id (kb-refs.js PROJECT_RE, the console's project ids). */
const PROJECT_RE = /^[a-z0-9][a-z0-9-]{0,27}$/;

/**
 * The reference the link may carry for an entity key: a uid (bare from a structured field, or `kb:<uid>`) becomes `kb:<uid>`,
 * an entity id stays as it is; anything else - a path, a URL, a scheme, `..`, a symbol, a commit, free text - is null.
 */
export function ideRef(key: unknown): string | null {
  if (typeof key !== "string") return null;
  const k = key.startsWith("kb:") ? key.slice(3) : key;
  if (ULID_RE.test(k)) return `kb:${k}`;
  if (key === k && ENTITY_ID_RE.test(k)) return k;
  return null;
}

/**
 * `vscode://corvinos.corvinos-chat/open?ref=<ref>[&project=<project>]`, or null when `ref` is not `kb:<ULID>` / an entity id or a
 * given project is not a valid project id (the handler would refuse the whole link, so none is rendered).
 */
export function vscodeLink(ref: string, project?: string | null): string | null {
  if (typeof ref !== "string" || ref.length > IDE_REF_MAX || ideRef(ref) !== ref) return null;
  if (project !== undefined && project !== null && (typeof project !== "string" || !PROJECT_RE.test(project))) return null;
  const q = `ref=${encodeURIComponent(ref)}${project ? `&project=${encodeURIComponent(project)}` : ""}`;
  return `vscode://${VSCODE_EXTENSION_AUTHORITY}${VSCODE_OPEN_PATH}?${q}`;
}

/** The link for a knowledge-graph entity (the reader's `entity.id` is its uid, or its id when it has none). */
export function vscodeLinkForEntity(entityKey: string | null | undefined, project?: string | null): string | null {
  const ref = ideRef(entityKey);
  return ref ? vscodeLink(ref, project) : null;
}

/**
 * The link for a task-board card: only a knowledge-base card (`external_ref` `kb:<uid>@<project>`, or `kb:<uid>` plus a legacy
 * `prj-<id>` label - the same rule as `service.project_of_card`); a manual card or a malformed reference has none.
 */
export function vscodeLinkForCard(externalRef: string | null | undefined, labels: readonly string[] = []): string | null {
  if (typeof externalRef !== "string" || !externalRef.startsWith("kb:")) return null;
  const at = externalRef.indexOf("@");
  const uid = at < 0 ? externalRef.slice(3) : externalRef.slice(3, at);
  if (!ULID_RE.test(uid)) return null;
  let project: string | null = at < 0 ? null : externalRef.slice(at + 1) || null;
  if (at < 0) {
    const l = labels.find((x) => typeof x === "string" && x.startsWith("prj-") && x.length > 4);
    project = l ? l.slice(4) : null;
  }
  return vscodeLink(`kb:${uid}`, project);
}
