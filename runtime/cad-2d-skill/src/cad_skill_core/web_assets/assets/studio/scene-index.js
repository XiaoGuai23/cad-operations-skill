// A broad-phase index in drawing coordinates. Delegates to `StudioSpatial2D.SpatialIndex2D`
// (uniform Float64Array grid + sub-pixel LOD culling) when bundled, with a standalone quadtree fallback.
function createSceneIndex(primitives, sceneBounds) {
  if (
    typeof StudioSpatial2D !== "undefined" &&
    StudioSpatial2D &&
    typeof StudioSpatial2D.SpatialIndex2D === "function"
  ) {
    const spatial = new StudioSpatial2D.SpatialIndex2D(primitives, sceneBounds);
    const fastQuery = function query(x0, y0, x1, y1, minFeatureMm) {
      return spatial.queryPrimitives(x0, y0, x1, y1, minFeatureMm);
    };
    fastQuery.spatial = spatial;
    return fastQuery;
  }
  function bounds(p) {
    if (p.k === "seg") {
      const [x, y, u, v] = p.d;
      return [Math.min(x,u), Math.min(y,v), Math.max(x,u), Math.max(y,v)];
    }
    if (p.k === "arc" || p.k === "circle") {
      const [x,y,r] = p.d;
      return [x-r, y-r, x+r, y+r];
    }
    if (p.k === "text") {
      // Covers rotation and alignment, including CJK and projected text height.
      const r = (2 + String(p.t ?? "").length * 2) * (p.s || 1);
      return [p.x-r, p.y-r, p.x+r, p.y+r];
    }
    const b = [Infinity,Infinity,-Infinity,-Infinity];
    for (const [x,y] of p.pts || []) {
      b[0] = Math.min(x,b[0]); b[1] = Math.min(y,b[1]);
      b[2] = Math.max(x,b[2]); b[3] = Math.max(y,b[3]);
    }
    return b;
  }
  const boxes = primitives.map(bounds);
  const rootBox = [Infinity,Infinity,-Infinity,-Infinity];
  for (const b of boxes) {
    rootBox[0] = Math.min(rootBox[0], b[0]); rootBox[1] = Math.min(rootBox[1], b[1]);
    rootBox[2] = Math.max(rootBox[2], b[2]); rootBox[3] = Math.max(rootBox[3], b[3]);
  }
  function build(ids, box, depth) {
    const node = {box, ids, children: []};
    if (ids.length <= 32 || depth >= 10) return node;
    const [left,bottom,right,top] = box;
    const mx = (left+right)/2, my = (bottom+top)/2;
    const groups = [[], [], [], []];
    node.ids = [];
    for (const id of ids) {
      const b = boxes[id];
      const col = b[2] <= mx ? 0 : b[0] >= mx ? 1 : -1;
      const row = b[3] <= my ? 0 : b[1] >= my ? 1 : -1;
      if (row < 0 || col < 0) node.ids.push(id);
      else groups[row*2+col].push(id);
    }
    groups.forEach((group, i) => {
      if (group.length) node.children.push(build(group, [
        i%2 ? mx : left, i>=2 ? my : bottom,
        i%2 ? right : mx, i>=2 ? top : my,
      ], depth+1));
    });
    return node;
  }
  const root = build(primitives.map((_,i) => i), rootBox, 0);
  return function query(x0,y0,x1,y1,minFeatureMm) {
    const minLod = Number(minFeatureMm) > 0 ? Number(minFeatureMm) : 0;
    const overlaps = b => b[0]<=x1 && b[2]>=x0 && b[1]<=y1 && b[3]>=y0 && (minLod <= 0 || Math.max(b[2]-b[0], b[3]-b[1]) >= minLod);
    if (minLod <= 0 && x0<=rootBox[0] && y0<=rootBox[1] && x1>=rootBox[2] && y1>=rootBox[3]) return primitives;
    const hits = [];
    function visit(node) {
      if (!(node.box[0]<=x1 && node.box[2]>=x0 && node.box[1]<=y1 && node.box[3]>=y0)) return;
      for (const id of node.ids) if (overlaps(boxes[id])) hits.push(id);
      for (const child of node.children) visit(child);
    }
    visit(root);
    // Preserve drawing order and point-pick tie breaking.
    return hits.sort((a,b) => a-b).map(i => primitives[i]);
  };
}
