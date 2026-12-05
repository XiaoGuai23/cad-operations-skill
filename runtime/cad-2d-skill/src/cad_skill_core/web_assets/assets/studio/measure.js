// Dimensions here are 2D distances in the DXF's drawing units, using the displayed scene.
// Snapping works on primitive geometry, so geometry inside blocks (INSERT) and dimensions,
// whose sub-primitives all carry the root handle, is snappable too.
// Supports OSNAP kinds: 端点, 顶点, 圆心, 中点, 象限点, 交点 (plus Shift 自由点).
class StudioMeasurement {
  // options.freePoint: the host forwards Shift (pick/nearest {free:true}) to take the raw
  // cursor position when nothing snappable is under it; only then is the hint shown.
  constructor(query, visible, options = {}) {
    this.query = query;
    this.visible = visible;
    this.freePoint = Boolean(options.freePoint);
    this.start(null, null);
  }

  start(mode, scene) {
    this.mode = mode;
    this.scene = scene;
    this.points = [];
    this.hover = null;
  }

  syncScene(scene) {
    if (!this.mode) return;
    if (scene !== this.scene) this.start(null, null);
    if (this.points.some(point => point.primitive && !this.visible(point.primitive))) this.points = [];
    this.hover = null;
  }

  // Root types whose primitives are fill/annotation strokes or tessellation samples rather
  // than CAD vertices. SPLINE/ELLIPSE samples are tessellated: only their ends are real.
  static skipRoot(type) {
    return type === "HATCH" || type === "TEXT" || type === "MTEXT";
  }

