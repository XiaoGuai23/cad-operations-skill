"""Verify design obligations independently of the primitives sent to the writer.

DrawingSpec entities and ordinary geometry declarations share source coordinates.
Feature graph center_mm values are relative to the lower left of the front outline.
Keep those frames separate even for a split or chamfered outline.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from ezdxf.units import MM

from .sheet_review import _layer, _outline_extent, _OUTLINE, _TOL, _view
from .workflow import issue


@dataclass
class _View:
    origin: tuple[float, float]
    source: tuple[float, float]
    scale: float
    items: list

    def place(self, point, relative=False):
        x, y = _point(point)
        a, b = (0, 0) if relative else self.source
        return self.origin[0] + (x-a)*self.scale, self.origin[1] + (y-b)*self.scale


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError
    return float(value)


def _positive(value):
    if _number(value) <= 0:
        raise ValueError
    return value


def _point(value):
    x, y = value
    return _number(x), _number(y)


def _line(items, a, b, layer):
    for e in items:
        if e.dxftype() != "LINE" or _layer(e) not in layer:
            continue
        start, end = tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]
        if any(math.dist(start, p) <= _TOL and math.dist(end, q) <= _TOL for p, q in ((a,b), (b,a))):
            return {e}
    return set()


def _round(items, center, diameter, *, arc=None):
    """A complete hole needs a circle or continuous, concentric 360° coverage."""
    intervals = []
    for parent in items:
        if _layer(parent) not in _OUTLINE:
            continue
        segments = (parent.virtual_entities() if parent.dxftype() == "LWPOLYLINE"
                    and parent.has_arc else (parent,))
        for e in segments:
            if e.dxftype() not in ("ARC", "CIRCLE") or abs(e.dxf.radius * 2 - diameter) > _TOL:
                continue
            normal = tuple(e.dxf.extrusion)
            if normal not in ((0,0,1), (0,0,-1)):
                continue
            if math.dist(tuple(e.ocs().to_wcs(e.dxf.center))[:2], center) > _TOL:
                continue
            if e.dxftype() == "CIRCLE":
                if arc is None:
                    return {parent}
                continue
            start, end = e.dxf.start_angle, e.dxf.end_angle
            span = (end-start) % 360 or 360
            start = (start if normal[2] > 0 else 180-end) % 360
            if arc is not None:
                if abs(math.remainder(start - arc[0], 360)) <= 1e-6 and abs(span - arc[1]) <= 1e-6:
                    return {parent}
                continue
            intervals.append((start, min(start+span, 360), parent))
            if start+span > 360:
                intervals.append((0, start+span-360, parent))
    covered, used = 0.0, set()
    for a, b, e in sorted(intervals, key=lambda r: r[0]):
        if a > covered + 1e-6:
            break
        if b > covered:
            covered = b
            used.add(e)
            if covered >= 360 - 1e-6:
                return used
    return set()


def _slot(items, center, length, width, angle):
    # Use the writer's angle convention but measure all four sides on the actual DXF.
    if length <= width:
        raise ValueError
    u, v = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    def point(x, y):
        return center[0] + x*u - y*v, center[1] + x*v + y*u
    half = (length-width)/2
    sides = [_line(items, point(-half,y), point(half,y), _OUTLINE) for y in (-width/2, width/2)]
    sides += [_round(items, point(x,0), width, arc=(start,180))
              for x,start in ((half,angle-90), (-half,angle+90))]
    return set.union(*sides) if all(sides) else set()


def _blind_depth(views, params, row, center, diameter):
    """Check projected walls and floor, not the length of an unrelated hidden line."""
    depth, thickness = _positive(row["depth_mm"]), _positive(params["thickness_mm"])
    if depth >= thickness or not ({"top", "left"} & views.keys()):
        raise ValueError
    for name in ("top", "left"):
        if name not in views:
            continue
        view = views[name]
        c = center[0 if name == "top" else 1]
        lo, hi = c-diameter/2, c+diameter/2
        def p(edge, d):
            return view.place((edge, thickness-d) if name == "top" else (d, edge), relative=True)
        for a, b in ((p(lo,0), p(lo,depth)), (p(hi,0), p(hi,depth)), (p(lo,depth), p(hi,depth))):
            if not _line(view.items, a, b, {"HIDDEN"}):
                return False
    return True


def _match(group, row, view, items, views, params, cache):
    kind = str(row.get("kind", {"holes": "circle", "centerlines": "line"}.get(group, ""))).lower()
    graph = group == "feature_expectations"
    scale = view.scale
    if row.get("count", 1) != 1 or row.get("units", "mm") != "mm":
        raise ValueError
    if group == "centerlines" or (group == "profiles" and kind == "line"):
        if kind != "line":
            raise ValueError
        layers = {"CENTER"} if group == "centerlines" else _OUTLINE
        return _line(items, view.place(row["start"]), view.place(row["end"]), layers)
    if group == "sections":
        if kind != "hatch" or "label" in row:
            raise ValueError
        bounds = row["bounds"]
        desired = (*view.place(bounds[:2]), *view.place(bounds[2:]))
        return next(({e} for e in items if e.dxftype() == "HATCH"
                     and (box := _outline_extent(e, cache)) and math.dist(box, desired) <= _TOL), set())
    if group == "profiles" and kind == "polyline":
        points = [view.place(p) for p in row["vertices"]]
        if len(points) < 2 or type(row.get("closed")) is not bool:
            raise ValueError
        for e in items:
            if (e.dxftype() == "LWPOLYLINE" and _layer(e) in _OUTLINE and not e.has_arc
                    and e.closed == row["closed"] and len(e) == len(points)
                    and all(math.dist(p, tuple(q)[:2]) <= _TOL for p,q in zip(points, e.vertices_in_wcs()))):
                return {e}
        return set()
    point = row["center_mm" if graph else "center"]
    center = view.place(point, relative=graph)
    if graph and kind == "slot_cutout":
        return _slot(items, center, _positive(row["length_mm"])*scale,
                     _positive(row["width_mm"])*scale, _number(row["angle_deg"]))
    if graph and kind == "rect_cutout":
        width, height = _positive(row["width_mm"])*scale, _positive(row["height_mm"])*scale
        for e in items:
            if e.dxftype() != "LWPOLYLINE" or not e.closed or _layer(e) not in _OUTLINE:
                continue
            bounds = _outline_extent(e, cache)
            if bounds and all(abs(a-b) <= _TOL for a, b in zip(
                bounds, (center[0]-width/2, center[1]-height/2, center[0]+width/2, center[1]+height/2)
            )):
                return {e}
        return set()
    if kind not in ("circle", "circle_hole", "hole", "arc"):
        raise ValueError
    if graph:
        diameter = _positive(row["diameter_mm"])
    elif "diameter" in row:
        diameter = _positive(row["diameter"])
        if "radius" in row and abs(2*_positive(row["radius"]) - diameter) > _TOL:
            raise ValueError
    else:
        diameter = 2*_positive(row["radius"])
    arc = None
    if kind == "arc":
        if group != "profiles":
            raise ValueError
        start = _number(row["start_angle"])
        arc = (start, (_number(row["end_angle"])-start) % 360 or 360)
    result = _round(items, center, diameter*scale, arc=arc)
    if result and row.get("through") is False:
        if view is not views.get("front"):
            raise ValueError
        relative = point if graph else (point[0]-view.source[0], point[1]-view.source[1])
        if not _blind_depth(views, params, row, relative, diameter):
            return set()
    return result


def review_declarations(declarations, spec, doc, entities, geometry, mapping, boxes, transforms,
                        contract_views, cache, *, formal):
    """One printable structure can satisfy one row per independent list."""
    params = spec["geometry"].get("parameters") or {}
    visible = set(geometry)
    views = {}
    for name, indices in mapping.items():
        key = _view(name)
        if key in transforms:
            source, factor = transforms[key]
            items = [entities[i] for i in indices if entities[i] in visible]
            views[key] = _View(boxes[key][:2], source, factor, items)
    for name, handles in contract_views.items():
        key = _view(name)
        if key not in views and key in boxes:
            items = [doc.entitydb.get(str(h).upper()) for h in handles]
            views[key] = _View(boxes[key][:2], (0,0), 1.0, [e for e in items if e in visible])
    if not views and not mapping and not contract_views and not spec.get("requirements", {}).get("views"):
        # No automatic layout: a companion spec can request direct model-space coordinates.
        views["model"] = _View((0,0), (0,0), 1.0, geometry)
    findings = []
    for group, rows in declarations.items():
        if not rows:
            continue
        used = set()
        for index, row in enumerate(rows, 1):
            label = f"{group}[{index}]"
            try:
                if (not isinstance(row, dict) or doc.units != MM
                        or (spec.get("standard") or {}).get("units", "mm") != "mm"):
                    raise ValueError
                owner = row.get("owner_view", row.get("view"))
                if owner is None:
                    owner = "front" if group == "feature_expectations" else (
                        next(iter(views)) if len(views) == 1 else None)
                view = views[_view(owner)]
                candidates = [e for e in view.items if e not in used]
                found = _match(group, row, view, candidates, views, params, cache)
                if found:
                    used.update(found)
                else:
                    findings.append(issue("DECLARED_FEATURE_MISSING",
                        f"{owner} 视图未找到与 {label} 匹配的可打印结构", "error" if formal else "pending"))
            except (KeyError, TypeError, ValueError, OverflowError):
                findings.append(issue("DECLARED_FEATURE_UNVERIFIED",
                    f"无法核实 {label} 的归属视图、单位或结构参数，须补充可测量的几何要求", "pending"))
    return findings
