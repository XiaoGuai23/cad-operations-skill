// @ts-check
/**
 * High-Performance 2D Spatial Grid / R-Tree Index, Frustum + Sub-Pixel LOD Batch Renderer,
 * and Exact CAD OSNAP Engine (Endpoint, Midpoint, Center, Quadrant, Intersection) for 100k+ Entities.
 */

(function (globalScope) {
  "use strict";

  const DEG2RAD = Math.PI / 180.0;

  /**
   * Compute exact world AABB `[minX, minY, maxX, maxY]` for a single Studio 2D primitive.
   * @param {any} p
   * @returns {[number, number, number, number] | null}
   */
  function computePrimBoundsFast2D(p) {
    if (!p) return null;
    if (p.k === "seg") {
      const d = p.d;
      return [
        d[0] < d[2] ? d[0] : d[2],
        d[1] < d[3] ? d[1] : d[3],
        d[0] > d[2] ? d[0] : d[2],
        d[1] > d[3] ? d[1] : d[3],
      ];
    }
    if (p.k === "circle") {
      const cx = p.d[0], cy = p.d[1], r = p.d[2];
      return [cx - r, cy - r, cx + r, cy + r];
    }
    if (p.k === "arc") {
      const cx = p.d[0], cy = p.d[1], r = p.d[2];
      const sa = p.d[3], ea = p.d[4];
      const sRad = sa * DEG2RAD, eRad = ea * DEG2RAD;
      let x0 = cx + r * Math.cos(sRad), y0 = cy + r * Math.sin(sRad);
      let x1 = cx + r * Math.cos(eRad), y1 = cy + r * Math.sin(eRad);
      let minX = x0 < x1 ? x0 : x1, maxX = x0 > x1 ? x0 : x1;
      let minY = y0 < y1 ? y0 : y1, maxY = y0 > y1 ? y0 : y1;
      const sn = ((sa % 360) + 360) % 360;
      const sweep = (((ea - sa) % 360) + 360) % 360 || 360;
      const inSweep = (c) => (((c - sn) % 360) + 360) % 360 <= sweep + 1e-6;
      if (inSweep(0)) maxX = Math.max(maxX, cx + r);
      if (inSweep(90)) maxY = Math.max(maxY, cy + r);
      if (inSweep(180)) minX = Math.min(minX, cx - r);
      if (inSweep(270)) minY = Math.min(minY, cy - r);
      return [minX, minY, maxX, maxY];
    }
    if ((p.k === "poly" || p.k === "solid") && p.pts && p.pts.length) {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      for (let i = 0; i < p.pts.length; i++) {
        const pt = p.pts[i];
        if (pt[0] < minX) minX = pt[0];
        if (pt[1] < minY) minY = pt[1];
        if (pt[0] > maxX) maxX = pt[0];
        if (pt[1] > maxY) maxY = pt[1];
      }
      return [minX, minY, maxX, maxY];
    }
    if (p.k === "text") {
      // Conservative radius covers rotated, aligned, and CJK text without clipping on pan.
      const s = Math.max(Number(p.s) || 1, 1e-4);
      const r = (2 + String(p.t ?? "").length * 2) * s;
      return [p.x - r, p.y - r, p.x + r, p.y + r];
    }
    return null;
  }

  class SpatialIndex2D {
    /**
     * @param {any[]} primitives
     * @param {number[]} [sceneBounds]
     * @param {number} [gridDim]
     */
    constructor(primitives, sceneBounds, gridDim) {
      this.primitives = primitives || [];
      const n = this.primitives.length;
      this.count = n;
      this.gridDim = gridDim || (n > 20000 ? 96 : 64);
      const gd = this.gridDim;

      this.primBounds = new Float64Array(n * 4);
      this.primSpan = new Float64Array(n);
      this.handleBounds = new Map();
      this.handlePrimIndices = new Map();

      let sMinX = sceneBounds ? sceneBounds[0] : Infinity;
      let sMinY = sceneBounds ? sceneBounds[1] : Infinity;
      let sMaxX = sceneBounds ? sceneBounds[2] : -Infinity;
      let sMaxY = sceneBounds ? sceneBounds[3] : -Infinity;

      for (let i = 0; i < n; i++) {
        const p = this.primitives[i];
        const b = computePrimBoundsFast2D(p);
        const off = i * 4;
        if (!b) {
          this.primBounds[off] = 0;
          this.primBounds[off + 1] = 0;
          this.primBounds[off + 2] = 0;
          this.primBounds[off + 3] = 0;
          this.primSpan[i] = 0;
          continue;
        }
        this.primBounds[off] = b[0];
        this.primBounds[off + 1] = b[1];
        this.primBounds[off + 2] = b[2];
        this.primBounds[off + 3] = b[3];
        const dx = b[2] - b[0], dy = b[3] - b[1];
        this.primSpan[i] = dx > dy ? dx : dy;
        if (b[0] < sMinX) sMinX = b[0];
        if (b[1] < sMinY) sMinY = b[1];
        if (b[2] > sMaxX) sMaxX = b[2];
        if (b[3] > sMaxY) sMaxY = b[3];

        if (p.h) {
          const prev = this.handleBounds.get(p.h);
          if (!prev) {
            this.handleBounds.set(p.h, [b[0], b[1], b[2], b[3]]);
            this.handlePrimIndices.set(p.h, [i]);
          } else {
            if (b[0] < prev[0]) prev[0] = b[0];
            if (b[1] < prev[1]) prev[1] = b[1];
            if (b[2] > prev[2]) prev[2] = b[2];
            if (b[3] > prev[3]) prev[3] = b[3];
            this.handlePrimIndices.get(p.h).push(i);
          }
        }
      }

      if (!Number.isFinite(sMinX) || sMaxX <= sMinX) {
        sMinX = 0; sMinY = 0; sMaxX = 420; sMaxY = 297;
      }
      const padX = Math.max((sMaxX - sMinX) * 0.02, 2.0);
      const padY = Math.max((sMaxY - sMinY) * 0.02, 2.0);
      this.minX = sMinX - padX;
      this.minY = sMinY - padY;
      this.spanX = Math.max(sMaxX - sMinX + 2 * padX, 1.0);
      this.spanY = Math.max(sMaxY - sMinY + 2 * padY, 1.0);

      /** @type {number[][]} */
      this.cells = new Array(gd * gd);
      for (let c = 0; c < gd * gd; c++) this.cells[c] = [];
      /** @type {number[]} */
      this.largeIndices = [];

      for (let i = 0; i < n; i++) {
        const off = i * 4;
        const bx0 = this.primBounds[off], by0 = this.primBounds[off + 1];
        const bx1 = this.primBounds[off + 2], by1 = this.primBounds[off + 3];
        const cx0 = Math.max(0, Math.min(gd - 1, Math.floor(((bx0 - this.minX) / this.spanX) * gd)));
        const cx1 = Math.max(0, Math.min(gd - 1, Math.floor(((bx1 - this.minX) / this.spanX) * gd)));
        const cy0 = Math.max(0, Math.min(gd - 1, Math.floor(((by0 - this.minY) / this.spanY) * gd)));
        const cy1 = Math.max(0, Math.min(gd - 1, Math.floor(((by1 - this.minY) / this.spanY) * gd)));
        if ((cx1 - cx0 + 1) * (cy1 - cy0 + 1) > 64) {
          this.largeIndices.push(i);
        } else {
          for (let gx = cx0; gx <= cx1; gx++) {
            const rowOff = gx * gd;
            for (let gy = cy0; gy <= cy1; gy++) {
              this.cells[rowOff + gy].push(i);
            }
          }
        }
      }
      this._stamp = new Int32Array(Math.max(n, 1));
      this._curStamp = 1;
    }

    /**
     * Return sorted visible primitive indices intersecting `[wx0, wy0, wx1, wy1]`, applying sub-pixel LOD culling.
     * @param {number} wx0
     * @param {number} wy0
     * @param {number} wx1
     * @param {number} wy1
     * @param {number} [minFeatureMm]
     * @returns {Int32Array}
     */
    queryViewport(wx0, wy0, wx1, wy1, minFeatureMm) {
      const gd = this.gridDim;
      const minLod = minFeatureMm || 0.0;
      let stamp = ++this._curStamp;
      if (stamp >= 0x7ffffff0) {
        this._stamp.fill(0);
        this._curStamp = stamp = 1;
      }
      const stampArr = this._stamp;
      const pb = this.primBounds;
      const ps = this.primSpan;
      const hits = [];

      const cx0 = Math.max(0, Math.min(gd - 1, Math.floor(((wx0 - this.minX) / this.spanX) * gd)));
      const cx1 = Math.max(0, Math.min(gd - 1, Math.floor(((wx1 - this.minX) / this.spanX) * gd)));
      const cy0 = Math.max(0, Math.min(gd - 1, Math.floor(((wy0 - this.minY) / this.spanY) * gd)));
      const cy1 = Math.max(0, Math.min(gd - 1, Math.floor(((wy1 - this.minY) / this.spanY) * gd)));

      for (let k = 0; k < this.largeIndices.length; k++) {
        const idx = this.largeIndices[k];
        const off = idx * 4;
        if (pb[off + 2] < wx0 || pb[off] > wx1 || pb[off + 3] < wy0 || pb[off + 1] > wy1) continue;
        if (minLod > 0 && ps[idx] < minLod) continue;
        stampArr[idx] = stamp;
        hits.push(idx);
      }
      for (let gx = cx0; gx <= cx1; gx++) {
        const rowOff = gx * gd;
        for (let gy = cy0; gy <= cy1; gy++) {
          const bucket = this.cells[rowOff + gy];
          for (let j = 0; j < bucket.length; j++) {
            const idx = bucket[j];
            if (stampArr[idx] === stamp) continue;
            stampArr[idx] = stamp;
            const off = idx * 4;
            if (pb[off + 2] < wx0 || pb[off] > wx1 || pb[off + 3] < wy0 || pb[off + 1] > wy1) continue;
            if (minLod > 0 && ps[idx] < minLod) continue;
            hits.push(idx);
          }
        }
      }
      const res = new Int32Array(hits.length);
      for (let i = 0; i < hits.length; i++) res[i] = hits[i];
      res.sort();
      return res;
    }

    /**
     * Return candidate primitive indices near `(wx, wy)` within `tolMm`.
     * @param {number} wx
     * @param {number} wy
     * @param {number} tolMm
     * @returns {Int32Array}
     */
    queryBox(wx0, wy0, wx1, wy1) {
      return this.queryViewport(wx0, wy0, wx1, wy1, 0.0);
    }

    /**
     * Return sorted visible primitive objects intersecting `[wx0, wy0, wx1, wy1]`, applying sub-pixel LOD culling.
     * @param {number} wx0
     * @param {number} wy0
     * @param {number} wx1
     * @param {number} wy1
     * @param {number} [minFeatureMm]
     * @returns {any[]}
     */
    queryPrimitives(wx0, wy0, wx1, wy1, minFeatureMm) {
      const minLod = Number(minFeatureMm) > 0 ? Number(minFeatureMm) : 0.0;
      if (
        minLod <= 0 &&
        wx0 <= this.minX &&
        wy0 <= this.minY &&
        wx1 >= this.minX + this.spanX &&
        wy1 >= this.minY + this.spanY
      ) {
        return this.primitives;
      }
      const idxs = this.queryViewport(wx0, wy0, wx1, wy1, minLod);
      const out = new Array(idxs.length);
      const prims = this.primitives;
      for (let i = 0; i < idxs.length; i++) {
        out[i] = prims[idxs[i]];
      }
      return out;
    }
  }

  /**
   * Exact segment-segment intersection in 2D.
   * @returns {[number, number] | null}
   */
  function intersectSegments2D(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2) {
    const dax = ax2 - ax1, day = ay2 - ay1;
    const dbx = bx2 - bx1, dby = by2 - by1;
    const denom = dax * dby - day * dbx;
    if (Math.abs(denom) <= 1e-9) return null;
    const dx = bx1 - ax1, dy = by1 - ay1;
    const t = (dx * dby - dy * dbx) / denom;
    const u = (dx * day - dy * dax) / denom;
    if (t >= -1e-5 && t <= 1.00001 && u >= -1e-5 && u <= 1.00001) {
      return [ax1 + t * dax, ay1 + t * day];
    }
    return null;
  }

  /**
   * Find nearest CAD OSNAP point (`ENDPOINT`, `MIDPOINT`, `CENTER`, `QUADRANT`, `INTERSECTION`) within `snapTolMm`.
   * @param {SpatialIndex2D | null} spatialIdx
   * @param {any[]} primitives
   * @param {number} wx
   * @param {number} wy
   * @param {number} snapTolMm
   * @param {Set<string>} [hiddenLayers]
   * @returns {{kind: string, labelZh: string, wx: number, wy: number, handle: string, distMm: number} | null}
   */
  function findNearestOsnap2D(spatialIdx, primitives, wx, wy, snapTolMm, hiddenLayers) {
    if (!primitives || !primitives.length) return null;
    const candIndices = spatialIdx
      ? spatialIdx.queryBox(wx - snapTolMm, wy - snapTolMm, wx + snapTolMm, wy + snapTolMm)
      : primitives.map((_, idx) => idx);

    let best = null;
    let bestScore = snapTolMm;
    /** @type {Array<[number, number, number, number, string]>} */
    const nearbySegs = [];

    const consider = (kind, labelZh, px, py, handle, priorityBias) => {
      const d = Math.hypot(wx - px, wy - py);
      if (d <= snapTolMm && d * priorityBias < bestScore) {
        bestScore = d * priorityBias;
        best = { kind, labelZh, wx: px, wy: py, handle: handle || "", distMm: d };
      }
    };

    for (let k = 0; k < candIndices.length; k++) {
      const p = primitives[candIndices[k]];
      if (!p || (hiddenLayers && hiddenLayers.has(p.l))) continue;
      if (p.k === "seg") {
        const [x1, y1, x2, y2] = p.d;
        consider("ENDPOINT", "端点", x1, y1, p.h, 0.85);
        consider("ENDPOINT", "端点", x2, y2, p.h, 0.85);
        consider("MIDPOINT", "中点", 0.5 * (x1 + x2), 0.5 * (y1 + y2), p.h, 0.95);
        if (nearbySegs.length < 48) nearbySegs.push([x1, y1, x2, y2, p.h || ""]);
      } else if (p.k === "poly" && p.pts && p.pts.length >= 2) {
        const pts = p.pts;
        const m = pts.length;
        for (let i = 0; i < m; i++) {
          consider("ENDPOINT", "端点", pts[i][0], pts[i][1], p.h, 0.85);
          if (i + 1 < m || p.c) {
            const nxt = pts[(i + 1) % m];
            consider("MIDPOINT", "中点", 0.5 * (pts[i][0] + nxt[0]), 0.5 * (pts[i][1] + nxt[1]), p.h, 0.95);
            if (nearbySegs.length < 48) nearbySegs.push([pts[i][0], pts[i][1], nxt[0], nxt[1], p.h || ""]);
          }
        }
      } else if (p.k === "circle") {
        const [cx, cy, r] = p.d;
        consider("CENTER", "圆心", cx, cy, p.h, 0.82);
        consider("QUADRANT", "象限点", cx + r, cy, p.h, 0.98);
        consider("QUADRANT", "象限点", cx - r, cy, p.h, 0.98);
        consider("QUADRANT", "象限点", cx, cy + r, p.h, 0.98);
        consider("QUADRANT", "象限点", cx, cy - r, p.h, 0.98);
      } else if (p.k === "arc") {
        const [cx, cy, r, sa, ea] = p.d;
        const sRad = sa * DEG2RAD, eRad = ea * DEG2RAD;
        consider("CENTER", "圆心", cx, cy, p.h, 0.85);
        consider("ENDPOINT", "端点", cx + r * Math.cos(sRad), cy + r * Math.sin(sRad), p.h, 0.85);
        consider("ENDPOINT", "端点", cx + r * Math.cos(eRad), cy + r * Math.sin(eRad), p.h, 0.85);
        const sweep = (((ea - sa) % 360) + 360) % 360 || 360;
        const midRad = (sa + 0.5 * sweep) * DEG2RAD;
        consider("MIDPOINT", "圆弧中点", cx + r * Math.cos(midRad), cy + r * Math.sin(midRad), p.h, 0.95);
      }
    }

    for (let i = 0; i < nearbySegs.length; i++) {
      const s1 = nearbySegs[i];
      for (let j = i + 1; j < nearbySegs.length; j++) {
        const s2 = nearbySegs[j];
        const inter = intersectSegments2D(s1[0], s1[1], s1[2], s1[3], s2[0], s2[1], s2[2], s2[3]);
        if (inter) {
          consider("INTERSECTION", "交点", inter[0], inter[1], s1[4] || s2[4], 0.88);
        }
      }
    }
    return best;
  }

  /**
   * Draw green AutoCAD-style OSNAP marker (`□`, `△`, `○`, `◇`, `×`) at screen coordinates.
   */
  function drawOsnapGlyph2D(ctx, snap, camPanX, camPanY, camScale) {
    if (!snap) return;
    const sx = camPanX + snap.wx * camScale;
    const sy = camPanY - snap.wy * camScale;
    const r = 5.5;
    ctx.save();
    ctx.strokeStyle = "#22c55e";
    ctx.fillStyle = "rgba(34, 197, 94, 0.16)";
    ctx.lineWidth = 2.0;
    ctx.setLineDash([]);
    ctx.beginPath();
    if (snap.kind === "ENDPOINT") {
      ctx.rect(sx - r, sy - r, 2 * r, 2 * r);
      ctx.fill();
      ctx.stroke();
    } else if (snap.kind === "MIDPOINT") {
      ctx.moveTo(sx, sy - r - 1);
      ctx.lineTo(sx + r + 1, sy + r);
      ctx.lineTo(sx - r - 1, sy + r);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
    } else if (snap.kind === "CENTER") {
      ctx.arc(sx, sy, r, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    } else if (snap.kind === "QUADRANT") {
      ctx.moveTo(sx, sy - r - 1.5);
      ctx.lineTo(sx + r + 1.5, sy);
      ctx.lineTo(sx, sy + r + 1.5);
      ctx.lineTo(sx - r - 1.5, sy);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
    } else {
      ctx.moveTo(sx - r, sy - r);
      ctx.lineTo(sx + r, sy + r);
      ctx.moveTo(sx + r, sy - r);
      ctx.lineTo(sx - r, sy + r);
      ctx.stroke();
    }
    ctx.font = "600 11px system-ui, sans-serif";
    const tag = `${snap.labelZh} (${snap.wx.toFixed(2)}, ${snap.wy.toFixed(2)})`;
    const tw = ctx.measureText(tag).width + 10;
    ctx.fillStyle = "rgba(15, 23, 42, 0.88)";
    ctx.fillRect(sx + 9, sy - 20, tw, 18);
    ctx.fillStyle = "#4ade80";
    ctx.fillText(tag, sx + 14, sy - 7);
    ctx.restore();
  }

  const exportsObj = {
    SpatialIndex2D,
    computePrimBoundsFast2D,
    findNearestOsnap2D,
    drawOsnapGlyph2D,
    intersectSegments2D,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exportsObj;
  }
  globalScope.StudioSpatial2D = exportsObj;
})(typeof globalThis !== "undefined" ? globalThis : this);
