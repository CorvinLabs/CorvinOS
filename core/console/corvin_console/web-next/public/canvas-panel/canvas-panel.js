// The canvas panel (ADR-2371 / CONCEPT-0154 backend; CONCEPT-0171 side-chat wiring; 2026-12-26 full paint program): a persistent,
// multi-canvas drawing surface shared between the person and the agent. A canvas is a server-side, versioned document of typed
// layers (stroke_group/image/text), each tagged `added_by: "user"|"agent"`, and lives across sessions.
//
// This module is the ONE paint program. It is mounted by the VS Code side chat (ide_chat) AND by the web console's main chat
// (core/console/.../chat/CanvasPane.tsx, which carries a vendored copy of this file). It never talks to the network: everything
// goes through the host's postMessage relay. The host answers with canvasList / canvasState / canvasStreamEvent /
// canvasAssetFetched / canvasAssetResult / canvasError; a `canvasRefresh` request asks it to re-read the open canvas.
//
//   const p = CorvinCanvasPanel.mount(container, { post(msg), onMaximizeChange(bool) -> (optional) });
//   p.handle(message)   // feed every message the host posts
//   p.destroy()
//
// Mutations the host forwards as `canvasOp` (op, layer, baseVersion):
//   add_stroke_layer | add_text_layer | add_image_layer  - append a layer
//   remove_layers    layer = { source_ids: [...] }
//   merge_layers     layer = { layer_id, source_ids: [...], group? }   (stroke layers only; one layer comes out)
//   update_layer     layer = { layer_id, <any of group, opacity, shadow, style, text, font, x, y, w, h> }
//   restore_layers   layer = { remove_ids?: [...], layers?: [{ index, layer }] }   (undo)
// Further requests: canvasRename { canvasId, title }, canvasDelete { canvasId }; the host answers with a new canvasList and,
// when the open drawing was renamed, its canvasState.
// The panel sends ONE op at a time and waits for the host's answer before the next: a canvasState or canvasError that carries the
// op's `opId`. canvasError { message, for: <request type>, opId?, status? }: `status` is the HTTP status, absent when there was no
// answer at all. Only a 4xx is a refusal; after anything else the op is kept and sent again (every op is safe to repeat).
// canvasFlush { canvasId, ops: [{ op, layer }] }: what was not saved when the drawing was left or the panel removed. The host
// stores it for THAT canvas, in order, without an answer. A host answers for the canvas that is open
// when the answer arrives, never for one the person has left. `canvas.ops` lists what the server can store; without it (an older
// CorvinOS) only strokes, plain text and images are offered, because everything else would be lost on saving.
(function (root) {
  "use strict";

  const CW = 960, CH = 600, BG = "#ffffff", MAX_ZOOM = 3, MAX_BTN_ROOM = 42, ROUND_RADIUS = 10, GRID = 40;
  const CHANGED_SINCE = "Somebody changed this since, so it stays as it is.";
  const MAX_TEXT = 5000;        // characters of one text layer; the server refuses more
  const SHAPES = ["rect", "round-rect", "diamond", "ellipse", "triangle", "star", "hexagon", "line", "arrow"];
  const TOOLS = ["select", "pen", "eraser", ...SHAPES, "text"];
  const LABEL = {
    select: "Select", pen: "Pen", eraser: "Eraser", rect: "Rectangle", "round-rect": "Process box", diamond: "Decision",
    ellipse: "Ellipse", triangle: "Triangle", star: "Star", hexagon: "Hexagon", line: "Line", arrow: "Arrow", text: "Text",
  };
  const WIDTHS = [1, 2, 4, 8, 16, 24];
  const PALETTE = ["#24292f", "#ffffff", "#e5484d", "#f76808", "#f5a524", "#ffe066", "#30a46c", "#0091ff", "#8e4ec6", "#ec4899", "#6b7280", "#7c2d12"];
  const FAMILIES = ["sans-serif", "serif", "monospace", "Georgia", "Arial", "Courier New", "Impact", "Comic Sans MS"];
  const SIZES = [12, 16, 20, 24, 32, 48, 64, 96];
  const DASHES = ["solid", "dashed", "dotted"];
  const ALIGNS = ["left", "center", "right"];
  const SHADOW_DEFAULT = { color: "rgba(0,0,0,0.35)", blur: 8, dx: 4, dy: 4 };

  const ICONS = {
    maximize: '<path d="M4 9V4h5"/><path d="M15 4h5v5"/><path d="M20 15v5h-5"/><path d="M9 20H4v-5"/>',
    minimize: '<path d="M9 4v5H4"/><path d="M15 4v5h5"/><path d="M20 15h-5v5"/><path d="M4 15h5v5"/>',
    select: '<path d="M6 3l12 10h-6l3 7-3 1-3-7-3 4z"/>',
    pen: '<path d="M4 20l1-5L16 4l4 4L9 19z"/><path d="M14 6l4 4"/>',
    eraser: '<path d="M4 16l10-11 6 6-8 9H8z"/><path d="M9 11l6 6"/><path d="M12 20h8"/>',
    rect: '<rect x="4" y="6" width="16" height="12"/>',
    "round-rect": '<rect x="4" y="6" width="16" height="12" rx="5"/>',
    diamond: '<path d="M12 3l9 9-9 9-9-9z"/>',
    ellipse: '<ellipse cx="12" cy="12" rx="9" ry="7"/>',
    triangle: '<path d="M12 4l9 16H3z"/>',
    star: '<path d="M12 3l2.7 5.8 6.3.7-4.7 4.3 1.3 6.2L12 16.9 6.4 20l1.3-6.2L3 9.5l6.3-.7z"/>',
    hexagon: '<path d="M8 4h8l5 8-5 8H8l-5-8z"/>',
    line: '<path d="M5 19L19 5"/>',
    arrow: '<path d="M5 19L19 5"/><path d="M10 5h9v9"/>',
    text: '<path d="M5 6V4h14v2"/><path d="M12 4v16"/><path d="M9 20h6"/>',
    image: '<rect x="3" y="5" width="18" height="14"/><path d="M5 17l5-5 4 4 2-2 3 3"/><circle cx="16" cy="9" r="1.5"/>',
    save: '<path d="M5 4h11l3 3v13H5z"/><path d="M8 4v5h7V4"/><path d="M8 20v-6h8v6"/>',
    back: '<path d="M10 6l-6 6 6 6"/><path d="M4 12h16"/>',
  };
  function iconSvg(name) {
    return `<svg class="svg" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${ICONS[name] || ""}</svg>`;
  }

  // Self-contained styles: both hosts get the identical look without depending on each host's stylesheet.
  const STYLE_ID = "corvin-canvas-panel-style";
  const STYLE = `
.canvas-panel{position:relative;
--cp-bg:var(--vscode-editor-background,#1f1f1f);--cp-surface:var(--vscode-sideBar-background,#181818);
--cp-fg:var(--vscode-foreground,#cccccc);--cp-border:var(--vscode-panel-border,#2b2b2b);
--cp-accent:var(--vscode-focusBorder,#0078d4);--cp-hover:var(--vscode-toolbar-hoverBackground,rgba(90,93,94,.31));
--cp-input:var(--vscode-dropdown-background,#313131);--cp-input-border:var(--vscode-dropdown-border,#3c3c3c);
--cp-btn:var(--vscode-button-background,#0078d4);--cp-btn-fg:var(--vscode-button-foreground,#ffffff);
--cp-btn-hover:var(--vscode-button-hoverBackground,#026ec1);--cp-sel:var(--vscode-list-activeSelectionBackground,#04395e);
--cp-sel-fg:var(--vscode-list-activeSelectionForeground,#ffffff);
font-family:var(--vscode-font-family,"Segoe UI",system-ui,sans-serif);font-size:13px;color:var(--cp-fg)}
.canvas-panel button,.canvas-panel select,.canvas-panel input{font:inherit;color:inherit}
.canvas-panel button:focus-visible,.canvas-panel select:focus-visible,.canvas-panel input:focus-visible{outline:1px solid var(--cp-accent);outline-offset:-1px}
.canvas-panel select{height:24px;background:var(--cp-input);color:var(--cp-fg);border:1px solid var(--cp-input-border);border-radius:2px;font-size:12px;padding:0 4px}
.canvas-panel option{background:var(--cp-input);color:var(--cp-fg)}
.canvas-panel input[type=checkbox]{accent-color:var(--cp-btn);margin:0;width:14px;height:14px}
.canvas-panel .canvas-fill-label{font-size:12px;display:flex;align-items:center;gap:4px;padding:0 2px}
.canvas-menubar{display:flex;gap:0;padding:0 0 0 4px;border-bottom:1px solid var(--cp-border);align-items:center;flex-wrap:wrap;background:var(--cp-surface);min-height:36px}
.canvas-menu-btn{background:none;border:0;padding:4px 8px;border-radius:4px;cursor:pointer}
.canvas-menu-btn:hover,.canvas-menu-btn[aria-expanded="true"]{background:var(--cp-hover)}
.canvas-dropdown{position:absolute;z-index:50;min-width:220px;background:var(--vscode-menu-background,#1f1f1f);color:var(--vscode-menu-foreground,#cccccc);border:1px solid var(--vscode-menu-border,#454545);border-radius:5px;box-shadow:0 2px 8px rgba(0,0,0,.36);padding:4px}
.canvas-dropdown button{display:flex;width:100%;justify-content:space-between;gap:24px;background:none;border:0;border-radius:3px;padding:3px 16px;text-align:left;cursor:pointer}
.canvas-dropdown button:hover:not([disabled]){background:var(--vscode-menu-selectionBackground,#0078d4);color:var(--vscode-menu-selectionForeground,#ffffff)}
.canvas-dropdown button[disabled]{opacity:.4;cursor:default}
.canvas-dropdown .sep{height:1px;margin:4px 6px;background:var(--vscode-menu-separatorBackground,#454545)}
.canvas-dropdown .kbd{opacity:.7;font-size:12px}
.canvas-bar{display:flex;flex-wrap:wrap;gap:4px;padding:2px 4px;align-items:center;background:var(--cp-surface);border-bottom:1px solid var(--cp-border)}
.canvas-tool{display:inline-flex;align-items:center;justify-content:center;min-width:26px;height:26px;padding:0 4px;border:1px solid transparent;border-radius:4px;background:none;cursor:pointer}
.canvas-tool:hover{background:var(--cp-hover)}
.canvas-tool[aria-pressed="true"]{background:var(--vscode-inputOption-activeBackground,rgba(36,137,219,.32));border-color:var(--cp-accent)}
.canvas-tool svg,.canvas-image svg,.canvas-save svg,.canvas-close svg{width:16px;height:16px}
.canvas-new,.canvas-refresh{height:26px;padding:0 12px;border:0;border-radius:2px;background:var(--cp-btn);color:var(--cp-btn-fg);cursor:pointer}
.canvas-new:hover,.canvas-refresh:hover{background:var(--cp-btn-hover)}
.canvas-image,.canvas-save,.canvas-close{display:inline-flex;align-items:center;gap:5px;height:26px;padding:0 8px;border:0;border-radius:4px;background:none;cursor:pointer;font-size:12px}
.canvas-image:hover,.canvas-save:hover,.canvas-close:hover{background:var(--cp-hover)}
.canvas-swatches{display:inline-flex;gap:2px;flex-wrap:wrap}
.canvas-swatch{width:16px;height:16px;border-radius:2px;border:1px solid var(--cp-input-border);padding:0;cursor:pointer}
.canvas-swatch[aria-pressed="true"]{outline:2px solid var(--cp-accent);outline-offset:1px}
.canvas-color{width:24px;height:22px;padding:0;border:1px solid var(--cp-input-border);background:var(--cp-input);border-radius:2px}
.canvas-body{display:flex;flex:1 1 auto;min-height:0;gap:0}
.canvas-stage{position:relative;flex:1 1 auto;min-height:0;min-width:0;overflow:hidden;display:flex;align-items:center;justify-content:center;background:var(--cp-bg)}
.canvas-stage-canvas{display:block;touch-action:none;background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.36)}
.canvas-maximize{position:absolute;z-index:5;display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;padding:0;border:0;border-radius:4px;background:var(--cp-btn);cursor:pointer}
.canvas-panel button.canvas-maximize{color:var(--cp-btn-fg)}
.canvas-panel button.canvas-maximize:hover{background:var(--cp-btn-hover)}
.canvas-maximize svg{width:22px;height:22px}
.canvas-text-editor{position:absolute;z-index:6;border:1px dashed var(--cp-accent);background:transparent;outline:none;resize:none;overflow:hidden;white-space:pre;padding:0;margin:0;min-width:40px;min-height:1em}
.canvas-status{font-size:12px;padding:2px 8px;min-height:18px;opacity:.85;background:var(--cp-surface);border-top:1px solid var(--cp-border)}
.canvas-status[hidden]{display:none}
.canvas-status button{margin-left:6px;font:inherit;cursor:pointer;color:inherit;background:transparent;border:1px solid currentColor;border-radius:4px;padding:0 6px}
.canvas-status.error{color:var(--vscode-errorForeground,#f85149)}
.canvas-layers{width:200px;flex:0 0 auto;overflow-y:auto;background:var(--cp-surface);border-left:1px solid var(--cp-border);font-size:13px;padding:0}
.canvas-layers-title{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;padding:6px 8px 4px}
.canvas-layers-empty{padding:4px 8px}
.canvas-group{padding:0}
.canvas-group-head{display:flex;align-items:center;gap:4px;font-weight:700;height:22px;padding:0 6px}
.canvas-group-head:hover,.canvas-layer-row:hover{background:var(--vscode-list-hoverBackground,#2a2d2e)}
.canvas-group-head .canvas-group-toggle{background:none;border:0;cursor:pointer;padding:0;width:14px}
.canvas-group-head .canvas-layer-kind{text-transform:none}
.canvas-layer-row{display:flex;align-items:center;gap:4px;height:22px;padding:0 6px 0 20px;cursor:pointer}
.canvas-layer-row.selected{background:var(--cp-sel);color:var(--cp-sel-fg)}
.canvas-layer-kind{flex:1;text-transform:capitalize;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.canvas-layer-who{border-radius:9px;padding:0 6px;font-size:10px;background:var(--vscode-badge-background,#616161);color:var(--vscode-badge-foreground,#f8f8f8)}
.canvas-layer-del{background:none;border:0;cursor:pointer;opacity:.7;padding:0 2px}
.canvas-picker-bar{display:flex;flex-wrap:wrap;gap:6px;padding:8px;align-items:center}
.canvas-picker-list{padding:0;overflow-y:auto}
.canvas-picker-row{display:flex;align-items:center;gap:8px;height:24px;padding:0 8px}
.canvas-picker-row:hover{background:var(--vscode-list-hoverBackground,#2a2d2e)}
.canvas-panel .canvas-picker-open{background:none;border:0;color:var(--vscode-textLink-foreground,#4daafc);cursor:pointer;flex:1;text-align:left}
.canvas-empty{font-size:12px;padding:6px 8px;opacity:.7}
.muted{opacity:.7}
.canvas-panel [hidden]{display:none!important}
.canvas-title{margin-left:auto;padding:0 10px;opacity:.75;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:40%}
.canvas-row-btn{background:none;border:0;border-radius:3px;padding:1px 6px;cursor:pointer;font-size:12px}
.canvas-row-btn:hover{background:var(--cp-hover)}
.canvas-row-btn.danger{color:var(--vscode-errorForeground,#f85149)}
.canvas-name-input{height:22px;flex:1;min-width:80px;background:var(--vscode-input-background,var(--cp-input));color:var(--cp-fg);border:1px solid var(--cp-accent);border-radius:2px;padding:0 6px}
.canvas-panel.narrow .canvas-body{flex-direction:column}
.canvas-panel.narrow .canvas-stage{padding-right:42px;box-sizing:border-box}
.canvas-panel.narrow .canvas-layers{width:auto!important;max-height:92px;border-left:0;border-top:1px solid var(--cp-border)}
.canvas-panel.narrow .canvas-image span,.canvas-panel.narrow .canvas-save span,.canvas-panel.narrow .canvas-close span{display:none}
html[data-ide-theme] .canvas-panel,html[data-theme="light"] .canvas-panel{
--cp-bg:hsl(var(--muted));--cp-surface:hsl(var(--card));--cp-fg:hsl(var(--foreground));--cp-border:hsl(var(--border));
--cp-accent:hsl(var(--primary));--cp-hover:hsl(var(--foreground)/.1);--cp-input:hsl(var(--background));--cp-input-border:hsl(var(--border));
--cp-btn:hsl(var(--primary));--cp-btn-fg:hsl(var(--primary-foreground));--cp-btn-hover:hsl(var(--primary)/.88);
--cp-sel:hsl(var(--primary)/.22);--cp-sel-fg:hsl(var(--foreground))}
html[data-ide-theme] .canvas-dropdown,html[data-theme="light"] .canvas-dropdown{background:hsl(var(--popover));color:hsl(var(--popover-foreground));border-color:hsl(var(--border))}
html[data-ide-theme] .canvas-group-head:hover,html[data-ide-theme] .canvas-layer-row:not(.selected):hover,html[data-ide-theme] .canvas-picker-row:hover,
html[data-theme="light"] .canvas-group-head:hover,html[data-theme="light"] .canvas-layer-row:not(.selected):hover,html[data-theme="light"] .canvas-picker-row:hover{background:var(--cp-hover)}
`;
  function ensureStyles(doc) {
    if (!doc || doc.getElementById(STYLE_ID)) return;
    const s = doc.createElement("style");
    s.id = STYLE_ID;
    // A webview that only allows nonce-carrying styles (the VS Code side chat) silently drops one without it.
    const nonce = doc.querySelector("style[nonce],script[nonce]")?.nonce;
    if (nonce) s.setAttribute("nonce", nonce);
    s.textContent = STYLE;
    doc.head.append(s);
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  const css = (n, p) => { Object.assign(n.style, p); return n; };
  const clamp01 = (v) => Math.max(0, Math.min(1, Number(v) || 0));
  const fontString = (st, family) => `${st.italic ? "italic " : ""}${st.bold ? "bold " : ""}${st.size || 24}px ${family || "sans-serif"}`;

  /** Splits text into lines; an empty string is one empty line so a caret/box still has a height. */
  function wrapLines(text) { return String(text == null ? "" : text).split("\n"); }

  /** Traces the outline of a closed shape between the two diagonal corners `p` bounds. Returns false for open shapes
   * (line/arrow) that the caller strokes itself. Shared by stroke and fill so they can never disagree. */
  function tracePath(ctx, shape, p) {
    const x = Math.min(p[0][0], p[1][0]), y = Math.min(p[0][1], p[1][1]);
    const w = Math.abs(p[1][0] - p[0][0]), h = Math.abs(p[1][1] - p[0][1]);
    const cx = x + w / 2, cy = y + h / 2;
    ctx.beginPath();
    if (shape === "rect") { ctx.rect(x, y, w, h); return true; }
    if (shape === "round-rect") {
      const r = Math.min(ROUND_RADIUS, w / 2, h / 2);
      if (typeof ctx.roundRect === "function") ctx.roundRect(x, y, w, h, r); else ctx.rect(x, y, w, h);
      return true;
    }
    if (shape === "diamond") { ctx.moveTo(cx, y); ctx.lineTo(x + w, cy); ctx.lineTo(cx, y + h); ctx.lineTo(x, cy); ctx.closePath(); return true; }
    if (shape === "ellipse") { ctx.ellipse(cx, cy, w / 2, h / 2, 0, 0, Math.PI * 2); return true; }
    if (shape === "triangle") { ctx.moveTo(cx, y); ctx.lineTo(x + w, y + h); ctx.lineTo(x, y + h); ctx.closePath(); return true; }
    if (shape === "hexagon") {
      ctx.moveTo(x + w / 4, y); ctx.lineTo(x + (3 * w) / 4, y); ctx.lineTo(x + w, cy); ctx.lineTo(x + (3 * w) / 4, y + h);
      ctx.lineTo(x + w / 4, y + h); ctx.lineTo(x, cy); ctx.closePath(); return true;
    }
    if (shape === "star") {
      const R = Math.min(w, h) / 2, r = R * 0.45;
      for (let i = 0; i < 10; i++) {
        const a = -Math.PI / 2 + (i * Math.PI) / 5, rad = i % 2 === 0 ? R : r;
        const px = cx + rad * Math.cos(a), py = cy + rad * Math.sin(a);
        if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.closePath();
      return true;
    }
    return false;
  }

  function applyDash(ctx, dash, width) {
    if (dash === "dashed") ctx.setLineDash([width * 3, width * 2]);
    else if (dash === "dotted") { ctx.lineCap = "round"; ctx.setLineDash([0.1, width * 2]); }
    else ctx.setLineDash([]);
  }

  function applyShadow(ctx, sh) {
    if (!sh) { ctx.shadowColor = "transparent"; ctx.shadowBlur = 0; ctx.shadowOffsetX = 0; ctx.shadowOffsetY = 0; return; }
    ctx.shadowColor = sh.color || SHADOW_DEFAULT.color;
    ctx.shadowBlur = sh.blur != null ? sh.blur : SHADOW_DEFAULT.blur;
    ctx.shadowOffsetX = sh.dx != null ? sh.dx : SHADOW_DEFAULT.dx;
    ctx.shadowOffsetY = sh.dy != null ? sh.dy : SHADOW_DEFAULT.dy;
  }

  function drawStroke(ctx, s) {
    const p = s.points;
    if (!p || !p.length || (s.shape && p.length < 2)) return;
    ctx.strokeStyle = s.color;
    ctx.fillStyle = s.color;
    ctx.lineWidth = s.width;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    applyDash(ctx, s.dash || "solid", s.width);
    if (s.fill && s.shape && tracePath(ctx, s.shape, p)) {
      ctx.save();
      ctx.fillStyle = s.fill_color || s.fillColor || s.color;
      ctx.fill();
      ctx.restore();
    }
    if (s.shape === "line" || s.shape === "arrow") {
      ctx.beginPath();
      ctx.moveTo(p[0][0], p[0][1]);
      ctx.lineTo(p[p.length - 1][0], p[p.length - 1][1]);
      ctx.stroke();
      if (s.shape === "arrow") {
        const end = p[p.length - 1], a = Math.atan2(end[1] - p[0][1], end[0] - p[0][0]);
        const len = 10 + s.width * 2;
        ctx.beginPath();
        ctx.moveTo(end[0], end[1]);
        ctx.lineTo(end[0] - len * Math.cos(a - Math.PI / 7), end[1] - len * Math.sin(a - Math.PI / 7));
        ctx.lineTo(end[0] - len * Math.cos(a + Math.PI / 7), end[1] - len * Math.sin(a + Math.PI / 7));
        ctx.closePath();
        ctx.fillStyle = s.color;
        ctx.fill();
      }
    } else if (s.shape && tracePath(ctx, s.shape, p)) {
      ctx.stroke();
    } else {
      // pen (freehand) or eraser: a plain polyline. An eraser stroke carries the background colour, so it reads as removal.
      ctx.beginPath();
      ctx.moveTo(p[0][0], p[0][1]);
      if (p.length === 1) ctx.lineTo(p[0][0] + 0.01, p[0][1]);
      for (let i = 1; i < p.length; i++) ctx.lineTo(p[i][0], p[i][1]);
      // A path drawn point by point (a heart, a leaf) is filled too when asked; fill() closes it itself.
      if (s.fill && p.length > 2) {
        ctx.save();
        ctx.fillStyle = s.fill_color || s.fillColor || s.color;
        ctx.fill();
        ctx.restore();
      }
      ctx.stroke();
    }
  }

  /** Lays out and draws a (possibly multi-line) text block with its top-left at (x, y). Returns its size in document units. */
  function drawTextBlock(ctx, layer) {
    const st = layer.style || {};
    const family = layer.font || "sans-serif";
    const size = Math.max(6, Number(st.size) || 24);
    const lineH = size * 1.2;
    const lines = wrapLines(layer.text);
    ctx.font = fontString(st, family);
    ctx.textBaseline = "top";
    ctx.fillStyle = st.color || "#24292f";
    const widths = lines.map((l) => ctx.measureText(l).width);
    const blockW = Math.max(0, ...widths);
    lines.forEach((line, i) => {
      const lw = widths[i];
      let dx = 0;
      if (st.align === "center") dx = (blockW - lw) / 2;
      else if (st.align === "right") dx = blockW - lw;
      ctx.fillText(line, layer.x + dx, layer.y + i * lineH);
    });
    return { w: blockW, h: lines.length * lineH };
  }

  function drawLayer(ctx, layer, assets) {
    if (layer.hiddenLocal) return;
    ctx.save();
    ctx.globalAlpha = clamp01(layer.opacity == null ? 1 : layer.opacity);
    applyShadow(ctx, layer.shadow);
    if (layer.type === "stroke_group") {
      for (const s of layer.strokes || []) {
        ctx.save();
        ctx.globalAlpha *= clamp01(s.opacity == null ? 1 : s.opacity);
        applyShadow(ctx, s.shadow);
        drawStroke(ctx, s);
        ctx.restore();
      }
    } else if (layer.type === "text") {
      drawTextBlock(ctx, layer);
    } else if (layer.type === "image") {
      const img = assets.get(layer.asset_ref);
      if (img && img.complete) ctx.drawImage(img, layer.x, layer.y, layer.w || img.width, layer.h || img.height);
    }
    ctx.restore();
  }

  /** One layer that cannot be drawn must not take the whole drawing with it. Returns whether it was drawn. */
  function drawLayerSafe(ctx, layer, assets) {
    ctx.save();
    try { drawLayer(ctx, layer, assets); return true; } catch { return false; } finally { ctx.restore(); }
  }

  /** A freehand path as it is stored: neighbouring points the eye cannot tell apart are dropped, coordinates get one decimal.
   * A pointer reports hundreds of points per second; storing them all makes every later op and repaint slower. */
  function simplifyPath(points, min = 1.2, max = 5000) {
    const round = (p) => [Math.round(p[0] * 10) / 10, Math.round(p[1] * 10) / 10];
    const out = [];
    for (let i = 0; i < points.length; i++) {
      const last = out[out.length - 1];
      if (!last || i === points.length - 1 || Math.hypot(points[i][0] - last[0], points[i][1] - last[1]) >= min) out.push(round(points[i]));
    }
    if (out.length <= max) return out;
    const step = out.length / max;
    return Array.from({ length: max }, (_, i) => out[i === max - 1 ? out.length - 1 : Math.floor(i * step)]);
  }

  /** What undoes an op, given the layers BEFORE it was applied. null when the op would change nothing. */
  function inverseOp(op, payload, layers) {
    const at = (ids) => layers.map((layer, index) => ({ index, layer })).filter((e) => ids.includes(e.layer.layer_id));
    if (op.startsWith("add_")) return { op: "remove_layers", layer: { source_ids: [payload.layer_id] } };
    if (op === "remove_layers") { const gone = at(payload.source_ids); return gone.length ? { op: "restore_layers", layer: { layers: gone } } : null; }
    if (op === "merge_layers") return { op: "restore_layers", layer: { remove_ids: [payload.layer_id], layers: at(payload.source_ids) } };
    if (op === "update_layer") {
      const before = layers.find((l) => l.layer_id === payload.layer_id);
      if (!before) return null;
      const back = { layer_id: payload.layer_id };
      for (const k of Object.keys(payload)) if (k !== "layer_id") back[k] = before[k] === undefined ? null : before[k];
      return { op, layer: back };
    }
    return null;
  }

  /** The same value, whatever object it is; "not set" is the same as null. */
  function same(a, b) { return JSON.stringify(a ?? null) === JSON.stringify(b ?? null); }

  /** Bounding box of a layer in document units, for hit-testing and selection outlines. `measure` is a 2D context (or null:
   * then text is estimated from its size, which is good enough for hit-testing in tests). */
  function layerBBox(layer, measure) {
    if (layer.type === "image") return { x: layer.x, y: layer.y, w: layer.w, h: layer.h };
    if (layer.type === "text") {
      const st = layer.style || {}, size = Math.max(6, Number(st.size) || 24);
      const lines = wrapLines(layer.text);
      let w = 0;
      for (const l of lines) {
        const lw = measure ? (measure.font = fontString(st, layer.font), measure.measureText(l).width) : l.length * size * 0.6;
        if (lw > w) w = lw;
      }
      return { x: layer.x, y: layer.y, w, h: lines.length * size * 1.2 };
    }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const s of layer.strokes || []) {
      const pad = (s.width || 1) / 2;
      for (const p of s.points || []) {
        x0 = Math.min(x0, p[0] - pad); y0 = Math.min(y0, p[1] - pad);
        x1 = Math.max(x1, p[0] + pad); y1 = Math.max(y1, p[1] + pad);
      }
    }
    if (!isFinite(x0)) return { x: 0, y: 0, w: 0, h: 0 };
    return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }

  function hitLayer(layers, p, measure) {
    for (let i = layers.length - 1; i >= 0; i--) {
      const l = layers[i];
      if (l.hiddenLocal) continue;
      const b = layerBBox(l, measure);
      const pad = l.type === "stroke_group" ? 4 : 0;
      if (p[0] >= b.x - pad && p[0] <= b.x + b.w + pad && p[1] >= b.y - pad && p[1] <= b.y + b.h + pad) return l;
    }
    return null;
  }

  function shiftLayerStrokes(strokes, dx, dy) {
    return (strokes || []).map((s) => ({ ...s, points: (s.points || []).map((p) => [p[0] + dx, p[1] + dy]) }));
  }

  function mount(container, opts = {}) {
    const post = opts.post || (() => {});
    ensureStyles(container.ownerDocument || document);

    let list = [];
    let canvas = null;
    let tool = "pen";
    const style = {
      color: "#24292f", width: 4, fillOn: false, fillColor: "#fde68a", dash: "solid", opacity: 1,
      shadowOn: false, shadowColor: SHADOW_DEFAULT.color, shadowBlur: 8,
      font: "sans-serif", size: 24, bold: false, italic: false, align: "left",
    };
    let draft = null;
    let scale = 1;
    let textEdit = null;        // { layerId|null, x, y, text, layer props } while a text block is being typed
    let drag = null;            // { id, start:[x,y], orig:{x,y}, dx, dy } while moving a text/image layer
    let selected = new Set();   // selected layer ids
    let activeId = null;        // the layer the style controls read from / the text editor reopens
    let showGrid = false;
    let maximized = false;
    // A host whose "maximise" only fills its own view (the VS Code side bar) names it accordingly.
    const [maxLabel, restoreLabel] = opts.maximizeLabels || ["Full screen", "Exit full screen"];
    let menuOpen = null;
    const collapsed = new Set();
    let undoStack = [];         // what this viewer did on this drawing, newest last: { batch, undo: op, redo: op }
    let redoStack = [];
    let batchSeq = 0;           // ops of one action (group five layers) are undone together
    const assets = new Map();
    const pendingAssetFetch = new Set();
    const layerVis = new Map(); // layer_id -> false when hidden in this view only (the backend has no such field)
    let assetReqSeq = 0;
    const assetReqs = new Map();
    let pendingImageImport = null;
    let opQueue = [];
    let current = null;         // the op the host is working on
    let inFlight = false;
    let refreshing = false;
    let idle = [];              // what waits for the last op to be saved: { fn, leaving? } (leaving the drawing, undo)
    let pumping = false;
    let gone = false;           // destroyed: whatever still arrives is ignored
    let opSeq = 0;
    let retryTimer = null;      // set while an op that got no answer waits for its next try
    let slowTimer = null;       // offers "Leave anyway" when saving takes long
    let seenVersion = 0;        // newest version the live stream reported while an op was in flight
    let layerSeq = 0;

    const wrap = css(el("div", "canvas-panel"), { display: "flex", flexDirection: "column", gap: "6px", width: "100%", height: "100%", minHeight: "0", minWidth: "0", boxSizing: "border-box" });
    const status = el("div", "canvas-status muted");
    function showStatus(text, isError) {
      status.textContent = text || "";
      status.classList.toggle("error", !!isError);
      status.hidden = !canvas && !text;
    }

    // ---- picker: saved canvases ----------------------------------------------------------------------------------------------
    const picker = el("div", "canvas-picker");
    const pickerList = el("div", "canvas-picker-list");
    const openNew = () => leave({ type: "canvasOpen", title: `Drawing ${new Date().toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })}` });
    const newBtn = el("button", "canvas-new", "New canvas");
    newBtn.type = "button";
    newBtn.addEventListener("click", openNew);
    const refreshBtn = el("button", "canvas-refresh", "Refresh");
    refreshBtn.type = "button";
    refreshBtn.addEventListener("click", () => post({ type: "canvasList" }));
    const pickerBar = el("div", "canvas-picker-bar");
    pickerBar.append(newBtn, refreshBtn);
    picker.append(pickerBar, pickerList);

    function renderPicker() {
      pickerList.textContent = "";
      if (!list.length) { pickerList.append(el("div", "muted canvas-empty", "No canvases yet - start a new one.")); return; }
      for (const c of list.slice().sort((a, b) => b.updated_at - a.updated_at)) {
        const row = el("div", "canvas-picker-row");
        const title = el("button", "canvas-picker-open", c.title || "Untitled");
        title.type = "button";
        title.addEventListener("click", () => post({ type: "canvasOpen", canvasId: c.canvas_id }));
        const meta = el("span", "muted", `${(c.layers || []).length} layer${(c.layers || []).length === 1 ? "" : "s"}`);
        const rename = el("button", "canvas-row-btn", "Rename");
        rename.type = "button";
        rename.setAttribute("aria-label", `Rename ${c.title || "Untitled"}`);
        rename.addEventListener("click", () => askName(title, c.title || "", (name) => post({ type: "canvasRename", canvasId: c.canvas_id, title: name })));
        const del = el("button", "canvas-row-btn", "Delete");
        del.type = "button";
        del.setAttribute("aria-label", `Delete ${c.title || "Untitled"}`);
        // The second click deletes: a drawing cannot be brought back.
        del.addEventListener("click", () => {
          if (del.classList.contains("danger")) { del.disabled = true; post({ type: "canvasDelete", canvasId: c.canvas_id }); return; }
          del.classList.add("danger");
          del.textContent = "Delete for good?";
          setTimeout(() => { del.classList.remove("danger"); del.textContent = "Delete"; }, 4000);
        });
        row.append(title, meta, rename, del);
        pickerList.append(row);
      }
    }
    /** Swaps `node` for a text field until Enter (keeps the name) or Escape / leaving it. */
    function askName(node, value, done) {
      const box = el("input", "canvas-name-input");
      box.type = "text";
      box.value = value;
      box.maxLength = 200;
      box.setAttribute("aria-label", "Name of the drawing");
      let open = true;
      const close = (keep) => {
        if (!open) return;
        open = false;
        const name = box.value.trim();
        box.replaceWith(node);
        if (keep && name && name !== value) done(name);
      };
      box.addEventListener("keydown", (e) => {
        e.stopPropagation();
        if (e.key === "Enter") close(true); else if (e.key === "Escape") close(false);
      });
      box.addEventListener("blur", () => close(false));
      node.replaceWith(box);
      box.focus();
      box.select();
    }

    // ---- editor -------------------------------------------------------------------------------------------------------------
    const editor = css(el("div", "canvas-editor"), { display: "none", flexDirection: "column", gap: "4px", flex: "1 1 auto", minHeight: "0" });

    const menubar = el("div", "canvas-menubar");
    menubar.setAttribute("role", "menubar");
    const dropdown = el("div", "canvas-dropdown");
    dropdown.hidden = true;
    dropdown.setAttribute("role", "menu");
    wrap.style.position = "relative";
    wrap.append(dropdown);

    const MENUS = [
      { label: "File", items: () => [
        { label: "New canvas", run: openNew },
        { label: "Rename...", run: () => askName(titleEl, canvas.title || "", (name) => post({ type: "canvasRename", canvasId: canvas.canvas_id, title: name })), disabled: !canvas },
        { label: "Insert image...", run: () => fileInput.click() },
        { label: "Save as PNG...", run: saveAsPng, disabled: !canvas },
        { sep: true },
        { label: "Back to list", run: () => leave({ type: "canvasClose" }) },
      ] },
      { label: "Edit", items: () => [
        { label: "Undo", kbd: "Ctrl+Z", run: () => travel("undo"), disabled: !undoStack.length },
        { label: "Redo", kbd: "Ctrl+Shift+Z", run: () => travel("redo"), disabled: !redoStack.length },
        { label: "Select all", kbd: "Ctrl+A", run: () => { selected = new Set((layersOrEmpty()).map((l) => l.layer_id)); renderLayers(); paint(); } },
        { label: "Clear selection", run: () => { selected = new Set(); renderLayers(); paint(); } },
        { label: "Delete selected", kbd: "Del", run: deleteSelected, disabled: !selected.size },
        { label: "Duplicate selected", kbd: "Ctrl+D", run: duplicateSelected, disabled: !selected.size },
      ] },
      { label: "View", items: () => [
        { label: maximized ? restoreLabel : maxLabel, run: () => setMaximized(!maximized) },
        { label: showGrid ? "Hide grid" : "Show grid", run: () => { showGrid = !showGrid; paint(); } },
      ] },
      { label: "Layer", items: () => [
        { label: "Merge selected strokes", kbd: "Ctrl+M", run: mergeSelected, disabled: selectedStrokeIds().length < 2 },
        { label: "Group selected", kbd: "Ctrl+G", run: () => groupSelected(true), disabled: !selected.size },
        { label: "Ungroup selected", run: () => groupSelected(false), disabled: !selected.size },
        { sep: true },
        { label: "Hide/show selected (this view)", run: toggleSelectedVisibility, disabled: !selected.size },
        { label: "Opacity 100% (selected)", run: () => setSelectedOpacity(1), disabled: !selected.size },
        { label: "Opacity 50% (selected)", run: () => setSelectedOpacity(0.5), disabled: !selected.size },
      ] },
      { label: "Shape", items: () => (isLegacy() ? [] : SHAPES).map((s) => ({ label: LABEL[s], run: () => setTool(s) })).concat([
        { sep: true }, { label: "Freehand pen", run: () => setTool("pen") }, { label: "Eraser", run: () => setTool("eraser") },
      ]) },
      { label: "Text", items: () => [
        { label: "New text", run: () => setTool("text") },
        { label: "Edit selected text", kbd: "Dbl-click", run: () => { const t = selectedTextLayer(); if (t) openTextEditor(t); }, disabled: !selectedTextLayer() },
        { sep: true },
        { label: "Bold (selected text)", run: () => setSelectedTextStyle({ bold: !(selectedTextLayer() || {}).style?.bold }), disabled: !selectedTextLayer() },
        { label: "Italic (selected text)", run: () => setSelectedTextStyle({ italic: !(selectedTextLayer() || {}).style?.italic }), disabled: !selectedTextLayer() },
        { label: "Align left", run: () => setSelectedTextStyle({ align: "left" }), disabled: !selectedTextLayer() },
        { label: "Align center", run: () => setSelectedTextStyle({ align: "center" }), disabled: !selectedTextLayer() },
        { label: "Align right", run: () => setSelectedTextStyle({ align: "right" }), disabled: !selectedTextLayer() },
      ] },
      { label: "Effect", items: () => [
        { label: style.shadowOn ? "Shadow: on" : "Shadow: off", run: () => { style.shadowOn = !style.shadowOn; renderToolbarState(); } },
        { label: "Shadow on selected", run: () => setSelectedShadow(true), disabled: !selected.size },
        { label: "Shadow off on selected", run: () => setSelectedShadow(false), disabled: !selected.size },
        { sep: true },
        { label: style.fillOn ? "Fill: on" : "Fill: off", run: () => { style.fillOn = !style.fillOn; renderToolbarState(); } },
        { label: "Dashed line", run: () => { style.dash = "dashed"; renderToolbarState(); } },
        { label: "Solid line", run: () => { style.dash = "solid"; renderToolbarState(); } },
      ] },
    ];

    function closeMenu() { menuOpen = null; dropdown.hidden = true; for (const b of menubar.querySelectorAll(".canvas-menu-btn")) b.setAttribute("aria-expanded", "false"); }
    function openMenu(idx, btn) {
      if (menuOpen === idx) { closeMenu(); return; }
      menuOpen = idx;
      dropdown.textContent = "";
      for (const item of MENUS[idx].items()) {
        if (item.sep) { dropdown.append(el("div", "sep")); continue; }
        const b = el("button", null);
        b.type = "button";
        b.setAttribute("role", "menuitem");
        b.disabled = !!item.disabled;
        b.append(document.createTextNode(item.label));
        if (item.kbd) b.append(el("span", "kbd", item.kbd));
        b.addEventListener("click", () => { closeMenu(); item.run(); });
        dropdown.append(b);
      }
      const r = btn.getBoundingClientRect(), wr = wrap.getBoundingClientRect();
      css(dropdown, { left: `${r.left - wr.left}px`, top: `${r.bottom - wr.top + 2}px` });
      dropdown.hidden = false;
      for (const b of menubar.querySelectorAll(".canvas-menu-btn")) b.setAttribute("aria-expanded", String(b === btn));
    }
    // Arrow keys as in any menu bar: down into a menu, up and down in it, left and right to the next one, Escape back out.
    function onMenuKey(e) {
      const bar = [...menubar.querySelectorAll(".canvas-menu-btn")];
      const items = () => [...dropdown.querySelectorAll("button:not([disabled])")];
      const inMenu = dropdown.contains(e.target);
      const at = inMenu ? menuOpen : bar.indexOf(e.target);
      if (at < 0 || at === null) return;
      const go = (i) => { const list = items(); if (list.length) list[(i + list.length) % list.length].focus(); };
      const show = (i, enter) => {
        const n = (i + bar.length) % bar.length;
        bar[n].focus();
        if (menuOpen !== null && menuOpen !== n) openMenu(n, bar[n]);
        if (enter) go(0);
      };
      if (e.key === "ArrowDown") { if (inMenu) go(items().indexOf(e.target) + 1); else { if (menuOpen !== at) openMenu(at, bar[at]); go(0); } }
      else if (e.key === "ArrowUp" && inMenu) go(items().indexOf(e.target) - 1);
      else if (e.key === "Home" && inMenu) go(0);
      else if (e.key === "End" && inMenu) go(-1);
      else if (e.key === "ArrowRight") show(at + 1, inMenu);
      else if (e.key === "ArrowLeft") show(at - 1, inMenu);
      else if (e.key === "Escape" && menuOpen !== null) { closeMenu(); bar[at].focus(); }
      else return;
      e.preventDefault();
      e.stopPropagation();
    }
    menubar.addEventListener("keydown", onMenuKey);
    dropdown.addEventListener("keydown", onMenuKey);
    MENUS.forEach((m, idx) => {
      const b = el("button", "canvas-menu-btn", m.label);
      b.type = "button";
      b.setAttribute("aria-haspopup", "menu");
      b.setAttribute("aria-expanded", "false");
      b.addEventListener("click", () => openMenu(idx, b));
      menubar.append(b);
    });
    const titleEl = el("span", "canvas-title");
    menubar.append(titleEl);

    const toolbar = el("div", "canvas-bar");
    toolbar.setAttribute("role", "toolbar");
    toolbar.setAttribute("aria-label", "Canvas tools");
    const toolBtns = {};
    for (const t of TOOLS) {
      const b = el("button", "canvas-tool");
      b.type = "button";
      b.innerHTML = iconSvg(t);
      b.title = LABEL[t];
      b.setAttribute("aria-label", LABEL[t]);
      b.dataset.tool = t;
      b.addEventListener("click", () => setTool(t));
      toolBtns[t] = b;
      toolbar.append(b);
    }
    const swatches = el("span", "canvas-swatches");
    const swatchBtns = [];
    for (const c of PALETTE) {
      const b = el("button", "canvas-swatch");
      b.type = "button";
      b.title = c;
      b.style.background = c;
      b.addEventListener("click", () => setColor(c));
      swatchBtns.push([c, b]);
      swatches.append(b);
    }
    const colorInput = el("input", "canvas-color");
    colorInput.type = "color";
    colorInput.value = style.color;
    colorInput.setAttribute("aria-label", "Colour");
    colorInput.addEventListener("input", () => setColor(colorInput.value));
    const fillCheck = el("input");
    fillCheck.type = "checkbox";
    fillCheck.addEventListener("change", () => { style.fillOn = fillCheck.checked; });
    const fillLabel = el("label", "canvas-fill-label", " Fill");
    fillLabel.prepend(fillCheck);
    const fillInput = el("input", "canvas-color canvas-fill-color");
    fillInput.type = "color";
    fillInput.value = style.fillColor;
    fillInput.title = "Fill colour";
    fillInput.setAttribute("aria-label", "Fill colour");
    fillInput.addEventListener("input", () => { style.fillColor = fillInput.value; style.fillOn = true; renderToolbarState(); });
    const widthSel = el("select", "canvas-width");
    widthSel.setAttribute("aria-label", "Stroke width");
    for (const w of WIDTHS) { const o = el("option", null, `${w} px`); o.value = String(w); widthSel.append(o); }
    widthSel.addEventListener("change", () => { style.width = Number(widthSel.value) || 4; });
    const dashSel = el("select", "canvas-dash");
    dashSel.setAttribute("aria-label", "Line style");
    for (const d of DASHES) { const o = el("option", null, d); o.value = d; dashSel.append(o); }
    dashSel.addEventListener("change", () => { style.dash = dashSel.value; });
    const opacitySel = el("select", "canvas-opacity");
    opacitySel.setAttribute("aria-label", "Opacity");
    for (const v of [1, 0.75, 0.5, 0.25]) { const o = el("option", null, `${Math.round(v * 100)}%`); o.value = String(v); opacitySel.append(o); }
    opacitySel.addEventListener("change", () => { style.opacity = Number(opacitySel.value) || 1; });
    const shadowCheck = el("input");
    shadowCheck.type = "checkbox";
    shadowCheck.addEventListener("change", () => { style.shadowOn = shadowCheck.checked; });
    const shadowLabel = el("label", "canvas-fill-label", " Shadow");
    shadowLabel.prepend(shadowCheck);
    const fontSel = el("select", "canvas-font");
    fontSel.setAttribute("aria-label", "Font");
    for (const f of FAMILIES) { const o = el("option", null, f); o.value = f; o.style.fontFamily = f; fontSel.append(o); }
    fontSel.addEventListener("change", () => { style.font = fontSel.value; applyTextStyleFromControls(); });
    const sizeSel = el("select", "canvas-size");
    sizeSel.setAttribute("aria-label", "Text size");
    for (const s of SIZES) { const o = el("option", null, `${s} px`); o.value = String(s); sizeSel.append(o); }
    sizeSel.addEventListener("change", () => { style.size = Number(sizeSel.value) || 24; applyTextStyleFromControls(); });
    const boldBtn = el("button", "canvas-tool", "B");
    boldBtn.type = "button";
    boldBtn.style.fontWeight = "700";
    boldBtn.addEventListener("click", () => { style.bold = !style.bold; applyTextStyleFromControls(); renderToolbarState(); });
    const italicBtn = el("button", "canvas-tool", "I");
    italicBtn.type = "button";
    italicBtn.style.fontStyle = "italic";
    italicBtn.addEventListener("click", () => { style.italic = !style.italic; applyTextStyleFromControls(); renderToolbarState(); });
    const alignSel = el("select", "canvas-align");
    alignSel.setAttribute("aria-label", "Text alignment");
    for (const a of ALIGNS) { const o = el("option", null, a); o.value = a; alignSel.append(o); }
    alignSel.addEventListener("change", () => { style.align = alignSel.value; applyTextStyleFromControls(); });
    const imageBtn = el("button", "canvas-image", "Insert image...");
    imageBtn.type = "button";
    imageBtn.innerHTML = `${iconSvg("image")}<span>Insert image...</span>`;
    const fileInput = el("input", "canvas-file-input");
    fileInput.type = "file";
    fileInput.accept = "image/png,image/jpeg,image/webp";
    fileInput.hidden = true;
    imageBtn.addEventListener("click", () => fileInput.click());
    const saveBtn = el("button", "canvas-save", "Save as image...");
    saveBtn.type = "button";
    saveBtn.innerHTML = `${iconSvg("save")}<span>Save as image...</span>`;
    saveBtn.addEventListener("click", saveAsPng);
    const closeBtn = el("button", "canvas-close", "Back to list");
    closeBtn.type = "button";
    closeBtn.innerHTML = `${iconSvg("back")}<span>Back to list</span>`;
    closeBtn.addEventListener("click", () => leave({ type: "canvasClose" }));
    toolbar.append(swatches, colorInput, fillLabel, fillInput, widthSel, dashSel, opacitySel, shadowLabel, fontSel, sizeSel, boldBtn, italicBtn, alignSel, imageBtn, fileInput, saveBtn, closeBtn);

    const body = css(el("div", "canvas-body"), { display: "flex", flex: "1 1 auto", minHeight: "0", gap: "6px" });
    const stage = css(el("div", "canvas-stage"), { position: "relative", flex: "1 1 auto", minHeight: "0", minWidth: "0", overflow: "hidden", display: "flex", alignItems: "center", justifyContent: "center" });
    const stageCanvas = css(el("canvas", "canvas-stage-canvas"), { display: "block", touchAction: "none" });
    stageCanvas.tabIndex = 0;
    stage.append(stageCanvas);
    const textArea = el("textarea", "canvas-text-editor");
    textArea.spellcheck = false;
    textArea.hidden = true;
    textArea.maxLength = MAX_TEXT;
    stage.append(textArea);
    const maximizeBtn = el("button", "canvas-maximize");
    maximizeBtn.type = "button";
    function renderMaximizeBtn() {
      maximizeBtn.innerHTML = iconSvg(maximized ? "minimize" : "maximize");
      maximizeBtn.title = maximized ? `${restoreLabel} (Esc)` : maxLabel;
      maximizeBtn.setAttribute("aria-label", maximizeBtn.title);
      maximizeBtn.setAttribute("aria-pressed", String(maximized));
    }
    function setMaximized(on) {
      maximized = on;
      renderMaximizeBtn();
      opts.onMaximizeChange?.(maximized);
      fit();
    }
    renderMaximizeBtn();
    maximizeBtn.addEventListener("click", () => setMaximized(!maximized));
    wrap.addEventListener("keydown", (e) => { if (e.key === "Escape" && maximized && !textEdit) { e.preventDefault(); setMaximized(false); } }, true);
    stage.append(maximizeBtn);

    const layersPanel = el("div", "canvas-layers");
    body.append(stage, layersPanel);
    editor.append(menubar, toolbar, body);
    wrap.append(picker, editor, status);
    container.append(wrap);
    const ctx = stageCanvas.getContext("2d");
    const measureCtx = (container.ownerDocument || document).createElement("canvas").getContext("2d");

    function layersOrEmpty() { return (canvas && Array.isArray(canvas.layers)) ? canvas.layers : []; }
    function selectedStrokeIds() {
      return layersOrEmpty().filter((l) => selected.has(l.layer_id) && l.type === "stroke_group").map((l) => l.layer_id);
    }
    function selectedTextLayer() {
      const t = layersOrEmpty().filter((l) => selected.has(l.layer_id) && l.type === "text");
      return t.length ? t[t.length - 1] : null;
    }

    function setTool(t) {
      tool = t;
      if (t !== "text") commitText();
      for (const [k, b] of Object.entries(toolBtns)) b.setAttribute("aria-pressed", String(k === t));
    }
    function setColor(c) {
      style.color = c;
      colorInput.value = c;
      // A colour pick while a text layer is selected recolours that text too (not while typing - the editor reads style.color).
      if (!textEdit && selectedTextLayer()) applyTextStyleFromControls();
      renderToolbarState();
    }
    function renderToolbarState() {
      for (const [c, b] of swatchBtns) b.setAttribute("aria-pressed", String(c.toLowerCase() === style.color.toLowerCase()));
      fillCheck.checked = style.fillOn;
      fillInput.value = style.fillColor;
      shadowCheck.checked = style.shadowOn;
      widthSel.value = String(style.width);
      dashSel.value = style.dash;
      opacitySel.value = String(style.opacity);
      fontSel.value = style.font;
      sizeSel.value = String(style.size);
      alignSel.value = style.align;
      boldBtn.setAttribute("aria-pressed", String(!!style.bold));
      italicBtn.setAttribute("aria-pressed", String(!!style.italic));
      colorInput.value = style.color;
    }

    function ensureAsset(ref) {
      if (!ref || assets.has(ref) || pendingAssetFetch.has(ref)) return;
      pendingAssetFetch.add(ref);
      const id = `a${++assetReqSeq}`;
      assetReqs.set(id, () => {});
      post({ type: "canvasFetchAsset", id, assetId: ref });
    }

    const base = (container.ownerDocument || document).createElement("canvas");
    /** Draws the document (no grid, no selection) into a context scaled to document units. */
    function drawDocument(c) {
      let broken = 0;
      for (const layer of layersOrEmpty()) {
        if (layerVis.get(layer.layer_id) === false) continue;
        if (textEdit && textEdit.layerId === layer.layer_id) continue; // the editor shows this one live instead
        if (layer.type === "image") ensureAsset(layer.asset_ref);
        const shown = drag && drag.id === layer.layer_id ? { ...layer, x: drag.orig.x + drag.dx, y: drag.orig.y + drag.dy } : layer;
        if (!drawLayerSafe(c, shown, assets)) broken++;
      }
      // Not saved yet, already drawn: a stroke must not vanish while the console answers.
      for (const p of [current, ...opQueue]) {
        if (p && p.op.startsWith("add_") && !layersOrEmpty().some((l) => l.layer_id === p.layer.layer_id)) drawLayerSafe(c, p.layer, assets);
      }
      return broken;
    }
    function paint() {
      base.width = stageCanvas.width;
      base.height = stageCanvas.height;
      const c = base.getContext("2d");
      c.fillStyle = BG;
      c.fillRect(0, 0, base.width, base.height);
      c.setTransform(base.width / CW, 0, 0, base.height / CH, 0, 0);
      if (showGrid) {
        c.strokeStyle = "rgba(0,0,0,0.07)";
        c.lineWidth = 1;
        for (let x = GRID; x < CW; x += GRID) { c.beginPath(); c.moveTo(x, 0); c.lineTo(x, CH); c.stroke(); }
        for (let y = GRID; y < CH; y += GRID) { c.beginPath(); c.moveTo(0, y); c.lineTo(CW, y); c.stroke(); }
      }
      const broken = drawDocument(c);
      if (broken) showStatus(`${broken} layer${broken === 1 ? "" : "s"} could not be drawn. Delete it in the layer list.`, true);
      paintTop();
    }
    /** The saved picture plus what changes with every pointer move: the stroke being drawn, the text being typed, the selection. */
    function paintTop() {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      if (base.width && base.height) ctx.drawImage(base, 0, 0);
      ctx.setTransform(stageCanvas.width / CW, 0, 0, stageCanvas.height / CH, 0, 0);
      if (textEdit) drawLayerSafe(ctx, textEditLayer(), assets);
      if (draft) drawLayerSafe(ctx, { type: "stroke_group", strokes: [draft] }, assets);
      ctx.save();
      ctx.setLineDash([6, 4]);
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = "#f5a524";
      for (const layer of selected.size ? layersOrEmpty() : []) {
        if (!selected.has(layer.layer_id) || layerVis.get(layer.layer_id) === false) continue;
        const b = layerBBox(layer, measureCtx);
        const moved = drag && drag.id === layer.layer_id ? [drag.dx, drag.dy] : [0, 0];
        ctx.strokeRect(b.x - 4 + moved[0], b.y - 4 + moved[1], b.w + 8, b.h + 8);
      }
      ctx.restore();
      positionTextArea();
    }

    function fit() {
      const rw = stage.clientWidth, rh = stage.clientHeight;
      if (!rw || !rh) return;
      // The maximize button sits beside the drawing; a narrow view keeps room for it on the right only (the stage's padding).
      const narrow = wrap.classList.contains("narrow");
      scale = Math.max(0.05, Math.min((rw - (narrow ? MAX_BTN_ROOM + 4 : 2 * MAX_BTN_ROOM)) / CW, rh / CH, MAX_ZOOM));
      const cw = Math.max(1, Math.floor(CW * scale)), ch = Math.max(1, Math.floor(CH * scale));
      const dpr = Math.max(1, Math.min(3, root.devicePixelRatio || 1));
      css(stageCanvas, { width: `${cw}px`, height: `${ch}px` });
      const bw = Math.round(cw * dpr), bh = Math.round(ch * dpr);
      if (stageCanvas.width !== bw || stageCanvas.height !== bh) { stageCanvas.width = bw; stageCanvas.height = bh; }
      css(maximizeBtn, { left: `${stageCanvas.offsetLeft + cw + 6}px`, top: `${stageCanvas.offsetTop}px` });
      paint();
    }
    const ro = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
      wrap.classList.toggle("narrow", wrap.clientWidth > 0 && wrap.clientWidth < 600);
      fit();
    }) : null;
    if (ro) { ro.observe(stage); ro.observe(wrap); }

    // ---- layer panel: layers folded by group (an agent turn, a task, or a merge group) -----------------------------------
    function renderLayers() {
      layersPanel.textContent = "";
      layersPanel.append(el("div", "canvas-layers-title", "Layers"));
      const layers = layersOrEmpty();
      if (!layers.length) { layersPanel.append(el("div", "muted canvas-layers-empty", "No layers yet.")); return; }
      // Newest first, like a paint program's layer stack; consecutive layers sharing a group become one folded entry.
      const rows = layers.slice().reverse();
      const seen = new Set();
      for (const layer of rows) {
        if (seen.has(layer.layer_id)) continue;
        if (layer.group) {
          const members = rows.filter((l) => l.group === layer.group);
          members.forEach((m) => seen.add(m.layer_id));
          layersPanel.append(groupBlock(layer.group, members));
        } else {
          seen.add(layer.layer_id);
          layersPanel.append(layerRow(layer));
        }
      }
    }
    function groupBlock(groupId, members) {
      const box = el("div", "canvas-group");
      const head = el("div", "canvas-group-head");
      const isCollapsed = collapsed.has(groupId);
      const toggle = el("button", "canvas-group-toggle", isCollapsed ? "+" : "-");
      toggle.type = "button";
      toggle.title = isCollapsed ? "Expand group" : "Collapse group";
      toggle.addEventListener("click", () => { if (isCollapsed) collapsed.delete(groupId); else collapsed.add(groupId); renderLayers(); });
      const who = members.some((m) => m.added_by === "agent") ? "Agent" : "You";
      const label = el("span", "canvas-layer-kind", `${groupId.length > 14 ? groupId.slice(0, 14) + "..." : groupId} (${members.length})`);
      const sel = el("input");
      sel.type = "checkbox";
      sel.title = "Select the whole group";
      sel.checked = members.every((m) => selected.has(m.layer_id));
      sel.addEventListener("change", () => { for (const m of members) { if (sel.checked) selected.add(m.layer_id); else selected.delete(m.layer_id); } renderLayers(); paint(); });
      const whoEl = el("span", `canvas-layer-who who-${who === "Agent" ? "agent" : "user"}`, who);
      head.append(toggle, sel, label, whoEl);
      box.append(head);
      if (!isCollapsed) for (const m of members) box.append(layerRow(m));
      return box;
    }
    function layerRow(layer) {
      const row = el("div", "canvas-layer-row" + (selected.has(layer.layer_id) ? " selected" : ""));
      const sel = el("input");
      sel.type = "checkbox";
      sel.checked = selected.has(layer.layer_id);
      sel.title = "Select";
      sel.addEventListener("change", () => { if (sel.checked) selected.add(layer.layer_id); else selected.delete(layer.layer_id); activeId = layer.layer_id; renderLayers(); paint(); });
      const vis = el("input");
      vis.type = "checkbox";
      vis.checked = layerVis.get(layer.layer_id) !== false;
      vis.title = "Show/hide in this view only (not saved)";
      vis.addEventListener("change", () => { layerVis.set(layer.layer_id, vis.checked); paint(); });
      const label = layer.type === "text" ? `text: ${String(layer.text || "").split("\n")[0].slice(0, 18)}` : layer.type.replace("_", " ");
      const kind = el("span", "canvas-layer-kind", label);
      const who = el("span", `canvas-layer-who who-${layer.added_by}`, layer.added_by === "agent" ? "Agent" : "You");
      const del = el("button", "canvas-layer-del", "x");
      del.type = "button";
      del.title = "Delete this layer";
      del.setAttribute("aria-label", "Delete this layer");
      del.addEventListener("click", (e) => { e.stopPropagation(); submitOp("remove_layers", { source_ids: [layer.layer_id] }); });
      row.addEventListener("click", (e) => {
        if (e.target === sel || e.target === vis || e.target === del) return;
        activeId = layer.layer_id;
        if (e.shiftKey) { if (selected.has(layer.layer_id)) selected.delete(layer.layer_id); else selected.add(layer.layer_id); }
        else { selected = new Set([layer.layer_id]); }
        renderLayers(); paint();
      });
      row.append(sel, vis, kind, who, del);
      return row;
    }

    // ---- hit-testing / pointer -----------------------------------------------------------------------------------------------
    const at = (e) => {
      const r = stageCanvas.getBoundingClientRect();
      return [(e.clientX - r.left) * (CW / r.width), (e.clientY - r.top) * (CH / r.height)];
    };

    // ---- text editor: a real multi-line textarea over the stage, with a live preview on the canvas -------------------------
    function textEditLayer() {
      return {
        type: "text", layer_id: textEdit.layerId || "__draft", x: textEdit.x, y: textEdit.y,
        text: textEdit.text, font: textEdit.font, style: { ...textEdit.style }, shadow: textEdit.shadow, opacity: textEdit.opacity,
        strokes: [], added_by: "user",
      };
    }
    function positionTextArea() {
      if (!textEdit) { textArea.hidden = true; return; }
      const sx = stageCanvas.offsetLeft, sy = stageCanvas.offsetTop;
      const size = Math.max(6, Number(textEdit.style.size) || 24) * scale;
      css(textArea, {
        left: `${sx + textEdit.x * scale}px`, top: `${sy + textEdit.y * scale}px`,
        font: fontString({ ...textEdit.style, size: size }, textEdit.font),
        color: textEdit.style.color, lineHeight: "1.2",
        width: `${Math.max(40, (layerBBox(textEditLayer(), measureCtx).w + 16) * scale)}px`,
        height: `${Math.max(size * 1.2, (wrapLines(textEdit.text).length * size * 1.2) + 4)}px`,
        textAlign: textEdit.style.align,
      });
      textArea.hidden = false;
    }
    function openTextEditor(layer) {
      if (!can("update_layer")) { tellOld(); return; }
      selected = new Set([layer.layer_id]);
      beginTextEdit(layer.layer_id, layer);
    }
    function beginTextEdit(layerId, layer, before) {
      const now = { x: layer.x, y: layer.y, text: String(layer.text || ""), font: layer.font || "sans-serif",
        style: { ...(layer.style || {}) }, shadow: layer.shadow || null, opacity: layer.opacity == null ? 1 : layer.opacity };
      textEdit = { ...now, layerId, before: before || now };
      loadEditorStyleFrom(textEdit.style, textEdit.font);
      showTextEditor();
    }
    function openNewText(p) {
      commitText();
      textEdit = { layerId: null, x: Math.round(p[0]), y: Math.round(p[1]), text: "", font: style.font,
        style: textStyleFromControls(), shadow: style.shadowOn ? { ...SHADOW_DEFAULT, color: style.shadowColor, blur: style.shadowBlur } : null, opacity: style.opacity };
      showTextEditor();
    }
    function showTextEditor() {
      textArea.value = textEdit.text;
      positionTextArea();
      textArea.focus();
      renderToolbarState();
      paint();
    }
    function textStyleFromControls() {
      return { size: style.size, bold: style.bold, italic: style.italic, align: style.align, color: style.color };
    }
    function loadEditorStyleFrom(st, family) {
      style.size = Number(st.size) || style.size;
      style.bold = !!st.bold;
      style.italic = !!st.italic;
      style.align = st.align || "left";
      style.color = st.color || style.color;
      style.font = family || style.font;
      renderToolbarState();
    }
    /** Style controls change the text being typed (live) or the selected committed text layer (as an update op). */
    function applyTextStyleFromControls() {
      if (textEdit) {
        textEdit.font = style.font;
        textEdit.style = textStyleFromControls();
        paint();
        return;
      }
      const t = selectedTextLayer();
      if (t) submitOp("update_layer", { layer_id: t.layer_id, font: style.font, style: textStyleFromControls() });
    }
    function setSelectedTextStyle(partial) {
      const t = selectedTextLayer();
      if (!t) return;
      const st = { ...(t.style || {}), ...partial };
      if ("bold" in partial) style.bold = !!partial.bold;
      if ("italic" in partial) style.italic = !!partial.italic;
      if ("align" in partial) style.align = partial.align;
      renderToolbarState();
      submitOp("update_layer", { layer_id: t.layer_id, style: st });
    }
    /** What the text being typed amounts to: a new text layer, or the CHANGED fields of the edited one (somebody else may have
     * moved it meanwhile). Empty text on a new block is nothing; on an existing block it deletes the block. */
    function textOp() {
      if (!textEdit) return null;
      const te = textEdit, there = te.layerId && layersOrEmpty().some((l) => l.layer_id === te.layerId);
      if (there) {
        if (!te.text.trim()) return { op: "remove_layers", layer: { source_ids: [te.layerId] } };
        const now = { text: te.text, x: te.x, y: te.y, style: te.style, font: te.font, shadow: te.shadow, opacity: te.opacity };
        const changed = Object.keys(now).filter((k) => !same(now[k], te.before[k]));
        return changed.length ? { op: "update_layer", layer: Object.fromEntries([["layer_id", te.layerId], ...changed.map((k) => [k, now[k]])]) } : null;
      }
      if (!te.text.trim()) return null;
      return { op: "add_text_layer", layer: { layer_id: newLayerId(), type: "text", created_at: Date.now() / 1000, text: te.text, x: te.x, y: te.y,
        font: te.font, style: te.style, shadow: te.shadow || undefined, opacity: te.opacity } };
    }
    function commitText() {
      if (!textEdit) return;
      const made = textOp();
      textEdit = null;
      textArea.hidden = true;
      if (made) submitOp(made.op, made.layer);
      paint();
    }
    /** A text that could not be saved goes back into the editor. */
    function reopenText(failed) {
      if (textEdit || typeof failed.layer.text !== "string") return;
      const l = { ...layersOrEmpty().find((x) => x.layer_id === failed.layer.layer_id), ...failed.layer };
      beginTextEdit(failed.op === "update_layer" ? l.layer_id : null, l, {});
    }
    function cancelText() {
      textEdit = null;
      textArea.hidden = true;
      paint();
    }
    textArea.addEventListener("input", () => {
      if (!textEdit) return;
      textEdit.text = textArea.value;
      if (textArea.value.length >= MAX_TEXT) showStatus(`One text holds up to ${MAX_TEXT} characters. Put the rest into a second one.`, true);
      positionTextArea();
      paint();
    });
    textArea.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); commitText(); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); cancelText(); }
    });

    // ---- ops: one at a time, each against the version the previous one produced ----------------------------------------------
    function newLayerId() { return `l${Date.now().toString(36)}${++layerSeq}`; }
    /** An older CorvinOS (no `ops` in the canvas) stores strokes, plain text and images and drops everything else. */
    function isLegacy() { return !!canvas && !Array.isArray(canvas.ops); }
    function can(op) { return !canvas || (isLegacy() ? op.startsWith("add_") : canvas.ops.includes(op)); }
    function tellOld() { showStatus("This needs a newer CorvinOS: the connected one cannot save it.", true); }

    /** `batch`: ops of one action, undone together. `entry` + `direction`: this op IS an undo or redo of that history entry. */
    function submitOp(op, layer, { batch = ++batchSeq, entry = null, direction = null } = {}) {
      if (!canvas) return;
      if (!can(op)) { tellOld(); return; }
      opQueue.push({ op, layer, batch, entry, direction });
      if (op.startsWith("add_")) paint();
      pumpOps();
    }
    /** Sends the next op, or runs what waited for all of them - one at a time, because an undo queues ops of its own. */
    function pumpOps() {
      if (pumping) return;
      pumping = true;
      try {
        while (canvas && !inFlight && !refreshing) {
          if (opQueue.length) startOp(opQueue.shift());
          else if (idle.length && !assetReqs.size) idle.shift().fn();
          else break;
        }
      } finally { pumping = false; }
      renderSaving();
    }
    function startOp(next) {
      const layer = narrowOp(next);
      if (!layer) {
        if (typeof next.layer.text === "string" && !next.entry) reopenText({ ...next, op: "add_text_layer" });
        showStatus(next.entry ? CHANGED_SINCE : "That layer is no longer on the canvas.", !next.entry);
        return;
      }
      if (next.entry && Object.keys(layer).length < Object.keys(next.layer).length) showStatus(CHANGED_SINCE, false);
      current = { ...next, layer, id: `o${++opSeq}`, tries: 0 };
      inFlight = true;
      if (!current.entry) {
        const undo = inverseOp(current.op, layer, layersOrEmpty());
        if (undo) {
          current.entry = { batch: current.batch, undo, redo: { op: current.op, layer } };
          undoStack.push(current.entry);
          if (undoStack.length > 200) undoStack.shift();
          redoStack = [];
        }
      }
      sendCurrent();
    }
    function sendCurrent() {
      retryTimer = null;
      post({ type: "canvasOp", op: current.op, layer: current.layer, baseVersion: canvas.version, opId: current.id });
    }
    /** The op without what is gone by now: layers somebody deleted, and - for an undo - values somebody changed after us.
     * null = nothing left to do. */
    function narrowOp({ op, layer, entry, direction }) {
      const byId = new Map(layersOrEmpty().map((l) => [l.layer_id, l]));
      if (op === "remove_layers" || op === "merge_layers") {
        const ids = layer.source_ids.filter((id) => byId.has(id));
        return ids.length < (op === "merge_layers" ? 2 : 1) ? null : { ...layer, source_ids: ids };
      }
      if (op !== "update_layer") return layer;
      const now = byId.get(layer.layer_id);
      if (!now) return null;
      if (!direction || !entry.after) return layer;
      const keys = Object.keys(layer).filter((k) => k !== "layer_id" && same(now[k], entry.after[k]));
      return keys.length ? Object.fromEntries([["layer_id", layer.layer_id], ...keys.map((k) => [k, layer[k]])]) : null;
    }
    /** The host answered the current op with the new document. */
    function opSaved(doc) {
      const { op, layer, entry } = current;
      // What the layer looks like now is what an undo expects to find; if it finds something else, somebody changed it.
      const now = op === "update_layer" && entry && (doc.layers || []).find((l) => l.layer_id === layer.layer_id);
      if (now) entry.after = Object.fromEntries(Object.keys(layer).map((k) => [k, now[k]]));
      if (current.tries) showStatus("", false);
      current = null;
      inFlight = false;
    }
    /** The current op failed. Only a refusal ends it; an op without an answer is kept, however long the console is away. */
    function opFailed(message, httpStatus) {
      const refused = httpStatus >= 400 && httpStatus < 500 && ![401, 408, 429].includes(httpStatus);
      if (!refused && !(httpStatus >= 500 && current.tries >= 5)) {
        const pause = Math.min(1000 * 2 ** current.tries++, 15000);
        showStatus("Not saved yet: the console does not answer. Trying again...", true);
        retryTimer = setTimeout(sendCurrent, pause);
        return;
      }
      const failed = current;
      current = null;
      inFlight = false;
      // Nothing was changed, so there is nothing to undo; the rest of the same action would be half of it. Others go on.
      opQueue = opQueue.filter((o) => o.batch !== failed.batch);
      undoStack = undoStack.filter((e) => e !== failed.entry);
      redoStack = redoStack.filter((e) => e !== failed.entry);
      // Whoever was about to leave stays: this is not saved, and here they can see it.
      idle = idle.filter((w) => !w.leaving);
      reopenText(failed);
      showStatus(message, true);
    }
    /** Runs `fn` once everything drawn so far is saved. */
    function whenIdle(fn, leaving = null) { idle.push({ fn, leaving }); pumpOps(); }
    /** Takes over text still being typed and waits until everything drawn is saved. Resolves to false when it is not. */
    function settle(ms = 10000) {
      commitText();
      if (!unsaved()) return Promise.resolve(true);
      return new Promise((resolve) => {
        const timer = setTimeout(() => resolve(false), ms);
        whenIdle(() => { clearTimeout(timer); resolve(!unsaved()); });
      });
    }
    /** Leaves the open drawing: text being typed and strokes on their way belong to THIS drawing, so they go first. */
    function leave(message) {
      commitText();
      if (!canvas) { post(message); return; }
      if (!idle.some((w) => w.leaving)) whenIdle(() => post(message), message);
    }
    /** Leaving waits for the last op. Say so, and after a while offer to go anyway - the host then goes on trying to save. */
    function renderSaving(slow = false) {
      const waiting = idle.find((w) => w.leaving);
      if (!waiting) { clearTimeout(slowTimer); slowTimer = null; return; }
      if (!slowTimer) slowTimer = setTimeout(() => renderSaving(true), 3000);
      if (!slow) { if (!status.querySelector("button") && !retryTimer) showStatus("Saving...", false); return; }
      showStatus("Not everything is saved yet. ", true);
      const go = el("button", "canvas-leave", "Leave anyway");
      go.type = "button";
      go.title = "What is missing is still saved if the console answers within a minute.";
      go.addEventListener("click", () => post(waiting.leaving));
      status.append(go);
    }
    /** Everything of the open drawing that has no answer yet, text being typed included; null when all is saved. */
    function unsaved() {
      if (!canvas) return null;
      const typed = textOp();
      const ops = [...(current ? [current] : []), ...opQueue, ...(typed ? [typed] : [])].map(({ op, layer }) => ({ op, layer }));
      return ops.length ? { type: "canvasFlush", canvasId: canvas.canvas_id, ops } : null;
    }
    function travel(direction) {
      commitText();
      whenIdle(() => {
        const [from, to] = direction === "undo" ? [undoStack, redoStack] : [redoStack, undoStack];
        const last = from[from.length - 1];
        if (!last) { showStatus(`Nothing to ${direction}.`, false); return; }
        if (!can(last[direction].op)) { tellOld(); return; }
        showStatus("", false);
        while (from.length && from[from.length - 1].batch === last.batch) {
          const entry = from.pop();
          to.push(entry);
          submitOp(entry[direction].op, entry[direction].layer, { batch: entry.batch, entry, direction });
        }
      });
    }
    function requestRefresh() {
      if (refreshing) return;
      refreshing = true;
      post({ type: "canvasRefresh" });
    }
    /** Another drawing (or none) is open now: nothing of the previous one may reach it. */
    function resetForCanvas() {
      const rest = unsaved();
      if (rest) post(rest);
      clearTimeout(retryTimer);
      clearTimeout(slowTimer);
      retryTimer = slowTimer = null;
      assetReqs.clear();
      opQueue = []; idle = []; current = null; inFlight = false; refreshing = false; seenVersion = 0;
      undoStack = []; redoStack = []; draft = null; drag = null; textEdit = null; activeId = null;
      textArea.hidden = true;
      selected = new Set();
      layerVis.clear();
      collapsed.clear();
      showStatus("", false);
    }
    function deleteSelected() {
      const ids = [...selected].filter((id) => layersOrEmpty().some((l) => l.layer_id === id));
      if (!ids.length) return;
      selected = new Set();
      submitOp("remove_layers", { source_ids: ids });
    }
    function duplicateSelected() {
      const batch = ++batchSeq;
      for (const layer of layersOrEmpty().filter((l) => selected.has(l.layer_id))) {
        const id = newLayerId();
        if (layer.type === "stroke_group") {
          submitOp("add_stroke_layer", { layer_id: id, type: "stroke_group", created_at: Date.now() / 1000, strokes: shiftLayerStrokes(layer.strokes, 20, 20), opacity: layer.opacity, shadow: layer.shadow || undefined }, { batch });
        } else if (layer.type === "text") {
          submitOp("add_text_layer", { layer_id: id, type: "text", created_at: Date.now() / 1000, text: layer.text, x: layer.x + 20, y: layer.y + 20, font: layer.font, style: layer.style, opacity: layer.opacity, shadow: layer.shadow || undefined }, { batch });
        } else if (layer.type === "image") {
          submitOp("add_image_layer", { layer_id: id, type: "image", created_at: Date.now() / 1000, asset_ref: layer.asset_ref, x: layer.x + 20, y: layer.y + 20, w: layer.w, h: layer.h, opacity: layer.opacity }, { batch });
        }
      }
    }
    function mergeSelected() {
      const ids = selectedStrokeIds();
      if (ids.length < 2) { showStatus("Select at least two stroke layers to merge.", true); return; }
      const merged = newLayerId();
      selected = new Set([merged]);
      submitOp("merge_layers", { layer_id: merged, source_ids: ids });
    }
    function groupSelected(on) {
      const ids = [...selected];
      if (!ids.length) return;
      const groupId = on ? `g${Date.now().toString(36)}` : null;
      const batch = ++batchSeq;
      for (const id of ids) submitOp("update_layer", { layer_id: id, group: groupId }, { batch });
    }
    function toggleSelectedVisibility() {
      for (const id of selected) layerVis.set(id, layerVis.get(id) === false);
      renderLayers();
      paint();
    }
    function setSelectedOpacity(v) {
      const batch = ++batchSeq;
      for (const id of selected) submitOp("update_layer", { layer_id: id, opacity: v }, { batch });
    }
    function setSelectedShadow(on) {
      const sh = on ? { color: style.shadowColor, blur: style.shadowBlur, dx: SHADOW_DEFAULT.dx, dy: SHADOW_DEFAULT.dy } : null;
      const batch = ++batchSeq;
      for (const id of selected) submitOp("update_layer", { layer_id: id, shadow: sh }, { batch });
    }

    // ---- draw / select on the stage ------------------------------------------------------------------------------------------
    stageCanvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || !canvas) return;
      closeMenu();
      const p = at(e);
      if (textEdit) { commitText(); }
      if (tool === "text") { e.preventDefault(); openNewText(p); return; }
      if (tool === "select") {
        const hit = hitLayer(layersOrEmpty(), p, measureCtx);
        if (hit) {
          activeId = hit.layer_id;
          if (e.shiftKey) { if (selected.has(hit.layer_id)) selected.delete(hit.layer_id); else selected.add(hit.layer_id); }
          else if (!selected.has(hit.layer_id)) selected = new Set([hit.layer_id]);
          if (hit.type !== "stroke_group" && selected.has(hit.layer_id) && can("update_layer")) {
            stageCanvas.setPointerCapture?.(e.pointerId);
            drag = { id: hit.layer_id, start: p, orig: { x: hit.x, y: hit.y }, dx: 0, dy: 0 };
          }
        } else {
          selected = new Set();
        }
        renderLayers();
        paint();
        return;
      }
      stageCanvas.setPointerCapture?.(e.pointerId);
      const shape = tool === "pen" || tool === "eraser" ? null : tool;
      const strokeColor = tool === "eraser" ? BG : style.color;
      const fillable = shape && shape !== "line" && shape !== "arrow";
      draft = {
        points: tool === "pen" || tool === "eraser" ? [p] : [p, p], color: strokeColor,
        width: tool === "eraser" ? Math.max(style.width, 12) : style.width, shape, fill: style.fillOn && !!fillable,
        fill_color: style.fillColor, dash: style.dash, opacity: style.opacity,
        shadow: style.shadowOn ? { color: style.shadowColor, blur: style.shadowBlur, dx: SHADOW_DEFAULT.dx, dy: SHADOW_DEFAULT.dy } : null,
      };
      paint();
    });
    // A pointerdown carries no click count, so re-opening a text block needs the real double-click event.
    stageCanvas.addEventListener("dblclick", (e) => {
      if (!canvas || textEdit) return;
      const hit = hitLayer(layersOrEmpty(), at(e), measureCtx);
      if (hit && hit.type === "text") { drag = null; openTextEditor(hit); }
    });
    stageCanvas.addEventListener("pointermove", (e) => {
      if (drag) {
        const p = at(e);
        drag.dx = p[0] - drag.start[0];
        drag.dy = p[1] - drag.start[1];
        paint();
        return;
      }
      if (!draft) return;
      const p = at(e);
      if (draft.shape) draft.points[1] = p; else draft.points.push(p);
      paintTop();
    });
    const finish = () => {
      if (drag) {
        const d = drag;
        drag = null;
        if (Math.abs(d.dx) + Math.abs(d.dy) > 0.5) submitOp("update_layer", { layer_id: d.id, x: Math.round(d.orig.x + d.dx), y: Math.round(d.orig.y + d.dy) });
        paint();
        return;
      }
      if (!draft || !canvas) { draft = null; return; }
      const d = draft;
      draft = null;
      const tiny = d.shape && d.shape !== "pen" && Math.hypot(d.points[1][0] - d.points[0][0], d.points[1][1] - d.points[0][1]) < 3;
      if (!tiny) {
        const stroke = { points: simplifyPath(d.points, d.shape ? 0 : 1.2), color: d.color, width: d.width, dash: d.dash, opacity: d.opacity };
        if (d.shape) stroke.shape = d.shape;
        if (d.fill) { stroke.fill = true; stroke.fill_color = d.fill_color; }
        if (d.shadow) stroke.shadow = d.shadow;
        submitOp("add_stroke_layer", { layer_id: newLayerId(), type: "stroke_group", created_at: Date.now() / 1000, strokes: [stroke] });
      }
      paint();
    };
    stageCanvas.addEventListener("pointerup", finish);
    stageCanvas.addEventListener("pointercancel", finish);

    /** Uploads an already-base64 image as a new asset and places it as a new layer. Used by "Insert image..." AND by the
     * lightbox's "Draw on this with the agent" button - same asset/layer path either way. */
    function importImageB64(b64, name, mime) {
      if (!canvas) { pendingImageImport = { b64, name, mime }; openNew(); return; }
      const id = `u${++assetReqSeq}`;
      assetReqs.set(id, (assetId) => {
        if (!assetId) { showStatus("The image could not be added. PNG, JPEG and WebP up to 10 MB work.", true); pumpOps(); return; }
        submitOp("add_image_layer", { layer_id: newLayerId(), type: "image", created_at: Date.now() / 1000, asset_ref: assetId, x: 40, y: 40, w: 240, h: 180 });
      });
      post({ type: "canvasUploadAsset", id, dataB64: b64, name: String(name || "image.png").slice(0, 200), mime: mime || "image/png" });
    }
    fileInput.addEventListener("change", async () => {
      const file = fileInput.files && fileInput.files[0];
      fileInput.value = "";
      if (!file) return;
      const b64 = await new Promise((resolve) => {
        const r = new FileReader();
        r.onload = () => resolve(String(r.result).split(",")[1] || "");
        r.readAsDataURL(file);
      });
      importImageB64(b64, file.name, file.type || "image/png");
    });

    async function saveAsPng() {
      // A changed text is in the drawing only once it is saved; without an answer, what is there is exported.
      await settle(3000);
      if (!canvas) return;
      // The drawing alone, always at 1920 x 1200: not the selection, the grid or the size this view happens to have.
      const out = (container.ownerDocument || document).createElement("canvas");
      out.width = CW * 2;
      out.height = CH * 2;
      const c = out.getContext("2d");
      c.fillStyle = BG;
      c.fillRect(0, 0, out.width, out.height);
      c.setTransform(2, 0, 0, 2, 0, 0);
      drawDocument(c);
      const dataUrl = out.toDataURL("image/png");
      post({ type: "canvasExportPng", dataB64: dataUrl.split(",")[1] || "", suggestedName: `${canvas.title || "drawing"}.png` });
    }

    // Keyboard shortcuts on the panel itself (ignored while typing in the text editor, which handles its own keys).
    wrap.addEventListener("keydown", (e) => {
      if (textEdit && e.target === textArea) return;
      const mod = e.ctrlKey || e.metaKey;
      if (/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName) && e.target.type !== "checkbox") return;
      if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); travel(e.shiftKey ? "redo" : "undo"); }
      else if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); travel("redo"); }
      else if (mod && e.key.toLowerCase() === "a") { e.preventDefault(); selected = new Set(layersOrEmpty().map((l) => l.layer_id)); renderLayers(); paint(); }
      else if (mod && e.key.toLowerCase() === "d") { e.preventDefault(); duplicateSelected(); }
      else if (mod && e.key.toLowerCase() === "m") { e.preventDefault(); mergeSelected(); }
      else if (mod && e.key.toLowerCase() === "g") { e.preventDefault(); groupSelected(true); }
      else if (e.key === "Delete" || e.key === "Backspace") { if (selected.size && e.target === stageCanvas) { e.preventDefault(); deleteSelected(); } }
      else if (e.key === "Escape") { if (menuOpen !== null) closeMenu(); else if (!textEdit) selected = new Set(); }
    });
    const doc = container.ownerDocument || document;
    const onOutside = (e) => { if (menuOpen !== null && !menubar.contains(e.target) && !dropdown.contains(e.target)) closeMenu(); };
    doc.addEventListener("pointerdown", onOutside);

    function showPicker() { editor.style.display = "none"; picker.style.display = ""; status.hidden = !status.textContent; }
    function showEditor() { picker.style.display = "none"; editor.style.display = "flex"; renderToolbarState(); fit(); }
    showPicker();

    function handle(m) {
      if (gone || !m || typeof m !== "object") return;
      if (m.type === "canvasList") {
        if (m.error) showStatus(String(m.error), true);          // the list we have is better than an empty one
        else list = Array.isArray(m.canvases) ? m.canvases : [];
        if (!canvas) renderPicker();
      }
      else if (m.type === "canvasState") {
        const next = m.canvas || null;
        if (!next || !canvas || next.canvas_id !== canvas.canvas_id) resetForCanvas();
        else if (current && m.opId === current.id) opSaved(next);
        else if (retryTimer) { clearTimeout(retryTimer); retryTimer = setTimeout(sendCurrent, 0); }   // the console is back
        refreshing = false;
        // A late answer must never roll the document back to an older version of itself.
        if (!(next && canvas && next.canvas_id === canvas.canvas_id && next.version < canvas.version)) canvas = next;
        if (canvas) {
          titleEl.textContent = canvas.title || "Untitled";
          titleEl.title = titleEl.textContent;
          const coming = [current, ...opQueue].filter(Boolean).map((o) => o.layer.layer_id);
          selected = new Set([...selected].filter((id) => coming.includes(id) || canvas.layers.some((l) => l.layer_id === id)));
          for (const t of SHAPES) toolBtns[t].hidden = isLegacy();
          if (isLegacy() && SHAPES.includes(tool)) setTool("pen");
          showEditor(); renderLayers(); paint();
          if (m.staleOp) showStatus("The canvas changed meanwhile - your last change was not applied. Reloaded.", true);
          else if (isLegacy()) showStatus("The connected CorvinOS saves pen strokes, plain text and images. Update it for shapes, layers and styles.", false);
          if (pendingImageImport) { const imp = pendingImageImport; pendingImageImport = null; importImageB64(imp.b64, imp.name, imp.mime); }
          // Someone else committed while our op was in flight: re-read before the next op goes out.
          if (!inFlight && seenVersion > canvas.version) { seenVersion = 0; requestRefresh(); }
          pumpOps();
        } else { showPicker(); renderPicker(); }
      } else if (m.type === "canvasStreamEvent" && m.event && canvas) {
        const ev = m.event;
        if (ev.type === "deleted") { requestRefresh(); return; }     // the host finds it gone and closes it
        // While our own op is in flight the stream also echoes it, often before the answer arrives. Acting on the echo
        // would send the next op against a version that is already outdated, so only remember how far the server is.
        if (inFlight) { seenVersion = Math.max(seenVersion, ev.version || 0); return; }
        if (!(ev.version > canvas.version)) return;
        if (ev.type === "op" && ev.layer && ev.version === canvas.version + 1) {
          canvas = { ...canvas, version: ev.version, layers: [...canvas.layers, { ...ev.layer, added_by: ev.added_by }] };
          renderLayers(); paint();
        } else {
          // Layers were changed, or events in between were missed: re-read the whole document instead of guessing.
          requestRefresh();
        }
      } else if (m.type === "canvasAssetFetched" && typeof m.assetId === "string") {
        pendingAssetFetch.delete(m.assetId);
        if (m.ok && typeof m.b64 === "string") {
          const img = new Image();
          img.onload = paint;
          img.src = `data:${m.mime || "image/png"};base64,${m.b64}`;
          assets.set(m.assetId, img);
        }
      } else if (m.type === "canvasAssetResult") {
        const cb = assetReqs.get(m.id);
        assetReqs.delete(m.id);
        if (cb) cb(m.ok ? m.assetId : null);
      } else if (m.type === "canvasError") {
        const message = String(m.message || "Canvas error.");
        if (m.for === "canvasRefresh") refreshing = false;
        if (current && m.opId === current.id) opFailed(message, m.status);
        else showStatus(message, true);
        if (canvas) { paint(); pumpOps(); }
      }
    }

    return {
      element: wrap,
      handle,
      isOpen: () => !!canvas,
      importImage: importImageB64,
      isMaximized: () => maximized,
      setMaximized,
      /** true while something drawn or typed is not saved yet - for a warning before the window closes */
      hasUnsaved: () => !!unsaved(),
      /** before a host takes the drawing over: see settle() */
      settle,
      destroy() {
        if (canvas) resetForCanvas();     // hands over what is not saved
        canvas = null;
        gone = true;
        if (ro) ro.disconnect(); doc.removeEventListener("pointerdown", onOutside);
        wrap.remove();
      },
    };
  }

  root.CorvinCanvasPanel = Object.freeze({
    mount,
    // Pure helpers, exported for the node tests (no DOM needed).
    _internal: Object.freeze({ tracePath, drawStroke, drawLayerSafe, simplifyPath, inverseOp, wrapLines, layerBBox, hitLayer, fontString, SHAPES, PALETTE, FAMILIES, SIZES }),
  });
})(typeof window !== "undefined" ? window : globalThis);
