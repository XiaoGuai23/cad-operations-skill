"""Identify the exact chord-volume factor for regular prismatic STL shells.

Both inputs must already be in millimetres. This screen never modifies either
input. The caller still checks bounding boxes and both surface directions.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .catia_stl import _ordered_shell
from .step_brep import read_step
from .step_integrity import validate_step_shape, validate_step_source


_LENGTH_MM = 1e-6
_ANGLE = 1e-9
_RELATIVE = 1e-6
_MAX_SEGMENTS = 16
_MAX_SIDES = 256


def _require(condition):
    if not condition:
        raise ValueError("Inconsistent coaxial cylinder evidence")


def _explore(shape, kind, cast, limit):
    from OCP.TopExp import TopExp_Explorer

    items = TopExp_Explorer(shape, kind)
    while items.More():
        _require(limit > 0)
        yield cast(items.Current())
        limit -= 1
        items.Next()


def _boundaries(face, origin, axis, rings, *, span=math.tau, side=False):
    """Check complete circular rims and exactly two generators per cylinder patch."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopoDS import TopoDS

    angles = np.zeros(len(rings))
    lines = 0
    for edge in _explore(face, TopAbs_EDGE, TopoDS.Edge_s, 16):
        curve = BRepAdaptor_Curve(edge)
        lo, hi = curve.FirstParameter(), curve.LastParameter()
        _require(lo < hi)
        if curve.GetType() == GeomAbs_Line and side:
            lines += 1
            _require(np.linalg.norm(np.cross(axis, curve.Line().Direction().Coord())) <= _ANGLE)
            points = np.array([curve.Value(u).Coord() for u in (lo, hi)]) - origin
            _require(np.max(np.abs(np.sort(points @ axis) - rings[:, 0])) <= _LENGTH_MM)
            _require(np.max(np.abs(np.linalg.norm(np.cross(points, axis), axis=1)
                                   - rings[:, 1])) <= _LENGTH_MM)
        else:
            _require(curve.GetType() == GeomAbs_Circle)
            circle = curve.Circle()
            delta = circle.Location().Coord() - origin
            _require(np.linalg.norm(np.cross(axis, circle.Axis().Direction().Coord())) <= _ANGLE
                     and np.linalg.norm(np.cross(delta, axis)) <= _LENGTH_MM)
            match = np.max(np.abs(rings - [delta @ axis, circle.Radius()]), axis=1) <= _LENGTH_MM
            _require(match.sum() == 1)
            angles[match] += hi - lo
    _require(lines == (2 if side else 0) and np.max(np.abs(angles - span)) <= _ANGLE)


