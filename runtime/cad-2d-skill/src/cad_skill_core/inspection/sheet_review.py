"""Source-independent geometry checks and drawing-specific engineering constraints."""
from __future__ import annotations

from collections import Counter
import math
import re

from ezdxf import bbox
from ezdxf.units import MM

from ..dimension_labels import NATIVE_DIMENSIONS
from .workflow import issue


_FRAME = {"FRAME", "图框", "图框线", "图框及标题栏", "BORDER"}
_OUTLINE = {"OUTLINE", "粗实线", "轮廓线", "可见轮廓", "轮廓", "0"}
_LABELS = {"front": "front", "主视图": "front", "主视": "front", "正视图": "front",
           "top": "top", "俯视图": "top", "俯视": "top", "bottom": "bottom", "仰视图": "bottom", "仰视": "bottom",
           "left": "left", "左视图": "left", "左视": "left", "right": "right", "右视图": "right", "右视": "right"}
_TYPES = {"line": "LINE", "circle": "CIRCLE", "arc": "ARC", "polyline": "LWPOLYLINE",
          "contour": "LWPOLYLINE", "spline": "SPLINE", "hatch": "HATCH",
          "leader": "LEADER", "dimension": "DIMENSION", "text": "TEXT", "mtext": "MTEXT"}
_TOL = 1e-3
_ROLE = {"粗实线":"OUTLINE", "轮廓线":"OUTLINE", "中心线":"CENTER", "虚线":"HIDDEN",
         "细实线":"THIN", "剖面线":"HATCH", "标注线":"DIM", "文字":"TEXT", "图框":"FRAME",
         "BUILDING": "建筑", "BUILDINGS": "建筑", "ROAD": "道路", "ROADS": "道路",
         "GREENERY": "绿化", "PLANTING": "绿化", "标注": "DIM"}


def _view(name):
    return _LABELS.get(str(name).strip().lower(), str(name))


def _layer(e):
    value = str(e.dxf.get("layer", "0")).upper()
    return _ROLE.get(value, value)


def _extent(e, cache):
    box = bbox.extents([e], cache=cache)
    if not box.has_data:
        return None
    return tuple(map(float, (box.extmin.x, box.extmin.y, box.extmax.x, box.extmax.y)))


def _outline_extent(entity, cache):
    """Use circular extrema, not a Bezier approximation, for dimension and projection checks."""
    kind = entity.dxftype()
    if kind == "ARC" and tuple(entity.dxf.extrusion) == (0, 0, 1):
        from ..layout.plan import _arc_span_bounds
        start = float(entity.dxf.start_angle)
        sweep = (float(entity.dxf.end_angle) - start) % 360 or 360
        bounds = _arc_span_bounds(tuple(entity.dxf.center)[:2], entity.dxf.radius, start, sweep)
        return bounds.min_x, bounds.min_y, bounds.max_x, bounds.max_y
    if kind == "LWPOLYLINE" and entity.has_arc:
        return _bounds(_outline_extent(segment, cache) for segment in entity.virtual_entities())
    return _extent(entity, cache)


def _bounds(values):
    boxes = [b for b in values if b is not None]
    if not boxes:
        return None
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _overlap(a, b, tolerance=_TOL):
    return all(min(a[i+2], b[i+2])-max(a[i], b[i]) > tolerance for i in (0,1))


def _outside(b, frame, tol=0.1):
    return any(b[i] < frame[i]-tol or b[i+2] > frame[i+2]+tol for i in (0,1))


def _rect(e):
    if e.dxftype() != "LWPOLYLINE" or not e.closed or len(e) not in (4,5):
        return None
    points = list(e.get_points("xyb"))
    if any(abs(p[2]) > _TOL for p in points):
        return None
    xs, ys = {p[0] for p in points}, {p[1] for p in points}
    if len(xs) != 2 or len(ys) != 2 or len({p[:2] for p in points}) != 4:
        return None
    return tuple(map(float,(min(xs), min(ys), max(xs), max(ys))))


