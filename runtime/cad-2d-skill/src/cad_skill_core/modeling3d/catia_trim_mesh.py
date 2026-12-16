"""Recognize separate samples of the same analytic STEP trim in two STL faces.

Only a plane and a cylinder sharing one native ellipse are supported. No STL
coordinate is moved. Raw vertices from both exports still enter the pose fit,
the volume check and the independent bidirectional surface comparison.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .catia_stl import _fit_indexed, _indexed_triangles

_ON_SURFACE_MM = 2e-5
_MAX_CHORD_SPLIT_MM = 0.001


def _require(condition):
    if not condition:
        raise ValueError("STL open seam is not proven by a shared native elliptic trim")


def _cycles(ids, size):
    # Preserve the direction and third vertex of each incident triangle.
    p, q, r = (np.roll(ids, -i, axis=1).ravel() for i in range(3))
    codes = p * size + q
    _require(len(np.unique(codes)) == len(codes))
    selected = np.flatnonzero(~np.isin(q * size + p, codes))
    _require(4 <= len(selected) <= 512)
    links = {p[i]: q[i] for i in selected}
    other = {p[i]: r[i] for i in selected}
    _require(len(links) == len(selected) and set(links.values()) == links.keys())
    while links:
        start = current = next(iter(links))
        path = []
        while current in links:
            path.append(current)
            current = links.pop(current)
        _require(current == start and len(path) >= 4 and len(path) % 2 == 0)
        yield np.array(path), other


def _ellipses(step):
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Ellipse, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_FORWARD
    from OCP.TopExp import TopExp
    from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
    from OCP.TopoDS import TopoDS

    from .step_brep import read_step

    shape = read_step(step)
    table = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, table)
    _require(table.Extent() <= 15000)
    found = []
    for index in range(1, table.Extent() + 1):
        faces = table.FindFromIndex(index)
        if faces.Size() != 2:
            continue
        curve = BRepAdaptor_Curve(TopoDS.Edge_s(table.FindKey(index)))
        if curve.GetType() != GeomAbs_Ellipse:
            continue
        lo, hi = curve.FirstParameter(), curve.LastParameter()
        if not 0 < hi - lo < math.pi:
            continue
        planes, cylinders = [], []
        for raw in faces:
            face = TopoDS.Face_s(raw)
            sign = 1 if face.Orientation() == TopAbs_FORWARD else -1
            surface = BRepAdaptor_Surface(face)
            if surface.GetType() == GeomAbs_Cylinder:
                cylinders.append((surface.Cylinder(), sign))
            if surface.GetType() == GeomAbs_Plane:
                planes.append((surface.Plane(), sign))
        if len(planes) == len(cylinders) == 1:
            found.append((index, curve.Ellipse(), lo, hi, *planes[0], *cylinders[0]))
            _require(len(found) <= 256)
    return found


def _prove_arc(record, vertices, cycle, other):
    key, ellipse, low, high, plane, plane_sign, cylinder, cyl_sign = record
    center = np.array(ellipse.Location().Coord())
    x = np.array(ellipse.XAxis().Direction().Coord()) * ellipse.MajorRadius()
    y = np.array(ellipse.YAxis().Direction().Coord()) * ellipse.MinorRadius()
    pts = vertices[cycle]
    angles = np.arctan2((pts - center) @ y / (y @ y), (pts - center) @ x / (x @ x))
    angles += math.tau * np.round(((low + high) / 2 - angles) / math.tau)
    on_curve = center + np.cos(angles[:, None]) * x + np.sin(angles[:, None]) * y
    deviation = float(np.max(np.linalg.norm(pts - on_curve, axis=1)))
    if deviation > _ON_SURFACE_MM or min(angles) < low - 1e-6 or max(angles) > high + 1e-6:
        return None
    _require(min(abs(min(angles) - low), abs(max(angles) - high)) <= 1e-6)
    # The two paths must cover the same sub-arc with opposite orientations,
    # the same two end vertices and no jumps, subdivisions or extra faces.
    order = np.roll(np.arange(len(cycle)), -np.argmin(angles))
    mid = len(cycle) // 2
    _require(np.all(np.diff(angles[order[:mid+1]]) > 0) and np.all(np.diff(angles[order[mid:]]) < 0))
    path = cycle[order]
    first, second = path[1:mid], path[:mid:-1]
    split = np.linalg.norm(vertices[first] - vertices[second], axis=1)
    lengths = np.linalg.norm(np.roll(pts, -1, axis=0) - pts, axis=1)
    _require(max(split) <= min(_MAX_CHORD_SPLIT_MM, 1e-3 * min(lengths)))

    base = np.array(plane.Location().Coord())
    normal = np.array(plane.Axis().Direction().Coord()) * plane_sign
    axis = np.array(cylinder.Axis().Direction().Coord())
    origin = np.array(cylinder.Location().Coord())
    sides = []
    for start, end in zip(path, np.roll(path, -1)):
        triangle = vertices[[start, end, other[start]]]
        a, b, c = triangle
        direction = np.cross(b - a, c - a)
        direction /= np.linalg.norm(direction)
        p_dist = np.abs((triangle - base) @ normal)
        radial = triangle - origin - ((triangle - origin) @ axis)[:, None] * axis
        r_dist = abs(np.linalg.norm(radial, axis=1) - cylinder.Radius())
        _require(max(p_dist[:2]) <= _ON_SURFACE_MM and max(r_dist[:2]) <= _ON_SURFACE_MM)
        if max(p_dist) <= _ON_SURFACE_MM:
            _require(direction @ normal > 0.9999)
            sides.append("plane")
        else:
            _require(max(r_dist) <= _ON_SURFACE_MM and p_dist[2] > 10 * _ON_SURFACE_MM)
            _require(cyl_sign * direction @ radial.mean(axis=0) > 0.98 * cylinder.Radius())
            sides.append("cylinder")
    left, right = set(sides[:mid]), set(sides[mid:])
    _require(len(left) == len(right) == 1 and left != right)
    return first, second, {
        "edge_index": key, "half_edges": len(cycle), "max_split_mm": float(max(split)),
        "max_curve_residual_mm": deviation,
    }


def split_trim_topology(step: Path, vertices, ids) -> tuple[np.ndarray, dict]:
    """Verify all unpaired edges against one unique analytic trim per directed cycle."""
    ellipses = _ellipses(step)
    reports = []
    same_vertex = np.arange(len(vertices))
    for cycle, other in _cycles(ids, len(vertices)):
        candidates = [_prove_arc(e, vertices, cycle, other) for e in ellipses]
        candidates = [c for c in candidates if c is not None]
        _require(len(candidates) == 1)
        first, second, evidence = candidates[0]
        reports.append(evidence)
        same_vertex[first] = second
    _require(len({r["edge_index"] for r in reports}) == len(reports))
    # Connectivity check only. Never use the equivalence classes to change
    # coordinates, area, volume, pose or any sampled distance.
    pairs = same_vertex[ids]
    ordered = np.sort(pairs, axis=1)
    _require(np.all(np.diff(ordered, axis=1) > 0) and len(np.unique(ordered, axis=0)) == len(ids))
    a, b = pairs.ravel(), np.roll(pairs, -1, axis=1).ravel()
    codes = np.sort(a * len(vertices) + b)
    _require(np.all(np.diff(codes) > 0) and np.array_equal(codes, np.sort(b * len(vertices) + a)))
    return pairs, {"method": "native_plane_cylinder_trim", "coordinates_modified": False, "trims": reports}


def verify_split_trims(step: Path, vertices, ids) -> dict:
    return split_trim_topology(step, vertices, ids)[1]


def fit_split_trims(step: Path, local, assembled, tolerance: float) -> dict:
    """Require identical ordered sampling and independently verify both raw exports."""
    source, source_ids = _indexed_triangles(local)
    target, target_ids = _indexed_triangles(assembled)
    _require(0 < tolerance <= 1e-4)
    fit = _fit_indexed(source, source_ids, target, target_ids, tolerance)
    matrix = np.asarray(fit["world_transform_4x4"])
    restored = (target - matrix[:3, 3]) @ matrix[:3, :3]
    fit["local_trim_check"] = verify_split_trims(step, source, source_ids)
    fit["assembly_trim_check"] = verify_split_trims(step, restored, target_ids)
    _same_trims(fit["local_trim_check"], fit["assembly_trim_check"])
    return fit


def _same_trims(first: dict, second: dict) -> None:
    def identities(proof):
        return [(t["edge_index"], t["half_edges"]) for t in proof["trims"]]

    _require(identities(first) == identities(second))


def verify_placed_trims(step: Path, target, placement: dict) -> dict:
    """Recheck against the selected native transform, independently of the mesh fit."""
    _require(placement["evidence"] == "native_prdbagrep_and_stl")
    matrix = np.asarray(placement["native_world_transform_4x4"])
    vertices, ids = _indexed_triangles(target)
    proof = verify_split_trims(step, (vertices - matrix[:3, 3]) @ matrix[:3, :3], ids)
    _same_trims(placement["local_trim_check"], proof)
    return proof
