"""Bounded, bidirectional surface sampling of already checked millimetre parts.

Coordinates are compared as supplied. No alignment, scaling or feature repair
is attempted. A successful screen cannot rule out changes between samples.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .catia_stl import UnpairedSTLEdges, _check_faces, _indexed_triangles, _ordered_shell
from .step_brep import read_step


_DEFLECTION_MM = 0.01
_MAX_TRIANGLES = 100_000
_MAX_SAMPLES = 4096
_MAX_BATCH_PAIRS = 400_000
_MAX_DISTANCE_PAIRS = 2_000_000
_MAX_CONE_DEGENERACIES = 32


def _pole_edge_uv(face, edge, mesh, nodes, pole_v, surface, *, sphere_point=None, cone_vertex=None):
    """Bind both coincident nodes to the actual degenerate edge of this triangulation."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepTools import BRepTools

    polygon = BRep_Tool.PolygonOnTriangulation_s(edge, mesh, face.Location())
    if (polygon is None or polygon.NbNodes() != 2
            or {polygon.Node(1) - 1, polygon.Node(2) - 1} != set(nodes)):
        raise ValueError("Degenerate STEP pole is not bound to its original mesh edge")
    u1, u2, v1, v2 = BRepTools.UVBounds_s(face, edge)
    uv = [mesh.UVNode(polygon.Node(i)).Coord() for i in (1, 2)]
    if not u1 < u2 or not np.isfinite([u1, u2, v1, v2, pole_v, *uv[0], *uv[1]]).all():
        raise ValueError("Degenerate STEP triangle lacks consistent pole parameters")
    if sphere_point is not None:
        _spherical_seam(face, edge, surface, sphere_point, uv, pole_v)
        return u1, u2

    _, _, low, high = BRepTools.UVBounds_s(face)
    rounding = 8 * math.ulp(min(math.tau, abs(high - low)))
    if (sorted(u for u, _ in uv) == [u1, u2]
            and all(abs(v - pole_v) <= rounding for v in (uv[0][1], uv[1][1], v1, v2))):
        return u1, u2

    # A conical apex has no unique longitude. For discrepancies in a stored
    # endpoint, require exact reevaluation to the analytic apex in 3D for
    # both mesh endpoints and both endpoints of the native UV line.
    stored = _edge_parameters(face, edge)
    apex = surface.Cone().Apex().Coord()
    if pole_v in (v1, v2) and all(
            abs(u - x) <= 2 * math.ulp(x) and v == y
            and surface.Value(u, v).Coord() == apex and surface.Value(x, y).Coord() == apex
            for (u, v), (x, y) in zip(uv, stored, strict=True)):
        return u1, u2

    # At a zero-radius origin the cone's V is signed distance along a
    # generator. Permit one rounded trim endpoint below the apex only if
    # mesh and stored UV agree exactly. Never change a mesh coordinate.
    if (cone_vertex is not None and surface.Cone().RefRadius() == 0.
            and v1 < v2 == pole_v == 0. and uv == stored
            and sorted(u for u, _ in uv) == [u1, u2] and sorted(v for _, v in uv) == [v1, v2]):
        tolerance = BRep_Tool.Tolerance_s(cone_vertex)
        limit = min(tolerance, 2 * min(map(math.ulp, apex)), 1e-12)
        if (math.isfinite(tolerance) and -v1 <= limit and all(
                surface.Value(u, v).Coord() == apex if v == pole_v
                else math.dist(surface.Value(u, v).Coord(), apex) <= limit
                for u, v in uv) and _cone_tip_sides_match(face, mesh, nodes, cone_vertex)):
            return u1, u2
    raise ValueError("Degenerate STEP triangle lacks consistent pole parameters")


