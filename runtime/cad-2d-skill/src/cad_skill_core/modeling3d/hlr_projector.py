"""General 3D-to-2D Hidden-Line Removal (HLR) & Section Projector.

Projects arbitrary external 3D models (`.step`, `.stl`, `.glb`) or `SolidMesh3D` instances into
GB/T first-angle 2D orthographic multi-views (`front`, `top`, `left`) with:
- Exact ray-triangle occlusion Hidden-Line Removal (`OUTLINE` visible contours + `HIDDEN` occluded edges),
- Circular loop recognition (`CircularEntity`) so `⌀` diameter dimensions bind natively,
- Optional full / half cutting-plane section views (`section_mode="full"|"half"`) with closed `HATCH` (`ANSI31`).
"""

from __future__ import annotations

from collections import defaultdict
from math import acos, ceil, cos, hypot, isclose, pi, radians
from pathlib import Path
import struct
from typing import Any, Literal, NamedTuple

import ezdxf
import numpy as np

from cad_skill_core.geometry.entities import CircularEntity, DrawingEntity, HatchEntity, LineEntity
from cad_skill_core.layout import LayoutOverflowError, plan_layout
from cad_skill_core.schema import DrawingSpec
from cad_skill_core.standards import load_standard

from .exporters import _apply_world_matrix_to_tris, read_assembly_glb_parts, read_assembly_step_parts
from .mesh_kernel import SolidMesh3D, _ear_clip_ring, _signed_area_2d

_DXF3D_INSUNITS_TO_MM: dict[int, float] = {
    0: 1.0,
    1: 25.4,
    2: 304.8,
    4: 1.0,
    5: 10.0,
    6: 1000.0,
    13: 0.001,
    14: 100.0,
}


