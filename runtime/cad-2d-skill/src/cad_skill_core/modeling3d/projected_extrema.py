"""Recover orthographic extents missed by a coarse STEP tessellation.

Use the existing hidden-line engine on the checked solid. Keep the mesh origin
for wall and circle checks. Never stretch the mesh or move its vertices.
"""
from __future__ import annotations

from itertools import product
from math import degrees, hypot, isfinite

import ezdxf
import numpy as np

from cad_skill_core.geometry.entities import CircularEntity, DrawingEntity, LineEntity, PolylineEntity
from cad_skill_core.geometry.parametric import _entity_outline_box, verify_orthographic_consistency

from .step_integrity import StepIntegrityError

# Match the orthographic consistency check in model mm. Curve sampling is
# finer so that the two ends of a span have a shared error budget.
_EXTENT_MM = 1e-3
_CHORD_MM = 2e-4
_MAX_FACES = 80_000
_MAX_ENTITIES = 20_000
_MAX_POINTS = 160_000


def _different_axes(envelope: dict) -> list[str]:
    if envelope.get("step_bounds_status") != "corroborated":
        return []
    step, mesh = envelope["step_bounds_mm"], envelope["mesh_bounds_mm"]
    # The mesh projector writes four decimal places and the sheet uses two.
    return [axis for i, axis in enumerate("xyz")
            if round(step[i + 3] - step[i], 2) != round(round(mesh[i + 3] - mesh[i], 4), 2)]


def _convert_curve(entity, origin, layer, source_id, remaining):
    """Convert only the planar entities produced by step_hlr, in their emitted order."""
    def point(raw):
        x, y = float(raw[0]) - origin[0], float(raw[1]) - origin[1]
        if not isfinite(x) or not isfinite(y):
            raise ValueError("nonfinite_projection")
        return x, y

    common = dict(layer=layer, source_id=source_id)
    kind = entity.dxftype()
    d = entity.dxf
    if kind == "LINE":
        return LineEntity(kind="line", start=point(d.start), end=point(d.end), **common), 2
    if kind in {"CIRCLE", "ARC"}:
        start = float(d.start_angle) if kind == "ARC" else 0.
        sweep = (float(d.end_angle) - start) % 360. if kind == "ARC" else 360.
        radius = round(float(d.radius), 4)
        if not (isfinite(radius) and radius > 0 and 0 < sweep <= 360):
            raise ValueError("invalid_arc")
        return CircularEntity(kind="circular", center=point(d.center), radius=radius,
                              start_angle=start, sweep=sweep, **common), 2
    if kind == "SPLINE":
        # step_hlr has already sampled the trimmed B-Rep curve. Re-fitting
        # the samples with another spline can introduce new extrema.
        raw = entity.fit_points
    elif kind == "LWPOLYLINE" and not entity.closed and not entity.has_arc:
        raw = entity.get_points("xy")
    elif kind == "ELLIPSE":
        raw = entity.flattening(_CHORD_MM)
    else:
        raise ValueError("unsupported_curve")
    points = []
    for p in raw:
        if len(points) >= remaining:
            raise ValueError("point_budget")
        points.append(point(p))
    if len(points) < 2:
        raise ValueError("empty_curve")
    return PolylineEntity(kind="polyline", vertices=points, **common), len(points)


def _sample_interval(points, arc):
    """Require the entire sampled path to follow an existing native circular curve."""
    if len(points) < 5 or arc.radius <= _CHORD_MM:
        return None
    if abs(hypot(points[0][0] - arc.center[0], points[0][1] - arc.center[1]) - arc.radius) > 1e-7:
        return None
    xy = np.asarray(points) - arc.center
    if np.any(np.abs(np.linalg.norm(xy, axis=1) - arc.radius) > 1e-7):
        return None
    # A polygon's corners can all be on the same circle. Its chords must
    # also stay within the error budget of this analytic HLR pass.
    midpoints = (xy[1:] + xy[:-1]) / 2
    if np.any(np.linalg.norm(midpoints, axis=1) < arc.radius - _CHORD_MM):
        return None
    angles = np.degrees(np.unwrap(np.arctan2(xy[:, 1], xy[:, 0])))
    if not ((np.diff(angles) > 0).all() or (np.diff(angles) < 0).all()):
        return None
    tolerance = degrees(1e-7 / arc.radius)
    start = (float(angles.min()) - arc.start_angle) % 360.
    if start > 360. - tolerance:
        start = 0.
    end = start + float(np.ptp(angles))
    if end - start > 360. + tolerance or (not arc.is_full_circle and end > arc.sweep + tolerance):
        return None
    return start, end


