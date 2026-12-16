"""Bounded, bidirectional screen for an independently exported CGR-linked solid."""

from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from . import catia_surface as sampling
from .catia_cgr import _MAX_TRIANGLES as _MAX_CGR
from .catia_rolling_ball import _FIT_MM
from .catia_stl import _MAX_SEGMENT_TRIANGLES as _MAX_STEP, _check_faces
from .catia_topology import require, xyz


_LIMIT_MM = .04


def _tip_sources(graph, arrays, surfaces, evidence):
    result = {}
    require(len(evidence["jets"]) <= 64)
    for f, rec in evidence["jets"].items():
        if not rec["variable"]:
            continue
        face = graph["faces"][f]
        require(rec["tag"] == face["tag"] and face["index"] == f)
        a, b, c, d = rec["corners"]
        loop, = face["outward_loops"]
        require(a == c and len({a, b, d}) == 3 and {a, b, d} == {i for i, _, _ in loop})
        point = tuple(graph["vertices"][a]["xyz"])
        require(point == tuple(arrays["points"][a]) and point not in result)
        value = surfaces[f]
        require(value["kind"] == "nurbs" and value["poles"]["kind"] == "polynomial")
        require(value["u_degree"] == value["v_degree"] == 10)
        require(not value["u_periodic"] and not value["v_periodic"])
        for k in ("u", "v"):
            knots = value[k + "_knots"]
            require([knots[0], knots[-1]] == rec[k + "_domain"])
        result[point] = value
    return result


def _cap_bound(surface, source, point, uv, stored):
    """Bound the entire pole trim using the first Bezier span's control hull."""
    s = surface.BSpline()
    require(not (s.IsURational() or s.IsVRational() or s.IsUPeriodic() or s.IsVPeriodic()))
    require(s.UDegree() == s.VDegree() == 10 and s.NbVPoles() == 11 and s.NbVKnots() == 2)
    rows = source["poles"]["rows"]
    require(s.NbUPoles() == len(rows) <= 161 and all(len(row) == 11 for row in rows))
    for i, row in enumerate(rows, 1):
        for j, p in enumerate(row, 1):
            require(s.Pole(i, j).Coord() == tuple(xyz(p)))
    for key in ("U", "V"):
        knots = []
        for i in range(1, getattr(s, "Nb"+key+"Knots")() + 1):
            knots.extend([getattr(s, key+"Knot")(i)] * getattr(s, key+"Multiplicity")(i))
        require(knots == source[key.lower()+"_knots"])
    require(s.UMultiplicity(1) == 11 and s.UMultiplicity(2) >= 10)
    require(s.VMultiplicity(1) == s.VMultiplicity(2) == 11)
    u0, u1 = s.UKnot(1), s.UKnot(2)
    v0, v1 = s.VKnot(1), s.VKnot(2)
    eps = 8 * math.ulp(max(u1-u0, v1-v0))
    require(np.isfinite(uv).all() and np.isfinite(stored).all() and np.max(abs(uv-stored)) <= eps)
    require(u0 <= min(uv[:, 0]) and v0 <= min(uv[:, 1]) < max(uv[:, 1]) <= v1)
    # Subdivide in U beyond the furthest endpoint. The linear pole edge
    # cannot leave this strip. Its V extent is covered in full.
    t = (max(uv[:, 0]) + 2*eps - u0) / (u1-u0)
    require(0 < t < 1)
    block = np.array([[s.Pole(i, j).Coord() for j in range(1, 12)] for i in range(1, 12)]) - point
    require(np.max(np.linalg.norm(block[0] - block[0, 0], axis=1)) <= _FIT_MM)
    left = []
    while len(block):
        left.append(block[0])
        block = (1-t)*block[:-1] + t*block[1:]
    return float(np.linalg.norm(left, axis=2).max())


