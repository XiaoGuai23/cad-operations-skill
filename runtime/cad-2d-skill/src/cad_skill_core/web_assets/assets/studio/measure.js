// Dimensions here are 2D distances in the DXF's drawing units, using the displayed scene.
class StudioMeasurement {
  constructor(query, visible) {
    this.query = query;
    this.visible = visible;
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
    if (this.points.some(point => !this.visible(point.primitive))) this.points = [];
    this.hover = null;
  }

  nearest(px, py, {panX, panY, scale}) {
    const x = (px - panX) / scale, y = (panY - py) / scale;
    let radius = 9 / scale;
    let nearest = null;
    const consider = (sx, sy, kind, primitive) => {
      const distance = Math.hypot(x - sx, y - sy);
      if (distance <= radius) {
        nearest = {x:sx, y:sy, kind, primitive};
        radius = distance;
      }
    };
    for (const p of this.query(x-radius, y-radius, x+radius, y+radius)) {
      if (!this.visible(p)) continue;
      const type = this.scene.entities_meta?.[p.h]?.t;
      // Only true vertices on supported drawing entities; tessellated curves and hatch
      // strokes in this scene are display primitives without CAD endpoint semantics.
      if (p.k === "seg" && ["LINE","LWPOLYLINE","POLYLINE"].includes(type)) {
        consider(p.d[0], p.d[1], "端点", p);
        consider(p.d[2], p.d[3], "端点", p);
      } else if (p.k === "poly" && ["LWPOLYLINE","POLYLINE"].includes(type)) {
        for (const [vx, vy] of p.pts) consider(vx, vy, "顶点", p);
      } else if ((p.k === "circle" || p.k === "arc") && ["CIRCLE","ARC","LWPOLYLINE","POLYLINE"].includes(type)) {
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
    return nearest;
  }

  get complete() {
    return this.points.length === (this.mode === "angle" ? 3 : 2);
  }

  pick(px, py, camera) {
    this.hover = this.nearest(px, py, camera);
    if (!this.hover) return false;
    if (this.complete) this.points = [];
    const last = this.points[this.points.length - 1];
    if (last && last.x === this.hover.x && last.y === this.hover.y) return false;
    this.points.push(this.hover);
    return true;
  }

  readout() {
    const [a, b, c] = this.points;
    if (this.complete) {
      if (this.mode === "angle") {
        const ux = a.x-b.x, uy = a.y-b.y, vx = c.x-b.x, vy = c.y-b.y;
        const angle = Math.atan2(Math.abs(ux*vy-uy*vx), ux*vx+uy*vy) * 180 / Math.PI;
        return `夹角 ${Number(angle.toFixed(3))}° · 点击开始下一次测量`;
      }
      const distance = Math.hypot(a.x-b.x, a.y-b.y);
      return `距离 ${Number(distance.toFixed(3))} ${StudioMeasurement.unit(this.scene.units)} · 点击开始下一次测量`;
    }
    const prompt = this.mode === "angle"
      ? ["选择第一条边上的点", "选择角的顶点", "选择第二条边上的点"][this.points.length]
      : (a ? "选择终点" : "选择起点");
    const snap = this.hover ? ` · ${this.hover.kind} #${this.hover.primitive.h}` : " · 捕捉端点、顶点或圆心";
    return prompt + snap + " · Esc 退出";
  }

  static unit(code) {
    return ({1:"in", 2:"ft", 3:"mi", 4:"mm", 5:"cm", 6:"m", 7:"km",
      8:"µin", 9:"mil", 10:"yd", 11:"Å", 12:"nm", 13:"µm", 14:"dm", 15:"dam",
      16:"hm", 17:"Gm", 18:"au", 19:"ly", 20:"pc", 21:"US survey ft",
      22:"US survey in", 23:"US survey yd", 24:"US survey mi"})[code] || "图纸单位";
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
