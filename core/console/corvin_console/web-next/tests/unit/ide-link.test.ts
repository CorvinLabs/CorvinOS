/**
 * "Open in VS Code" link builder (Corvin-Knowledge ADR-2353 decision 6, T-0607).
 *
 * The link must be exactly what the CorvinOS Chat extension's URI handler accepts - path /open, keys ref + optional project,
 * ref an entity reference - and the builder must refuse everything that is not an entity uid/id (paths, schemes, "..", symbols,
 * commits, free text). The cross-check reads the handler and the shared grammar module from the plugin checkout when one is present
 * (IDE_CHAT_DIR, default the navigation worktree); without it that block is skipped, the contract block still runs.
 */
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  IDE_LINK_KEYS, IDE_REF_MAX, VSCODE_EXTENSION_AUTHORITY, VSCODE_OPEN_PATH, ideRef, vscodeLink, vscodeLinkForCard, vscodeLinkForEntity,
} from "@/lib/ide-link";

const UID = "01M9ZDR59WP80TA8XN760VEKC3";

describe("vscodeLink - the contract", () => {
  it("builds the deep link from a uid and a project", () => {
    expect(vscodeLink(`kb:${UID}`, "injectinator"))
      .toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}&project=injectinator`);
  });

  it("omits project when none is shown, and accepts a bare entity id", () => {
    expect(vscodeLink("ADR-0264")).toBe("vscode://corvinos.corvinos-chat/open?ref=ADR-0264");
    expect(vscodeLink("T-0607", null)).toBe("vscode://corvinos.corvinos-chat/open?ref=T-0607");
    for (const id of ["CONCEPT-0146", "IDEA-0001", "PLAN-0976", "REVIEW-0093", "NOTE-0024", "E-070", "I-18"]) {
      expect(vscodeLink(id)).toBe(`vscode://corvinos.corvinos-chat/open?ref=${id}`);
    }
  });

  it("parses back to exactly path /open with the keys ref and project", () => {
    const u = new URL(vscodeLink(`kb:${UID}`, "corvin")!);
    expect(u.protocol).toBe("vscode:");
    expect(u.host).toBe(VSCODE_EXTENSION_AUTHORITY);
    expect(u.pathname).toBe(VSCODE_OPEN_PATH);
    expect([...u.searchParams.keys()]).toEqual(["ref", "project"]);
    expect(u.searchParams.get("ref")).toBe(`kb:${UID}`);
    expect(u.hash).toBe("");
  });

  it("refuses paths, schemes, traversal, symbols, commits and free text", () => {
    const refused = [
      "", " ", "../../x", "/etc/passwd:1", "src/.env:1", ".env", "core/x.py", "repo:CorvinOS/core/x.py", "core/x.py::fn",
      "commit:abcdef1", "abcdef1234", "javascript:alert(1)", "https://evil.example/ADR-0001", "file:///etc/passwd",
      "corvin://kb/corvin/ADR-0001", "kb:ADR-0001", `kb:${UID}@T-0607`, `kb:${UID}/x`, UID.toLowerCase(), `kb:${UID}0`,
      "ADR-0264 and more", "ADR-0264\n", "adr-0264", "T-1", "X-0001", "ADR-0264&project=evil", `kb:${UID}&x=1`,
      "kb:" + "0".repeat(IDE_REF_MAX),
    ];
    for (const r of refused) expect(vscodeLink(r), r).toBeNull();
    // a bare 26-character uid is not a reference in TEXT; vscodeLink takes references only
    expect(vscodeLink(UID)).toBeNull();
  });

  it("refuses an invalid project instead of passing it on", () => {
    for (const p of ["Evil", "a/b", "..", "-x", "a".repeat(29), "x&ref=ADR-0001", "x y", ""]) {
      expect(vscodeLink("ADR-0264", p), p).toBeNull();
    }
  });
});

describe("entity and card adapters", () => {
  it("a reader entity: uid -> kb:<uid>, id -> id, anything else -> no link", () => {
    expect(ideRef(UID)).toBe(`kb:${UID}`);
    expect(ideRef(`kb:${UID}`)).toBe(`kb:${UID}`);
    expect(ideRef("ADR-2353")).toBe("ADR-2353");
    expect(ideRef("docs/x.md")).toBeNull();
    expect(ideRef(42)).toBeNull();
    expect(vscodeLinkForEntity(UID, "corvin")).toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}&project=corvin`);
    expect(vscodeLinkForEntity("ADR-2353", null)).toBe("vscode://corvinos.corvinos-chat/open?ref=ADR-2353");
    expect(vscodeLinkForEntity(`${UID}@injectinator`, null)).toBeNull();   // a joined-view node key is not an entity key
    expect(vscodeLinkForEntity(null)).toBeNull();
  });

  it("a board card: kb:<uid>@<project>, the legacy prj- label, and nothing for a manual card", () => {
    expect(vscodeLinkForCard(`kb:${UID}@injectinator`)).toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}&project=injectinator`);
    expect(vscodeLinkForCard(`kb:${UID}`, ["prj-trading", "x"])).toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}&project=trading`);
    expect(vscodeLinkForCard(`kb:${UID}`)).toBe(`vscode://corvinos.corvinos-chat/open?ref=kb%3A${UID}`);
    expect(vscodeLinkForCard(null)).toBeNull();
    expect(vscodeLinkForCard("GH-12", ["prj-trading"])).toBeNull();
    expect(vscodeLinkForCard("kb:01TASK")).toBeNull();
    expect(vscodeLinkForCard(`kb:${UID}@Evil/../x`)).toBeNull();
  });
});

