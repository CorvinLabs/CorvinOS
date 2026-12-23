// ADR-2368 (T-0668): the console's panel catalog, derived at BUILD time from the one hand-maintained list - NAV_GROUPS in
// src/components/layout.tsx - and emitted as panel-catalog.json next to index.html. The running console serves the catalog of the
// build it serves (routes/capabilities.py), merged with the manifest's plugin panels; there is no second list to keep in step.
// Parsed with the TypeScript compiler API (no regexes over source): object literals only, values must be string/boolean/array
// literals; an icon is recorded by its identifier name. A NAV_GROUPS that cannot be read fails the build loudly.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

export function readCatalog(layoutFile) {
  const src = ts.createSourceFile(layoutFile, fs.readFileSync(layoutFile, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let groups = null;
  const visit = (n) => {
    if (ts.isVariableDeclaration(n) && n.name.getText() === "NAV_GROUPS" && n.initializer && ts.isArrayLiteralExpression(n.initializer)) groups = n.initializer;
    else ts.forEachChild(n, visit);
  };
  visit(src);
  if (!groups) throw new Error("panel catalog: NAV_GROUPS not found in layout.tsx");
  const value = (e) => {
    if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return e.text;
    if (e.kind === ts.SyntaxKind.TrueKeyword) return true;
    if (e.kind === ts.SyntaxKind.FalseKeyword) return false;
    if (ts.isArrayLiteralExpression(e)) return e.elements.map(value);
    if (ts.isAsExpression(e) || ts.isSatisfiesExpression?.(e)) return value(e.expression);
    if (ts.isIdentifier(e)) return { identifier: e.text };
    return undefined;
  };
  const obj = (o) => Object.fromEntries(o.properties.filter(ts.isPropertyAssignment).map((p) => [p.name.getText(), p.initializer]));
  const panels = [];
  for (const g of groups.elements) {
    if (!ts.isObjectLiteralExpression(g)) continue;
    const gp = obj(g);
    const gid = value(gp.id);
    const glabel = gp.label ? value(gp.label) : undefined;
    const items = gp.items && ts.isArrayLiteralExpression(gp.items) ? gp.items.elements : [];
    for (const it of items) {
      if (!ts.isObjectLiteralExpression(it)) continue;
      const p = obj(it);
      const route = value(p.to);
      if (typeof route !== "string" || !route.startsWith("/app/")) continue;
      const icon = p.icon ? value(p.icon) : null;
      const entry = { id: route.slice(5).replace(/\/.*$/, ""), route, title: value(p.label), group: gid, group_label: glabel ?? null,
        icon: icon && icon.identifier ? icon.identifier : null, sensitive: value(p.sensitive ?? ts.factory.createFalse()) === true,
        ide: p.ide === undefined ? true : value(p.ide) !== false };
      for (const k of ["requiredFlag", "requiredCapability"]) if (p[k]) entry[k] = value(p[k]);
      if (p.requiredTier) entry.requiredTier = value(p.requiredTier);
      panels.push(entry);
    }
  }
  if (panels.length < 5) throw new Error(`panel catalog: only ${panels.length} panels read from NAV_GROUPS - the parser no longer understands it`);
  // never on a sensitive panel or the chat (review finding 12): a marker there fails the build, the server drops it as well
  const closed = new Set([...panels.filter((p) => p.sensitive).map((p) => p.id), ...NEVER_CONTROLLED]);
  const elements = readElements(path.join(path.dirname(layoutFile), ".."), new Set(panels.map((p) => p.id)), closed);
  for (const p of panels) p.elements = elements.get(p.id) || [];
  return { format: "corvin.panel-catalog", version: 1, source: "NAV_GROUPS (src/components/layout.tsx)", panels };
}

/**
 * ADR-2370 (T-0676): the elements Corvin may operate in a console page, DECLARED in the source - `data-ide-el="<panel>.<element>"` with
 * `data-ide-kind="field|button"`, `data-ide-label="..."` and, on a button, an optional bare `data-ide-safe`. Read here at BUILD time from
 * every .tsx under src/: only these ids are ever controllable; an element that shows up in the DOM at runtime (rendered markdown, data) never
 * is. The id's prefix names its panel. A non-literal value, an unknown kind, a duplicate id or an unknown panel fails the build.
 */
/** Panels whose pages may never declare controllable elements, whatever NAV_GROUPS says (mirrors capabilities.SENSITIVE_PANEL_IDS + the chat). */
export const NEVER_CONTROLLED = ["chat", "api-keys", "tenant-backup", "compliance", "people", "orgs", "license", "licensing-audit", "consent", "secrets", "vault"];

export function readElements(srcDir, panelIds, closed = new Set(NEVER_CONTROLLED)) {
  const out = new Map();
  const seen = new Set();
  const files = [];
  const walk = (d) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) { const f = path.join(d, e.name); if (e.isDirectory()) walk(f); else if (/\.(tsx|jsx)$/.test(e.name)) files.push(f); } };
  walk(srcDir);
  for (const file of files) {
    const text = fs.readFileSync(file, "utf8");
    if (!text.includes("data-ide-el")) continue;
    const src = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const visit = (n) => {
      if (ts.isJsxAttributes(n)) {
        const attrs = new Map(n.properties.filter(ts.isJsxAttribute).map((a) => [a.name.getText(), a]));
        const el = attrs.get("data-ide-el");
        if (el && n.properties.some(ts.isJsxSpreadAttribute)) {
          throw new Error(`${path.relative(srcDir, file)}: an element with data-ide-el must not take spread props ({...x}) - they could override its id (ADR-2370)`);
        }
        if (el) {
          const lit = (name) => {
            const a = attrs.get(name);
            if (!a) return undefined;
            if (!a.initializer) return true;                                      // a bare attribute
            if (ts.isStringLiteral(a.initializer)) return a.initializer.text;
            throw new Error(`${path.relative(srcDir, file)}: ${name} must be a literal string (ADR-2370), not an expression`);
          };
          const id = lit("data-ide-el");
          const kind = lit("data-ide-kind");
          const label = lit("data-ide-label");
          const where = path.relative(srcDir, file);
          if (typeof id !== "string" || !/^[a-z0-9-]+\.[a-z0-9][a-z0-9-]{0,47}$/.test(id)) throw new Error(`${where}: data-ide-el "${id}" must be "<panel>.<element>" (ADR-2370)`);
          if (kind !== "field" && kind !== "button") throw new Error(`${where}: ${id}: data-ide-kind must be "field" or "button"`);
          if (typeof label !== "string" || !label.trim() || label.length > 80) throw new Error(`${where}: ${id}: data-ide-label is required (at most 80 characters)`);
          const panel = id.split(".")[0];
          if (!panelIds.has(panel)) throw new Error(`${where}: ${id}: no console panel "${panel}" in NAV_GROUPS`);
          if (closed.has(panel)) throw new Error(`${where}: ${id}: "${panel}" is sensitive or the chat - Corvin never operates it, so it declares no elements (ADR-2370)`);
          if (seen.has(id)) throw new Error(`${where}: ${id} is declared twice - an element id is unique (ADR-2370)`);
          seen.add(id);
          if (!out.has(panel)) out.set(panel, []);
          out.get(panel).push({ id, kind, label, safe: kind === "button" && lit("data-ide-safe") === true });
        }
      }
      ts.forEachChild(n, visit);
    };
    visit(src);
  }
  return out;
}

/** The vite plugin: emits panel-catalog.json into whatever outDir the build writes (dist/ or console-deploy.sh's dist.next/). */
export default function panelCatalog() {
  return {
    name: "corvin-panel-catalog",
    generateBundle() {
      const cat = readCatalog(path.resolve(path.dirname(fileURLToPath(import.meta.url)), "src/components/layout.tsx"));
      this.emitFile({ type: "asset", fileName: "panel-catalog.json", source: JSON.stringify(cat, null, 1) });
    },
  };
}