def _sanitize_non_degenerate_faces(
    verts: np.ndarray, faces: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Filter out zero-area / repeated-index triangles and compute NaN-free unit normals."""
    if verts.size > 0 and not np.all(np.isfinite(verts)):
        raise ValueError("3D mesh contains non-finite (NaN or Inf) vertex coordinates")
    if verts.shape[0] == 0 or faces.shape[0] == 0:
        return np.zeros((0, 3), dtype=np.int32), np.zeros((0, 3), dtype=np.float64)
    f_arr = np.asarray(faces, dtype=np.int32)
    idx_ok = (
        (f_arr[:, 0] != f_arr[:, 1])
        & (f_arr[:, 1] != f_arr[:, 2])
        & (f_arr[:, 2] != f_arr[:, 0])
        & (f_arr[:, 0] >= 0)
        & (f_arr[:, 1] >= 0)
        & (f_arr[:, 2] >= 0)
        & (f_arr[:, 0] < verts.shape[0])
        & (f_arr[:, 1] < verts.shape[0])
        & (f_arr[:, 2] < verts.shape[0])
    )
    f_cand = f_arr[idx_ok]
    if f_cand.shape[0] == 0:
        return np.zeros((0, 3), dtype=np.int32), np.zeros((0, 3), dtype=np.float64)
    v0 = verts[f_cand[:, 0]]
    v1 = verts[f_cand[:, 1]]
    v2 = verts[f_cand[:, 2]]
    cross = np.cross(v1 - v0, v2 - v0)
    norms = np.linalg.norm(cross, axis=1)
    area_ok = np.isfinite(norms) & (norms > 1e-12)
    f_valid = f_cand[area_ok]
    if f_valid.shape[0] == 0:
        return np.zeros((0, 3), dtype=np.int32), np.zeros((0, 3), dtype=np.float64)
    fnorms = cross[area_ok] / norms[area_ok, None]
    return f_valid, fnorms


def extract_3d_mesh_from_dxf(
    doc_or_path: Path | str | ezdxf.document.Drawing,
    *,
    max_insert_depth: int = 8,
) -> SolidMesh3D:
    """Extract a world-space `SolidMesh3D` from a 3D DXF, expanding nested `INSERT`/`MINSERT` transforms."""
    doc = (
        doc_or_path
        if isinstance(doc_or_path, ezdxf.document.Drawing)
        else ezdxf.readfile(Path(doc_or_path).expanduser().resolve(strict=True))
    )
    try:
        insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    except Exception:
        insunits = 0
    unit_scale = _DXF3D_INSUNITS_TO_MM.get(insunits, 1.0)
    root_mat = np.diag([unit_scale, unit_scale, unit_scale, 1.0]).astype(np.float64)

    tri_blocks: list[np.ndarray] = []
    skip_layers = {"FRAME", "BORDER", "DEFPOINTS"}

    def _collect_container(entities: Any, world_mat: np.ndarray, depth: int, ancestors: frozenset[str]) -> None:
        for ent in entities:
            if not getattr(ent, "is_alive", True):
                continue
            lay = str(ent.dxf.get("layer", "0") or "0").strip().upper()
            if lay in skip_layers:
                continue
            dt = ent.dxftype()
            if dt == "MESH":
                v_list = [tuple(float(c) for c in v) for v in ent.vertices]
                if len(v_list) < 3:
                    continue
                v_np = np.asarray(v_list, dtype=np.float64)
                local_tris: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
                for face in ent.faces:
                    f_idx = [int(k) for k in face]
                    if len(f_idx) >= 3:
                        p0 = v_np[f_idx[0]]
                        for k in range(1, len(f_idx) - 1):
                            local_tris.append((p0, v_np[f_idx[k]], v_np[f_idx[k + 1]]))
                if local_tris:
                    tw, _ = _apply_world_matrix_to_tris(np.asarray(local_tris, dtype=np.float64), world_mat)
                    tri_blocks.append(tw)
            elif dt == "3DFACE":
                v0 = np.asarray(tuple(ent.dxf.vtx0), dtype=np.float64)
                v1 = np.asarray(tuple(ent.dxf.vtx1), dtype=np.float64)
                v2 = np.asarray(tuple(ent.dxf.vtx2), dtype=np.float64)
                v3 = np.asarray(tuple(ent.dxf.get("vtx3", ent.dxf.vtx2)), dtype=np.float64)
                f_tris = [(v0, v1, v2)]
                if float(np.linalg.norm(v3 - v2)) > 1e-9 and float(np.linalg.norm(v3 - v0)) > 1e-9:
                    f_tris.append((v0, v2, v3))
                tw, _ = _apply_world_matrix_to_tris(np.asarray(f_tris, dtype=np.float64), world_mat)
                tri_blocks.append(tw)
            elif dt == "POLYLINE" and (getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False)):
                try:
                    _collect_container(list(ent.virtual_entities()), world_mat, depth, ancestors)
                except Exception:
                    pass
            elif dt == "INSERT":
                if depth >= max_insert_depth:
                    continue
                bname = str(ent.dxf.get("name", "") or "").strip()
                b_upper = bname.upper()
                if not bname or b_upper in ancestors or bname not in doc.blocks:
                    continue
                if any(kw in b_upper for kw in ("TITLEBLOCK", "TITLE_BLOCK", "COUNTERSIGN")):
                    continue
                blk_def = doc.blocks.get(bname)
                is_minsert = int(getattr(ent, "mcount", 1) or 1) > 1
                sub_inserts = list(ent.multi_insert()) if is_minsert else [ent]
                for sub_ins in sub_inserts:
                    m_col = np.asarray(list(sub_ins.matrix44()), dtype=np.float64).reshape(4, 4).T
                    _collect_container(blk_def, world_mat @ m_col, depth + 1, ancestors | {b_upper})

    _collect_container(doc.modelspace(), root_mat, 0, frozenset())
    if not tri_blocks:
        raise ValueError("3D DXF contains no MESH, 3DFACE, or nested INSERT mesh geometry")
    return _weld_triangles_to_mesh(np.vstack(tri_blocks))


def load_3d_mesh_from_file(path: Path | str) -> SolidMesh3D:
    """Load an external `.step`/`.stp`, `.stl`, `.glb`, or 3D `.dxf` file into a welded `SolidMesh3D`."""
    p = Path(path).expanduser().resolve(strict=True)
    ext = p.suffix.lower()

    if ext in {".step", ".stp"}:
        from .step_integrity import StepIntegrityError, validate_step_source

        validate_step_source(p)
        parts = read_assembly_step_parts(p)
        if parts:
            if any(t.shape[0] == 0 for t, _ in parts.values()):
                raise StepIntegrityError("STEP contains a component without geometry")
            return _weld_triangles_to_mesh(np.vstack([t for t, _ in parts.values()]))
        from .step_hlr import _extract_analytic_step_fallback_mesh

        try:
            return _extract_analytic_step_fallback_mesh(p)
        except StepIntegrityError:
            raise
        except ValueError as exc:
            raise ValueError(
                f"STEP file '{p.name}' contains empty or unsupported geometry. "
                "Install the step-hlr extra to project analytic STEP files."
            ) from exc

    if ext == ".stl":
        return _load_stl_file(p)

    if ext == ".glb":
        parts = read_assembly_glb_parts(p)
        if not parts:
            raise ValueError(f"GLB file '{p.name}' contains empty geometry (no mesh parts found)")
        tri_arrays = [t for t, _ in parts.values() if t.shape[0] > 0]
        if not tri_arrays:
            raise ValueError(f"GLB file '{p.name}' contains empty geometry (0 triangles)")
        all_tris = np.vstack(tri_arrays)
        return _weld_triangles_to_mesh(all_tris)

    if ext == ".dxf":
        return extract_3d_mesh_from_dxf(p)

    raise ValueError(f"unsupported 3D model format for HLR projection: {p.suffix!r} (expected .step, .stp, .stl, .glb, .dxf)")


def _load_stl_file(path: Path) -> SolidMesh3D:
    raw = path.read_bytes()
    if len(raw) >= 84:
        tri_cnt = struct.unpack_from("<I", raw, 80)[0]
        if 84 + tri_cnt * 50 == len(raw) and tri_cnt > 0:
            dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
            recs = np.frombuffer(raw, dtype=dt, count=tri_cnt, offset=84)
            return _weld_triangles_to_mesh(recs["v"].astype(np.float64))
    # ASCII STL fallback
    verts_list: list[tuple[float, float, float]] = []
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        tok = line.strip().split()
        if len(tok) == 4 and tok[0].lower() == "vertex":
            verts_list.append((float(tok[1]), float(tok[2]), float(tok[3])))
    if len(verts_list) < 3 or len(verts_list) % 3 != 0:
        raise ValueError(f"invalid or empty STL file: {path}")
    tris = np.asarray(verts_list, dtype=np.float64).reshape(-1, 3, 3)
    return _weld_triangles_to_mesh(tris)


def _weld_triangles_to_mesh(tris: np.ndarray) -> SolidMesh3D:
    if tris.size == 0:
        raise ValueError("cannot build 3D mesh from empty triangle array")
    if not np.all(np.isfinite(tris)):
        raise ValueError("3D triangle array contains NaN or Inf coordinates")
    flat = tris.reshape(-1, 3)
    quant = np.round(flat * 10000.0).astype(np.int64)
    _, first_idx, inv = np.unique(quant, axis=0, return_index=True, return_inverse=True)
    verts = flat[first_idx]
    raw_faces = inv.reshape(-1, 3).astype(np.int32)
    faces, _ = _sanitize_non_degenerate_faces(verts, raw_faces)
    if faces.shape[0] == 0:
        raise ValueError("3D mesh contains only degenerate zero-area triangles")
    used_v = np.unique(faces.ravel())
    if used_v.shape[0] < verts.shape[0]:
        remap = np.full(verts.shape[0], -1, dtype=np.int32)
        remap[used_v] = np.arange(used_v.shape[0], dtype=np.int32)
        verts = verts[used_v]
        faces = remap[faces]
    mins = verts.min(axis=0)
    maxs = verts.max(axis=0)
    mesh = SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=1.0,
        expected_bbox_mm=(float(mins[0]), float(mins[1]), float(mins[2]), float(maxs[0]), float(maxs[1]), float(maxs[2])),
    )
    return SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=abs(mesh.signed_volume_mm3()),
        expected_bbox_mm=mesh.actual_bbox_mm(),
    )


def _view_basis(view_name: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return `(u_axis, v_axis, depth_toward_viewer_axis)` in GB/T first-angle projection."""
    vnorm = str(view_name).strip().lower()
    if vnorm == "front":
        # Viewer looks from -Y toward +Y: right = +X, up = +Z, toward_viewer = -Y
        return (
            np.array([1.0, 0.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([0.0, -1.0, 0.0]),
        )
    if vnorm == "top":
        # Viewer looks from +Z down toward -Z (placed below front): right = +X, up_on_sheet = +Y, toward_viewer = +Z
        return (
            np.array([1.0, 0.0, 0.0]),
            np.array([0.0, 1.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
        )
    if vnorm in {"left", "left_side", "left-side"}:
        # Viewer looks from -X toward +X (placed right of front): right_on_sheet = -Y, up = +Z, toward_viewer = -X
        return (
            np.array([0.0, -1.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([-1.0, 0.0, 0.0]),
        )
    if vnorm in {"right", "right_side", "right-side"}:
        return (
            np.array([0.0, 1.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([1.0, 0.0, 0.0]),
        )
    if vnorm in {"back", "rear"}:
        return (
            np.array([-1.0, 0.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([0.0, 1.0, 0.0]),
        )
    if vnorm == "bottom":
        return (
            np.array([1.0, 0.0, 0.0]),
            np.array([0.0, -1.0, 0.0]),
            np.array([0.0, 0.0, -1.0]),
        )
    if vnorm in {"iso", "isometric"}:
        from .step_hlr import _view_orthonormal_basis

        return _view_orthonormal_basis("iso")
    raise ValueError(f"unsupported HLR view: {view_name!r}")


def _has_only_analytic_step_faces(path: Path) -> bool:
    """Reject faceted data even if a STEP token straddles a read boundary."""
    overlap = max(map(len, (b"ADVANCED_FACE", b"POLY_LOOP", b"FACETED_BREP"))) - 1
    tail = b""
    analytic = False
    with path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            data = tail + chunk.upper()
            if b"POLY_LOOP" in data or b"FACETED_BREP" in data:
                return False
            analytic = analytic or b"ADVANCED_FACE" in data
            tail = data[-overlap:]
    return analytic


_XYZ = tuple[float, float, float]
_StepCircleArc = tuple[_XYZ, float, _XYZ, _XYZ, float]
_MAX_STEP_CIRCLE_ARCS = 8192


def _step_circle_arc(curve: Any) -> _StepCircleArc:
    """Use increasing curve parameters, independent of topological orientation."""
    circle = curve.Circle()
    position = circle.Position()
    # gp_Ax2 has no Direct(). X cross Y gives the right-handed sweep axis
    # even for a reversed normal or an indirect coordinate frame.
    axis = position.XDirection().Crossed(position.YDirection()).Coord()
    center, radius = circle.Location().Coord(), circle.Radius()
    first, last = curve.FirstParameter(), curve.LastParameter()
    sweep = last - first
    if not (radius > 0 and 0 < sweep <= 2 * pi + 1e-12):
        raise ValueError("Invalid STEP circular edge radius or parameter range")
    start, end = curve.Value(first).Coord(), curve.Value(last).Coord()
    if not np.isfinite((*center, radius, *axis, *start, *end, first, last)).all():
        raise ValueError("Non-finite STEP circular edge")
    return center, radius, axis, start, min(sweep, 2 * pi)


class _StepEdgeHints(NamedTuple):
    folds: frozenset[tuple[int, int]] = frozenset()
    # Exact apex vertex, unit axis and cosine of the cone half-angle.
    cones: tuple[tuple[int, tuple[float, float, float], float], ...] = ()
    # None means unavailable/incomplete. An empty tuple means no circular edges.
    circle_arcs: tuple[_StepCircleArc, ...] | None = None
    solid_bounds_mm: tuple[float, ...] | None = None


def _solid_step_bounds(shape) -> tuple[float, ...] | None:
    """Measure solids in their world frame without tessellation or construction axes."""
    try:
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib
        from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
        from OCP.TopExp import TopExp_Explorer

        if TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More():
            return None
        box = Bnd_Box()
        solids = TopExp_Explorer(shape, TopAbs_SOLID)
        while solids.More():
            BRepBndLib.AddOptimal_s(solids.Current(), box, False, False)
            solids.Next()
        if not box.IsVoid() and not box.IsOpen():
            return tuple(box.Get())
    except Exception:
        # Some optional OCP builds do not provide optimal bounds.
        return None
    return None


def _dimension_envelope(mesh: SolidMesh3D, hints: _StepEdgeHints) -> tuple[tuple[float, ...], dict]:
    """Corroborate all six world coordinates before using the solid for overall dimensions."""
    bounds = tuple(map(float, mesh.actual_bbox_mm()))
    evidence = {"source": "projected_mesh", "mesh_bounds_mm": list(bounds)}
    if hints.solid_bounds_mm is None:
        return bounds, evidence
    exact = np.asarray(hints.solid_bounds_mm, dtype=float)
    if exact.shape != (6,) or not np.isfinite(exact).all() or (exact[3:] <= exact[:3]).any():
        return bounds, {**evidence, "step_bounds_status": "invalid"}
    # A chord can miss an extremum but must not materially exceed the solid.
    # Limit the difference by the absolute tessellation deflection budget.
    inward = np.asarray(bounds) - exact
    inward[3:] *= -1.
    limit = max(1e-3, min(0.1, float(np.linalg.norm(exact[3:] - exact[:3])) * 1e-3))
    evidence.update(step_bounds_mm=exact.tolist(), max_boundary_delta_mm=float(np.max(np.abs(inward))),
                    tessellation_budget_mm=limit)
    if np.min(inward) < -1e-5 or np.max(inward) > limit + 1e-5:
        return bounds, {**evidence, "step_bounds_status": "mesh_mismatch"}
    return tuple(exact.tolist()), {**evidence, "source": "step_solid_bounds", "step_bounds_status": "corroborated"}


def _step_edge_hints(path: Path, mesh: SolidMesh3D) -> _StepEdgeHints:
    """Identify STEP folds and cone apices with exact mesh counterparts."""
    if path.suffix.lower() not in {".step", ".stp"}:
        return _StepEdgeHints()
    try:
        from OCP.BRep import BRep_Tool
        from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
        from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cone, GeomAbs_Line, GeomAbs_Plane
        from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
        from OCP.TopExp import TopExp, TopExp_Explorer
        from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
        from OCP.TopoDS import TopoDS
    except ImportError:
        return _StepEdgeHints()
    from .step_brep import read_step

    # A faceted export represents curvature with flat polygons too. Do not promote
    # those polygon boundaries to design features.
    if not _has_only_analytic_step_faces(path):
        return _StepEdgeHints()
    try:
        shape = read_step(path)
        cones = set()
        explorer = TopExp_Explorer(shape, TopAbs_FACE)
        while explorer.More():
            surface = BRepAdaptor_Surface(TopoDS.Face_s(explorer.Current()))
            if surface.GetType() == GeomAbs_Cone:
                cone = surface.Cone()
                cones.add((cone.Apex().Coord(), cone.Axis().Direction().Coord(), cos(cone.SemiAngle())))
            explorer.Next()
        adjacent = TopTools_IndexedDataMapOfShapeListOfShape()
        TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, adjacent)
        segments = []
        arcs: list[_StepCircleArc] | None = []
        for index in range(1, adjacent.Extent() + 1):
            faces = adjacent.FindFromIndex(index)
            if faces.Size() != 2:
                continue
            edge = TopoDS.Edge_s(adjacent.FindKey(index))
            if BRep_Tool.Degenerated_s(edge):
                continue
            curve = BRepAdaptor_Curve(edge)
            kind = curve.GetType()
            if kind == GeomAbs_Circle and arcs is not None:
                # The indexed map visits a shared edge only once. Never expose
                # partial coverage if one arc fails or the budget is exceeded.
                if len(arcs) >= _MAX_STEP_CIRCLE_ARCS:
                    arcs = None
                else:
                    try:
                        arcs.append(_step_circle_arc(curve))
                    except Exception:
                        # OCP's Standard_* errors derive directly from Exception.
                        # This optional extraction cannot invalidate plane/cone hints.
                        arcs = None
            if kind != GeomAbs_Line:
                continue
            a, b = (BRepAdaptor_Surface(TopoDS.Face_s(face)) for face in faces)
            if a.GetType() != GeomAbs_Plane or b.GetType() != GeomAbs_Plane:
                continue
            if a.Plane().Axis().Direction().IsParallel(b.Plane().Axis().Direction(), 1e-7):
                continue
            segments.append((
                BRep_Tool.Pnt_s(TopExp.FirstVertex_s(edge)).Coord(),
                BRep_Tool.Pnt_s(TopExp.LastVertex_s(edge)).Coord(),
            ))
    except (ValueError, RuntimeError):
        # Optional enrichment only: alternate STEP readers can handle files
        # without transferable OCP roots. Keep the validated mesh in that case.
        return _StepEdgeHints()

    # Require exact endpoints in the same world frame. Never snap to a nearby
    # vertex, extend a line or insert a segment absent from mesh adjacency.
    endpoints = {p for segment in segments for p in segment}
    endpoints.update(apex for apex, _, _ in cones)
    ids = {p: i for i, v in enumerate(mesh.vertices) if (p := tuple(v)) in endpoints}
    folds = frozenset(
        (min(ids[a], ids[b]), max(ids[a], ids[b])) for a, b in segments if a in ids and b in ids
    )
    return _StepEdgeHints(
        folds,
        tuple((ids[p], axis, c) for p, axis, c in sorted(cones) if p in ids),
        tuple(arcs) if arcs is not None else None,
        _solid_step_bounds(shape),
    )


def _pair_split_cone_edges(
    verts: np.ndarray,
    faces: np.ndarray,
    edge_faces: dict[tuple[int, int], list[int]],
    hints: _StepEdgeHints,
) -> None:
    """Resolve a long triangle side opposite a chain on the same cone generator."""
    adjacent: dict[int, list[int]] = defaultdict(list)
    for (a, b), owners in edge_faces.items():
        if len(owners) == 1:
            adjacent[a].append(b)
            adjacent[b].append(a)
    for apex, axis, cosine in hints.cones:
        for start in adjacent.get(apex, ()):
            # Only an unbranched closed walk back to this exact apex qualifies.
            path = [apex, start]
            while len(adjacent[path[-1]]) == 2 and len(path) <= 64:
                a, b = adjacent[path[-1]]
                nxt = b if a == path[-2] else a
                if nxt == apex:
                    break
                path.append(nxt)
            else:
                continue
            if len(path) < 3:
                continue
            delta = verts[path] - verts[apex]
            length = np.linalg.norm(delta[-1])
            if length == 0:
                continue
            direction = delta[-1] / length
            t = delta @ direction
            if np.any(np.diff(t) <= 0) or np.max(np.abs(delta - t[:, None] * direction)) > 1e-8:
                continue
            pairs = list(zip(path, path[1:] + [apex]))
            keys = [(min(a, b), max(a, b)) for a, b in pairs]
            if any(len(edge_faces.get(key, ())) != 1 or key in hints.folds for key in keys):
                continue
            owners = [edge_faces[key][0] for key in keys]
            # Require consistent winding around the walk (opposite along the
            # long edge) and all supporting triangles on the same cone.
            winding = {
                int(faces[i, (list(faces[i]).index(a) + 1) % 3]) == b
                for (a, b), i in zip(pairs, owners)
            }
            offsets = verts[faces[owners].ravel()] - verts[apex]
            height = offsets @ axis
            if direction @ axis < 0:
                height = -height
            error = np.abs(height - cosine * np.linalg.norm(offsets, axis=1))
            if len(winding) != 1 or np.max(error) > 1e-6:
                continue
            # The shorter edges now have both owners. Apply the usual crease
            # and view-dependent silhouette tests to each one independently.
            del edge_faces[keys[-1]]
            for key in keys[:-1]:
                edge_faces[key].append(owners[-1])


def _extract_feature_and_silhouette_edges(
    verts: np.ndarray,
    faces: np.ndarray,
    face_normals: np.ndarray,
    view_ray_toward_viewer: np.ndarray,
    *,
    crease_deg: float = 24.0,
    step_hints: _StepEdgeHints = _StepEdgeHints(),
) -> list[tuple[int, int]]:
    """Return undirected vertex pairs `(u, v)` that are boundary, sharp crease, or silhouette edges."""
    cos_thr = cos(radians(crease_deg))
    edge_faces: dict[tuple[int, int], list[int]] = defaultdict(list)
    for f_idx, (a, b, c) in enumerate(faces):
        ia, ib, ic = int(a), int(b), int(c)
        for u, v in ((ia, ib), (ib, ic), (ic, ia)):
            key = (u, v) if u < v else (v, u)
            edge_faces[key].append(f_idx)

    if step_hints.cones:
        _pair_split_cone_edges(verts, faces, edge_faces, step_hints)
    facing = face_normals @ view_ray_toward_viewer
    selected: list[tuple[int, int]] = []
    for key, f_list in edge_faces.items():
        if len(f_list) == 1 or (len(f_list) == 2 and key in step_hints.folds):
            selected.append(key)
            continue
        f0, f1 = f_list[0], f_list[1]
        # Silhouette edge: one adjacent face faces viewer, the other faces away
        # Exclude coplanar grazing edges where BOTH adjacent faces are edge-on (`|facing| <= 1e-7`)
        if not (abs(facing[f0]) <= 1e-7 and abs(facing[f1]) <= 1e-7):
            if (facing[f0] >= -1e-7 and facing[f1] <= 1e-7) or (facing[f0] <= 1e-7 and facing[f1] >= -1e-7):
                selected.append(key)
                continue
        # Sharp dihedral crease edge
        if float(np.dot(face_normals[f0], face_normals[f1])) < cos_thr:
            selected.append(key)
    del verts
    return selected


_PROJECTION_RESOLUTION_MM = 1e-4  # DrawingEntity coordinates are rounded to four decimal places.


def _coalesce_collinear_2d(
    segs: list[tuple[float, float, float, float]], *, angle_tol_deg: float = 0.1, dist_tol: float = _PROJECTION_RESOLUTION_MM
) -> list[tuple[float, float, float, float]]:
    """Merge collinear touching/overlapping 2D segments into clean continuous CAD lines."""
    if not segs:
        return []
    cos_tol = cos(radians(angle_tol_deg))
    buckets: list[tuple[float, float, float, float, list[tuple[float, float]]]] = []
    for x1, y1, x2, y2 in segs:
        ln = hypot(x2 - x1, y2 - y1)
        if ln <= _PROJECTION_RESOLUTION_MM:
            continue
        dx, dy = (x2 - x1) / ln, (y2 - y1) / ln
        if dx < -1e-6 or (abs(dx) <= 1e-6 and dy < 0.0):
            dx, dy = -dx, -dy
        matched = False
        for ox, oy, odx, ody, intervals in buckets:
            if odx * dx + ody * dy >= cos_tol:
                # A shared start alone cannot identify a support line (e.g. adjacent arc chords).
                perp = max(abs((x1 - ox) * ody - (y1 - oy) * odx),
                           abs((x2 - ox) * ody - (y2 - oy) * odx))
                if perp > 1e-3:
                    continue
                a0 = (x1 - ox) * odx + (y1 - oy) * ody
                a1 = (x2 - ox) * odx + (y2 - oy) * ody
                lo, hi = min(a0, a1), max(a0, a1)
                if perp <= dist_tol:
                    intervals.append((lo, hi))
                    matched = True
                    break
                # Suppress only a fully coincident projected span at the mesh's
                # sub-micron precision. Never extend a span across a positive gap.
                if any(abs(lo - s) <= 1e-9 and abs(hi - e) <= 1e-9 for s, e in intervals):
                    matched = True
                    break
        if not matched:
            t = (x2 - x1) * dx + (y2 - y1) * dy
            buckets.append((x1, y1, dx, dy, [(min(0.0, t), max(0.0, t))]))

    merged: list[tuple[float, float, float, float]] = []
    for ox, oy, odx, ody, intervals in buckets:
        intervals.sort(key=lambda item: item[0])
        cur_s, cur_e = intervals[0]
        for ns, ne in intervals[1:]:
            if ns <= cur_e + 1e-9:
                cur_e = max(cur_e, ne)
            else:
                if cur_e - cur_s > _PROJECTION_RESOLUTION_MM:
                    merged.append((ox + cur_s * odx, oy + cur_s * ody, ox + cur_e * odx, oy + cur_e * ody))
                cur_s, cur_e = ns, ne
        if cur_e - cur_s > _PROJECTION_RESOLUTION_MM:
            merged.append((ox + cur_s * odx, oy + cur_s * ody, ox + cur_e * odx, oy + cur_e * ody))
    return merged


def _extract_closed_circles_from_segments(
    segs: list[tuple[float, float, float, float]],
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float, float]]]:
    """Recognize regular polygonalized circles (`>= 12` chords) and replace them with exact `(cx, cy, r)` circles."""
    if len(segs) < 12:
        return [], segs

    pt_key = lambda x, y: (int(round(x * 20.0)), int(round(y * 20.0)))
    adj: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(segs):
        adj[pt_key(x1, y1)].append(idx)
        adj[pt_key(x2, y2)].append(idx)

    used: set[int] = set()
    circles: list[tuple[float, float, float]] = []
    for start_idx in range(len(segs)):
        if start_idx in used:
            continue
        x1, y1, x2, y2 = segs[start_idx]
        k1, k2 = pt_key(x1, y1), pt_key(x2, y2)
        if len(adj[k1]) != 2 or len(adj[k2]) != 2:
            continue
        chain = [start_idx]
        pts_chain = [(x1, y1), (x2, y2)]
        cur_k = k2
        closed_ok = False
        while len(chain) < 1024:
            nxts = [s_i for s_i in adj[cur_k] if s_i not in chain]
            if not nxts:
                closed_ok = cur_k == k1 and len(chain) >= 12
                break
            if len(nxts) != 1:
                break
            ni = nxts[0]
            sx1, sy1, sx2, sy2 = segs[ni]
            nk1, nk2 = pt_key(sx1, sy1), pt_key(sx2, sy2)
            if nk1 == cur_k:
                cur_k = nk2
                pts_chain.append((sx2, sy2))
            else:
                cur_k = nk1
                pts_chain.append((sx1, sy1))
            chain.append(ni)
            if cur_k == k1 and len(chain) >= 12:
                closed_ok = True
                break
        if not closed_ok:
            continue
        arr = np.asarray(pts_chain[:-1], dtype=np.float64)
        next_arr = np.roll(arr, -1, axis=0)
        seg_vecs = next_arr - arr
        seg_lens = np.hypot(seg_vecs[:, 0], seg_vecs[:, 1])
        med_len = float(np.median(seg_lens)) if seg_lens.size else 0.0
        if med_len <= 1e-6 or float(np.max(seg_lens)) > 2.2 * med_len:
            continue

        cx, cy = float(arr[:, 0].mean()), float(arr[:, 1].mean())
        radii = np.hypot(arr[:, 0] - cx, arr[:, 1] - cy)
        r_mean = float(radii.mean())
        mids = 0.5 * (arr + next_arr)
        mid_radii = np.hypot(mids[:, 0] - cx, mids[:, 1] - cy)
        expected_apothem = r_mean * cos(pi / max(len(arr), 12))
        full_360 = (
            bool(np.any(arr[:, 0] > cx + 0.35 * r_mean))
            and bool(np.any(arr[:, 0] < cx - 0.35 * r_mean))
            and bool(np.any(arr[:, 1] > cy + 0.35 * r_mean))
            and bool(np.any(arr[:, 1] < cy - 0.35 * r_mean))
        )
        if (
            full_360
            and r_mean >= 1.2
            and float(np.max(np.abs(radii - r_mean))) <= max(0.15, 0.015 * r_mean)
            and float(np.max(np.abs(mid_radii - expected_apothem))) <= max(0.20, 0.025 * r_mean)
        ):
            circles.append((round(cx, 4), round(cy, 4), round(r_mean, 4)))
            used.update(chain)

    rem = [s for idx, s in enumerate(segs) if idx not in used]
    return circles, rem


def _visible_overlap_bounds(
    visible: list[tuple[float, float, float, float]],
    hidden: list[tuple[float, float, float, float]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Pad visible boxes for conservative filtering before the exact interval cuts."""
    if len(visible) < 64 or len(hidden) < 16:
        return None  # Small views are cheaper to scan directly.
    coords = np.asarray(visible, dtype=np.float64)
    # Any cut has a point projecting inside the hidden span. Both visible ends
    # lie within the perpendicular tolerance, so that point does too. Allow
    # extra roundoff for the normalization and dot products at this view's scale.
    scale = max(np.abs(coords).max(), np.abs(hidden).max())
    pad = _PROJECTION_RESOLUTION_MM + 32 * np.finfo(np.float64).eps * scale
    x1, y1, x2, y2 = coords.T
    return (np.minimum(x1, x2) - pad, np.minimum(y1, y2) - pad,
            np.maximum(x1, x2) + pad, np.maximum(y1, y2) + pad)


def project_mesh_view_hlr(
    mesh: SolidMesh3D,
    view_name: Literal["front", "top", "left"],
    *,
    source_id: str,
    include_hidden: bool = True,
    origin_uv: tuple[float, float] | None = None,
    exact_span_uv: tuple[float, float] | None = None,
    step_hints: _StepEdgeHints = _StepEdgeHints(),
) -> list[DrawingEntity]:
    """Project `mesh` onto `view_name` using accelerated ray-triangle Hidden-Line Removal."""
    u_ax, v_ax, w_ax = _view_basis(view_name)
    verts = mesh.vertices
    if verts.shape[0] == 0 or mesh.faces.shape[0] == 0:
        return []
    faces, fnorms = _sanitize_non_degenerate_faces(verts, mesh.faces)
    if faces.shape[0] == 0:
        return []

    active_v = np.unique(faces.ravel())
    proj_u = verts @ u_ax
    proj_v = verts @ v_ax
    proj_w = verts @ w_ax  # larger w = closer to viewer!

    # Normalize view origin to (min_u, min_v) = (0, 0) using non-degenerate face vertices for GB/T layout alignment
    u0 = float(proj_u[active_v].min()) if origin_uv is None else float(origin_uv[0])
    v0 = float(proj_v[active_v].min()) if origin_uv is None else float(origin_uv[1])
    pu = proj_u - u0
    pv = proj_v - v0
    pu_max = float(pu[active_v].max())
    pv_max = float(pv[active_v].max())
    exact_u = round(pu_max if exact_span_uv is None else float(exact_span_uv[0]), 4)
    exact_v = round(pv_max if exact_span_uv is None else float(exact_span_uv[1]), 4)
    u_span = max(pu_max, exact_u, 1.0)
    v_span = max(pv_max, exact_v, 1.0)

    # Keep only front-facing or silhouette occluder triangles (backfaces of a closed solid redundant)
    front_mask = (fnorms @ w_ax) >= -1e-6
    occ_faces = faces[front_mask] if np.any(front_mask) else faces
    tu = pu[occ_faces]  # (Fo, 3)
    tv = pv[occ_faces]
    tw = proj_w[occ_faces]

    # Pre-filter non-degenerate 2D occluder triangles and bin into `20 x 20` spatial grid (Opt-O9a vectorized HLR)
    ax_all, bx_all, cx_all = tu[:, 0], tu[:, 1], tu[:, 2]
    ay_all, by_all, cy_all = tv[:, 0], tv[:, 1], tv[:, 2]
    det_all = (by_all - cy_all) * (ax_all - cx_all) + (cx_all - bx_all) * (ay_all - cy_all)
    valid_occ = np.abs(det_all) > 1e-10
    occ_faces = occ_faces[valid_occ]
    tu = tu[valid_occ]
    tv = tv[valid_occ]
    tw = tw[valid_occ]
    ax_all, bx_all, cx_all = ax_all[valid_occ], bx_all[valid_occ], cx_all[valid_occ]
    ay_all, by_all, cy_all = ay_all[valid_occ], by_all[valid_occ], cy_all[valid_occ]
    inv_det_all = 1.0 / det_all[valid_occ]
    tw_max_all = tw.max(axis=1)

    grid_n = 20
    bins: list[list[int]] = [[] for _ in range(grid_n * grid_n)]
    if occ_faces.shape[0] > 0:
        tmin_u = np.clip((tu.min(axis=1) / u_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
        tmax_u = np.clip((tu.max(axis=1) / u_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
        tmin_v = np.clip((tv.min(axis=1) / v_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
        tmax_v = np.clip((tv.max(axis=1) / v_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
        for idx_t in range(occ_faces.shape[0]):
            for gx in range(int(tmin_u[idx_t]), int(tmax_u[idx_t]) + 1):
                base = gx * grid_n
                for gy in range(int(tmin_v[idx_t]), int(tmax_v[idx_t]) + 1):
                    bins[base + gy].append(idx_t)
    bin_arrays = [np.asarray(b, dtype=np.int32) for b in bins]

    w_span = float(proj_w.max() - proj_w.min())
    depth_eps = min(0.15, max(min(0.05, 1e-2 * w_span), 1e-4 * w_span))

    edges = _extract_feature_and_silhouette_edges(verts, faces, fnorms, w_ax, step_hints=step_hints)
    vis_segs: list[tuple[float, float, float, float]] = []
    hid_segs: list[tuple[float, float, float, float]] = []

    # Build all midpoint samples across active edges and evaluate cell-by-cell in vectorized NumPy batches
    edge_meta: list[tuple[float, float, float, float, int, int]] = []
    samp_u_list: list[np.ndarray] = []
    samp_v_list: list[np.ndarray] = []
    samp_w_list: list[np.ndarray] = []
    samp_va_list: list[np.ndarray] = []
    samp_vb_list: list[np.ndarray] = []
    sample_offset = 0

    for va, vb in edges:
        ua, va_2d, wa = float(pu[va]), float(pv[va]), float(proj_w[va])
        ub, vb_2d, wb = float(pu[vb]), float(pv[vb]), float(proj_w[vb])
        len_2d = hypot(ub - ua, vb_2d - va_2d)
        # Short chords at a silhouette extremum can complete a long physical edge.
        if len_2d <= _PROJECTION_RESOLUTION_MM:
            continue
        n_sub = 1 if len_2d <= 1.0 else min(256, max(4, int(ceil(len_2d / 1.0))))
        tm = (np.arange(n_sub, dtype=np.float64) + 0.5) / n_sub
        samp_u_list.append(ua + tm * (ub - ua))
        samp_v_list.append(va_2d + tm * (vb_2d - va_2d))
        samp_w_list.append(wa + tm * (wb - wa))
        samp_va_list.append(np.full(n_sub, va, dtype=np.int32))
        samp_vb_list.append(np.full(n_sub, vb, dtype=np.int32))
        edge_meta.append((ua, va_2d, ub, vb_2d, sample_offset, n_sub))
        sample_offset += n_sub

    if sample_offset > 0:
        all_qu = np.concatenate(samp_u_list)
        all_qv = np.concatenate(samp_v_list)
        all_qw = np.concatenate(samp_w_list)
        all_va = np.concatenate(samp_va_list)
        all_vb = np.concatenate(samp_vb_list)
        all_occluded = np.zeros(sample_offset, dtype=bool)

        if occ_faces.shape[0] > 0:
            s_gx = np.clip((all_qu / u_span * (grid_n - 1)).astype(np.int32), 0, grid_n - 1)
            s_gy = np.clip((all_qv / v_span * (grid_n - 1)).astype(np.int32), 0, grid_n - 1)
            s_cell = s_gx * grid_n + s_gy
            s_order = np.argsort(s_cell, kind="mergesort")
            s_cell_sorted = s_cell[s_order]
            c_starts = np.searchsorted(s_cell_sorted, np.arange(grid_n * grid_n), side="left")
            c_ends = np.searchsorted(s_cell_sorted, np.arange(grid_n * grid_n), side="right")

            for cid in range(grid_n * grid_n):
                i0_s, i1_s = int(c_starts[cid]), int(c_ends[cid])
                cand = bin_arrays[cid]
                if i0_s >= i1_s or cand.size == 0:
                    continue
                s_idxs = s_order[i0_s:i1_s]
                min_qw = float(all_qw[s_idxs].min())
                cand = cand[tw_max_all[cand] > min_qw + depth_eps]
                if cand.size == 0:
                    continue

                f_c0 = occ_faces[cand, 0]
                f_c1 = occ_faces[cand, 1]
                f_c2 = occ_faces[cand, 2]
                c_ax, c_bx, c_cx = ax_all[cand], bx_all[cand], cx_all[cand]
                c_ay, c_by, c_cy = ay_all[cand], by_all[cand], cy_all[cand]
                c_inv_det = inv_det_all[cand]
                c_tw0, c_tw1, c_tw2 = tw[cand, 0], tw[cand, 1], tw[cand, 2]
                c_twmax = tw_max_all[cand]
                by_cy = c_by - c_cy
                cx_bx = c_cx - c_bx
                cy_ay = c_cy - c_ay
                ax_cx = c_ax - c_cx

                # Process in chunks to bound peak memory
                chunk_p = max(1, 131072 // max(int(cand.size), 1))
                for p0 in range(0, s_idxs.size, chunk_p):
                    sub_s = s_idxs[p0 : p0 + chunk_p]
                    qu_b = all_qu[sub_s, None]
                    qv_b = all_qv[sub_s, None]
                    qw_b = all_qw[sub_s, None] + depth_eps

                    in_front = c_twmax[None, :] > qw_b
                    if not np.any(in_front):
                        continue

                    du = qu_b - c_cx[None, :]
                    dv = qv_b - c_cy[None, :]
                    l1 = (by_cy[None, :] * du + cx_bx[None, :] * dv) * c_inv_det[None, :]
                    l2 = (cy_ay[None, :] * du + ax_cx[None, :] * dv) * c_inv_det[None, :]
                    l3 = 1.0 - l1 - l2
                    hit = in_front & (l1 >= -1e-4) & (l2 >= -1e-4) & (l3 >= -1e-4)
                    if not np.any(hit):
                        continue

                    va_b = all_va[sub_s, None]
                    vb_b = all_vb[sub_s, None]
                    has_va = (f_c0[None, :] == va_b) | (f_c1[None, :] == va_b) | (f_c2[None, :] == va_b)
                    has_vb = (f_c0[None, :] == vb_b) | (f_c1[None, :] == vb_b) | (f_c2[None, :] == vb_b)
                    hit &= ~(has_va & has_vb)
                    if not np.any(hit):
                        continue

                    w_occ = l1 * c_tw0[None, :] + l2 * c_tw1[None, :] + l3 * c_tw2[None, :]
                    occ_p = np.any(hit & (w_occ > qw_b), axis=1)
                    all_occluded[sub_s] = occ_p

        for ua, va_2d, ub, vb_2d, s_off, n_sub in edge_meta:
            vis_flags = ~all_occluded[s_off : s_off + n_sub]
            run_vis = bool(vis_flags[0])
            run_t0 = 0.0
            for k in range(1, n_sub):
                is_vis = bool(vis_flags[k])
                if is_vis != run_vis:
                    t0 = k / n_sub
                    s_seg = (
                        ua + run_t0 * (ub - ua),
                        va_2d + run_t0 * (vb_2d - va_2d),
                        ua + t0 * (ub - ua),
                        va_2d + t0 * (vb_2d - va_2d),
                    )
                    if run_vis:
                        vis_segs.append(s_seg)
                    elif include_hidden:
                        hid_segs.append(s_seg)
                    run_vis = is_vis
                    run_t0 = t0
            s_seg = (
                ua + run_t0 * (ub - ua),
                va_2d + run_t0 * (vb_2d - va_2d),
                ub,
                vb_2d,
            )
            if run_vis:
                vis_segs.append(s_seg)
            elif include_hidden:
                hid_segs.append(s_seg)

    circles_vis, rem_vis = _extract_closed_circles_from_segments(vis_segs)
    merged_vis = _coalesce_collinear_2d(rem_vis)
    merged_hid = _coalesce_collinear_2d(hid_segs) if include_hidden else []

    out_entities: list[DrawingEntity] = []

    def _clamp_uv(u_val: float, v_val: float) -> tuple[float, float]:
        cu = min(exact_u, max(0.0, round(u_val, 4)))
        cv = min(exact_v, max(0.0, round(v_val, 4)))
        # Snap silhouette vertices within 0.02 mm of mesh analytical extremum to exact extremum for GB/T 3-view parity
        if cu <= 0.02:
            cu = 0.0
        if exact_u - cu <= 0.02:
            cu = exact_u
        if cv <= 0.02:
            cv = 0.0
        if exact_v - cv <= 0.02:
            cv = exact_v
        return cu, cv

    for cx, cy, r in circles_vis:
        r_exact = round(max(0.1, float(r)), 4)
        out_entities.append(
            CircularEntity(
                kind="circular",
                layer="OUTLINE",
                center=(round(float(cx), 4), round(float(cy), 4)),
                radius=r_exact,
                source_id=source_id,
            )
        )
    for x1, y1, x2, y2 in merged_vis:
        p_s = _clamp_uv(x1, y1)
        p_e = _clamp_uv(x2, y2)
        if hypot(p_e[0] - p_s[0], p_e[1] - p_s[1]) > 1e-4:
            out_entities.append(LineEntity(kind="line", layer="OUTLINE", start=p_s, end=p_e, source_id=source_id))
    visible_bounds = _visible_overlap_bounds(merged_vis, merged_hid)
    for x1, y1, x2, y2 in merged_hid:
        hlen = hypot(x2 - x1, y2 - y1)
        if hlen <= _PROJECTION_RESOLUTION_MM:
            continue
        mx_h, my_h = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        if any(
            abs(hypot(x1 - cx, y1 - cy) - r) < 0.25
            and abs(hypot(x2 - cx, y2 - cy) - r) < 0.25
            and abs(hypot(mx_h - cx, my_h - cy) - r) < 0.25
            for cx, cy, r in circles_vis
        ):
            continue

        # Subtract any collinear overlapping visible OUTLINE segments (GB/T 4457.4 visible-over-hidden priority)
        hdx, hdy = (x2 - x1) / hlen, (y2 - y1) / hlen
        rem_iv: list[tuple[float, float]] = [(0.0, hlen)]
        candidates = merged_vis
        if visible_bounds is not None:
            xmin, ymin, xmax, ymax = visible_bounds
            nearby = (
                (xmin <= max(x1, x2)) & (xmax >= min(x1, x2))
                & (ymin <= max(y1, y2)) & (ymax >= min(y1, y2))
            )
            # Keep the original tuples and cut order, with one mask per hidden line.
            candidates = [merged_vis[i] for i in np.flatnonzero(nearby)]
        for vx1, vy1, vx2, vy2 in candidates:
            vlen = hypot(vx2 - vx1, vy2 - vy1)
            if vlen <= _PROJECTION_RESOLUTION_MM:
                continue
            vdx, vdy = (vx2 - vx1) / vlen, (vy2 - vy1) / vlen
            if abs(hdx * vdx + hdy * vdy) < 0.9995:
                continue
            perp_d = max(abs((vx1 - x1) * hdy - (vy1 - y1) * hdx),
                         abs((vx2 - x1) * hdy - (vy2 - y1) * hdx))
            if perp_d > _PROJECTION_RESOLUTION_MM:
                continue
            tv1 = (vx1 - x1) * hdx + (vy1 - y1) * hdy
            tv2 = (vx2 - x1) * hdx + (vy2 - y1) * hdy
            # Shared endpoints are intentional. Subtract only the actual visible interval.
            cut_lo = min(tv1, tv2)
            cut_hi = max(tv1, tv2)
            if cut_hi <= 0.0 or cut_lo >= hlen:
                continue
            next_iv: list[tuple[float, float]] = []
            for a0, a1 in rem_iv:
                if cut_hi <= a0 or cut_lo >= a1:
                    next_iv.append((a0, a1))
                else:
                    if cut_lo > a0 + _PROJECTION_RESOLUTION_MM:
                        next_iv.append((a0, cut_lo))
                    if cut_hi < a1 - _PROJECTION_RESOLUTION_MM:
                        next_iv.append((cut_hi, a1))
            rem_iv = next_iv
            if not rem_iv:
                break

        for a0, a1 in rem_iv:
            p_hs = _clamp_uv(x1 + a0 * hdx, y1 + a0 * hdy)
            p_he = _clamp_uv(x1 + a1 * hdx, y1 + a1 * hdy)
            if hypot(p_he[0] - p_hs[0], p_he[1] - p_hs[1]) > _PROJECTION_RESOLUTION_MM:
                out_entities.append(LineEntity(kind="line", layer="HIDDEN", start=p_hs, end=p_he, source_id=source_id))

    # Guarantee exact silhouette extremum alignment across Front / Top / Left (`长对正、高平齐、宽相等`)
    # Include CircularEntity extrema and ONLY snap endpoints already within <= 0.5 mm of the outer boundary
    out_lines = [idx for idx, e in enumerate(out_entities) if isinstance(e, LineEntity) and e.layer == "OUTLINE"]
    out_circles = [e for e in out_entities if isinstance(e, CircularEntity) and e.layer == "OUTLINE"]
    if out_lines:
        cur_us = [c for idx in out_lines for c in (out_entities[idx].start[0], out_entities[idx].end[0])]  # type: ignore[union-attr]
        cur_vs = [c for idx in out_lines for c in (out_entities[idx].start[1], out_entities[idx].end[1])]  # type: ignore[union-attr]
        for circ in out_circles:
            cur_us.extend((circ.center[0] - circ.radius, circ.center[0] + circ.radius))
            cur_vs.extend((circ.center[1] - circ.radius, circ.center[1] + circ.radius))
        min_u, max_u = min(cur_us), max(cur_us)
        min_v, max_v = min(cur_vs), max(cur_vs)
        snap_tol = 0.5
        for idx in out_lines:
            ln = out_entities[idx]
            assert isinstance(ln, LineEntity)
            sx, sy = ln.start
            ex, ey = ln.end
            if 0.0 < min_u <= snap_tol and abs(sx - min_u) < 1e-6:
                sx = 0.0
            if 0.0 < min_u <= snap_tol and abs(ex - min_u) < 1e-6:
                ex = 0.0
            if 0.0 < exact_u - max_u <= snap_tol and abs(sx - max_u) < 1e-6:
                sx = exact_u
            if 0.0 < exact_u - max_u <= snap_tol and abs(ex - max_u) < 1e-6:
                ex = exact_u
            if 0.0 < min_v <= snap_tol and abs(sy - min_v) < 1e-6:
                sy = 0.0
            if 0.0 < min_v <= snap_tol and abs(ey - min_v) < 1e-6:
                ey = 0.0
            if 0.0 < exact_v - max_v <= snap_tol and abs(sy - max_v) < 1e-6:
                sy = exact_v
            if 0.0 < exact_v - max_v <= snap_tol and abs(ey - max_v) < 1e-6:
                ey = exact_v
            if (sx, sy) != ln.start or (ex, ey) != ln.end:
                out_entities[idx] = LineEntity(kind="line", layer="OUTLINE", start=(sx, sy), end=(ex, ey), source_id=source_id)
    return out_entities


def _point_in_polygon_2d(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    px, py = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if x_int > px:
                inside = not inside
    return inside


def _loop_inside_loop(inner: list[tuple[float, float]], outer: list[tuple[float, float]]) -> bool:
    n = len(inner)
    if n == 0:
        return False
    sample_idxs = sorted({0, n // 3, (2 * n) // 3})
    hits = sum(1 for idx in sample_idxs if _point_in_polygon_2d(inner[idx], outer))
    return hits * 2 >= len(sample_idxs)


def _clean_polygon_2d(poly: list[tuple[float, float]], *, tol: float = 1e-4) -> list[tuple[float, float]]:
    cleaned: list[tuple[float, float]] = []
    for pt in poly:
        if not cleaned or hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > tol:
            cleaned.append(pt)
    while len(cleaned) >= 2 and hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= tol:
        cleaned.pop()
    return cleaned


def _orient_loops_by_nesting(loops: list[list[tuple[float, float]]]) -> list[tuple[int, list[tuple[float, float]]]]:
    """Classify nested 2D cut loops by containment depth: even depth -> CCW solid outer, odd depth -> CW void hole."""
    valid = []
    areas = []
    for lp in loops:
        cl = _clean_polygon_2d(lp, tol=1e-4)
        if len(cl) >= 3:
            a = _signed_area_2d(cl)
            if abs(a) > 1e-4:
                valid.append(cl)
                areas.append(abs(a))
    result: list[tuple[int, list[tuple[float, float]]]] = []
    for i, lp in enumerate(valid):
        depth = 0
        for j, other in enumerate(valid):
            if i != j and areas[j] > areas[i] + 1e-4 and _loop_inside_loop(lp, other):
                depth += 1
        want_ccw = (depth % 2) == 0
        signed = _signed_area_2d(lp)
        oriented = lp if (signed > 0.0) == want_ccw else list(reversed(lp))
        result.append((depth, oriented))
    return result


def _clip_oriented_loops_x(
    oriented_loops: list[list[tuple[float, float]]],
    x_split: float,
    *,
    keep_ge: bool,
) -> list[list[tuple[float, float]]]:
    """Clip oriented 2D loops (solid on LEFT: outer=CCW, holes=CW) to `x >= x_split` or `x <= x_split` and close along `x = x_split`."""
    if not oriented_loops:
        return []
    xs_all = [pt[0] for lp in oriented_loops for pt in lp]
    xs_c = x_split
    if any(abs(x - xs_c) < 1e-5 for x in xs_all):
        xs_c += 1.37e-4
        while any(abs(x - xs_c) < 1e-6 for x in xs_all):
            xs_c += 1.37e-4

    pts_by_id: dict[int, tuple[float, float]] = {}
    next_map: dict[int, int] = {}
    crossings: list[tuple[float, str, int]] = []  # (z, "entry"|"exit", vid)
    next_vid = 0

    for lp in oriented_loops:
        n = len(lp)
        if n < 3:
            continue
        in_flags = [(pt[0] > xs_c) if keep_ge else (pt[0] < xs_c) for pt in lp]
        vids: list[int | None] = [None] * n
        for i, flag in enumerate(in_flags):
            if flag:
                vids[i] = next_vid
                pts_by_id[next_vid] = lp[i]
                next_vid += 1

        for i in range(n):
            j = (i + 1) % n
            in0, in1 = in_flags[i], in_flags[j]
            if in0 and in1:
                assert vids[i] is not None and vids[j] is not None
                next_map[vids[i]] = vids[j]
            elif (not in0) and in1:
                p0, p1 = lp[i], lp[j]
                t = (xs_c - p0[0]) / (p1[0] - p0[0])
                zc = p0[1] + t * (p1[1] - p0[1])
                cid = next_vid
                next_vid += 1
                pts_by_id[cid] = (xs_c, zc)
                assert vids[j] is not None
                next_map[cid] = vids[j]
                crossings.append((zc, "entry", cid))
            elif in0 and (not in1):
                p0, p1 = lp[i], lp[j]
                t = (xs_c - p0[0]) / (p1[0] - p0[0])
                zc = p0[1] + t * (p1[1] - p0[1])
                cid = next_vid
                next_vid += 1
                pts_by_id[cid] = (xs_c, zc)
                assert vids[i] is not None
                next_map[vids[i]] = cid
                crossings.append((zc, "exit", cid))

    crossings.sort(key=lambda item: item[0])
    for k in range(0, len(crossings) - 1, 2):
        _, kind_a, vid_a = crossings[k]
        _, kind_b, vid_b = crossings[k + 1]
        if kind_a == "exit" and kind_b == "entry":
            next_map[vid_a] = vid_b
        elif kind_b == "exit" and kind_a == "entry":
            next_map[vid_b] = vid_a
        elif keep_ge:
            next_map[vid_b] = vid_a
        else:
            next_map[vid_a] = vid_b

    visited: set[int] = set()
    out_loops: list[list[tuple[float, float]]] = []
    for start_v in list(next_map.keys()):
        if start_v in visited:
            continue
        cur = start_v
        cycle: list[tuple[float, float]] = []
        guard = 0
        while cur not in visited and guard < 10000:
            visited.add(cur)
            cycle.append(pts_by_id[cur])
            nxt = next_map.get(cur)
            if nxt is None:
                break
            cur = nxt
            guard += 1
        if cur == start_v:
            cleaned = _clean_polygon_2d(cycle, tol=1e-4)
            if len(cleaned) >= 3 and abs(_signed_area_2d(cleaned)) > 1e-4:
                out_loops.append(cleaned)
    return out_loops


def _partition_solid_regions_no_holes(
    oriented_loops: list[list[tuple[float, float]]],
    *,
    max_depth: int = 32,
) -> list[list[tuple[float, float]]]:
    """Partition nested outer+hole loops into disjoint simple hole-free CCW polygons for `HatchEntity`."""
    classified = _orient_loops_by_nesting(oriented_loops)
    if not classified:
        return []

    out_polys: list[list[tuple[float, float]]] = []
    for idx, (depth, outer_lp) in enumerate(classified):
        if depth % 2 != 0:
            continue
        direct_holes = [
            lp_h
            for j_idx, (d_h, lp_h) in enumerate(classified)
            if j_idx != idx and d_h == depth + 1 and _loop_inside_loop(lp_h, outer_lp)
        ]
        if not direct_holes or max_depth <= 0:
            out_polys.append(outer_lp)
            continue
        # Choose a vertical line strictly crossing the interior of the first hole to cut it open
        h0 = direct_holes[0]
        hx_min = min(p[0] for p in h0)
        hx_max = max(p[0] for p in h0)
        if hx_max - hx_min <= 1e-4:
            out_polys.append(outer_lp)
            continue
        x_split = 0.5 * (hx_min + hx_max)
        comp = [outer_lp, *direct_holes]
        left_loops = _clip_oriented_loops_x(comp, x_split, keep_ge=False)
        right_loops = _clip_oriented_loops_x(comp, x_split, keep_ge=True)
        out_polys.extend(_partition_solid_regions_no_holes(left_loops, max_depth=max_depth - 1))
        out_polys.extend(_partition_solid_regions_no_holes(right_loops, max_depth=max_depth - 1))
    return out_polys


def _clip_triangles_halfspace(
    tris: np.ndarray, axis: int, threshold: float, *, keep_ge: bool
) -> np.ndarray:
    """Clip `(F, 3, 3)` triangles to `p[axis] >= threshold` (or `<=` when `keep_ge=False`), preserving winding."""
    if tris.shape[0] == 0:
        return tris
    d = tris[:, :, axis] - threshold
    if not keep_ge:
        d = -d
    inside = d >= 0.0
    cnt = inside.sum(axis=1)
    kept_blocks: list[np.ndarray] = []
    full_mask = cnt == 3
    if np.any(full_mask):
        kept_blocks.append(tris[full_mask])

    straddle_idxs = np.flatnonzero((cnt == 1) | (cnt == 2))
    extra_tris: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for idx in straddle_idxs:
        tri = tris[idx]
        dv = d[idx]
        poly: list[np.ndarray] = []
        for i in range(3):
            j = (i + 1) % 3
            di, dj = float(dv[i]), float(dv[j])
            vi, vj = tri[i], tri[j]
            in_i = di >= 0.0
            in_j = dj >= 0.0
            if in_i:
                poly.append(vi)
            if in_i != in_j:
                denom = di - dj
                t = 0.5 if abs(denom) < 1e-12 else di / denom
                poly.append(vi + t * (vj - vi))
        if len(poly) >= 3:
            extra_tris.append((poly[0], poly[1], poly[2]))
        if len(poly) == 4:
            extra_tris.append((poly[0], poly[2], poly[3]))

    if extra_tris:
        extra_arr = np.asarray(extra_tris, dtype=np.float64)
        areas = 0.5 * np.linalg.norm(
            np.cross(extra_arr[:, 1] - extra_arr[:, 0], extra_arr[:, 2] - extra_arr[:, 0]), axis=1
        )
        valid_extra = extra_arr[areas > 1e-8]
        if valid_extra.shape[0] > 0:
            kept_blocks.append(valid_extra)

    if not kept_blocks:
        return np.zeros((0, 3, 3), dtype=np.float64)
    return np.vstack(kept_blocks)


def slice_mesh_section_front(
    mesh: SolidMesh3D,
    *,
    source_id: str,
    y_plane: float | None = None,
    half_section: bool = False,
    section_report: dict[str, Any] | None = None,
) -> list[DrawingEntity]:
    """Slice `mesh` at `y = y_plane` (default mid-Y) and return sectioned front view with `HATCH` (`ANSI31`)."""
    verts = mesh.vertices
    faces, _ = _sanitize_non_degenerate_faces(verts, mesh.faces)
    if faces.shape[0] == 0:
        if section_report is not None:
            section_report.update(
                {
                    "section_mode": "half" if half_section else "full",
                    "y_plane_mm": round(float(y_plane or 0.0), 4),
                    "bbox_y_range_mm": [0.0, 0.0],
                    "plane_within_bbox": False,
                    "empty_section": True,
                    "cut_loop_count": 0,
                    "hatch_region_count": 0,
                    "fallback_unsectioned_projection": False,
                    "warnings": ["三维网格不包含有效非退化三角面片，无法生成剖视图。"],
                }
            )
        return []

    active_v = verts[np.unique(faces.ravel())]
    bmin_x, bmin_y, bmin_z = (float(v) for v in active_v.min(axis=0))
    bmax_x, bmax_y, bmax_z = (float(v) for v in active_v.max(axis=0))
    yc = 0.5 * (bmin_y + bmax_y) if y_plane is None else float(y_plane)
    if not np.isfinite(yc):
        raise ValueError(f"section y_plane must be finite, got {y_plane!r}")
    xc = 0.5 * (bmin_x + bmax_x)
    xc_local = xc - bmin_x
    plane_within_bbox = (bmin_y + 1e-6) < yc < (bmax_y - 1e-6)

    # Intersect triangles with plane `y = y_cut` (nudged strictly off mesh vertices to avoid degeneracy)
    y_cut = yc + 1.3e-5 if plane_within_bbox else yc
    if plane_within_bbox and np.any(np.abs(verts[:, 1] - y_cut) < 1e-6):
        y_cut += 2.7e-5

    # Extract FULL cross-section segments across entire Y cut plane first (clip to x >= xc AFTER loop reconstruction)
    raw_cut_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    if plane_within_bbox:
        f_ys = verts[faces, 1]
        straddle_y = (f_ys.min(axis=1) <= y_cut) & (f_ys.max(axis=1) >= y_cut)
        for a, b, c in faces[straddle_y]:
            tri = verts[[int(a), int(b), int(c)]]
            dy = tri[:, 1] - y_cut
            if (dy[0] > 0 and dy[1] > 0 and dy[2] > 0) or (dy[0] < 0 and dy[1] < 0 and dy[2] < 0):
                continue
            cross_pts: list[tuple[float, float]] = []
            for i0, i1 in ((0, 1), (1, 2), (2, 0)):
                if (dy[i0] < 0.0 <= dy[i1]) or (dy[i1] < 0.0 <= dy[i0]):
                    denom = dy[i1] - dy[i0]
                    t = 0.5 if abs(denom) < 1e-12 else -dy[i0] / denom
                    px = float(tri[i0, 0] + t * (tri[i1, 0] - tri[i0, 0])) - bmin_x
                    pz = float(tri[i0, 2] + t * (tri[i1, 2] - tri[i0, 2])) - bmin_z
                    cross_pts.append((px, pz))
            if len(cross_pts) == 2 and hypot(cross_pts[0][0] - cross_pts[1][0], cross_pts[0][1] - cross_pts[1][1]) > 1e-4:
                raw_cut_segs.append((cross_pts[0], cross_pts[1]))

    # Chain cut segments into closed 2D loops
    qkey = lambda pt: (int(round(pt[0] * 200.0)), int(round(pt[1] * 200.0)))
    pt_by_k: dict[tuple[int, int], tuple[float, float]] = {}
    adj: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for p0, p1 in raw_cut_segs:
        k0, k1 = qkey(p0), qkey(p1)
        if k0 != k1:
            pt_by_k[k0] = p0
            pt_by_k[k1] = p1
            adj[k0].append(k1)
            adj[k1].append(k0)

    visited_edges: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    raw_loops: list[list[tuple[float, float]]] = []
    for start_k in list(adj.keys()):
        for nxt_k in adj[start_k]:
            ek = (start_k, nxt_k) if start_k < nxt_k else (nxt_k, start_k)
            if ek in visited_edges:
                continue
            loop_ks = [start_k, nxt_k]
            visited_edges.add(ek)
            prev_k, cur_k = start_k, nxt_k
            guard = 0
            while cur_k != start_k and guard < 4000:
                guard += 1
                cands = [cand for cand in adj[cur_k] if cand != prev_k]
                unvis = [
                    cand
                    for cand in cands
                    if ((cur_k, cand) if cur_k < cand else (cand, cur_k)) not in visited_edges
                ]
                if not unvis:
                    if start_k in adj[cur_k] and len(loop_ks) >= 3:
                        cur_k = start_k
                    break
                chosen = unvis[0]
                ek2 = (cur_k, chosen) if cur_k < chosen else (chosen, cur_k)
                visited_edges.add(ek2)
                prev_k, cur_k = cur_k, chosen
                loop_ks.append(cur_k)
            if cur_k == start_k and len(loop_ks) >= 4:
                raw_loops.append([pt_by_k[k] for k in loop_ks[:-1]])

    # Classify outer vs inner void loops via point-in-polygon (outer=CCW, inner void=CW)
    oriented_full = [lp for _, lp in _orient_loops_by_nesting(raw_loops)]
    if half_section:
        section_loops = _clip_oriented_loops_x(oriented_full, xc_local, keep_ge=True)
    else:
        section_loops = oriented_full

    # Partition solid regions so interior voids are NEVER hatched solid
    hatch_polys = _partition_solid_regions_no_holes(section_loops)

    # Only loop tracing needs the offset above. Clip the retained mesh on the actual
    # planes: a sub-weld offset can collapse one end of a thin clipped triangle but
    # leave the other end distinct, exposing a face diagonal as a boundary edge.
    all_tris = verts[faces]  # (F, 3, 3)
    if half_section:
        left_tris = _clip_triangles_halfspace(all_tris, 0, xc, keep_ge=False)
        right_raw = _clip_triangles_halfspace(all_tris, 0, xc, keep_ge=True)
        right_tris = _clip_triangles_halfspace(right_raw, 1, yc, keep_ge=True)
        retained_blocks = [t for t in (left_tris, right_tris) if t.shape[0] > 0]
    else:
        back_tris = _clip_triangles_halfspace(all_tris, 1, yc, keep_ge=True)
        retained_blocks = [back_tris] if back_tris.shape[0] > 0 else []

    # Add solid cut-plane cap triangles facing -Y (toward camera) so features behind solid cut metal stay occluded
    cap_tris_list: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    for poly in hatch_polys:
        try:
            tri_idxs = _ear_clip_ring(list(range(len(poly))), poly)
        except ValueError:
            continue
        for i0, i1, i2 in tri_idxs:
            p0 = (poly[i0][0] + bmin_x, yc, poly[i0][1] + bmin_z)
            p1 = (poly[i1][0] + bmin_x, yc, poly[i1][1] + bmin_z)
            p2 = (poly[i2][0] + bmin_x, yc, poly[i2][1] + bmin_z)
            cap_tris_list.append((p0, p1, p2))
    if cap_tris_list:
        retained_blocks.append(np.asarray(cap_tris_list, dtype=np.float64))

    out: list[DrawingEntity] = []
    if retained_blocks:
        retained_mesh = _weld_triangles_to_mesh(np.vstack(retained_blocks))
        base_front = project_mesh_view_hlr(
            retained_mesh,
            "front",
            source_id=source_id,
            include_hidden=half_section,
            origin_uv=(bmin_x, bmin_z),
            exact_span_uv=(bmax_x - bmin_x, bmax_z - bmin_z),
        )
        for ent in base_front:
            if not half_section and getattr(ent, "layer", "") == "HIDDEN":
                continue
            if half_section and isinstance(ent, LineEntity):
                sx, sy = ent.start
                ex, ey = ent.end
                # Suppress dividing-plane seam segments along x == xc_local on OUTLINE/HIDDEN (replaced by CENTER axis)
                if abs(sx - xc_local) <= 0.08 and abs(ex - xc_local) <= 0.08:
                    continue
                if getattr(ent, "layer", "") == "HIDDEN":
                    # In GB/T half-sections, omit hidden dashed lines on the sectioned right half (`x > xc_local`)
                    if sx > xc_local + 0.05 and ex > xc_local + 0.05:
                        continue
                    if (sx > xc_local) != (ex > xc_local):
                        t_c = (xc_local - sx) / (ex - sx)
                        cy = sy + t_c * (ey - sy)
                        if sx > xc_local:
                            sx, sy = round(xc_local, 4), round(cy, 4)
                        else:
                            ex, ey = round(xc_local, 4), round(cy, 4)
                        if hypot(ex - sx, ey - sy) <= 0.12:
                            continue
                        ent = LineEntity(kind="line", layer="HIDDEN", start=(sx, sy), end=(ex, ey), source_id=source_id)
            out.append(ent)

    # Emit OUTLINE edges for the physical cut boundary loops (omitting the half-section symmetry axis at x == xc_local)
    for lp in section_loops:
        rounded_lp = _clean_polygon_2d([(round(p[0], 4), round(p[1], 4)) for p in lp], tol=1e-4)
        for a_pt, b_pt in zip(rounded_lp, rounded_lp[1:] + [rounded_lp[0]]):
            if half_section and abs(a_pt[0] - xc_local) <= 0.08 and abs(b_pt[0] - xc_local) <= 0.08:
                continue
            if hypot(b_pt[0] - a_pt[0], b_pt[1] - a_pt[1]) > 0.12:
                out.append(LineEntity(kind="line", layer="OUTLINE", start=a_pt, end=b_pt, source_id=source_id))

    if half_section and (bmax_z - bmin_z) > 0.12:
        out.append(
            LineEntity(
                kind="line",
                layer="CENTER",
                start=(round(xc_local, 4), 0.0),
                end=(round(xc_local, 4), round(bmax_z - bmin_z, 4)),
                source_id=source_id,
            )
        )

    # Emit HatchEntity ONLY for the hole-free partitioned solid regions
    emitted_hatches = 0
    for poly in hatch_polys:
        rounded_poly = _clean_polygon_2d([(round(p[0], 4), round(p[1], 4)) for p in poly], tol=1e-3)
        if len(rounded_poly) >= 3 and abs(_signed_area_2d(rounded_poly)) > 1e-4:
            out.append(HatchEntity(kind="hatch", layer="HATCH", boundary=rounded_poly, pattern="ANSI31", source_id=source_id))
            emitted_hatches += 1

    if section_report is not None:
        sec_warnings: list[str] = []
        is_empty = emitted_hatches == 0
        if not plane_within_bbox:
            sec_warnings.append(
                f"剖切平面 Y={yc:.3f} mm 超出模型包围盒范围 [{bmin_y:.3f}, {bmax_y:.3f}] mm，未产生有效实体剖面（空剖面）。"
            )
        elif is_empty:
            sec_warnings.append(
                f"剖切平面 Y={yc:.3f} mm 穿过模型空隙/通孔，未截获实体截面（空剖面）。"
            )
        section_report.update(
            {
                "section_mode": "half" if half_section else "full",
                "y_plane_mm": round(yc, 4),
                "bbox_y_range_mm": [round(bmin_y, 4), round(bmax_y, 4)],
                "plane_within_bbox": bool(plane_within_bbox),
                "empty_section": bool(is_empty),
                "cut_loop_count": len(section_loops),
                "hatch_region_count": emitted_hatches,
                "fallback_unsectioned_projection": False,
                "warnings": sec_warnings,
            }
        )
    return out


def build_hlr_multi_view_entities(
    mesh: SolidMesh3D,
    *,
    source_id: str,
    views: tuple[str, ...] = ("front", "top", "left"),
    section_mode: Literal["none", "full", "half"] = "none",
    y_plane: float | None = None,
    section_report: dict[str, Any] | None = None,
    dimension_report: dict[str, Any] | None = None,
    is_assembly: bool = False,
    step_hints: _StepEdgeHints = _StepEdgeHints(),
    _recovered_views: dict[str, list[DrawingEntity]] | None = None,
    _solid_envelope_only: bool = False,
) -> tuple[list[str], list[DrawingEntity], dict[str, list[int]], list[dict[str, Any]]]:
    """Project visible edges and bind measured dimensions to the projected views."""
    from .step_hlr import normalize_projection_options

    views, section_mode, y_plane = normalize_projection_options(views, section_mode, y_plane)
    all_entities: list[DrawingEntity] = []
    view_indices: dict[str, list[int]] = {}
    dims: list[dict[str, Any]] = []
    sec_meta: dict[str, Any] = {}

    for vw in views:
        if vw == "front" and section_mode in {"full", "half"}:
            vw_ents = slice_mesh_section_front(
                mesh,
                source_id=source_id,
                y_plane=y_plane,
                half_section=(section_mode == "half"),
                section_report=sec_meta,
            )
            if not vw_ents and sec_meta.get("empty_section"):
                # Cutting plane in front of model clipped away entire solid: fall back to unsectioned exterior view
                # while keeping hatch_count == 0 and preserving explicit empty_section warning metadata.
                vw_ents = project_mesh_view_hlr(mesh, "front", source_id=source_id, include_hidden=True)
                sec_meta["fallback_unsectioned_projection"] = True
                sec_meta.setdefault("warnings", []).append("剖切保留半空间无实体，主视图已诚实退回未剖切外轮廓投影（无剖面线）。")
        elif _recovered_views is not None:
            vw_ents = _recovered_views[vw]
        else:
            vw_ents = project_mesh_view_hlr(
                mesh, vw, source_id=source_id, include_hidden=True, step_hints=step_hints  # type: ignore[arg-type]
            )
        if section_mode == "none" and vw != "iso" and step_hints.solid_bounds_mm is not None:
            from .projected_visibility import resolve_projected_visibility

            vw_ents = resolve_projected_visibility(vw_ents)
        idxs: list[int] = []
        for e in vw_ents:
            idxs.append(len(all_entities))
            all_entities.append(e)
        view_indices[vw] = idxs

    if section_report is not None:
        if sec_meta:
            section_report.update(sec_meta)
        else:
            section_report.update(
                {
                    "section_mode": section_mode,
                    "y_plane_mm": round(float(y_plane), 4) if y_plane is not None else None,
                    "plane_within_bbox": None,
                    "empty_section": False,
                    "cut_loop_count": 0,
                    "hatch_region_count": 0,
                    "fallback_unsectioned_projection": False,
                    "warnings": [],
                }
            )

    # Attach overall bounding dimensions (width, height, depth, plus largest circular diameter if present)
    bounds, envelope = _dimension_envelope(mesh, step_hints)
    bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, bmax_z = bounds
    span_x = round(bmax_x - bmin_x, 2)
    span_y = round(bmax_y - bmin_y, 2)
    span_z = round(bmax_z - bmin_z, 2)

    if "front" in view_indices:
        if span_x > 0.5:
            dims.append(
                {
                    "kind": "linear",
                    "value": span_x,
                    "origin": "derived",
                    "source_id": source_id,
                    "owner_view": "front",
                    "orientation": "horizontal",
                }
            )
        if span_z > 0.5:
            dims.append(
                {
                    "kind": "linear",
                    "value": span_z,
                    "origin": "derived",
                    "source_id": source_id,
                    "owner_view": "front",
                    "orientation": "vertical",
                }
            )
    if "left" in view_indices and span_y > 0.5:
        dims.append(
            {
                "kind": "linear",
                "value": span_y,
                "origin": "derived",
                "source_id": source_id,
                "owner_view": "left",
                "orientation": "horizontal",
            }
        )

    circle_check = None
    if step_hints.circle_arcs is not None and (dimension_report is not None or _recovered_views is not None):
        from .projected_circles import check_projected_circles

        circle_check = check_projected_circles(
            mesh, all_entities, view_indices, step_hints.circle_arcs, section_mode=section_mode,
        )
    if _solid_envelope_only:
        # A companion review of excluded faces must not imply their visibility
        # or infer hole features from the remaining visible circles.
        evidence = {"status": "solid_envelope_only", "source": envelope["source"]}
    elif is_assembly:
        # A visible pattern can span unrelated parts. Only dimension the envelope.
        evidence = {"status": "assembly_envelope_only", "source": "projected_mesh"}
    else:
        from .projected_dimensions import build_projected_diameters

        diameters, evidence = build_projected_diameters(mesh, all_entities, view_indices, source_id)
        if diameters:
            # A diameter replaces a linear extent only when they measure the
            # same axis and length. Keep any genuinely larger body dimension.
            axes = {
                "top": {("front", "horizontal"), ("left", "horizontal")},
                "front": {("front", "horizontal"), ("front", "vertical")},
                "left": {("left", "horizontal"), ("front", "vertical")},
                "right": {("left", "horizontal"), ("front", "vertical")},
            }.get(evidence["owner_view"], set())
            dims = [
                d for d in dims
                if (d["owner_view"], d["orientation"]) not in axes
                or abs(d["value"] - evidence["outer_diameter_mm"]) > 0.0051
            ]
            dims.extend(diameters)
        else:
            # An unclassified diameter identifies only a visible circle. It
            # makes no claim about a hole, thread, tolerance or machining intent.
            circles = (
                (all_entities[i].radius, view, i)
                for view, indices in view_indices.items() if view != "iso" for i in indices
                if isinstance(all_entities[i], CircularEntity) and all_entities[i].is_full_circle
                and all_entities[i].layer == "OUTLINE"
            )
            if _recovered_views is not None:
                # An analytic silhouette can be a sphere, not a circular
                # edge. Prefer a confirmed rim that adds a new measurement.
                matched = {row["entity_index"] for row in (circle_check or {}).get("rows", [])
                           if row["matching_locus_count"]}
                extents = {"front": (span_x, span_z), "top": (span_x, span_y), "left": (span_y, span_z)}
                circles = (item for item in circles if item[2] in matched
                           and any(round(2 * item[0], 2) != length for length in extents[item[1]]))
            visible = max(circles, key=lambda item: item[0], default=None)
            if visible is not None:
                radius, view, idx = visible
                dims.append({
                    "kind": "diameter", "value": round(2 * radius, 4), "source_id": source_id,
                    "owner_view": view, "target_entity_index": idx, "orientation": "diameter",
                    "origin": "derived",
                })
    if dimension_report is not None:
        dimension_report.update(evidence, dimension_count=len(dims), envelope=envelope)
        if circle_check is not None:
            dimension_report["circle_edge_check"] = circle_check

    return list(views), all_entities, view_indices, dims


def _auto_projection_scale(spec: DrawingSpec, standard) -> str:
    """Leave room for fixed-size view labels and legible small assembly features."""
    lengths = [d.value for d in spec.dimensions if d.kind == "linear" and d.value is not None and d.value > 0]
    text_height = standard.text_styles["normal"].height_mm
    # On small projections a label and a perpendicular dimension compete for
    # the same space. Shrinking the views cannot resolve that collision.
    if not lengths:
        return "1:1"
    sheet = standard.sheets[spec.sheet.size]
    if spec.project.drawing_type == "assembly":
        if max(lengths) > 10 * text_height:
            return "1:1"
        target = .4 * sheet.width_mm
    else:
        if min(lengths) >= 4 * text_height or max(lengths) > 8 * text_height:
            return "1:1"
        target = .4 * sheet.height_mm
    # Two rows of views plus clearances. The ordinary layout solver retains
    # the final decision on all views, notes, dimensions and protected zones.
    for factor in (10, 5, 2):
        if factor * max(lengths) <= target:
            return f"{factor}:1"
    return "1:1"


def project_external_3d_file_to_2d(
    input_3d_path: Path | str,
    output_dir: Path | str,
    *,
    project_name: str | None = None,
    drawing_number: str = "HLR-01",
    views: tuple[str, ...] = ("front", "top", "left"),
    section_mode: Literal["none", "full", "half"] = "none",
    y_plane: float | None = None,
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = "A3",
    scale: str = "auto",
    companion_step_path: Path | str | None = None,
    reference_step_path: Path | str | None = None,
    review_shaft_diameter: bool = False,
    _separate_sheet_count: int = 0,
) -> dict[str, Any]:
    """Read an external model and create a separate dimensioned sheet without opening desktop CAD."""
    from contextlib import nullcontext
    from cad_skill_core.revision.common import sha256_file
    from .projected_assembly import inspect_projected_assembly, load_projected_assembly_mesh
    from .step_hlr import normalize_projection_options

    views, section_mode, y_plane = normalize_projection_options(views, section_mode, y_plane)
    src_p = Path(input_3d_path).expanduser().resolve(strict=True)
    source_hash = sha256_file(src_p)
    if _separate_sheet_count and (
        type(_separate_sheet_count) is not int or _separate_sheet_count < 1 or review_shaft_diameter
        or src_p.suffix.lower() not in {".step", ".stp"} or section_mode != "none"
        or views != ("front", "top", "left")
    ):
        raise ValueError("Separate sheet review requires one unsectioned solid STEP")
    if not isinstance(review_shaft_diameter, bool):
        raise ValueError("review_shaft_diameter must be boolean")
    if review_shaft_diameter:
        from .catia_options import validate_shaft_request

        validate_shaft_request(src_p, "project_hlr", section_mode, views)
    if src_p.suffix.lower() in {".catpart", ".catproduct"}:
        from .catia_input import resolve_catia_source

        source = resolve_catia_source(
            src_p, companion_step_path=companion_step_path,
            reference_step_path=reference_step_path, stage_parent=output_dir,
        )
    else:
        if reference_step_path is not None:
            raise ValueError("reference_step_path requires a native CATPart")
        if companion_step_path is not None:
            raise ValueError("companion_step_path requires CATPart or CATProduct input")
        source = nullcontext((src_p, {"format": src_p.suffix[1:].lower(), "source_sha256": source_hash}))
    sid = "hlr-3d-src"
    recovered_views = recovery = None
    with source as (geometry_path, source_info):
        assembly = inspect_projected_assembly(geometry_path)
        if _separate_sheet_count and assembly is not None:
            raise ValueError("Separate sheet review cannot select a body from an assembly")
        if review_shaft_diameter and assembly is not None:
            raise ValueError("Shaft review requires a single part, not an assembly")
        if assembly is not None:
            from .step_integrity import validate_step_source

            validate_step_source(geometry_path)
            if src_p.suffix.lower() == ".catpart":
                raise ValueError("CATPart 的配套文件包含装配关系，请使用与单件匹配的 STEP。")
            if src_p.suffix.lower() == ".catproduct":
                from .catia_pair import check_product_structure

                check_product_structure(source_info, assembly)
                # Keep the full byte-level token evidence in the preflight command only.
                preflight = source_info["product_preflight"]
                source_info["product_preflight"] = {k: preflight[k] for k in (
                    "schema", "assembly_name", "instance_count", "reference_count",
                    "transform_candidate_count", "resolved_transform_count", "assembly_ready",
                )}
            mesh = load_projected_assembly_mesh(geometry_path, assembly)
            if geometry_path != src_p:
                assembly["source_step_path"] = None
                assembly["source_import"] = source_info
        else:
            if src_p.suffix.lower() == ".catproduct":
                raise ValueError("CATProduct 缺少可核对的装配层级和实例关系，已停止生成装配图。")
            mesh = load_3d_mesh_from_file(geometry_path)
        step_hints = _step_edge_hints(geometry_path, mesh)
        if assembly is None and section_mode == "none" and step_hints.solid_bounds_mm is not None:
            from .projected_extrema import recover_step_views

            _, envelope = _dimension_envelope(mesh, step_hints)
            recovered_views, recovery = recover_step_views(geometry_path, mesh, envelope, views, sid)

        section_meta: dict[str, Any] = {}
        dimension_meta: dict[str, Any] = {}
        vw_list, entities, view_indices, dims = build_hlr_multi_view_entities(
            mesh,
            source_id=sid,
            views=views,
            section_mode=section_mode,
            y_plane=y_plane,
            section_report=section_meta,
            dimension_report=dimension_meta,
            is_assembly=assembly is not None,
            step_hints=step_hints,
            _recovered_views=recovered_views,
            _solid_envelope_only=bool(_separate_sheet_count),
        )
        if review_shaft_diameter:
            from .projected_shaft import review_shaft

            if recovery is not None and recovered_views is None:
                shaft = {"status": "skipped", "reason": "projection_unverified"}
            else:
                shaft = review_shaft(
                    geometry_path, source_info.get("step_sha256", source_hash),
                    dimension_meta, dims, entities, view_indices,
                )
    if sha256_file(src_p) != source_hash:
        raise ValueError("3D source changed during import. Retry on a stable copy.")

    from cad_skill_core.pipeline import PipelineOptions, run_task
    from cad_skill_core.web_assets import resolve_knowledge_dir

    sec_warnings = list(section_meta.get("warnings") or [])
    sec_warnings.extend(source_info.get("warnings", []))
    if recovery is not None:
        dimension_meta["envelope"]["reprojection"] = recovery
        if recovered_views is None:
            sec_warnings.append("STEP 实体与网格外形的标注读数不一致，未能核实完整三视图。请复测轮廓与尺寸界线。")
    if dimension_meta.get("envelope", {}).get("step_bounds_status") in {"invalid", "mesh_mismatch"}:
        sec_warnings.append("STEP 实体边界与投影网格未能相互核实。当前外形尺寸取自网格，请对照原模型复测。")
    table = []
    if assembly is not None:
        from .projected_assembly import build_assembly_table

        table = build_assembly_table(assembly)
        sec_warnings.extend(assembly["warnings"])
        tech_notes = [{
            "text": f"装配共 {assembly['unique_part_count']} 种零件，合计 {assembly['total_leaf_instances']} 件。详见配套明细表。",
            "source_id": sid,
        }]
    else:
        tech_notes = [{"text": f"由三维模型 {src_p.name} 自动消隐投影生成", "source_id": sid}]
    if _separate_sheet_count:
        source_info.update(review_required=True, excluded_planar_face_count=_separate_sheet_count)
        message = f"仅画实体，另存{_separate_sheet_count}张独立平面片。仅供审图，禁止用于加工。"
        tech_notes.append({"text": message, "source_id": sid})
        sec_warnings.append(message)
    elif source_info.get("review_required"):
        tech_notes.append({"text": "原生格式转换待复核，仅供审图。尺寸、公差以原始设计为准。", "source_id": sid})
    if section_meta.get("empty_section"):
        yp_disp = section_meta.get("y_plane_mm", 0.0)
        if section_meta.get("plane_within_bbox") is False:
            tech_notes.append({"text": f"注：剖切面 Y={yp_disp:g} 超出包围盒，剖面为空", "source_id": sid})
        else:
            tech_notes.append({"text": f"注：剖切面 Y={yp_disp:g} 未截获实体，剖面为空", "source_id": sid})

    needs_review = bool(review_shaft_diameter or source_info.get("review_required") or (assembly and assembly["status"] != "passed")
                        or (recovery is not None and recovered_views is None))
    spec_2d = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {
                "name": project_name or src_p.stem,
                "drawing_number": drawing_number,
                "drawing_type": "assembly" if assembly is not None else "part",
            },
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {
                "size": sheet_size,
                "orientation": "landscape",
                "scale": "1:1" if scale == "auto" else scale,
                "title_block_language": "zh",
            },
            "requirements": {
                "material": None,
                "views": vw_list,
                "technical_notes": tech_notes,
            },
            "geometry": {
                "parameters": {
                    "projected_from_3d_file": src_p.name,
                    "source_import": source_info,
                    "external_assembly_bom": assembly is not None,
                    "section_mode": section_mode,
                    "section_metadata": section_meta,
                    "dimension_metadata": dimension_meta,
                },
                "entities": [e.model_dump(mode="json") for e in entities],
                "view_entity_indices": view_indices,
            },
            "dimensions": dims,
            "annotations": [],
            "parts_list": table,
            "provenance": [{"id": sid, "file": src_p.name, "locator": "3D-BRep/Mesh", "confidence": 1.0}],
            "validation": {
                "missing": [],
                "conflicts": [],
                "assumptions": sec_warnings,
                "readiness": "schematic_only" if needs_review else "fit_ready",
            },
        }
    )

    standard = load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")
    if scale == "auto":
        spec_2d.sheet.scale = _auto_projection_scale(spec_2d, standard)
        try:
            plan_layout(spec_2d, standard)
        except LayoutOverflowError as err:
            if ":" in err.suggested_scale:
                spec_2d.sheet.scale = err.suggested_scale
    if review_shaft_diameter:
        from .projected_shaft import apply_shaft_review

        spec_2d, warning = apply_shaft_review(spec_2d, standard, shaft, sid)
        dimension_meta = spec_2d.geometry.parameters["dimension_metadata"]
        sec_warnings.append(warning)

    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe
    from cad_skill_core.task import prepare_task, require_task_file, validate_work_identity
    from ._projection_output import reserve_sheet_task

    task_dir = reserve_sheet_task(output_dir)
    out_p = task_dir.parent
    paths = prepare_task(task_dir)
    validate_work_identity(paths)
    with (paths.work / "drawing-spec.json").open("x", encoding="utf-8") as spec_file:
        spec_file.write(spec_2d.model_dump_json(indent=2))

    task_res = run_task(task_dir, PipelineOptions(run_autocad=False))
    published = {}
    if task_res.status in {"passed", "complete", "partial"}:
        for ext in ("svg", "png", "dxf"):
            source = paths.output / f"drawing.{ext}"
            if source in task_res.outputs:
                source = require_task_file(source, task_dir, source.name)
                published[ext] = str(_publish_output_safe(source, out_p / f"projected_2d.{ext}"))

    passed = "dxf" in published
    bom_files = {}
    if assembly is not None:
        from .projected_assembly import publish_projected_assembly

        bom_files = publish_projected_assembly(assembly, out_p)
    return {
        "status": ("partial" if needs_review else "passed") if passed else "failed",
        "task_status": task_res.status,
        "source_3d_path": str(src_p),
        "source_import": source_info,
        "drawing_type": spec_2d.project.drawing_type,
        "on_sheet_bom_count": len(table),
        "assembly": ({k: assembly[k] for k in (
            "status", "geometry_status", "geometry_engine", "root_name", "unique_part_count", "total_leaf_instances",
        )} if assembly is not None else None),
        **bom_files,
        "section_mode": section_mode,
        "section_metadata": section_meta,
        "empty_section": bool(section_meta.get("empty_section", False)),
        "warnings": sec_warnings,
        "views": vw_list,
        "view_order": vw_list,
        "sheet_size": spec_2d.sheet.size,
        "dimension_metadata": dimension_meta,
        "scale": getattr(task_res, "published_sheet_scale", None) or spec_2d.sheet.scale,
        "entity_count": len(entities),
        "visible_outline_count": sum(1 for e in entities if getattr(e, "layer", "") == "OUTLINE"),
        "hidden_edge_count": sum(1 for e in entities if getattr(e, "layer", "") == "HIDDEN"),
        "hatch_count": sum(1 for e in entities if getattr(e, "layer", "") == "HATCH"),
        "dxf_path": published.get("dxf"),
        "svg_path": published.get("svg"),
        "png_path": published.get("png"),
        "task_dir": str(task_dir),
        "audit_path": str(task_res.audit_path),
    }


from .step_hlr import project_step_analytic_views  # noqa: E402,F401