def _jet_pole(face, mesh, surface, points, indices, equal, sources):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_VERTEX
    from OCP.TopoDS import TopoDS

    # Exactly one doubled segment. Two distinct adjacent retained triangles
    # must still cover both of its sides with the opposite node directions.
    (row,), (side,) = np.nonzero(equal)
    left, right, common = np.roll(indices[row], -int(side))
    require(len({left, right, common}) == 3 and mesh.HasUVNodes() and np.isfinite(points).all())
    point = points[left]
    require(tuple(point) in sources and np.count_nonzero(np.all(points == point, axis=1)) == 2)
    kept = indices[~equal.any(axis=1)]
    adjacent = kept[(points[kept] == point).all(2).any(1) & (points[kept] == points[common]).all(2).any(1)]
    require(len(adjacent) == 2)
    for a, b in ((left, common), (common, right)):
        require(np.count_nonzero((adjacent == a) & (np.roll(adjacent, -1, axis=1) == b)) == 1)
    edge, = [e for e in _explore(face, TopAbs_EDGE, TopoDS.Edge_s) if BRep_Tool.Degenerated_s(e)]
    a, b = _explore(edge, TopAbs_VERTEX, TopoDS.Vertex_s)
    require(a.IsSame(b) and BRep_Tool.Pnt_s(a).Coord() == tuple(point))
    poly = BRep_Tool.PolygonOnTriangulation_s(edge, mesh, face.Location())
    require(poly is not None and poly.NbNodes() == 2 and {poly.Node(1)-1, poly.Node(2)-1} == {left, right})
    transform = face.Location().Transformation()
    for j in (left, right, common):
        require(mesh.Node(int(j)+1).Transformed(transform).Coord() == tuple(points[j]))
    require(surface.Value(*mesh.UVNode(int(common)+1).Coord()).Coord() == tuple(points[common]))
    uv = np.array([mesh.UVNode(poly.Node(i)).Coord() for i in (1, 2)])
    stored = np.array(sampling._edge_parameters(face, edge))
    source = sources.pop(tuple(point))
    bound = _cap_bound(surface, source, point, uv, stored)
    tol = min(2e-5, BRep_Tool.Tolerance_s(a))
    v = source["v_knots"]
    require(bound + 1e-10 <= tol and np.max(abs(np.sort(uv[:, 1]) - [v[0], v[-1]])) <= tol)
    require(all(np.linalg.norm(point - surface.Value(*p).Coord()) <= tol for p in np.vstack([uv, stored])))
    return points[kept], bound


def _explore(shape, kind, cast):
    from OCP.TopExp import TopExp_Explorer

    items = TopExp_Explorer(shape, kind)
    while items.More():
        yield cast(items.Current())
        items.Next()


def _step_parts(step, graph, sources, stats):
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.GeomAbs import GeomAbs_BSplineSurface
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    shape = sampling.read_step(step)
    require(TopExp_Explorer(shape, TopAbs_SOLID).More() and not TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More())
    require(0 < len(graph["faces"]) <= sampling._MAX_TRIANGLES)
    require(sum(1 for _ in _explore(shape, TopAbs_FACE, TopoDS.Face_s)) == len(graph["faces"]))
    require(BRepMesh_IncrementalMesh(shape, sampling._DEFLECTION_MM, False, .2, False).IsDone())
    for face in _explore(shape, TopAbs_FACE, TopoDS.Face_s):
        loc = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, loc)
        require(mesh is not None and 0 < mesh.NbTriangles() <= sampling._MAX_TRIANGLES)
        stats["step_triangles"] += mesh.NbTriangles()
        require(stats["step_triangles"] <= _MAX_STEP and 0 < mesh.NbNodes() <= 3*mesh.NbTriangles())
        transform = loc.Transformation()
        pts = np.array([mesh.Node(i+1).Transformed(transform).Coord() for i in range(mesh.NbNodes())])
        ix = np.array([mesh.Triangle(i+1).Get() for i in range(mesh.NbTriangles())]) - 1
        require(ix.min() >= 0 and ix.max() < len(pts))
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_BSplineSurface:
            equal = np.all(pts[ix] == pts[np.roll(ix, -1, axis=1)], axis=2)
            if equal.any():
                part, bound = _jet_pole(face, mesh, surface, pts, ix, equal, sources)
                stats["jet_pole_count"] += 1
                stats["max_cap_bound_mm"] = max(stats["max_cap_bound_mm"], bound)
                yield part
                continue
        part = sampling._face_triangles(face, mesh, pts, ix)
        stats["analytic_pole_count"] += len(ix) - len(part)
        yield part
    require(not sources)


def _native_parts(graph, arrays):
    points, ix = arrays["xyz"], arrays["triangles"]
    require(0 < len(ix) == graph["display_triangle_count"] <= _MAX_CGR)
    require(ix.shape == (len(ix), 3) and np.issubdtype(ix.dtype, np.integer))
    require(points.shape == (len(points), 3) and 0 < len(points) <= 3*len(ix))
    require(ix.min() >= 0 and ix.max() < len(points) and np.isfinite(points).all())
    for start in range(0, len(ix), sampling._MAX_TRIANGLES):
        yield points[ix[start:start+sampling._MAX_TRIANGLES]].astype(float, copy=False)


