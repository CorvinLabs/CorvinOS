// ADR-2368 (T-0668): the console's panel catalog, derived at BUILD time from the one hand-maintained list - NAV_GROUPS in
// src/components/layout.tsx - and emitted as panel-catalog.json next to index.html. The running console serves the catalog of the
// build it serves (routes/capabilities.py), merged with the manifest's plugin panels; there is no second list to keep in step.
// Parsed with the TypeScript compiler API (no regexes over source): object literals only, values must be string/boolean/array
// literals; an icon is recorded by its identifier name. A NAV_GROUPS that cannot be read fails the build loudly.
import fs from "node:fs";
import path from "node:path";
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
  return { format: "corvin.panel-catalog", version: 1, source: "NAV_GROUPS (src/components/layout.tsx)", panels };
}

/** The vite plugin: emits panel-catalog.json into whatever outDir the build writes (dist/ or console-deploy.sh's dist.next/). */
export default function panelCatalog() {
  return {
    name: "corvin-panel-catalog",
    generateBundle() {
      const cat = readCatalog(path.resolve(path.dirname(new URL(import.meta.url).pathname), "src/components/layout.tsx"));
      this.emitFile({ type: "asset", fileName: "panel-catalog.json", source: JSON.stringify(cat, null, 1) });
    },
  };
}