// ---- cross-check against the real handler (Corvin-Marketplace ide_chat) ---------------------------------------------------------------

const PLUGIN_DIR = process.env.IDE_CHAT_DIR ?? "/tmp/idechat/wt-nav/plugins/buildin/integration/ide_chat";
const KBNAV = path.join(PLUGIN_DIR, "vscode/src/kbnav.js");
const REFS = path.join(PLUGIN_DIR, "vscode/lib/kb-refs.js");   // the copy kbnav.js require()s (built from shared/webview/kb-refs.js)
const PKG = path.join(PLUGIN_DIR, "vscode/package.json");
const HAVE_PLUGIN = [KBNAV, REFS, PKG].every((f) => existsSync(f));

describe.skipIf(!HAVE_PLUGIN)("cross-check with the extension's URI handler", () => {
  const src = HAVE_PLUGIN ? readFileSync(KBNAV, "utf8") : "";
  const handler = src.slice(src.indexOf("async handleUri(uri)"));

  it("the extension identity, path, keys and length limit are the ones this module emits", () => {
    const pkg = JSON.parse(readFileSync(PKG, "utf8"));
    expect(`${pkg.publisher}.${pkg.name}`).toBe(VSCODE_EXTENSION_AUTHORITY);
    expect(pkg.activationEvents).toContain("onUri");
    expect(handler).toContain(`uri.path !== "${VSCODE_OPEN_PATH}"`);
    const keysLine = /keys\.some\(\(k\) => ([^)]*)\)/.exec(handler);
    expect(keysLine, "the handler's key allowlist").not.toBeNull();
    const accepted = [...keysLine![1].matchAll(/k !== "([a-z]+)"/g)].map((m) => m[1]).sort();
    expect(accepted).toEqual([...IDE_LINK_KEYS].sort());
    expect(Number(/const URI_REF_MAX = (\d+);/.exec(src)?.[1])).toBe(IDE_REF_MAX);
    const kinds = [...(/r\.kind === "id" \|\| r\.kind === "qualified" \|\| r\.kind === "uid"/.exec(handler) ?? [""])[0].matchAll(/"([a-z]+)"/g)].map((m) => m[1]);
    expect(kinds).toEqual(["id", "qualified", "uid"]);
  });

  it("every link this module builds passes the handler's checks, and the refused forms are refused there too", () => {
    // the grammar module is a function wrapper that sets module.exports when `module` exists (ADR-2351 decision 9); the plugin
    // package is "type": "module", so evaluate it as the host's require() does rather than import it
    const mod: { exports: unknown } = { exports: {} };
    new Function("module", "window", "globalThis", readFileSync(REFS, "utf8"))(mod, undefined, {});
    const Refs = mod.exports as { parseRef: (s: string) => { kind: string } | null };
    // what handleUri does: VS Code hands it the DECODED query; it reads it with URLSearchParams, checks the keys, then parseRef
    const handlerAccepts = (link: string): boolean => {
      const u = new URL(link);
      if (u.host !== VSCODE_EXTENSION_AUTHORITY || u.pathname !== VSCODE_OPEN_PATH) return false;
      const q = new URLSearchParams(decodeURIComponent(u.search.slice(1)));
      const keys = [...q.keys()];
      if (keys.some((k) => k !== "ref" && k !== "project") || keys.filter((k) => k === "ref").length !== 1
        || keys.filter((k) => k === "project").length > 1) return false;
      const ref = q.get("ref") ?? "";
      const r = ref.length <= IDE_REF_MAX ? Refs.parseRef(ref) : null;
      return !!r && ["id", "qualified", "uid"].includes(r.kind);
    };
    const built = [
      vscodeLink(`kb:${UID}`, "injectinator"), vscodeLink("ADR-0264"), vscodeLink("T-0607", "corvin"),
      vscodeLinkForCard(`kb:${UID}@trading`), vscodeLinkForEntity("CONCEPT-0146", null), vscodeLinkForEntity(UID, "corvin"),
    ];
    for (const l of built) expect(handlerAccepts(l!), l!).toBe(true);
    // negative control: the same handler check refuses a path, a repo path, a symbol and an extra key
    for (const bad of ["ref=src%2F.env%3A1", "ref=repo%3ACorvinOS%2Fx.py", "ref=core%2Fx.py%3A%3Afn", "ref=ADR-0264&cmd=x"]) {
      expect(handlerAccepts(`vscode://${VSCODE_EXTENSION_AUTHORITY}${VSCODE_OPEN_PATH}?${bad}`), bad).toBe(false);
    }
  });
});