def _profile(step, geometry):
    """Derive contiguous full cylinders and their oriented disks or shoulders."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Check
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED, TopAbs_SOLID
    from OCP.TopoDS import TopoDS

    _require(geometry["solid_count"] == 1 and geometry["self_intersection_check"] == "passed"
             and 3 <= geometry["face_count"] <= 6 * _MAX_SEGMENTS)
    validate_step_source(step)
    shape = validate_step_shape(read_step(step))
    [solid] = _explore(shape, TopAbs_SOLID, TopoDS.Solid_s, 1)
    faces = list(_explore(solid, TopAbs_FACE, TopoDS.Face_s, geometry["face_count"]))
    _require(len(faces) == geometry["face_count"] and BRepAlgoAPI_Check(solid, True, True).IsValid())
    planes, patches = [], []
    for face in faces:
        surface = BRepAdaptor_Surface(face)
        _require(face.Orientation() in (TopAbs_FORWARD, TopAbs_REVERSED))
        if surface.GetType() == GeomAbs_Plane:
            planes.append((face, surface.Plane()))
            continue
        _require(surface.GetType() == GeomAbs_Cylinder and face.Orientation() == TopAbs_FORWARD)
        cylinder = surface.Cylinder()
        center = np.array(cylinder.Location().Coord())
        direction = np.array(cylinder.Axis().Direction().Coord())
        if not patches:
            origin, axis = center, direction
        _require(np.linalg.norm(np.cross(direction, axis)) <= _ANGLE
                 and np.linalg.norm(np.cross(center - origin, axis)) <= _LENGTH_MM)
        u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
        lo, hi = sorted((center - origin) @ axis + np.array([v0, v1]) * (direction @ axis))
        radius = cylinder.Radius()
        _require(hi - lo > 2 * _LENGTH_MM and radius > 2 * _LENGTH_MM and 0 < u1 - u0 <= math.tau + _ANGLE)
        _boundaries(face, origin, axis, np.array([[lo, radius], [hi, radius]]), span=u1-u0, side=True)
        patches.append((lo, hi, radius, u1 - u0))
    _require(patches)
    segments, spans = [], []
    for lo, hi, radius, span in sorted(patches):
        if segments and np.max(np.abs(np.array(segments[-1]) - [lo, hi, radius])) <= _LENGTH_MM:
            spans[-1] += span
        else:
            if segments:
                _, last, previous = segments[-1]
                _require(abs(lo - last) <= 1e-9 and abs(previous - radius) > 2 * _LENGTH_MM)
            segments.append((lo, hi, radius))
            spans.append(span)
    _require(len(segments) <= _MAX_SEGMENTS and len(planes) == len(segments) + 1
             and np.max(np.abs(np.array(spans) - math.tau)) <= _ANGLE)
    lo, hi, radii = np.asarray(segments).T
    heights = np.r_[lo[0], hi]
    r = np.r_[0., radii, 0.]
    planes.sort(key=lambda pair: (pair[1].Location().Coord() - origin) @ axis)
    for i, (face, plane) in enumerate(planes):
        normal = np.array(plane.Axis().Direction().Coord())
        if face.Orientation() == TopAbs_REVERSED:
            normal *= -1
        _require(np.linalg.norm(normal - np.sign(r[i] - r[i+1]) * axis) <= _ANGLE
                 and abs((plane.Location().Coord() - origin) @ axis - heights[i]) <= _LENGTH_MM)
        rings = np.array([[heights[i], radius] for radius in r[i:i+2] if radius])
        _boundaries(face, origin, axis, rings)

    weights = math.pi * radii**2 * (hi - lo)
    volume = float(weights.sum())
    area = math.tau * (radii @ (hi - lo)) + math.pi * np.abs(np.diff(r**2)).sum()
    center = origin + axis * ((lo + hi) @ weights / (2 * volume))
    _require(abs(geometry["volume_mm3"] / volume - 1) <= _RELATIVE
             and abs(geometry["surface_mm2"] / area - 1) <= _RELATIVE
             and np.linalg.norm(geometry["centroid_mm"] - center) <= _LENGTH_MM)
    return origin, axis, np.asarray(segments), volume


def _rings(vertices, origin, axis, segments):
    """Require a bijection to all vertices of the aligned regular rings."""
    n, remainder = divmod(len(vertices), 2 * len(segments))
    _require(not remainder and 16 <= n <= _MAX_SIDES)
    pitch = math.tau / n
    delta = vertices - origin
    heights = delta @ axis
    offsets = delta - heights[:, None] * axis
    radii = np.linalg.norm(offsets, axis=1)
    _require(np.min(radii) > 0)
    x = offsets[0] / radii[0]
    y = np.cross(axis, x)
    angles = np.arctan2(offsets @ y, offsets @ x)
    bins = np.rint(angles / pitch).astype(int) % n
    unit = np.cos(bins[:, None] * pitch) * x + np.sin(bins[:, None] * pitch) * y
    ring = np.full(len(vertices), -1)
    maximum = 0.
    for i, (lo, hi, radius) in enumerate(segments):
        for k, h in enumerate((lo, hi)):
            match = (np.abs(heights - h) <= _LENGTH_MM) & (np.abs(radii - radius) <= _LENGTH_MM)
            _require(np.all(ring[match] < 0) and match.sum() == n and len(np.unique(bins[match])) == n)
            ring[match] = 2*i + k
            error = np.linalg.norm(delta[match] - h * axis - radius * unit[match], axis=1)
            # STL coordinates are binary32. Bound the error absolutely and
            # relative to the local radius even for parts far from the origin.
            _require(error.max() <= min(_LENGTH_MM, 3 * np.finfo(np.float32).eps * radius))
            maximum = max(maximum, float(error.max()))
    _require(np.all(ring >= 0))
    return n, ring, bins, unit, maximum


def _coverage(triangles, ids, segments, axis, n, ring, bins, unit):
    """Prove every prism strip and every polygonal disk or annulus is covered."""
    # A directed closed shell plus positive planar winding and the verified
    # strip boundaries give winding number one over each disk or annulus.
    # This permits arbitrary valid triangulations of narrow shoulders.
    borders = ring[ids]
    levels = (borders + 1) // 2
    flat = np.ptp(levels, axis=1) == 0
    a, b, c = triangles.transpose(1, 0, 2)
    normals = np.cross(b-a, c-a)
    twice_area = np.linalg.norm(normals, axis=1)
    directions = normals / twice_area[:, None]
    radii = np.r_[0., segments[:, 2], 0.]
    pitch = math.tau / n
    max_area_error = 0.
    for j, change in enumerate(np.diff(radii**2)):
        mask = flat & (levels[:, 0] == j)
        count = n-2 if j in (0, len(segments)) else 2*n
        _require(mask.sum() == count)
        _require(np.max(np.linalg.norm(directions[mask] + np.sign(change) * axis, axis=1)) <= 1e-5)
        expected = n * math.sin(pitch) * abs(change)
        error = abs(float(twice_area[mask].sum()) / expected - 1)
        _require(error <= _RELATIVE)
        max_area_error = max(max_area_error, error)

    # Every nonplanar transition must be one axial strip. Each of its
    # quadrilaterals must contain one triangle per horizontal edge.
    for i, (lo, hi, radius) in enumerate(segments):
        mask = ~flat & (np.min(borders, axis=1) == 2*i) & (np.max(borders, axis=1) == 2*i+1)
        _require(mask.sum() == 2*n)
        indices = ids[mask]
        angular = bins[indices]
        rel = (angular - angular[:, :1]) % n
        start = (angular[:, 0] - (rel == n-1).any(axis=1)) % n
        _require(np.all((angular - start[:, None]) % n <= 1))
        top = (borders[mask] == 2*i+1).sum(axis=1) == 2
        _require(len(np.unique(2 * start + top)) == 2*n)
        horizontal = np.where(top[:, None], borders[mask] == 2*i+1, borders[mask] == 2*i)
        pair = indices[horizontal].reshape(-1, 2)
        outward = unit[pair].sum(axis=1) / (2 * math.cos(pitch / 2))
        _require(np.max(np.linalg.norm(directions[mask] - outward, axis=1)) <= 1e-5)
        expected = 2 * radius * math.sin(pitch / 2) * (hi - lo)
        error = float(np.max(np.abs(twice_area[mask] / expected - 1)))
        _require(error <= 1e-5)
        max_area_error = max(max_area_error, error)
    _require((~flat).sum() == 2*n*len(segments))
    return int(flat.sum()), max_area_error


def check_round_mesh(step: Path, triangles: np.ndarray, geometry: dict, volume: float) -> dict | None:
    """Return a bounded chord-volume proof, or None if any premise fails."""
    try:
        _require(len(triangles) <= 4 * _MAX_SEGMENTS * _MAX_SIDES and math.isfinite(volume) and volume > 0)
        vertices, ids = _ordered_shell(triangles)
        t = vertices[ids]
        bounds = np.r_[vertices.min(axis=0), vertices.max(axis=0)]
        _require(np.max(np.abs(bounds - geometry["bbox_mm"])) <= 0.1)
        a, b, c = (t - t.mean(axis=(0, 1))).transpose(1, 0, 2)
        observed = float(np.einsum("ij,ij->", a, np.cross(b, c)) / 6)
        _require(abs(observed / volume - 1) <= 1e-10)
        origin, axis, segments, analytic = _profile(step, geometry)
        n, ring, bins, unit, error = _rings(vertices, origin, axis, segments)
        planar_count, area_error = _coverage(t, ids, segments, axis, n, ring, bins, unit)
        pitch = math.tau / n
        factor = math.sin(pitch) / pitch
        prism = factor * analytic
        corrected = observed / factor
        reference = geometry["volume_mm3"]
        relative = abs(corrected / reference - 1)
        _require(abs(observed / prism - 1) <= _RELATIVE and relative <= _RELATIVE and relative <= 0.005)
        return {
            "method": "regular_coaxial_prisms", "sides_per_ring": n,
            "axis_origin_mm": origin.tolist(), "axis_direction": axis.tolist(),
            "segments": [{"start_mm": float(lo), "end_mm": float(hi), "radius_mm": float(r)}
                         for lo, hi, r in segments],
            "vertex_count": len(vertices), "max_vertex_error_mm": error,
            "planar_triangles": planar_count, "side_triangles": len(t) - planar_count,
            "max_area_relative": area_error, "analytic_volume_mm3": analytic,
            "expected_prism_volume_mm3": prism, "mesh_volume_mm3": observed,
            "chord_volume_ratio": factor, "corrected_volume_mm3": corrected,
            "raw_volume_relative": abs(observed / reference - 1),
            "corrected_volume_relative": relative, "geometry_equivalence_verified": False,
        }
    except (ArithmeticError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
