/**
 * The main chat's canvas uses a VENDORED copy of the shared paint program (public/canvas-panel/).
 * The source of truth lives in Corvin-Marketplace; this test fails when the copy drifts from it.
 * Run scripts/sync-canvas-panel.sh to refresh the copy. Skipped when the marketplace checkout is
 * not present on this machine (CI without the sibling repo).
 */
import { existsSync, readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const here = dirname(fileURLToPath(import.meta.url));
const vendored = join(here, "../../public/canvas-panel/canvas-panel.js");
const marketplace =
  process.env.CORVIN_MARKETPLACE_ROOT ??
  join(process.env.HOME ?? "", "projects/Corvin-Marketplace");
const source = join(marketplace, "plugins/buildin/integration/ide_chat/shared/webview/canvas-panel.js");

describe("vendored canvas panel", () => {
  it("is present in the console build", () => {
    expect(existsSync(vendored)).toBe(true);
  });

  it.skipIf(!existsSync(source))("matches the marketplace source byte for byte", () => {
    expect(readFileSync(vendored, "utf8")).toBe(readFileSync(source, "utf8"));
  });
});