def _native_arc_coverage(items):
    """Prefer native arcs over complete samples at the same visibility.

    A visible sampled path takes priority over a hidden circle only when
    the union covers it in full. Never infer a circle from fitted points.
    """
    arcs = [(i, e) for i, e in enumerate(items) if isinstance(e, CircularEntity)]
    if not arcs or len(arcs) * len(items) > 1_000_000:
        return items
    vertices = sum(len(e.vertices) for e in items if isinstance(e, PolylineEntity))
    if len(arcs) * vertices > 2_000_000:
        return items
    omit = set()
    for index, arc in arcs:
        spans = []
        for j, path in enumerate(items):
            if not isinstance(path, PolylineEntity) or path.closed or path.source_id != arc.source_id:
                continue
            interval = _sample_interval(path.vertices, arc)
            if interval is None:
                continue
            if arc.layer == "OUTLINE" or path.layer == "HIDDEN":
                omit.add(j)
            else:
                lo, hi = interval
                spans.append((lo, min(hi, 360.)))
                if hi > 360.:
                    spans.append((0., hi - 360.))
        if spans:
            end = 0.
            tolerance = degrees(1e-7 / arc.radius)
            for a, b in sorted(spans):
                if a > end + tolerance:
                    break
                end = max(end, b)
            if end >= arc.sweep - tolerance:
                omit.add(index)
    return [e for i, e in enumerate(items) if i not in omit] if omit else items


def _checked_views(reports, envelope, views, source_id):
    from .step_hlr import _view_orthonormal_basis

    def corners(key):
        b = envelope[key]
        return np.array(list(product(*zip(b[:3], b[3:]))))

    step, mesh = corners("step_bounds_mm"), corners("mesh_bounds_mm")
    result: dict[str, list[DrawingEntity]] = {}
    checks = {}
    count = points = 0
    for view in views:
        u, v, _ = _view_orthonormal_basis(view)
        basis = np.column_stack((u, v))
        origin = tuple(map(float, (mesh @ basis).min(axis=0)))
        expected = step @ basis - origin
        low, high = expected.min(axis=0), expected.max(axis=0)
        layers = {view.upper() + "_VISIBLE": "OUTLINE", view.upper() + "_HIDDEN": "HIDDEN"}
        entities = []
        for entity in reports[view]["_entities"]:
            count += 1
            if count > _MAX_ENTITIES or points + 2 > _MAX_POINTS:
                raise ValueError("projection_budget")
            curve, size = _convert_curve(entity, origin, layers[entity.dxf.layer], source_id, _MAX_POINTS - points)
            points += size
            entities.append(curve)
        entities = _native_arc_coverage(entities)
        boxes = [box for e in entities if (box := _entity_outline_box(e)) is not None]
        if not boxes:
            raise ValueError("missing_outline")
        actual_low = np.min(boxes, axis=0)[:2]
        actual_high = np.max(boxes, axis=0)[2:]
        span = actual_high - actual_low
        delta = float(np.max(np.abs([actual_low - low, actual_high - high, span - (high - low)])))
        # Only front X/Z and left Y own linear dimensions. Require their
        # displayed values as well as independent geometric checks on every
        # axis, including the redundant top and left-height projections.
        dimensioned = {"front": (0, 1), "top": (), "left": (0,)}[view]
        if (not isfinite(delta) or delta > _EXTENT_MM
                or any(round(float(span[i]), 2) != round(float(high[i] - low[i]), 2) for i in dimensioned)):
            raise ValueError("unsupported_extent")
        checks[view] = {"span_mm": span.tolist(), "max_boundary_or_span_delta_mm": delta}
        result[view] = entities

    all_entities = []
    indices = {}
    for name, entities in result.items():
        first = len(all_entities)
        all_entities.extend(entities)
        indices[name] = list(range(first, len(all_entities)))
    if verify_orthographic_consistency(all_entities, indices):
        raise ValueError("inconsistent_views")
    return result, checks


def recover_step_views(path, mesh, envelope: dict, views, source_id):
    """All three views must pass, otherwise leave the ordinary projection intact."""
    axes = _different_axes(envelope)
    if not axes or len(views) != 3 or set(views) != {"front", "top", "left"}:
        return None, None
    info = {"method": "step_hlr", "mesh_span_mismatch_axes": axes, "chord_mm": _CHORD_MM,
            "extent_limit_mm": _EXTENT_MM, "status": "pending_confirmation"}
    if len(mesh.faces) > _MAX_FACES:
        return None, {**info, "reason": "mesh_budget"}
    from .step_hlr import _project_with_ocp_hlr, _read_projection_step

    try:
        shape, _ = _read_projection_step(path)
        reports, _ = _project_with_ocp_hlr(ezdxf.new("R2013"), shape, list(views), None, _CHORD_MM, "ANSI31")
        result, checks = _checked_views(reports, envelope, views, source_id)
    except StepIntegrityError:
        raise
    except Exception as exc:
        # The optional kernel also raises native exceptions. A failure can
        # never certify the mesh or silently drop one of the requested views.
        reason = str(exc) if type(exc) is ValueError and str(exc).isidentifier() else type(exc).__name__
        return None, {**info, "reason": reason}
    return result, {**info, "status": "corroborated", "views": checks}
