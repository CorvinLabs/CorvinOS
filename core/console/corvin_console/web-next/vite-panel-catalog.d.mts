// Types for vite-panel-catalog.mjs (ADR-2368): the build-time panel catalog plugin.
import type { Plugin } from "vite";
export function readCatalog(layoutFile: string): { format: string; version: number; source: string; panels: Record<string, unknown>[] };
export default function panelCatalog(): Plugin;