def _paper_edge(entity, frame):
    """Recognize a thin A-series trim rectangle around a real inner frame."""
    if (entity.dxftype() != "LWPOLYLINE" or _layer(entity) != "THIN" or len(entity) != 4
            or entity.doc.units != MM or entity.has_arc or entity.has_width
            or tuple(entity.dxf.extrusion) != (0, 0, 1) or entity.dxf.elevation != 0):
        return False
    edge = _rect(entity)
    if edge is None:
        return False
    points = list(entity.get_points("xy"))
    if any(x != u and y != v for (x, y), (u, v) in zip(points, points[1:] + points[:1])):
        return False
    from ..standards._sheet_measurements import SHEET_DIMS
    sizes = sorted((edge[2] - edge[0], edge[3] - edge[1]), reverse=True)
    if not any(max(abs(sizes[0]-w), abs(sizes[1]-h)) <= _TOL for w, h in SHEET_DIMS.values()):
        return False
    left, bottom = frame[0] - edge[0], frame[1] - edge[1]
    right, top = edge[2] - frame[2], edge[3] - frame[3]
    return (5 <= bottom <= 20 and bottom <= left <= 30
            and max(abs(top-bottom), abs(right-bottom)) <= _TOL)


def _degenerate(e):
    kind = e.dxftype()
    for field in ("start", "end", "center", "insert", "defpoint", "text_midpoint"):
        if e.dxf.hasattr(field) and not all(math.isfinite(n) for n in e.dxf.get(field)):
            return True
    if kind == "LINE":
        return e.dxf.start.distance(e.dxf.end) <= 1e-8
    if kind in ("CIRCLE", "ARC"):
        return (not math.isfinite(e.dxf.radius) or e.dxf.radius <= 1e-8 or (
                kind == "ARC" and abs(e.dxf.end_angle - e.dxf.start_angle) < 1e-9))
    if kind == "LWPOLYLINE":
        return (len(e) < 2 or len({tuple(p) for p in e.get_points("xy")}) < 2
                or any(not math.isfinite(float(v)) for point in e.get_points("xyb") for v in point))
    if kind == "ELLIPSE":
        return e.dxf.major_axis.magnitude <= 1e-8 or not (0 < e.dxf.ratio <= 1.0)
    return False


def _dimension_box(entity, cache):
    # Measure rendered text, not the extension lines of the whole DIMENSION.
    try:
        texts = [e for e in entity.virtual_entities() if e.dxftype() in ("TEXT","MTEXT")]
        return _bounds(_extent(text, cache) for text in texts)
    except (ValueError, AttributeError, TypeError, ZeroDivisionError):
        return None


def _project(views, findings, *, require_position, first_angle=False):
    for i, (name, box) in enumerate(views.items()):
        for other in list(views)[i+1:]:
            if _overlap(box, views[other]):
                findings.append(issue("VIEW_OVERLAP", f"{name} 与 {other} 视图相交"))
    if first_angle and "front" in views:
        front = views["front"]
        for name, axis, after in (("top", 1, False), ("bottom", 1, True),
                                  ("left", 0, True), ("right", 0, False)):
            if name not in views:
                continue
            a, b = (front, views[name]) if after else (views[name], front)
            if a[axis+2] > b[axis] + _TOL:
                findings.append(issue("PROJECTION_POSITION", f"{name} 视图位置与规定的第一角投影不符"))
    for side in ("left", "right"):
        if "front" in views and side in views:
            a, b = views["front"], views[side]
            if abs(a[3]-a[1]-b[3]+b[1]) > _TOL or (require_position and abs(a[1]-b[1]) > _TOL):
                findings.append(issue("PROJECTION_HEIGHT", f"主视图与 {side} 未高平齐"))
    for vertical in ("top", "bottom"):
        if vertical not in views:
            continue
        b = views[vertical]
        if "front" in views:
            a = views["front"]
            if abs(a[2]-a[0]-b[2]+b[0]) > _TOL or (require_position and abs(a[0]-b[0]) > _TOL):
                findings.append(issue("PROJECTION_WIDTH", f"主视图与 {vertical} 未长对正"))
        for side in ("left", "right"):
            if side in views:
                c = views[side]
                if abs(b[3]-b[1]-c[2]+c[0]) > _TOL:
                    findings.append(issue("PROJECTION_DEPTH", f"{vertical} 与 {side} 未宽相等"))