def _stage(parts, directory, prefix):
    """Keep triangle order across bounded blocks. Never skip a face or a block."""
    paths, pending, count = [], [], 0

    def flush():
        path = directory / f"{prefix}-{len(paths)}.npy"
        np.save(path, np.concatenate(pending), allow_pickle=False)
        paths.append((path, count))
        pending.clear()

    for part in parts:
        require(0 < len(part) <= sampling._MAX_TRIANGLES)
        _check_faces(part)
        if len(part) + count > sampling._MAX_TRIANGLES:
            flush()
            count = 0
        pending.append(part)
        count += len(part)
    require(count > 0)
    flush()
    return paths


def _samples(paths):
    """Exactly the global sampling order of catia_surface._samples, across blocks."""
    vertices = np.empty((0, 3))
    for path, _ in paths:
        unique = np.unique(np.load(path, allow_pickle=False).reshape(-1, 3), axis=0)
        require(len(vertices) + len(unique) <= 3 * sampling._MAX_TRIANGLES)
        vertices = np.unique(np.vstack([vertices, unique]), axis=0)
    total = sum(n for _, n in paths)
    limit = sampling._MAX_SAMPLES
    n = min(len(vertices), max(limit//2, limit-total))
    first = vertices[np.arange(n)*len(vertices)//n]
    n = min(total, limit-len(first))
    ids = np.arange(n)*total//n
    centers, pos = [], 0
    for path, count in paths:
        selected = ids[(ids >= pos) & (ids < pos + count)] - pos
        centers.append(np.load(path, allow_pickle=False)[selected].mean(1))
        pos += count
    return np.concatenate([first, *centers])


def _directed(source, target):
    """All target blocks share the same minimum distances and evaluation budget."""
    points = _samples(source)
    best = np.full(len(points), np.inf)
    budget = sampling._MAX_DISTANCE_PAIRS
    for path, _ in target:
        triangles = np.load(path, allow_pickle=False)
        low, high, ids, layers = sampling._box_tree(triangles)
        for start in range(0, len(points), 512):
            i = np.arange(start, min(start+512, len(points)))
            j = np.zeros_like(i)
            for mins, maxs in layers:
                require(2*len(i) <= sampling._MAX_BATCH_PAIRS)
                i = np.repeat(i, 2)
                j = np.repeat(2*j, 2)
                j[1::2] += 1
                keep = ((points[i] >= mins[j]-_LIMIT_MM) & (points[i] <= maxs[j]+_LIMIT_MM)).all(1)
                i, j = i[keep], j[keep]
            require(len(i)*ids.shape[1] <= sampling._MAX_BATCH_PAIRS)
            i, j = np.repeat(i, ids.shape[1]), ids[j].ravel()
            keep = ((points[i] >= low[j]-_LIMIT_MM) & (points[i] <= high[j]+_LIMIT_MM)).all(1)
            i, j = i[keep], j[keep]
            budget -= len(i)
            require(budget >= 0)
            for offset in range(0, len(i), 16384):
                a, b = i[offset:offset+16384], j[offset:offset+16384]
                np.minimum.at(best, a, sampling._distances_squared(points[a], triangles[b]))
    if not np.isfinite(best).all() or best.max() > _LIMIT_MM**2:
        raise ValueError("CGR/STEP surface sample outside the 0.04 mm limit")
    return dict(sample_count=len(points), max_distance_mm=float(np.sqrt(best.max())),
                distance_pairs=sampling._MAX_DISTANCE_PAIRS-budget)


def screen_cgr_step(step: Path, graph: dict, arrays: dict, surfaces: dict, evidence: dict) -> dict:
    """Check an already exported solid against its native CGR in the original frame."""
    stats = dict(step_triangles=0, analytic_pole_count=0, jet_pole_count=0, max_cap_bound_mm=0.)
    try:
        with TemporaryDirectory(dir=step.parent, prefix=".cgr-") as folder, np.errstate(
                over="raise", invalid="raise", divide="raise"):
            sources = _tip_sources(graph, arrays, surfaces, evidence)
            right = _stage(_native_parts(graph, arrays), Path(folder), "cgr")
            left = _stage(_step_parts(step, graph, sources, stats), Path(folder), "step")
            forward, reverse = _directed(left, right), _directed(right, left)
    except (ArithmeticError, AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError) as exc:
        raise ValueError("Invalid CGR/STEP screening data") from exc
    return dict(status="sampled_match", method="bidirectional_point_to_triangle", reference_kind="native_cgr",
                geometry_equivalence_verified=False, step_deflection_mm=sampling._DEFLECTION_MM, limit_mm=_LIMIT_MM,
                cgr_triangles=sum(n for _, n in right), step_blocks=len(left), cgr_blocks=len(right), **stats,
                step_to_cgr=forward, cgr_to_step=reverse,
                max_distance_mm=max(forward["max_distance_mm"], reverse["max_distance_mm"]))
