/**
 * api/canvas — the collaborative persistent canvas (ADR-2371 / CONCEPT-0154).
 * Backend: core/console/corvin_console/routes/canvas_routes.py.
 */

import { api, BASE } from "./client";

export type CanvasOwnerScope = "chat" | "project";

export interface CanvasLayer {
  layer_id: string;
  type: "image" | "stroke_group" | "text";
  added_by: "user" | "agent";
  created_at: number;
  asset_ref?: string | null;
  x: number;
  y: number;
  w: number;
  h: number;
  strokes: { points: [number, number][]; color: string; width: number }[];
  text: string;
  font: string;
}

export interface CanvasDoc {
  canvas_id: string;
  tenant_id: string;
  owner_scope: CanvasOwnerScope;
  owner_ref: string;
  title: string;
  order: number;
  version: number;
  layers: CanvasLayer[];
  created_at: number;
  updated_at: number;
}

export async function listCanvasSet(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
): Promise<{ canvases: CanvasDoc[] }> {
  return api(`/canvas/sets/${ownerScope}/${encodeURIComponent(ownerRef)}`);
}

export async function createCanvas(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  title: string,
  csrf: string,
): Promise<CanvasDoc> {
  return api(`/canvas/sets/${ownerScope}/${encodeURIComponent(ownerRef)}`, {
    method: "POST",
    csrf,
    body: { title },
  });
}

export async function getCanvas(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
): Promise<CanvasDoc> {
  return api(`/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}`);
}

export async function appendCanvasOp(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  op: string,
  layer: Partial<CanvasLayer>,
  baseVersion: number,
  csrf: string,
): Promise<CanvasDoc> {
  return api(`/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/ops`, {
    method: "POST",
    csrf,
    body: { op, layer, base_version: baseVersion },
  });
}

export function canvasAssetUrl(ownerScope: CanvasOwnerScope, ownerRef: string, canvasId: string, assetId: string): string {
  return `${BASE}/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/assets/${assetId}`;
}

export function canvasStreamUrl(ownerScope: CanvasOwnerScope, ownerRef: string, canvasId: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/v1/console/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/stream`;
}