_HOUSING = re.compile(r"减速(?:[机器箱].*)?[箱壳]体|(?:reducer|gearbox)[_ .-]*(?:case|housing)", re.I)
_TITLE_FIELDS = {"TITLE", "TITLEBLOCK", "DRAWING_TITLE", "DRAWING_NAME", "PART_NAME",
                 "图名", "图纸名称", "零件名称", "标题栏"}
# Untagged text must read as a part name, optionally with a drawing number,
# mechanical modifiers and a view/drawing suffix. A sentence about the part
# (e.g. "Bond gearbox housing") does not define the subject of the sheet.
_HOUSING_CAPTION = re.compile(
    r"(?:[a-z0-9._-]*\d[a-z0-9._-]*\s+)?"
    r"(?:(?:[一二三四五六七八九十\d]+级|圆柱|圆锥|蜗轮|蜗杆|齿轮|行星|斜齿|直齿|单级|双级)*"
    r"减速[机器箱]?(?:上|下|左|右|中间)?[箱壳]体(?:零件图|装配图|三视图|剖视图|图)?"
    r"|(?:(?:upper|lower|speed|gear|worm|planetary|helical|spur|bevel)[_ .-]+)*"
    r"(?:reducer|gearbox)[_ .-]*(?:case|housing)(?:[_ .-]+(?:drawing|detail|assembly))?)", re.I)


def _is_housing(name, spec):
    title = (spec.get("project") or {}).get("name", "")
    family = ((spec.get("geometry") or {}).get("parameters") or {}).get("part_family", "")
    return any(_HOUSING.search(str(field)) for field in (name, title, family))


def _housing_title(entity):
    value = entity.plain_text()[:256]
    if not _HOUSING.search(value):
        return False
    if (entity.has_xdata("CAD_TITLEBLOCK") or _layer(entity) in _TITLE_FIELDS
            or (entity.dxftype() == "ATTRIB" and entity.dxf.tag.upper() in _TITLE_FIELDS)):
        return True
    for line in value.splitlines():
        caption = line.strip()
        if _HOUSING_CAPTION.fullmatch(caption):
            return True
        if re.match(r"^(?:图名|零件名称|drawing title|title)\s*[:：]", caption, re.I) and _HOUSING.search(caption):
            return True
    return False


def _feature_matches(entity, feature, cache):
    if entity.dxftype() != feature["kind"].upper():
        return False
    if feature.get("layer") and _layer(entity) != _ROLE.get(feature["layer"],feature["layer"]):
        return False
    if "handle" in feature and entity.dxf.handle != str(feature["handle"]).upper():
        return False
    def close(a,b):
        return len(a) == len(b) and all(abs(float(x)-float(y)) <= _TOL for x,y in zip(a,b))
    if "bounds" in feature:
        box = _outline_extent(entity, cache)
        if not box or not close(box,feature["bounds"]):
            return False
    if "closed" in feature:
        if entity.dxftype() != "LWPOLYLINE" or bool(entity.closed) is not feature["closed"]:
            return False
    if any(key in feature for key in ("start_angle", "end_angle", "sweep")):
        if entity.dxftype() != "ARC":
            return False
        for key in ("start_angle", "end_angle"):
            if key in feature and not abs(math.remainder(entity.dxf.get(key) - float(feature[key]), 360)) <= 1e-6:
                return False
        sweep = (entity.dxf.end_angle - entity.dxf.start_angle) % 360 or 360
        if "sweep" in feature and not abs(sweep - float(feature["sweep"])) <= 1e-6:
            return False
    if "center" in feature and not close(tuple(entity.dxf.center)[:2],feature["center"]):
        return False
    if "radius" in feature and not abs(entity.dxf.radius-float(feature["radius"])) <= _TOL:
        return False
    if "diameter" in feature and not abs(2*entity.dxf.radius-float(feature["diameter"])) <= _TOL:
        return False
    if "start" in feature or "end" in feature:
        a,b = tuple(entity.dxf.start)[:2], tuple(entity.dxf.end)[:2]
        return (close(a,feature["start"]) and close(b,feature["end"])) or (
            close(b,feature["start"]) and close(a,feature["end"]))
    return True


