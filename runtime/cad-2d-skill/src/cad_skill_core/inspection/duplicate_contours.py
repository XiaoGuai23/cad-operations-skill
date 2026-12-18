"""Exact whole-curve repeats on project-selected model layers, supplementing legacy audit."""
from __future__ import annotations

from math import tau

from cad_skill_core.inspection.project_editability import _layer


def _interval(start, end, period):
    # The same start and end is degenerate, but 0 to 360 is a full turn.
    if start == end:
        return None
    start, end = start % period, end % period
    return (0, period) if start == end else (start, end)


def _polyline_key(entity):
    dxf = entity.dxf
    if dxf.flags & ~129:  # fitted, spline, 3D, mesh or polyface
        return None
    if entity.dxftype() == "LWPOLYLINE":
        elevation = dxf.elevation
        width = dxf.const_width
        points = [(x, y, width or sw, width or ew, b) for x, y, sw, ew, b in entity.get_points("xyseb")]
    else:
        elevation = dxf.elevation.z
        points = []
        for vertex in entity.vertices:
            v = vertex.dxf
            if v.flags or v.location.z:
                return None
            points.append((v.location.x, v.location.y, v.get("start_width", dxf.default_start_width),
                           v.get("end_width", dxf.default_end_width), v.bulge))

    # Compare the complete multiset of directed segments after normalizing
    # their direction. Reversal exchanges the widths and negates the bulge.
    # Sorting once avoids trying every cyclic rotation of a closed contour.
    segments = []
    for i in range(len(points) if entity.is_closed else len(points) - 1):
        x, y, sw, ew, bulge = points[i]
        a, b = (x, y), points[(i + 1) % len(points)][:2]
        if a == b:
            if bulge or sw or ew:
                return None
            continue
        segments.append((a, b, sw, ew, bulge) if a < b else (b, a, ew, sw, -bulge))
    if not segments:
        return None
    return ("POLYLINE", tuple(dxf.extrusion), elevation, dxf.thickness, entity.is_closed, tuple(sorted(segments)))


def _curve_key(entity, kind):
    dxf = entity.dxf
    if kind == "ARC":
        angles = _interval(dxf.start_angle, dxf.end_angle, 360)
        if angles is not None and dxf.radius > 0:
            return (kind, tuple(dxf.center), dxf.radius, tuple(dxf.extrusion), dxf.thickness, angles)
    elif kind == "ELLIPSE":
        angles = _interval(dxf.start_param, dxf.end_param, tau)
        if angles is not None:
            return (kind, tuple(dxf.center), tuple(dxf.major_axis), dxf.ratio, tuple(dxf.extrusion), angles)
    elif kind in {"LWPOLYLINE", "POLYLINE"}:
        return _polyline_key(entity)
    return None


def check_duplicate_contours(model, layers, findings, pending):
    """Compare each eligible curve to the first exact match, never all pairs."""
    seen = {}
    unknown = {}
    for entity in model:
        layer = _layer(entity)
        key = layer.casefold()
        if key not in layers:
            continue
        kind = entity.dxftype()
        if kind in {"LINE", "CIRCLE", "TEXT", "MTEXT"}:
            continue  # already checked by legacy_audit
        handle = entity.dxf.handle
        geometry = _curve_key(entity, kind)
        if geometry is None:
            unknown.setdefault((layer, kind), []).append(handle)
            continue
        identity = key, geometry
        if identity in seen:
            findings.append({"code": "DUPLICATE_OVERLAPPING_ENTITY", "layout": "Model",
                             "layers": [layer], "handles": [seen[identity], handle], "dxftype": kind})
        else:
            seen[identity] = handle
    for (layer, kind), handles in unknown.items():
        pending.append({"code": "unverified_duplicate_geometry", "layout": "Model",
                        "layers": [layer], "dxftype": kind, "handles": handles})