def _cone_tip_sides_match(face, mesh, nodes, vertex):
    """Corroborate both pole UVs against the two adjacent trim edges."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepTools import BRepTools
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopoDS import TopoDS

    tips = {int(i) + 1 for i in nodes}
    seen = set()
    edges = TopExp_Explorer(face, TopAbs_EDGE)
    while edges.More():
        side = TopoDS.Edge_s(edges.Current())
        edges.Next()
        if BRep_Tool.Degenerated_s(side):
            continue
        first, last = TopExp.FirstVertex_s(side), TopExp.LastVertex_s(side)
        if not (first.IsSame(vertex) or last.IsSame(vertex)):
            continue
        poly = BRep_Tool.PolygonOnTriangulation_s(side, mesh, face.Location())
        if poly is None or poly.NbNodes() < 2 or first.IsSame(last):
            return False
        tip, far = poly.Node(1), poly.Node(poly.NbNodes())
        if last.IsSame(vertex):
            tip, far = far, tip
        if tip not in tips or tip in seen or far in tips or not 1 <= far <= mesh.NbNodes():
            return False
        u, v = mesh.UVNode(tip).Coord()
        x, y = mesh.UVNode(far).Coord()
        left, right, low, high = BRepTools.UVBounds_s(face, side)
        if not (u == x and v == low and left <= u <= right and right-left <= 2 * math.ulp(u)
                and 0. < y < math.inf and 0. < high < math.inf):
            return False
        seen.add(tip)
    return seen == tips


def _edge_parameters(face, edge):
    from OCP.BRep import BRep_Tool
    from OCP.Geom2d import Geom2d_Line

    line = BRep_Tool.CurveOnSurface_s(edge, face, 0., 0.)
    if not isinstance(line, Geom2d_Line):
        raise ValueError("Degenerate STEP edge lacks linear pole parameters")
    return [line.Value(t).Coord() for t in BRep_Tool.Range_s(edge, face)]


def _spherical_seam(face, edge, surface, point, uv, pole_v):
    """Validate the stored trim of an exactly repeated spherical mesh edge."""
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    vertices = TopExp_Explorer(edge, TopAbs_VERTEX)
    ends = []
    while vertices.More():
        ends.append(TopoDS.Vertex_s(vertices.Current()))
        vertices.Next()
    if len(ends) != 2 or not ends[0].IsSame(ends[1]) or BRep_Tool.Pnt_s(ends[0]).Coord() != tuple(point):
        raise ValueError("Degenerate STEP triangle does not match a unique spherical pole")
    # Some STEP files store both ends of a degenerate line just off the
    # analytic latitude. The vertex's own tolerance bounds the stored trim
    # only. Mesh coincidences and the two covering edges remain exact.
    limit = min(BRep_Tool.Tolerance_s(ends[0]), 1e-5)
    for (u, v), (x, y) in zip(uv, _edge_parameters(face, edge), strict=True):
        if not (u == x and abs(v - y) <= 2 * math.ulp(y)
                and max(abs(pole_v - v), abs(pole_v - y)) * surface.Sphere().Radius() <= limit
                and np.linalg.norm(point - surface.Value(x, y).Coord()) <= limit
                and np.linalg.norm(point - surface.Value(u, v).Coord()) <= limit):
            raise ValueError("Degenerate STEP triangle lacks spherical pole parameters")


def _cone_generator_matches(surface, points, uv, tip):
    """Require a single U reproducing every 3D coordinate on each generator."""
    generators = {}
    for i, (u, v) in uv.items():
        if not tip[i]:
            generators.setdefault(u, []).append((v, tuple(points[i])))
    for u, samples in generators.items():
        # Check only the immediately adjacent representations of the same
        # longitude. Never vary V or fit separate angles for individual nodes.
        if not any(all(surface.Value(x, v).Coord() == p for v, p in samples)
                   for x in (u, math.nextafter(u, -math.inf), math.nextafter(u, math.inf))):
            return False
    return True


def _cone_triangles(face, surface, mesh, points, indices, triangles):
    """Prove both sides of each zero-area cone generator survive in the same mesh."""
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    # Match _check_faces, including distinct collinear nodes. A small area
    # identifies candidates only. Never use it as proof that a row can go.
    a, b = triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    longest_sq = np.maximum(np.sum(a * a, axis=1), np.sum(b * b, axis=1))
    bad = np.linalg.norm(np.cross(a, b), axis=1) <= 1e-12 * longest_sq
    if bad.sum() > _MAX_CONE_DEGENERACIES:
        raise ValueError("STEP conical pole exceeds the degeneracy budget")
    if bad.all() or mesh is None or not mesh.HasUVNodes():
        raise ValueError("Unsupported degenerate STEP cone mesh")

    cone = surface.Cone()
    apex = cone.Apex().Coord()
    v0 = -cone.RefRadius() / math.sin(cone.SemiAngle())
    pole_edges = []
    edges = TopExp_Explorer(face, TopAbs_EDGE)
    while edges.More():
        edge = TopoDS.Edge_s(edges.Current())
        if BRep_Tool.Degenerated_s(edge):
            pole_edges.append(edge)
        edges.Next()
    if len(pole_edges) != 1:
        raise ValueError("STEP cone requires one degenerate apex edge")
    vertices = TopExp_Explorer(pole_edges[0], TopAbs_VERTEX)
    ends = []
    while vertices.More():
        ends.append(TopoDS.Vertex_s(vertices.Current()))
        vertices.Next()
    tip = (points == apex).all(axis=1)
    if (len(ends) != 2 or not ends[0].IsSame(ends[1])
            or BRep_Tool.Pnt_s(ends[0]).Coord() != apex or tip.sum() != 2):
        raise ValueError("STEP cone lacks exact apex geometry")

    rows = indices[bad]
    tip_count = tip[rows].sum(axis=1)
    if (np.count_nonzero(tip_count == 2) != 1 or (tip_count == 0).any()
            or len(np.unique(np.sort(rows, axis=1), axis=0)) != len(rows)
            or (rows == np.roll(rows, -1, axis=1)).any()):
        raise ValueError("Invalid degenerate STEP cone triangles")
    u1, u2 = _pole_edge_uv(face, pole_edges[0], mesh, np.flatnonzero(tip), v0, surface,
                           cone_vertex=ends[0])
    uv = {i: mesh.UVNode(int(i) + 1).Coord() for i in np.unique(rows)}
    transform = face.Location().Transformation()
    if (any(not np.isfinite(p).all() or mesh.Node(int(i) + 1).Transformed(transform).Coord() != tuple(points[i])
            for i, p in uv.items()) or not _cone_generator_matches(surface, points, uv, tip)):
        raise ValueError("STEP cone mesh disagrees with exact surface parameters")

    # The two U values at the apex represent one point. Away from it, a
    # generator has constant U. Collect the farthest V on each affected ray.
    rays = {}
    for row in rows:
        radial = [uv[i] for i in row if not tip[i]]
        u = radial[0][0]
        if (not u1 < u < u2 or any(x != u or v <= v0 for x, v in radial)
                or len(set(radial)) != len(radial)):
            raise ValueError("Unsupported degenerate STEP cone generator")
        rays[u] = max(rays.get(u, v0), max(v for _, v in radial))

    # Use only edges of retained triangles and only exact node identities.
    # One side can be subdivided while its opposite spans the entire ray.
    kept = indices[~bad]
    sides = np.column_stack((kept.ravel(), np.roll(kept, -1, axis=1).ravel()))
    sides = sides[np.isin(sides, list(uv)).all(axis=1)]
    if len(sides) > 6 * len(rows):
        raise ValueError("STEP conical pole exceeds the coverage budget")
    for u, end in rays.items():
        spans = [(v0 if tip[i] else uv[i][1], v0 if tip[j] else uv[j][1]) for i, j in sides
                 if (tip[i] or uv[i][0] == u) and (tip[j] or uv[j][0] == u)]
        for direction in (spans, [(b, a) for a, b in spans]):
            pieces = sorted((a, b) for a, b in direction if a < b)
            if (not pieces or pieces[0][0] != v0 or pieces[-1][1] != end
                    or any(b != c for (_, b), (c, _) in zip(pieces, pieces[1:]))):
                raise ValueError("Degenerate STEP cone lacks two-sided adjacent face coverage")
    return triangles[~bad]


def _face_triangles(face, mesh, points: np.ndarray, indices: np.ndarray) -> np.ndarray:
    """Omit only pole degeneracies already covered twice by the same analytic face."""
    if not np.isfinite(points).all():
        raise ValueError("STEP surface mesh contains a non-finite node")
    triangles = points[indices]
    equal = np.all(triangles == np.roll(triangles, -1, axis=1), axis=2)
    collapsed = equal.any(axis=1)
    if not collapsed.any():
        return triangles

    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Sphere
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    surface = BRepAdaptor_Surface(face)
    if surface.GetType() == GeomAbs_Cone:
        return _cone_triangles(face, surface, mesh, points, indices, triangles)
    remaining = triangles[~collapsed]
    if (not len(remaining) or collapsed.sum() > 2 or np.any(equal.sum(axis=1) > 1)
            or surface.GetType() != GeomAbs_Sphere or not mesh.HasUVNodes()):
        raise ValueError("STEP surface contains an unsupported degenerate triangle")
    poles = {}
    edges = TopExp_Explorer(face, TopAbs_EDGE)
    while edges.More():
        edge = TopoDS.Edge_s(edges.Current())
        if BRep_Tool.Degenerated_s(edge):
            vertices = TopExp_Explorer(edge, TopAbs_VERTEX)
            while vertices.More():
                vertex = TopoDS.Vertex_s(vertices.Current())
                poles[BRep_Tool.Pnt_s(vertex).Coord()] = edge
                vertices.Next()
        edges.Next()
    for row, side in zip(*np.nonzero(equal)):
        pole = triangles[row, side]
        other = triangles[row, (side + 2) % 3]
        nodes = indices[row]
        if len(set(nodes)) != 3 or tuple(pole) not in poles:
            raise ValueError("Degenerate STEP triangle does not match a unique spherical pole")
        edge = poles.pop(tuple(pole))
        u1, v1 = mesh.UVNode(int(nodes[side]) + 1).Coord()
        u2, v2 = mesh.UVNode(int(nodes[(side + 1) % 3]) + 1).Coord()
        if not (np.isfinite([u1, u2, v1, v2]).all() and u1 != u2):
            raise ValueError("Degenerate STEP triangle lacks spherical pole parameters")
        if v1 != v2 or abs(v1) != np.pi / 2:
            _pole_edge_uv(face, edge, mesh, nodes[[side, (side + 1) % 3]], math.copysign(math.pi / 2, v1),
                          surface, sphere_point=pole)
        adjacent = (remaining == pole).all(axis=2).any(axis=1) & (remaining == other).all(axis=2).any(axis=1)
        if np.count_nonzero(adjacent) != 2:
            raise ValueError("Degenerate STEP triangle lacks adjacent face coverage")
        # The triangle is precisely a doubled segment. Both directed sides
        # must survive with reversed node identities in distinct neighbors.
        left, right, common = np.roll(nodes, -int(side))
        kept = indices[~collapsed][adjacent]
        start, end = kept.ravel(), np.roll(kept, -1, axis=1).ravel()
        if (np.count_nonzero((start == left) & (end == common)) != 1
                or np.count_nonzero((start == common) & (end == right)) != 1):
            raise ValueError("Degenerate STEP triangle lacks directed adjacent face coverage")
    return remaining


def _mesh_step(path: Path) -> tuple[np.ndarray, int]:
    shape = read_step(path)
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    if not TopExp_Explorer(shape, TopAbs_SOLID).More() or TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More():
        raise ValueError("Surface screen requires STEP solids without loose faces")
    # Each face needs at least one triangle. Reject impossible budgets before
    # calling the native mesher, then check the actual per-face meshes below.
    faces = TopExp_Explorer(shape, TopAbs_FACE)
    face_count = 0
    while faces.More():
        face_count += 1
        if face_count > _MAX_TRIANGLES:
            raise ValueError("STEP surface face count exceeds the triangle budget")
        faces.Next()
    # The drawing tessellator adapts to overall scale. Use the same absolute
    # deflection on both inputs here so drawing scale cannot hide local changes.
    mesh = BRepMesh_IncrementalMesh(shape, _DEFLECTION_MM, False, 0.2, False)
    if not mesh.IsDone():
        raise ValueError("STEP surface tessellation failed")
    blocks = []
    count = 0
    faces.ReInit()
    while faces.More():
        loc = TopLoc_Location()
        face = TopoDS.Face_s(faces.Current())
        tri = BRep_Tool.Triangulation_s(face, loc)
        if tri is None or not tri.NbTriangles():
            raise ValueError("STEP surface screen encountered an unmeshed face")
        count += tri.NbTriangles()
        if count > _MAX_TRIANGLES or tri.NbNodes() > 3 * tri.NbTriangles():
            raise ValueError("STEP surface tessellation exceeds the triangle or node budget")
        transform = loc.Transformation()
        points = np.array([tri.Node(i + 1).Transformed(transform).Coord() for i in range(tri.NbNodes())])
        indices = np.array([tri.Triangle(i + 1).Get() for i in range(tri.NbTriangles())]) - 1
        if indices.min() < 0 or indices.max() >= len(points):
            raise ValueError("Invalid STEP surface triangle index")
        blocks.append(_face_triangles(face, tri, points, indices))
        faces.Next()
    if not blocks:
        raise ValueError("STEP surface screen found no faces")
    triangles = np.concatenate(blocks)
    try:
        _check_faces(triangles)
    except ValueError as exc:
        raise ValueError("STEP surface mesh contains a degenerate or non-finite triangle") from exc
    return triangles, count - len(triangles)


def _samples(triangles: np.ndarray) -> np.ndarray:
    """Give both vertices and triangle interiors a deterministic share of the budget."""
    vertices = np.unique(triangles.reshape(-1, 3), axis=0)
    centers = triangles.mean(axis=1)

    def select(points, capacity):
        if len(points) <= capacity:
            return points
        return points[np.arange(capacity) * len(points) // capacity]

    first = select(vertices, max(_MAX_SAMPLES // 2, _MAX_SAMPLES - len(centers)))
    return np.concatenate((first, select(centers, _MAX_SAMPLES - len(first))))


def _dot(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.einsum("ij,ij->i", a, b)


def _distances_squared(points: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """One distance per pair. Project onto the face interior or its nearest edge."""
    a, b, c = triangles.transpose(1, 0, 2)
    normal = np.cross(b - a, c - a)
    inside = np.ones(len(triangles), dtype=bool)
    closest = np.full(len(triangles), np.inf)
    for start, end in ((a, b), (b, c), (c, a)):
        edge = end - start
        delta = points - start
        inside &= _dot(np.cross(edge, delta), normal) >= 0
        fraction = np.clip(_dot(edge, delta) / _dot(edge, edge), 0.0, 1.0)
        residual = delta - edge * fraction[:, None]
        closest = np.minimum(closest, _dot(residual, residual))
    plane = _dot(points - a, normal) ** 2 / _dot(normal, normal)
    return np.where(inside, plane, closest)


def _box_tree(triangles: np.ndarray):
    """Balanced binary boxes, splitting each group along its widest center extent."""
    centers = triangles.mean(axis=1)
    leaves = 1 << ((len(centers) - 1) // 16).bit_length()
    width = (len(centers) + leaves - 1) // leaves
    # Repeating the last triangle makes equal leaf sizes without changing minima.
    ids = np.minimum(np.arange(leaves * width), len(centers) - 1)[None, :]
    while len(ids) < leaves:
        groups = centers[ids]
        axes = np.ptp(groups, axis=1).argmax(axis=1)
        coords = np.take_along_axis(groups, axes[:, None, None], axis=2)[:, :, 0]
        order = np.argsort(coords, axis=1, kind="stable")
        ids = np.take_along_axis(ids, order, axis=1).reshape(2 * len(ids), -1)
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    mins, maxs = low[ids].min(axis=1), high[ids].max(axis=1)
    layers = []
    while len(mins) > 1:
        layers.append((mins, maxs))
        mins = np.minimum(mins[::2], mins[1::2])
        maxs = np.maximum(maxs[::2], maxs[1::2])
    return low, high, ids, layers[::-1]


def _directed(source: np.ndarray, target: np.ndarray, limit: float, direction: str) -> dict:
    points = _samples(source)
    low, high, ids, layers = _box_tree(target)
    best = np.full(len(points), np.inf)
    budget = _MAX_DISTANCE_PAIRS
    # A triangle entirely outside the sample's tolerance box cannot pass.
    # Passing distances remain exact for the selected points and target mesh.
    for start in range(0, len(points), 512):
        i = np.arange(start, min(start + 512, len(points)))
        j = np.zeros_like(i)
        for mins, maxs in layers:
            if 2 * len(i) > _MAX_BATCH_PAIRS:
                raise ValueError("Surface comparison exceeds the box search budget")
            i = np.repeat(i, 2)
            j = np.repeat(2 * j, 2)
            j[1::2] += 1
            keep = ((points[i] >= mins[j] - limit) & (points[i] <= maxs[j] + limit)).all(axis=1)
            i, j = i[keep], j[keep]
        if len(i) * ids.shape[1] > _MAX_BATCH_PAIRS:
            raise ValueError("Surface comparison exceeds the candidate budget")
        i, j = np.repeat(i, ids.shape[1]), ids[j].ravel()
        keep = ((points[i] >= low[j] - limit) & (points[i] <= high[j] + limit)).all(axis=1)
        i, j = i[keep], j[keep]
        budget -= len(i)
        if budget < 0:
            raise ValueError("Surface comparison exceeds the distance budget")
        for offset in range(0, len(i), 16384):
            left, right = i[offset:offset + 16384], j[offset:offset + 16384]
            np.minimum.at(best, left, _distances_squared(points[left], target[right]))
    worst = int(np.argmax(best))
    if not np.isfinite(best[worst]) or best[worst] > limit**2:
        raise ValueError(f"Surface sample exceeds {limit:g} mm ({direction}) at {points[worst].tolist()}")
    return {"sample_count": len(points), "max_distance_mm": float(np.sqrt(best[worst]))}


def check_surface_samples(step: Path, reference: Path | np.ndarray) -> dict:
    """Screen a verified STEP against separate STEP or STL geometry in its own frame."""
    is_stl = isinstance(reference, np.ndarray)
    limit = 0.10 if is_stl else 0.04
    evidence = {}
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            if is_stl:
                if reference.ndim != 3 or len(reference) > _MAX_TRIANGLES:
                    raise ValueError("Invalid STL surface or triangle budget exceeded")
                try:
                    _ordered_shell(reference)
                except UnpairedSTLEdges:
                    from .catia_trim_mesh import verify_split_trims

                    evidence["native_trim_check"] = verify_split_trims(step, *_indexed_triangles(reference))
                right = reference.astype(np.float64, copy=False)
                removed_right = 0
            else:
                right, removed_right = _mesh_step(Path(reference))
            left, removed_left = _mesh_step(Path(step))
            forward = _directed(left, right, limit, "step_to_reference")
            reverse = _directed(right, left, limit, "reference_to_step")
    except FloatingPointError as exc:
        raise ValueError("Surface comparison has invalid numeric geometry") from exc
    return {
        **evidence,
        "status": "sampled_match", "geometry_equivalence_verified": False,
        "method": "bidirectional_point_to_triangle", "reference_kind": "stl" if is_stl else "step",
        "step_deflection_mm": _DEFLECTION_MM, "limit_mm": limit,
        "omitted_pole_triangles": {"step": removed_left, "reference": removed_right},
        "step_to_reference": forward, "reference_to_step": reverse,
        "max_distance_mm": max(forward["max_distance_mm"], reverse["max_distance_mm"]),
    }