def _matches_target(dim, requested, sources, mapping, view_boxes, cache):
    """Bind the native measuring points, not the movable text or dimension line, to an explicit target."""
    index = requested.get("target_entity_index")
    owner = _view(requested.get("owner_view")) if requested.get("owner_view") else None
    if index is None and not owner:
        return True
    target = None
    if index is not None:
        if type(index) is not int or not 0 <= index < len(sources):
            return False
        if owner and mapping and not any(_view(k) == owner and index in ids for k, ids in mapping.items()):
            return False
        target = sources[index]
        if target is None:
            return False
    orientation = requested.get("orientation")
    kind = int(dim.dxf.get("dimtype", 0)) & 7
    owner_box = view_boxes.get(owner)
    if kind in (3, 4):
        a, b = dim.dxf.defpoint, dim.dxf.defpoint4
        center = (a + b) * 0.5 if kind == 3 else a
        if target is not None:
            if target.dxftype() not in ("CIRCLE", "ARC"):
                return False
            return (math.dist(tuple(center)[:2], tuple(target.dxf.center)[:2]) <= _TOL
                    and abs(center.distance(b) - target.dxf.radius) <= _TOL)
        return not owner_box or not _outside((center.x, center.y, center.x, center.y), owner_box)
    if kind not in (0, 1):
        return target is None
    a, b = dim.dxf.defpoint2, dim.dxf.defpoint3
    if target is None:
        # A projected diameter/shaft may use extension origins on centerlines,
        # beyond the visible edge. Reject positive evidence of another view.
        if owner_box and len(view_boxes) > 1:
            for point in (a, b):
                xy = (point.x, point.y, point.x, point.y)
                if _outside(xy, owner_box) and any(not _outside(xy, box) for box in view_boxes.values()):
                    return False
        return True
    if orientation == "aligned" and target.dxftype() == "LINE":
        return any(a.distance(p) <= _TOL and b.distance(q) <= _TOL for p, q in (
            (target.dxf.start, target.dxf.end), (target.dxf.end, target.dxf.start)))
    if orientation not in ("horizontal", "vertical"):
        return True
    bounds = _outline_extent(target, cache)
    if bounds is None:
        return False
    axis = 1 if orientation == "vertical" else 0
    lo, hi = sorted((a[axis], b[axis]))
    if abs(lo - bounds[axis]) > _TOL or abs(hi - bounds[axis+2]) > _TOL:
        return False
    # Layout may project a measured span to the outer edge of its own view
    # to avoid extension lines cutting through a part. Check that edge too.
    cross = 1 - axis
    if all(bounds[cross] - _TOL <= point[cross] <= bounds[cross+2] + _TOL for point in (a, b)):
        return True
    return bool(owner_box and any(all(abs(point[cross] - edge) <= _TOL for point in (a, b))
                                  for edge in (owner_box[cross], owner_box[cross+2])))


