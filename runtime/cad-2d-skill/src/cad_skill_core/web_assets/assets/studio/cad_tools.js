// @ts-check
/**
 * Interactive CAD Canvas Micro-Manipulation Tools:
 * 1. Real-Time OSNAP Distance / Delta / Angle Ruler (`measureMode2D`)
 * 2. Direct Annotation Grip Dragging (`gripEditMode2D`) with live collision preview & undoable DXF persistence.
 */

(function (globalScope) {
  "use strict";

  /**
   * Collect draggable cyan grip points `[handle, wx, wy, dxftype, bbox]` for `DIMENSION`, `LEADER`, `TEXT`, `MTEXT`.
   * @param {any} cadScene
   * @param {Set<string>} [hiddenLayers]
   * @returns {Array<{handle: string, wx: number, wy: number, kind: string, bounds: [number, number, number, number]}>}
   */
  function collectAnnotationGrips2D(cadScene, hiddenLayers) {
    if (!cadScene || !cadScene.entities_meta || !Array.isArray(cadScene.primitives)) return [];
    const metaMap = cadScene.entities_meta;
    const userShownOff = (globalScope && globalScope.userShownOffLayers2D instanceof Set)
      ? globalScope.userShownOffLayers2D
      : ((typeof globalThis !== "undefined" && globalThis.userShownOffLayers2D instanceof Set)
        ? globalThis.userShownOffLayers2D
        : null);
    /** @type {Set<string>} */
    const offOrFrozenLayers = new Set();
    if (Array.isArray(cadScene.layers)) {
      for (let li = 0; li < cadScene.layers.length; li++) {
        const lyr = cadScene.layers[li];
        if (lyr && lyr.name && (Boolean(lyr.is_off) || Boolean(lyr.is_frozen))) {
          if (!userShownOff || !userShownOff.has(lyr.name)) {
            offOrFrozenLayers.add(lyr.name);
          }
        }
      }
    }
    /** @type {Map<string, {wx: number, wy: number, kind: string, bounds: [number, number, number, number], hasTextAnchor: boolean}>} */
    const byHandle = new Map();

    for (let i = 0; i < cadScene.primitives.length; i++) {
      const p = cadScene.primitives[i];
      if (!p || !p.h || (hiddenLayers && hiddenLayers.has(p.l)) || offOrFrozenLayers.has(p.l)) continue;
      const meta = metaMap[p.h];
      if (!meta || meta.ro) continue;
      const t = meta.t;
      if (t !== "DIMENSION" && t !== "LEADER" && t !== "TEXT" && t !== "MTEXT") continue;

      let cur = byHandle.get(p.h);
      if (!cur) {
        cur = { wx: 0, wy: 0, kind: t, bounds: [Infinity, Infinity, -Infinity, -Infinity], hasTextAnchor: false };
        byHandle.set(p.h, cur);
      }
      if (p.k === "text") {
        cur.wx = p.x;
        cur.wy = p.y;
        cur.hasTextAnchor = true;
        if (typeof globalScope.primitiveBounds2D === "function") {
          const tb = globalScope.primitiveBounds2D(p);
          if (Array.isArray(tb) && tb.length === 4) {
            cur.bounds = [tb[0], tb[1], tb[2], tb[3]];
            continue;
          }
        }
        const lines = String(p.t || "").split(/\r?\n/);
        const h = Math.max(Number(p.s) || 3.5, 1e-4);
        const w = Math.max(...lines.map(ln => Math.max(ln.length * h * 0.72, h)), h);
        const bh = h + Math.max(0, lines.length - 1) * h * 1.25;
        const align = String(p.a || "").toLowerCase();
        const px = Number(p.x) || 0;
        const py = Number(p.y) || 0;
        let bx0, bx1, by0, by1;
        if (align === "r" || align === "tr" || align === "mr" || align === "br") {
          bx0 = px - w; bx1 = px;
        } else if (align === "c" || align === "tc" || align === "mc" || align === "bc") {
          bx0 = px - w * 0.5; bx1 = px + w * 0.5;
        } else {
          bx0 = px; bx1 = px + w;
        }
        if (align === "tl" || align === "tc" || align === "tr") {
          by0 = py - bh; by1 = py;
        } else if (align === "ml" || align === "mc" || align === "mr") {
          by0 = py - bh * 0.5; by1 = py + bh * 0.5;
        } else {
          by0 = py; by1 = py + bh;
        }
        cur.bounds = [bx0, by0, bx1, by1];
      } else if (!cur.hasTextAnchor && p.k === "seg") {
        // For LEADER without inline text, grip sits at the landing/tail endpoint `(x2, y2)`
        cur.wx = p.d[2];
        cur.wy = p.d[3];
        cur.bounds[0] = Math.min(cur.bounds[0], p.d[0], p.d[2]);
        cur.bounds[1] = Math.min(cur.bounds[1], p.d[1], p.d[3]);
        cur.bounds[2] = Math.max(cur.bounds[2], p.d[0], p.d[2]);
        cur.bounds[3] = Math.max(cur.bounds[3], p.d[1], p.d[3]);
      }
    }

    const out = [];
    for (const [handle, info] of byHandle.entries()) {
      if (!Number.isFinite(info.bounds[0])) {
        info.bounds = [info.wx - 4, info.wy - 2, info.wx + 4, info.wy + 2];
      }
      out.push({ handle, wx: info.wx, wy: info.wy, kind: info.kind, bounds: info.bounds });
    }
    return out;
  }

  /**
   * Hit-test a screen click `(mx, my)` against collected cyan annotation grips (`9px` radius).
   */
  function findClickedGrip2D(grips, mx, my, camPanX, camPanY, camScale) {
    if (!grips || !grips.length) return null;
    let best = null;
    let bestD = 10.0;
    for (let i = 0; i < grips.length; i++) {
      const g = grips[i];
      const sx = camPanX + g.wx * camScale;
      const sy = camPanY - g.wy * camScale;
      const d = Math.hypot(mx - sx, my - sy);
      if (d <= bestD) {
        bestD = d;
        best = g;
      }
    }
    return best;
  }

  /**
   * Draw cyan AutoCAD grips & live drag preview on `ctx`.
   */
  function drawGripsOverlay2D(ctx, grips, activeDrag, camPanX, camPanY, camScale) {
    if (!grips || !grips.length) return;
    ctx.save();
    for (let i = 0; i < grips.length; i++) {
      const g = grips[i];
      const isDragging = activeDrag && activeDrag.handle === g.handle;
      const sx = camPanX + g.wx * camScale;
      const sy = camPanY - g.wy * camScale;
      ctx.fillStyle = isDragging ? "#f59e0b" : "#06b6d4";
      ctx.strokeStyle = "#082f49";
      ctx.lineWidth = 1.4;
      ctx.setLineDash([]);
      ctx.fillRect(sx - 4.5, sy - 4.5, 9, 9);
      ctx.strokeRect(sx - 4.5, sy - 4.5, 9, 9);
    }

    if (activeDrag) {
      const sx0 = camPanX + activeDrag.origWx * camScale;
      const sy0 = camPanY - activeDrag.origWy * camScale;
      const sx1 = camPanX + activeDrag.curWx * camScale;
      const sy1 = camPanY - activeDrag.curWy * camScale;

      // Translate original entity bounds by `(dx, dy)` instead of re-centering on `curWx/curWy` (no half-width jump!)
      const dx = activeDrag.curWx - activeDrag.origWx;
      const dy = activeDrag.curWy - activeDrag.origWy;
      const nx0 = activeDrag.bounds[0] + dx, ny0 = activeDrag.bounds[1] + dy;
      const nx1 = activeDrag.bounds[2] + dx, ny1 = activeDrag.bounds[3] + dy;
      let collides = false;
      for (let i = 0; i < grips.length; i++) {
        const o = grips[i];
        if (o.handle === activeDrag.handle) continue;
        if (!(nx1 < o.bounds[0] || nx0 > o.bounds[2] || ny1 < o.bounds[1] || ny0 > o.bounds[3])) {
          collides = true;
          break;
        }
      }

      ctx.strokeStyle = collides ? "#ef4444" : "#06b6d4";
      ctx.lineWidth = 1.8;
      ctx.setLineDash([5, 3]);
      ctx.beginPath();
      ctx.moveTo(sx0, sy0);
      ctx.lineTo(sx1, sy1);
      ctx.stroke();

      const boxCxScreen = camPanX + 0.5 * (nx0 + nx1) * camScale;
      const boxCyScreen = camPanY - 0.5 * (ny0 + ny1) * camScale;
      const rw = Math.max((nx1 - nx0) * camScale, 28);
      const rh = Math.max((ny1 - ny0) * camScale, 14);
      ctx.fillStyle = collides ? "rgba(239,68,68,0.18)" : "rgba(6,182,212,0.18)";
      ctx.fillRect(boxCxScreen - rw * 0.5, boxCyScreen - rh * 0.5, rw, rh);
      ctx.strokeRect(boxCxScreen - rw * 0.5, boxCyScreen - rh * 0.5, rw, rh);
    }
    ctx.restore();
  }

  /**
   * Draw interactive ruler measurement overlay (`P1 -> P2`: distance `L`, `ΔX`, `ΔY`, angle `θ°`).
   */
  function drawMeasureOverlay2D(ctx, measureState, camPanX, camPanY, camScale) {
    if (!measureState || !measureState.p1) return;
    const p1 = measureState.p1;
    const p2 = measureState.p2 || measureState.hoverPt;
    if (!p2) return;

    const sx1 = camPanX + p1.wx * camScale, sy1 = camPanY - p1.wy * camScale;
    const sx2 = camPanX + p2.wx * camScale, sy2 = camPanY - p2.wy * camScale;
    const dx = p2.wx - p1.wx;
    const dy = p2.wy - p1.wy;
    const dist = Math.hypot(dx, dy);
    const ang = ((Math.atan2(dy, dx) * 180.0 / Math.PI) + 360.0) % 360.0;

    ctx.save();
    // Orthogonal ΔX / ΔY helper right-triangle
    ctx.strokeStyle = "rgba(56, 189, 248, 0.55)";
    ctx.lineWidth = 1.2;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(sx1, sy1);
    ctx.lineTo(sx2, sy1);
    ctx.lineTo(sx2, sy2);
    ctx.stroke();

    // Direct Euclidean ruler vector
    ctx.strokeStyle = "#facc15";
    ctx.fillStyle = "#facc15";
    ctx.lineWidth = 2.2;
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.moveTo(sx1, sy1);
    ctx.lineTo(sx2, sy2);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(sx1, sy1, 4.0, 0, Math.PI * 2);
    ctx.arc(sx2, sy2, 4.0, 0, Math.PI * 2);
    ctx.fill();

    const label = `📏 L = ${dist.toFixed(3)} mm  |  ΔX = ${dx.toFixed(2)}  ΔY = ${dy.toFixed(2)}  |  ∠ ${ang.toFixed(2)}°`;
    ctx.font = "600 12px system-ui, sans-serif";
    const tw = ctx.measureText(label).width + 16;
    const mx = 0.5 * (sx1 + sx2);
    const my = 0.5 * (sy1 + sy2) - 14;
    ctx.fillStyle = "rgba(15, 23, 42, 0.92)";
    ctx.strokeStyle = "#facc15";
    ctx.lineWidth = 1.2;
    ctx.fillRect(mx - tw * 0.5, my - 14, tw, 24);
    ctx.strokeRect(mx - tw * 0.5, my - 14, tw, 24);
    ctx.fillStyle = "#fef08a";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, mx, my - 2);
    ctx.restore();
  }

  const exportsObj = {
    collectAnnotationGrips2D,
    findClickedGrip2D,
    drawGripsOverlay2D,
    drawMeasureOverlay2D,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exportsObj;
  }
  globalScope.StudioCadTools2D = exportsObj;
})(typeof globalThis !== "undefined" ? globalThis : this);