  static segIntersect(x1, y1, x2, y2, x3, y3, x4, y4) {
    const den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4);
    if (Math.abs(den) < 1e-10) return null;
    const t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den;
    const u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / den;
    // Exclude exact endpoints (t/u at 0 or 1) so endpoint snaps win cleanly there.
    if (t <= 1e-6 || t >= 1 - 1e-6 || u <= 1e-6 || u >= 1 - 1e-6) return null;
    return [x1 + t * (x2 - x1), y1 + t * (y2 - y1)];
  }

  static arcContainsDeg(start, end, deg) {
    const sweep = (((end - start) % 360) + 360) % 360;
    const rel = (((deg - start) % 360) + 360) % 360;
    return sweep > 1e-6 && rel > 1e-4 && rel < sweep - 1e-4;
  }

  nearest(px, py, {panX, panY, scale}, {free = false} = {}) {
    const x = (px - panX) / scale, y = (panY - py) / scale;
    let radius = 9 / scale; // tolerance is 9 screen (CSS) pixels at any zoom
    let nearest = null;
    let bestPrio = 99;
    const consider = (sx, sy, kind, primitive, prio = 1) => {
      if (!Number.isFinite(sx) || !Number.isFinite(sy)) return;
      const distance = Math.hypot(x - sx, y - sy);
      if (distance > radius) return;
      // On exact tie, higher-priority (lower prio number: 端点/顶点/圆心 > 交点 > 中点/象限点) wins.
      if (nearest && Math.abs(distance - radius) < 1e-9 && prio >= bestPrio) return;
      nearest = {x: sx, y: sy, kind, primitive};
      radius = distance;
      bestPrio = prio;
    };
    const meta = this.scene?.entities_meta || {};
    const segs = [];
    const rimCircles = [];
    const tolWorld = radius;
    for (const p of this.query(x - radius, y - radius, x + radius, y + radius)) {
      if (!p || p.k === "text" || p.k === "solid" || !this.visible(p)) continue;
      const type = meta[p.h]?.t;
      if (StudioMeasurement.skipRoot(type)) continue;
      if (p.k === "seg" && p.d) {
        const [x1, y1, x2, y2] = p.d;
        consider(x1, y1, "端点", p, 1);
        consider(x2, y2, "端点", p, 1);
        consider((x1 + x2) * 0.5, (y1 + y2) * 0.5, "中点", p, 3);
        if (segs.length < 40) segs.push([x1, y1, x2, y2, p]);
      } else if (p.k === "poly" && Array.isArray(p.pts) && p.pts.length) {
        if (type === "SPLINE" || type === "ELLIPSE") {
          const first = p.pts[0], last = p.pts[p.pts.length - 1];
          consider(first[0], first[1], "端点", p, 1);
          consider(last[0], last[1], "端点", p, 1);
        } else {
          for (const [vx, vy] of p.pts) consider(vx, vy, "顶点", p, 1);
          const segCount = p.c ? p.pts.length : p.pts.length - 1;
          for (let i = 0; i < segCount; i++) {
            const a = p.pts[i], b = p.pts[(i + 1) % p.pts.length];
            consider((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, "中点", p, 3);
            if (segs.length < 40) segs.push([a[0], a[1], b[0], b[1], p]);
          }
        }
      } else if ((p.k === "circle" || p.k === "arc") && p.d) {
        const [cx, cy, r, start, end] = p.d;
        consider(cx, cy, "圆心", p, 1);
        if (rimCircles.length < 32) rimCircles.push(p);
        if (p.k === "circle") {
          consider(cx + r, cy, "象限点", p, 3);
          consider(cx - r, cy, "象限点", p, 3);
          consider(cx, cy + r, "象限点", p, 3);
          consider(cx, cy - r, "象限点", p, 3);
        } else if (p.k === "arc") {
          for (const degrees of [start, end]) {
            const radians = degrees * Math.PI / 180;
            consider(cx + r * Math.cos(radians), cy + r * Math.sin(radians), "端点", p, 1);
          }
          for (const [deg, dx, dy] of [[0, 1, 0], [90, 0, 1], [180, -1, 0], [270, 0, -1]]) {
            if (StudioMeasurement.arcContainsDeg(start, end, deg)) {
              consider(cx + r * dx, cy + r * dy, "象限点", p, 3);
            }
          }
        }
      }
    }
    // Segment-segment intersections among nearby candidates
    for (let i = 0; i < segs.length; i++) {
      const a = segs[i];
      for (let j = i + 1; j < segs.length; j++) {
        const b = segs[j];
        const pt = StudioMeasurement.segIntersect(a[0], a[1], a[2], a[3], b[0], b[1], b[2], b[3]);
        if (pt) consider(pt[0], pt[1], "交点", a[4], 2);
      }
    }
    // CAD CEN OSNAP fallback: hovering a circle/arc rim away from quadrants snaps its center (cx, cy)
    if (!nearest && rimCircles.length) {
      let bestRimErr = tolWorld;
      for (const cp of rimCircles) {
        const [cx, cy, r, start, end] = cp.d;
        if (!(r > 0)) continue;
        const distCenter = Math.hypot(x - cx, y - cy);
        const rimErr = Math.abs(distCenter - r);
        if (rimErr > bestRimErr) continue;
        if (cp.k === "arc") {
          const deg = ((Math.atan2(y - cy, x - cx) * 180 / Math.PI) % 360 + 360) % 360;
          if (!StudioMeasurement.arcContainsDeg(start, end, deg)) continue;
        }
        bestRimErr = rimErr;
        nearest = {x: cx, y: cy, kind: "圆心", primitive: cp};
      }
    }
    if (!nearest && free && Number.isFinite(x) && Number.isFinite(y)) {
      nearest = {x, y, kind: "自由点", primitive: null};
    }
    return nearest;
  }

  get complete() {
    return this.points.length === (this.mode === "angle" ? 3 : 2);
  }

  pick(px, py, camera, options = {}) {
    this.hover = this.nearest(px, py, camera, options);
    if (!this.hover) return false;
    if (this.complete) this.points = [];
    const last = this.points[this.points.length - 1];
    if (last && last.x === this.hover.x && last.y === this.hover.y) return false;
    this.points.push(this.hover);
    return true;
  }

  static fmt(value) {
    return String(Number(value.toFixed(3)));
  }

  static angle(a, b, c) {
    const ux = a.x - b.x, uy = a.y - b.y, vx = c.x - b.x, vy = c.y - b.y;
    return Math.atan2(Math.abs(ux * vy - uy * vx), ux * vx + uy * vy) * 180 / Math.PI;
  }

  distanceText(a, b) {
    const unit = StudioMeasurement.unit(this.scene?.units);
    const f = StudioMeasurement.fmt;
    return `距离 ${f(Math.hypot(a.x - b.x, a.y - b.y))} ${unit}`
      + ` (ΔX ${f(Math.abs(b.x - a.x))} ${unit}, ΔY ${f(Math.abs(b.y - a.y))} ${unit})`;
  }

  copyText() {
    if (!this.complete) return "";
    const [a, b, c] = this.points;
    if (this.mode === "angle") return `夹角 ${StudioMeasurement.fmt(StudioMeasurement.angle(a, b, c))}°`;
    return this.distanceText(a, b);
  }

  readout() {
    const [a, b, c] = this.points;
    if (this.complete) {
      if (this.mode === "angle") {
        return `夹角 ${StudioMeasurement.fmt(StudioMeasurement.angle(a, b, c))}° · 点击开始下一次测量`;
      }
      return `${this.distanceText(a, b)} · 点击开始下一次测量`;
    }
    const prompt = this.mode === "angle"
      ? ["选择第一条边上的点", "选择角的顶点", "选择第二条边上的点"][this.points.length]
      : (a ? "选择终点" : "选择起点");
    const h = this.hover;
    let snap = " · 捕捉端点、中点、圆心、象限点或交点" + (this.freePoint ? "（按住 Shift 取任意点）" : "");
    if (h) snap = ` · ${h.kind}` + (h.primitive ? ` #${h.primitive.h}` : "");
    let live = "";
    if (h && this.mode !== "angle" && a) live = " · " + this.distanceText(a, h);
    else if (h && this.mode === "angle" && b && (h.x !== b.x || h.y !== b.y)) {
      live = ` · 夹角 ${StudioMeasurement.fmt(StudioMeasurement.angle(a, b, h))}°`;
    }
    return prompt + snap + live + " · Esc 退出";
  }

  // Accepts the scene's numeric $INSUNITS code (or a numeric string) as well as revision
  // unit names such as "mm"; unitless/unknown drawings read as "图纸单位".
  static unit(code) {
    if (typeof code === "string" && code.trim() && !/^\d+$/.test(code.trim())) {
      return code.trim() === "unitless" ? "图纸单位" : code.trim();
    }
    return ({1: "in", 2: "ft", 3: "mi", 4: "mm", 5: "cm", 6: "m", 7: "km",
      8: "µin", 9: "mil", 10: "yd", 11: "Å", 12: "nm", 13: "µm", 14: "dm", 15: "dam",
      16: "hm", 17: "Gm", 18: "au", 19: "ly", 20: "pc", 21: "US survey ft",
      22: "US survey in", 23: "US survey yd", 24: "US survey mi"})[Number(code)] || "图纸单位";
  }

  static osnapBadge(kind) {
    if (kind === "端点" || kind === "顶点") return "□ 端点";
    if (kind === "中点") return "△ 中点";
    if (kind === "圆心") return "○ 圆心";
    if (kind === "象限点") return "◇ 象限点";
    if (kind === "交点") return "✕ 交点";
    return "＋ 自由点";
  }

  static osnapSymbol(kind) {
    if (kind === "端点" || kind === "顶点") return "square";
    if (kind === "中点") return "triangle";
    if (kind === "圆心") return "circle";
    if (kind === "象限点") return "diamond";
    if (kind === "交点") return "cross";
    return "plus";
  }

  static pairMetrics(a, b, unitCode) {
    const dx = b.x - a.x, dy = b.y - a.y;
    const length = Math.hypot(dx, dy);
    const rawDeg = Math.atan2(dy, dx) * 180 / Math.PI;
    const angleDeg = Math.abs(rawDeg) < 1e-9 ? 0 : rawDeg;
    const unit = StudioMeasurement.unit(unitCode);
    const formatted = `L = ${length.toFixed(2)} ${unit} | ΔX = ${dx.toFixed(2)} ${unit} | ΔY = ${dy.toFixed(2)} ${unit} | ∠ = ${angleDeg.toFixed(1)}°`;
    return {
      length,
      dx,
      dy,
      absDx: Math.abs(dx),
      absDy: Math.abs(dy),
      angleDeg,
      unit,
      formatted,
    };
  }

  static radialMetrics(pointOrPrim, unitCode) {
    const p = pointOrPrim?.primitive || pointOrPrim;
    if (!p || (p.k !== "circle" && p.k !== "arc") || !Array.isArray(p.d) || !Number.isFinite(p.d[2])) {
      return null;
    }
    const [cx, cy, r, start, end] = p.d;
    const diameter = r * 2;
    const sweepDeg = p.k === "circle" ? 360 : ((((end - start) % 360) + 360) % 360 || 360);
    const unit = StudioMeasurement.unit(unitCode);
    const formatted = `R = ${r.toFixed(2)} ${unit} | Ø = ${diameter.toFixed(2)} ${unit}`;
    return { kind: p.k, handle: p.h || "", cx, cy, radius: r, diameter, sweepDeg, unit, formatted };
  }

  metrics(a = this.points[0], b = this.points[1] || this.hover) {
    if (!a || !b) return null;
    return StudioMeasurement.pairMetrics(a, b, this.scene?.units);
  }

  cardInfo() {
    if (!this.mode) return { visible: false, primary: "", secondary: "", anchorWorld: null };
    const unitCode = this.scene?.units;
    const unit = StudioMeasurement.unit(unitCode);
    const [a, b, c] = this.points;
    const h = this.hover;

    if (this.mode === "angle") {
      if (a && b && (c || (h && (h.x !== b.x || h.y !== b.y)))) {
        const ptC = c || h;
        const deg = StudioMeasurement.angle(a, b, ptC);
        return {
          visible: true,
          primary: `∠ = ${deg.toFixed(1)}°`,
          secondary: c ? "已完成三点夹角快测 · 点击画布重新测量或按 Esc 退出" : `实时预览 · ${StudioMeasurement.osnapBadge(ptC.kind)}`,
          anchorWorld: b,
        };
      }
    } else {
      const endPt = b || (a && h && (h.x !== a.x || h.y !== a.y) ? h : null);
      if (a && endPt) {
        const m = StudioMeasurement.pairMetrics(a, endPt, unitCode);
        const radA = StudioMeasurement.radialMetrics(a, unitCode);
        const radB = StudioMeasurement.radialMetrics(endPt, unitCode);
        const radExtra = radB ? ` · 终点 ${radB.formatted}` : (radA ? ` · 起点 ${radA.formatted}` : "");
        return {
          visible: true,
          primary: m.formatted,
          secondary: `${StudioMeasurement.osnapBadge(a.kind)} → ${StudioMeasurement.osnapBadge(endPt.kind)}${radExtra}${b ? " · 点击可重测 / Esc 退出" : ""}`,
          anchorWorld: { x: (a.x + endPt.x) * 0.5, y: (a.y + endPt.y) * 0.5 },
        };
      }
      const singleTarget = a || h;
      if (singleTarget) {
        const rad = StudioMeasurement.radialMetrics(singleTarget, unitCode);
        if (rad) {
          return {
            visible: true,
            primary: `${rad.formatted} | 圆心 (${rad.cx.toFixed(2)}, ${rad.cy.toFixed(2)})`,
            secondary: a
              ? `${StudioMeasurement.osnapBadge(a.kind)} #${rad.handle} · 继续点选第 2 点测中心距 L（Esc 退出）`
              : `${StudioMeasurement.osnapBadge(singleTarget.kind)} #${rad.handle} · 单击锁定圆心或测孔距`,
            anchorWorld: singleTarget,
          };
        }
        return {
          visible: true,
          primary: `${StudioMeasurement.osnapBadge(singleTarget.kind)}  X = ${singleTarget.x.toFixed(2)} ${unit} | Y = ${singleTarget.y.toFixed(2)} ${unit}`,
          secondary: a ? "移动鼠标捕捉第 2 点实时测算 L / ΔX / ΔY / ∠ · Esc 退出" : "单击拾取测量起点（支持 □端点 / △中点 / ○圆心 / ◇象限点）",
          anchorWorld: singleTarget,
        };
      }
    }
    return {
      visible: true,
      primary: "📏 OSNAP 快测已开启：移动光标捕捉 □ 端点 / △ 中点 / ○ 圆心 / ◇ 象限点",
      secondary: "依次点击两点测算 L / ΔX / ΔY / ∠，或点击圆/圆弧直读 R / Ø · 按 Esc 退出",
      anchorWorld: null,
    };
  }

  paint(overlay, camera) {
    const {panX, panY, scale} = camera;
    const positions = this.points.slice();
    if (this.hover && !this.complete) positions.push(this.hover);
    const vertices = positions.map(p => [panX + p.x * scale, panY - p.y * scale]);
    overlay.firstElementChild.setAttribute("points", vertices.map(v => v.join(",")).join(" "));
    const kindColors = {
      "端点": "#0891b2", "顶点": "#0891b2", "中点": "#10b981",
      "圆心": "#f59e0b", "象限点": "#a855f7", "交点": "#ef4444", "自由点": "#64748b",
    };
    for (let i = 0; i < 3; i++) {
      const marker = overlay.children[i + 1];
      if (!marker) continue;
      marker.style.display = vertices[i] ? "" : "none";
      if (vertices[i]) {
        marker.setAttribute("cx", vertices[i][0]);
        marker.setAttribute("cy", vertices[i][1]);
        marker.setAttribute("stroke", kindColors[positions[i]?.kind] || "#0891b2");
      }
    }
  }
}