def _requirements(contract, geometry, dims, cache, problems, source_dimensions, sources, mapping, view_boxes):
    from .rubric_scorer import _effective_dim_measurement
    requirements = contract.get("features", [])
    if not isinstance(requirements, list):
        raise ValueError("Invalid required features")
    remaining = list(geometry)
    for feature in requirements:
        if not isinstance(feature,dict) or not feature.get("kind"):
            raise ValueError("Invalid feature contract")
        count = feature.get("count",1)
        if type(count) is not int or not 0 < count <= 100000:
            raise ValueError("Invalid minimum feature count")
        candidates = [e for e in remaining if _feature_matches(e, feature, cache)]
        if len(candidates) < count:
            label = feature.get("id",feature["kind"])
            problems.append(issue("MISSING_STRUCTURE", f"缺少或改变了规定结构 {label}，需要 {count} 个，找到 {len(candidates)} 个"))
        for match in candidates[:count]:
            remaining.remove(match)
    def direction_matches(e, orientation):
        kind = int(e.dxf.get("dimtype", 0)) & 7
        if orientation in ("diameter", "radius"):
            return kind == (3 if orientation=="diameter" else 4)
        if orientation == "aligned":
            return kind in (0, 1)
        if orientation in ("horizontal","vertical"):
            if kind not in (0,1):
                return False
            if kind==1:
                delta = e.dxf.defpoint3 - e.dxf.defpoint2
                angle = math.degrees(math.atan2(delta.y,delta.x))
            else:
                angle = float(e.dxf.get("angle",0.0))
            return abs(math.remainder(angle - (90 if orientation=="vertical" else 0),180)) < _TOL
        return True
    # A repeated requirement from two independent sources is still a single
    # dimension. Repetition *within* a source requires distinct entities.
    for wanted in (source_dimensions,[{"value":v} for v in contract.get("required_measurements", [])]):
        if not wanted:
            continue
        measurements = [(e, _effective_dim_measurement(e)) for e in dims]
        for requested in sorted(wanted, key=lambda r: (r.get("target_entity_index") is None,
                                                        not r.get("owner_view"), not r.get("orientation"))):
            value = float(requested["value"])
            # Count each measured object at most once. A text override or a
            # second label on the same entity cannot replace a deleted size.
            match = next((p for p,(e,number) in enumerate(measurements)
                          if number is not None and abs(value - number) <= _TOL
                          and direction_matches(e,requested.get("orientation"))
                          and _matches_target(e, requested, sources, mapping, view_boxes, cache)),None)
            if match is None:
                problems.append(issue("REQUIRED_MEASUREMENT_MISSING",f"未找到实际量值为 {value:g} 的必需原生尺寸"))
            else:
                measurements.pop(match)


def _shape_integrity(spec, modelspace, mapping, view_boxes, issues):
    """Compare every line endpoint and hole with its original view, allowing only layout translation and scale."""
    from ..geometry.contours import compile_contour
    from ..geometry.parametric import _entity_outline_box
    from ..schema.models import DrawingSpec
    parsed = DrawingSpec.model_validate(spec)
    original = parsed.geometry.entities
    transforms = {}
    for label, indices in mapping.items():
        view = view_boxes.get(_view(label))
        if not view or any(i < 0 or i >= min(len(original),len(modelspace)) for i in indices):
            continue
        bounds = _bounds(_entity_outline_box(original[i]) for i in indices)
        if bounds is None:
            continue
        axis = 0 if bounds[2]-bounds[0] >= bounds[3]-bounds[1] else 1
        if bounds[axis+2]-bounds[axis] <= _TOL:
            continue
        factor = (view[axis+2]-view[axis])/(bounds[axis+2]-bounds[axis])
        other = 1 - axis
        if factor <= 0 or abs(factor*(bounds[other+2]-bounds[other]) - view[other+2]+view[other]) > _TOL:
            issues.append(issue("VIEW_ASPECT_CHANGED", f"{label} 视图与规约比例不符"))
            continue
        transforms[_view(label)] = (bounds[:2], factor)
        def close(actual, expected):
            return all(abs(actual[n]-view[n]-(expected[n]-bounds[n])*factor) <= _TOL for n in (0,1))
        for i in indices:
            source,e = original[i], modelspace[i]
            if source.layer not in ("OUTLINE", "HIDDEN", "CENTER"):
                continue
            ok = _layer(e) == source.layer
            if source.kind == "circle" or (source.kind=="circular" and source.sweep==360):
                ok = ok and e.dxftype()=="CIRCLE" and close(e.dxf.center,source.center) and (
                    abs(e.dxf.radius-factor*source.radius) <= _TOL)
            elif source.kind in ("arc", "circular"):
                span = (source.sweep if source.kind == "circular"
                        else (source.end_angle - source.start_angle) % 360 or 360)
                ok = (ok and e.dxftype() == "ARC" and close(e.dxf.center, source.center)
                      and abs(e.dxf.radius - factor*source.radius) <= _TOL
                      and abs(math.remainder(e.dxf.start_angle - source.start_angle, 360)) <= 1e-6
                      and abs(((e.dxf.end_angle - e.dxf.start_angle) % 360 or 360) - span) <= 1e-6)
            elif source.kind == "line":
                ok = ok and e.dxftype()=="LINE" and (
                    (close(e.dxf.start,source.start) and close(e.dxf.end,source.end)) or
                    (close(e.dxf.end,source.start) and close(e.dxf.start,source.end)))
            elif source.kind in ("polyline", "contour"):
                contour = source.kind == "contour"
                vertices = compile_contour(source) if contour else [(*p, 0.0) for p in source.vertices]
                ok = (ok and e.dxftype() == "LWPOLYLINE" and bool(e.closed) == (contour or source.closed)
                      and len(e) == len(vertices) and all(
                          close(p, q) and abs(p[2] - q[2]) <= 1e-9
                          for p, q in zip(e.get_points("xyb"), vertices)))
            if not ok:
                issues.append(issue("REQUIRED_FEATURE_CHANGED",f"{label} 视图第 {i+1} 个源结构缺少或偏移",
                                    handle=e.dxf.handle))
                break
    return transforms


