"""Screen for catastrophic omissions, never certify shape or dimension accuracy."""
from collections import Counter
from itertools import count
from math import ceil


def _samples(points):
    """Bound the curve signature and select the same vertices in either direction."""
    end = len(points) - 1
    if end < 9:
        return tuple(points)
    indexes = {i * end // 8 for i in range(5)}
    return tuple(points[i] for i in sorted(indexes | {end - i for i in indexes}))


def geometry_keys(entities, printable, *, paper=False, visits=None):
    """Distinct edges. Skip tiny paper strokes (outlined fonts), never count labels as edges."""
    from ezdxf.math import Vec3
    keys = set()
    if visits is None:
        visits = count(1)

    def point(p):
        return tuple(round(v, 6) for v in Vec3(p))

    def edge(a, b):
        if Vec3(a).distance(Vec3(b)) <= (8 if paper else 1e-7):
            return
        a, b = point(a), point(b)
        keys.add((a, b) if a < b else (b, a))

    def curve(kind, samples):
        # Count the visible span, not control-handle length or the number of
        # short chords the slide reader used to approximate a single arc.
        vertices = tuple(Vec3(p) for p in samples)
        if paper and not any(a.distance(b) > 8 + 1e-9
                             for i, a in enumerate(vertices) for b in vertices[:i]):
            return
        shape = tuple(map(point, vertices))
        if len(set(shape)) < 2:
            return
        if shape[0] == shape[-1]:
            # A closed ellipse can start at either end of its major axis.
            ring = shape[:-1]
            signature = min(path[i:] + path[:i] for path in (ring, ring[::-1]) for i in range(len(path)))
        else:
            signature = min(shape, shape[::-1])
        keys.add((kind, signature))

    def visit(items, depth=0):
        for e in items:
            if next(visits) > 500000 or depth > 12:
                raise ValueError("整图复核超出图元预算，请按页拆分")
            if not printable(e):
                continue
            t, d = e.dxftype(), e.dxf
            if t == "LINE":
                edge(d.start, d.end)
            elif t in ("ARC", "CIRCLE") and d.radius > (4 if paper else 0):
                angles = (d.start_angle, d.end_angle) if t == "ARC" else ()
                keys.add((t, point(d.center), round(d.radius, 6), angles))
            elif paper and t in ("LWPOLYLINE", "POLYLINE"):
                vertices = e.vertices_in_wcs() if t == "LWPOLYLINE" else e.points_in_wcs()
                curve(t, _samples(tuple(vertices)))
            elif t in ("LWPOLYLINE", "POLYLINE", "INSERT") and not paper:
                visit(e.virtual_entities(), depth+1)
            elif t == "SPLINE":
                if paper:
                    curve(t, e.construction_tool().approximate(segments=8))
                else:
                    pts = e.control_points if len(e.control_points) else e.fit_points
                    curve(t, _samples(pts))
            elif t == "ELLIPSE":
                curve(t, e.vertices(e.params(9)))
    visit(entities)
    return keys


def page_detail(space):
    from .inspection.native_editability import _BORDER_NAMES
    from .reference_review import plot_filter

    auxiliary = _BORDER_NAMES | {"TABLE", "BOM", "表格", "明细表", "TEXT", "文字", "标注线", "DIM"}
    visible = plot_filter(space.doc)
    return len(geometry_keys(space, lambda e: e.dxf.layer.upper() not in auxiliary and visible(e), paper=True))


def review_detail(counts, ref, spec, drawing):
    if counts:
        groups = ref.page_views
        if groups is None:
            if len(counts) > 1:
                return ["整图多页转绘须提供 page_views 逐页分配视图，或按页分别建任务"]
            groups = {str(next(iter(counts))): ref.views}
        if (set(groups) != {str(p) for p in counts} or not all(groups.values())
                or Counter(v for group in groups.values() for v in group) != Counter(set(ref.views))):
            return ["清单 page_views 必须覆盖所选页，每个视图只归属一页"]
        pages = [(page, groups[str(page)]) for page in counts]
    else:
        # A DXF or raster has no paper stroke count. Each mapped view still
        # needs real, printable geometry when the finished drawing is available.
        pages = [(None, ref.views)]
    errors = []
    assigned = set()
    entities = list(drawing.modelspace()) if drawing is not None else []
    if drawing is not None:
        from .inspection.native_editability import _BORDER_NAMES
        from cad_skill_core.reference_review import plot_filter
        plotted = plot_filter(drawing)

        def printable(entity):
            return (plotted(entity) and entity.dxf.layer.upper() not in _BORDER_NAMES
                    and not (entity.dxftype() == "INSERT" and entity.dxf.name.upper() in _BORDER_NAMES))

    for page, views in pages:
        ids, details = set(), set()
        visits = count(1)  # Keep the expansion budget per page, not per view.
        for view in views:
            indices = spec.geometry.view_entity_indices.get(view, ())
            ids.update(indices)
            if drawing is None:
                continue
            mapped = (entities[i] for i in indices if 0 <= i < len(entities))
            keys = geometry_keys(mapped, printable, visits=visits)
            if not keys:
                prefix = f"第 {page} 页" if page is not None else ""
                errors.append(f"{prefix}视图 {view} 缺少可见主体几何，文字、标注和图框不能代替视图。")
            details.update(keys)
        if ids & assigned:
            errors.append(f"第 {page} 页与其他页重复使用同一批图元，请核对视图映射")
        assigned.update(ids)
        if drawing is None or page is None:
            continue
        error = shortfall(page, counts[page], len(details))
        if error:
            errors.append(error)
    return errors


def shortfall(page, baseline, actual):
    # PDF strokes can split at clipping boundaries, dashes and hatching.
    # Only flag gross losses. No absolute minimum for small diagrams.
    if actual == 0 or (baseline >= 100 and actual < ceil(baseline / 6)):
        return (f"第 {page} 页原图有 {baseline} 条长线或大曲线，映射成品仅有 {actual} 条"
                "可见独立几何，疑似漏绘。请逐视图核对、补绘并复验，禁止用重复线凑数。")
