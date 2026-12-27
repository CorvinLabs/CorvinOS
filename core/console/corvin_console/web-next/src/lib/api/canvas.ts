/**
 * api/canvas — the collaborative persistent canvas (ADR-2371 / CONCEPT-0154).
 * Backend: core/console/corvin_console/routes/canvas_routes.py.
 */

import { api, BASE } from "./client";

export type CanvasOwnerScope = "chat" | "project";

export interface CanvasStroke {
  points: [number, number][];
  color: string;
  width: number;
  shape?: string | null;
  fill?: boolean;
  fill_color?: string | null;
  dash?: string;
  opacity?: number;
  shadow?: { color: string; blur: number; dx: number; dy: number } | null;
}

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
  strokes: CanvasStroke[];
  text: string;
  font: string;
  style?: Record<string, unknown>;
  group?: string | null;
  opacity?: number;
  shadow?: { color: string; blur: number; dx: number; dy: number } | null;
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
  agent_inbox_path?: string;
  /** The ops this server can store. */
  ops?: string[];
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

export async function renameCanvas(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  title: string,
  csrf: string,
): Promise<CanvasDoc> {
  return api(`/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}`, { method: "PATCH", csrf, body: { title } });
}

export async function deleteCanvas(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  csrf: string,
): Promise<{ deleted: string }> {
  return api(`/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}`, { method: "DELETE", csrf });
}

/** Every op - append (add_*) and the mutations (remove_layers, merge_layers, update_layer, restore_layers) - goes to the same endpoint. */
export async function appendCanvasOp(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  op: string,
  layer: Record<string, unknown>,
  baseVersion: number,
  csrf: string,
): Promise<CanvasDoc> {
  return api(`/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/ops`, {
    method: "POST",
    csrf,
    body: { op, layer, base_version: baseVersion },
  });
}

/** Uploads an image as a canvas asset (the route accepts PNG, JPEG and WebP up to 10 MiB). */
export async function uploadCanvasAsset(
  ownerScope: CanvasOwnerScope,
  ownerRef: string,
  canvasId: string,
  file: Blob,
  name: string,
  csrf: string,
): Promise<{ asset_id: string }> {
  const form = new FormData();
  form.append("file", file, name);
  const res = await fetch(`${BASE}/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/assets`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "X-CSRF-Token": csrf, Accept: "application/json" },
    body: form,
  });
  if (!res.ok) throw new Error(`upload failed: HTTP ${res.status}`);
  return res.json();
}

export function canvasAssetUrl(ownerScope: CanvasOwnerScope, ownerRef: string, canvasId: string, assetId: string): string {
  return `${BASE}/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/assets/${assetId}`;
}

export function canvasStreamUrl(ownerScope: CanvasOwnerScope, ownerRef: string, canvasId: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/v1/console/canvas/${ownerScope}/${encodeURIComponent(ownerRef)}/${canvasId}/stream`;
}
