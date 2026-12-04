// Dimensions here are 2D distances in the DXF's drawing units, using the displayed scene.
// Snapping works on primitive geometry, so geometry inside blocks (INSERT) and dimensions,
// whose sub-primitives all carry the root handle, is snappable too.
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

  nearest(px, py, {panX, panY, scale}, {free = false} = {}) {
    const x = (px - panX) / scale, y = (panY - py) / scale;
    let radius = 9 / scale; // tolerance is 9 screen (CSS) pixels at any zoom
    let nearest = null;
    const consider = (sx, sy, kind, primitive) => {
      if (!Number.isFinite(sx) || !Number.isFinite(sy)) return;
      const distance = Math.hypot(x - sx, y - sy);
      if (distance <= radius) {
        nearest = {x:sx, y:sy, kind, primitive};
        radius = distance;
      }
    };
    const meta = this.scene?.entities_meta || {};
    for (const p of this.query(x-radius, y-radius, x+radius, y+radius)) {
      if (!p || p.k === "text" || p.k === "solid" || !this.visible(p)) continue;
      const type = meta[p.h]?.t;
      if (StudioMeasurement.skipRoot(type)) continue;
      if (p.k === "seg" && p.d) {
        consider(p.d[0], p.d[1], "端点", p);
        consider(p.d[2], p.d[3], "端点", p);
      } else if (p.k === "poly" && Array.isArray(p.pts) && p.pts.length) {
        if (type === "SPLINE" || type === "ELLIPSE") {
          const first = p.pts[0], last = p.pts[p.pts.length - 1];
          consider(first[0], first[1], "端点", p);
          consider(last[0], last[1], "端点", p);
        } else {
          for (const [vx, vy] of p.pts) consider(vx, vy, "顶点", p);
        }
      } else if ((p.k === "circle" || p.k === "arc") && p.d) {
        const [cx, cy, r, start, end] = p.d;
        consider(cx, cy, "圆心", p);
        if (p.k === "arc") {
          for (const degrees of [start, end]) {
            const radians = degrees * Math.PI / 180;
            consider(cx + r*Math.cos(radians), cy + r*Math.sin(radians), "端点", p);
          }
        }
      }
    }
    if (!nearest && free && Number.isFinite(x) && Number.isFinite(y)) {
      nearest = {x, y, kind:"自由点", primitive:null};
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
    const ux = a.x-b.x, uy = a.y-b.y, vx = c.x-b.x, vy = c.y-b.y;
    return Math.atan2(Math.abs(ux*vy-uy*vx), ux*vx+uy*vy) * 180 / Math.PI;
  }

  distanceText(a, b) {
    const unit = StudioMeasurement.unit(this.scene?.units);
    const f = StudioMeasurement.fmt;
    return `距离 ${f(Math.hypot(a.x-b.x, a.y-b.y))} ${unit}`
      + ` (ΔX ${f(Math.abs(b.x-a.x))} ${unit}, ΔY ${f(Math.abs(b.y-a.y))} ${unit})`;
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
    let snap = " · 捕捉端点、顶点或圆心" + (this.freePoint ? "（按住 Shift 取任意点）" : "");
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
    return ({1:"in", 2:"ft", 3:"mi", 4:"mm", 5:"cm", 6:"m", 7:"km",
      8:"µin", 9:"mil", 10:"yd", 11:"Å", 12:"nm", 13:"µm", 14:"dm", 15:"dam",
      16:"hm", 17:"Gm", 18:"au", 19:"ly", 20:"pc", 21:"US survey ft",
      22:"US survey in", 23:"US survey yd", 24:"US survey mi"})[Number(code)] || "图纸单位";
  }

  paint(overlay, camera) {
    const {panX, panY, scale} = camera;
    const positions = this.points.slice();
    if (this.hover && !this.complete) positions.push(this.hover);
    const vertices = positions.map(p => [panX+p.x*scale, panY-p.y*scale]);
    overlay.firstElementChild.setAttribute("points", vertices.map(v => v.join(",")).join(" "));
    for (let i = 0; i < 3; i++) {
      const marker = overlay.children[i+1];
      marker.style.display = vertices[i] ? "" : "none";
      if (vertices[i]) {
        marker.setAttribute("cx", vertices[i][0]);
        marker.setAttribute("cy", vertices[i][1]);
      }
    }
  }
}