def inspect_sheet(doc, spec, *, formal, name, controlled):
    try:
        return _inspect(doc, spec, formal=formal, name=name, controlled=controlled)
    except Exception as exc:
        return {"issues":[issue("SHEET_INSPECTION_INCOMPLETE", f"图面复核未完成 ({type(exc).__name__})", "pending")]}


def _inspect(doc, spec, *, formal, name, controlled):
    from ..reference_review import is_trace_draft, plot_filter

    findings = []
    if is_trace_draft(doc):
        findings.append(issue("REFERENCE_TRACE_DRAFT",
                              "PDF/PPTX 纸面提取稿须对照原件核实比例、视图和轮廓并重建原生尺寸，不能直接交付"))
    geom = spec.get("geometry") or {}
    params = geom.get("parameters") or {}
    contract = params.get("sheet_contract", spec.get("sheet_contract", {}))
    expected = geom.get("entities") or []
    required = {_view(v) for v in (spec.get("requirements") or {}).get("views", [])}
    housing = _is_housing(name, spec)
    cache = bbox.Cache()
    entities = list(doc.modelspace())
    printable = plot_filter(doc)
    excluded = set()
    frames, frame_lines, rectangles, dims, dim_boxes, labels = [], [], [], [], [], []
    geometry = []
    actual = Counter()
    for e in entities:
        kind = e.dxftype()
        layer = _layer(e)
        # Keep the housing checks when a file is uploaded under a generic
        # name. Inspect title fields as well as plain external title text.
        if not housing and kind in {"TEXT", "MTEXT", "INSERT"}:
            fields = e.attribs if kind == "INSERT" else (e,)
            housing = any(_housing_title(field) for field in fields)
        if _degenerate(e):
            findings.append(issue("ABNORMAL_GEOMETRY", f"{kind} 几何退化", handle=e.dxf.handle))
            excluded.add(e)
            continue
        # Do not compact the original list: view and measurement indices refer
        # to the unfiltered model space. Hidden helpers can still be edited.
        if not printable(e):
            excluded.add(e)
            continue
        if layer in _FRAME:
            rect = _rect(e)
            if rect:
                frames.append(rect)
            elif kind == "LINE":
                frame_lines.append(_extent(e,cache))
            continue
        if kind in NATIVE_DIMENSIONS:
            dims.append(e)
            actual[kind, layer] += 1
            box = _dimension_box(e, cache)
            if box:
                dim_boxes.append((box, str(e.dxf.handle)))
            continue
        if kind not in ("TEXT", "MTEXT", "POINT", "VIEWPORT", "ATTDEF", "ATTRIB"):
            actual[kind, layer] += 1
            geometry.append(e)
            if layer in _OUTLINE:
                rect = _rect(e)
                if rect:
                    rectangles.append(rect)
        elif kind in ("TEXT","MTEXT") and not e.has_xdata("CAD_TITLEBLOCK"):
            actual[kind, layer] += 1
            labels.append(e)
    # Each plan must preserve the declared entities. Extra structural geometry
    # is not a substitute for a missing circle, hidden edge or dimension.
    expected_types = Counter()
    for item in expected:
        k = item.get("kind")
        if k == "circular":
            typ = "CIRCLE" if item.get("sweep", 360.0) == 360 else "ARC"
        else:
            typ = _TYPES.get(k)
        if typ:
            layer = str(item.get("layer","0")).upper()
            expected_types[typ, _ROLE.get(layer, layer)] += 1
    for (kind, layer), count in (expected_types - actual).items():
        findings.append(issue("MISSING_STRUCTURE", f"{layer} 层缺少 {count} 个 {kind} 结构"))
    original_dimensions = spec.get("dimensions") or []
    needed = max(len(original_dimensions), int(contract.get("minimum_dimensions", 0)),
                 sum(item.get("kind") == "dimension" for item in expected))
    # Include special dimensions in sheet extents and collisions, but never
    # treat their subtype as a verified ordinary measurement or baseline item.
    ordinary_dims = [e for e in dims if e.dxftype() == "DIMENSION"]
    if len(ordinary_dims) < needed:
        label = "实测" if len(ordinary_dims) == len(dims) else "可用于比对的普通尺寸有"
        findings.append(issue("MISSING_DIMENSIONS",
                              f"规约要求至少 {needed} 个原生尺寸，{label} {len(ordinary_dims)} 个"))
    if formal and params.get("orthographic_check") is False and len(required) >= 2:
        findings.append(issue("PROJECTION_DISABLED", "交付时不得取消规约要求的投影检查"))
    active = []
    for box, handle in sorted(dim_boxes):
        active = [(b,h) for b,h in active if b[2] > box[0]]
        for before, other in active:
            if _overlap(box, before, 0.20):
                findings.append(issue("DIMENSION_COLLISION", "尺寸文字重叠", handles=[other, handle]))
                break
        active.append((box,handle))

    # A model may contain multiple unrelated sheets or a paper-space frame.
    # Never infer that the smallest of many independent frames bounds them all.
    border = _bounds(frame_lines) if len(frame_lines) >= 4 else None
    if frames:
        outer = max(frames, key=lambda r:(r[2]-r[0])*(r[3]-r[1]))
        if all(not _outside(f,outer) for f in frames):
            border = outer
    if contract.get("border") is not None:
        limits = tuple(map(float, contract["border"]))
        if (len(limits) != 4 or not all(math.isfinite(z) for z in limits)
                or limits[0] >= limits[2] or limits[1] >= limits[3]):
            raise ValueError("Invalid drawing border")
        if border and _outside(limits, border):
            findings.append(issue("FRAME_RELAXED", "规约范围超出图纸实体边框"))
        else:
            border = limits
    if border and (formal or housing or controlled or contract):
        # A separate thin paper edge is common on civil sheets. It must
        # never enlarge the usable border or excuse any other overflow.
        allow_trim = border in frames
        for e in geometry + dims + labels:
            bounds = _extent(e, cache)
            if bounds is not None and _outside(bounds, border):
                if allow_trim and _paper_edge(e, border):
                    allow_trim = False
                    continue
                findings.append(issue("FRAME_OVERFLOW", "图元越过图框", handle=e.dxf.handle))
                if sum(i["code"] == "FRAME_OVERFLOW" for i in findings) >= 20:
                    break
    view_boxes = {}
    mapping = geom.get("view_entity_indices") or {}
    if (not mapping and len(required) <= 1 and spec.get("schema_version") == "1.0"
            and any(item.get("layer") == "OUTLINE" for item in expected)):
        # The legacy writer assigns all source indices to the sole requested
        # view, or front when unnamed. Its missing map must not disable QA.
        mapping = {next(iter(required), "front"): range(len(expected))}
    if mapping and expected:
        for view, indices in mapping.items():
            selected = []
            unavailable = []
            for i in indices:
                if type(i) is not int or not 0 <= i < len(entities) or not i < len(expected):
                    findings.append(issue("VIEW_STRUCTURE_MISSING", f"{view} 视图的结构索引缺失"))
                    continue
                entity = entities[i]
                if entity in excluded:
                    unavailable.append(entity.dxf.handle)
                    continue
                if _layer(entity) in _OUTLINE:
                    selected.append(_outline_extent(entity, cache))
            if unavailable:
                findings.append(issue("VIEW_STRUCTURE_MISSING", f"{view} 视图的必需图元不可打印或已退化",
                                      handles=unavailable))
            box = _bounds(selected)
            if box:
                view_boxes[_view(view)] = box

    # For an explicitly declared mechanical layout, calculate extents from
    # the referenced entities. Declared window rectangles alone are no proof.
    for label, handles in (contract.get("views") or {}).items():
        selected = [doc.entitydb.get(str(h).upper()) for h in handles]
        if not handles or any(e is None or e in excluded or e not in entities for e in selected):
            findings.append(issue("VIEW_STRUCTURE_MISSING", f"{label} 视图缺少可打印的必需图元"))
            continue
        box = _bounds(_outline_extent(e, cache) for e in selected)
        if box:
            key = _view(label)
            if key in view_boxes and any(abs(a-b) > _TOL for a,b in zip(view_boxes[key],box)):
                findings.append(issue("VIEW_DEFINITION_CONFLICT", f"{label} 的图元范围与原始规约冲突"))
            else:
                view_boxes[key] = box
    if housing and not view_boxes and len(rectangles) == 3:
        top, front, side = sorted(rectangles, key=lambda b: b[0])
        front, top = sorted((top, front), key=lambda b: -b[1])
        view_boxes = {"front":front, "top":top, "left":side}
    if housing and not (expected or contract.get("features")):
        findings.append(issue("STRUCTURAL_BASELINE_REQUIRED", "箱体图须有可核实的结构和尺寸基准", "pending"))
    if housing and not needed and not contract.get("required_measurements"):
        findings.append(issue("DIMENSION_BASELINE_REQUIRED", "箱体图缺少必需尺寸基准", "pending"))
    if housing and border is None:
        findings.append(issue("FRAME_BASELINE_REQUIRED", "缺少可核验的箱体图框", "pending"))
    transforms = {}
    declarations = {key: geom.get(key) for key in ("holes", "profiles", "centerlines", "sections")}
    declarations["feature_expectations"] = params.get("feature_expectations")
    has_declarations = any(declarations.values())
    if mapping and expected and spec.get("schema_version") == "1.0" and (housing or formal or has_declarations):
        transforms = _shape_integrity(spec, entities, mapping, view_boxes, findings)
    if has_declarations:
        from .declared_features import review_declarations

        findings.extend(review_declarations(
            declarations, spec, doc, entities, geometry, mapping, view_boxes, transforms,
            contract.get("views") or {}, cache, formal=formal,
        ))
    if formal or housing or contract:
        sources = [None if e in excluded else e for e in entities[:len(expected)]]
        _requirements(contract, geometry, ordinary_dims, cache, findings, original_dimensions,
                      sources, mapping, view_boxes)
    complete_views = {k for k,v in view_boxes.items() if v[2]-v[0] > _TOL and v[3]-v[1] > _TOL}
    if housing and not ("front" in complete_views and {"top","bottom"} & complete_views
                        and {"left","right"} & complete_views):
        findings.append(issue("VIEW_BASELINE_REQUIRED", "缺少箱体各视图映射，不能确认投影", "pending"))
    if formal and (housing or mapping or len(required.intersection(_LABELS.values())) >= 3):
        for missing in sorted(required - set(view_boxes)):
            findings.append(issue("MISSING_VIEW", f"缺少可核对的 {missing} 视图"))
    if len(view_boxes) >= 2 and (formal or housing):
        _project(view_boxes, findings, require_position=True,
                 first_angle=(spec.get("standard") or {}).get("projection") == "first-angle")
    return {"issues":findings, "native_dimensions":len(dims), "minimum_dimensions":needed,
            "view_bounds":{k:list(v) for k,v in view_boxes.items()}, "frame":list(border) if border else None,
            "checked_entities":len(entities), "source_entities":len(expected), "housing":housing}
