"""3D OCP B-Rep Feature-Level DFM Analyzer & Autonomous Closed-Loop Remediation Engine (`cad-brep-dfm-report/v1`).

Provides:
1. `analyze_brep_dfm`: Exact `1e-4 mm` OpenCASCADE B-Rep manufacturability analysis (`engine="ocp_brep"`) using:
   - `BRepAdaptor_Surface` (`Plane`, `Cylinder`, `Cone`, `Torus`, `BSpline`) + `BRepGProp_Face` outward solid normals;
   - `BRepExtrema_DistShapeShape` + `BRepClass3d_SolidClassifier` for thin walls (`THIN_WALL_3D`) & blind-hole floors (`BLIND_HOLE_THIN_FLOOR`);
   - Coaxial cylindrical feature clustering for deep-hole aspect ratio (`DEEP_HOLE_LD_RATIO`) & concave corner fillets (`INTERNAL_CORNER_RADIUS`);
   - `IntCurvesFace_ShapeIntersector` bidirectional `±tool_axis` ray casting for 3-axis CNC undercuts (`CNC_UNDERCUT_3AXIS`, e.g., T-slots, dovetails, internal grooves);
   - Deterministic pure-Python `SolidMesh3D` fallback (`engine="mesh_fallback"`, `ocp_available=False`) when `OCP` is absent in headless CI.
2. `apply_dfm_remediation_patches`: Autonomous closed-loop self-healing across:
   - 2D `.dxf` drawings (shifting holes inward, adjusting hole/outer radii, expanding plate envelopes);
   - 3D parametric fixture & part configurations (`DrillingJigConfig`, parametric spec dicts);
   - Direct 3D `.step` / `TopoDS_Shape` / `SolidMesh3D` solids (thickening thin walls & blind-hole floors, relieving deep holes & small internal fillets, and opening/filling 3-axis CNC undercuts), re-running DFM to verify `0` violations.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from io import BytesIO
import math
import os
from pathlib import Path
import sys
import tempfile
from threading import local
from typing import Any

from cad_skill_core.dxf_metadata import save_dxf
import ezdxf
import numpy as np


def _is_ocp_available() -> bool:
    """Dynamically check OpenCASCADE (`OCP`) availability, honoring `sys.modules['OCP'] = None` mocks."""
    if "OCP" in sys.modules and sys.modules["OCP"] is None:
        return False
    try:
        import OCP  # noqa: F401
        from OCP.BRepAdaptor import BRepAdaptor_Surface  # noqa: F401
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape  # noqa: F401
        from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector  # noqa: F401

        return True
    except Exception:
        return False


def _normalize_tool_axis(tool_axis: Sequence[float]) -> tuple[float, float, float]:
    if not isinstance(tool_axis, Sequence) or len(tool_axis) != 3:
        raise ValueError(f"tool_axis must be a 3-element numeric vector, got {tool_axis!r}")
    ax, ay, az = float(tool_axis[0]), float(tool_axis[1]), float(tool_axis[2])
    if not (math.isfinite(ax) and math.isfinite(ay) and math.isfinite(az)):
        raise ValueError(f"tool_axis must contain finite numbers, got {tool_axis!r}")
    mag = math.sqrt(ax * ax + ay * ay + az * az)
    if mag <= 1e-12:
        raise ValueError("tool_axis must be non-zero")
    return (ax / mag, ay / mag, az / mag)


def _validate_dfm_thresholds(
    *,
    min_wall_mm: float,
    min_floor_mm: float,
    max_hole_ld: float,
    min_internal_radius_mm: float,
) -> None:
    for name, val, allow_zero in (
        ("min_wall_mm", min_wall_mm, False),
        ("min_floor_mm", min_floor_mm, False),
        ("max_hole_ld", max_hole_ld, False),
        ("min_internal_radius_mm", min_internal_radius_mm, True),
    ):
        fv = float(val)
        if not math.isfinite(fv) or (fv < 0.0 if allow_zero else fv <= 0.0):
            op = ">= 0" if allow_zero else "> 0"
            raise ValueError(f"{name} must be finite and {op}, got {val!r}")


def _canonicalize_axis_dir(vec: np.ndarray) -> np.ndarray:
    v = np.asarray(vec, dtype=np.float64)
    n = math.sqrt(float(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]))
    if n <= 1e-12:
        return np.array([0.0, 0.0, 1.0], dtype=np.float64)
    v = v / n
    # Canonical hemisphere so parallel/anti-parallel axes hash identically
    if v[2] < -1e-6 or (abs(v[2]) <= 1e-6 and (v[1] < -1e-6 or (abs(v[1]) <= 1e-6 and v[0] < 0.0))):
        v = -v
    return v


def _axis_perp_foot(origin: np.ndarray, axis_unit: np.ndarray) -> np.ndarray:
    p = np.asarray(origin, dtype=np.float64)
    return p - float(np.dot(p, axis_unit)) * axis_unit


def _write_ocp_shape_to_step(shape: Any, output_step: Path) -> Path:
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    dest = Path(output_step).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".brep-dfm-", dir=dest.parent) as td:
        staged = Path(td) / "healed.step"
        writer = STEPControl_Writer()
        proc = writer.WS().TransferWriter().FinderProcess()
        proc.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
        if writer.Transfer(shape, STEPControl_AsIs) != IFSelect_RetDone:
            raise RuntimeError("OpenCASCADE failed to transfer healed B-Rep shape to STEP")
        with staged.open("wb") as fh:
            if writer.WriteStream(fh) != IFSelect_RetDone:
                raise OSError(f"OpenCASCADE failed to write STEP stream to {dest}")
        os.replace(staged, dest)
    return dest


def _load_ocp_shape(step_or_shape: Any) -> Any:
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopoDS import TopoDS_Shape

    if isinstance(step_or_shape, TopoDS_Shape):
        if step_or_shape.IsNull():
            raise ValueError("supplied TopoDS_Shape is null")
        return step_or_shape

    if isinstance(step_or_shape, (str, Path)):
        p = Path(step_or_shape).expanduser().resolve(strict=True)
        if p.suffix.lower() not in {".step", ".stp"}:
            return None
        reader = STEPControl_Reader()
        if reader.ReadFile(str(p)) != IFSelect_RetDone:
            raise ValueError(f"OpenCASCADE could not read STEP file: {p.name}")
        reader.SetSystemLengthUnit(1.0)
        n_roots = reader.NbRootsForTransfer()
        if n_roots == 0 or reader.TransferRoots() == 0:
            raise ValueError(f"STEP file '{p.name}' contains no transferable roots")
        shape = reader.OneShape()
        if shape.IsNull():
            raise ValueError(f"STEP file '{p.name}' transferred a null shape")
        return shape

    return None


def _analyze_with_ocp_brep(
    shape: Any,
    *,
    min_wall_mm: float,
    min_floor_mm: float,
    max_hole_ld: float,
    min_internal_radius_mm: float,
    u_tool: tuple[float, float, float],
) -> dict[str, Any]:
    from OCP.Bnd import Bnd_Box
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepGProp import BRepGProp, BRepGProp_Face
    from OCP.BRepTopAdaptor import BRepTopAdaptor_FClass2d
    from OCP.ElSLib import ElSLib
    from OCP.GeomAbs import (
        GeomAbs_BSplineSurface,
        GeomAbs_Circle,
        GeomAbs_Cone,
        GeomAbs_Cylinder,
        GeomAbs_Line,
        GeomAbs_Plane,
        GeomAbs_Torus,
    )
    from OCP.GProp import GProp_GProps
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_IN, TopAbs_SOLID, TopAbs_WIRE
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.TopTools import TopTools_IndexedMapOfShape
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt, gp_Pnt2d, gp_Vec

    tool_np = np.asarray(u_tool, dtype=np.float64)

    # Pre-load fast BVH shape intersector once for both interior wall verification and ±tool_axis undercut rays
    isec = IntCurvesFace_ShapeIntersector()
    isec.Load(shape, 1e-3)

    # Fallback solid classifier only for torus concavity edge cases & witness midpoint verification
    solids: list[Any] = []
    exp_sol = TopExp_Explorer(shape, TopAbs_SOLID)
    while exp_sol.More():
        solids.append(TopoDS.Solid_s(exp_sol.Current()))
        exp_sol.Next()
    classifiers: list[Any] | None = None

    def _point_inside_solid(pt_xyz: np.ndarray, tol: float = 1e-5) -> bool:
        nonlocal classifiers
        if classifiers is None:
            classifiers = [BRepClass3d_SolidClassifier(s) for s in solids] if solids else [BRepClass3d_SolidClassifier(shape)]
        gp_p = gp_Pnt(float(pt_xyz[0]), float(pt_xyz[1]), float(pt_xyz[2]))
        for clf in classifiers:
            clf.Perform(gp_p, tol)
            if clf.State() == TopAbs_IN:
                return True
        return False

    # O(F + E) face & edge indexing via `TopTools_IndexedMapOfShape` (eliminates slow pybind11 `TopTools_ListOfShape` iteration)
    face_map = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, face_map)
    n_faces = face_map.Extent()
    faces_list: list[Any] = [TopoDS.Face_s(face_map.FindKey(k)) for k in range(1, n_faces + 1)]

    edge_map = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_EDGE, edge_map)
    edge_to_faces: list[set[int]] = [set() for _ in range(edge_map.Extent() + 1)]
    face_wire_counts: list[int] = [0] * n_faces
    face_edges_list: list[list[Any]] = [[] for _ in range(n_faces)]
    for idx_f, f_obj in enumerate(faces_list):
        exp_w = TopExp_Explorer(f_obj, TopAbs_WIRE)
        w_cnt = 0
        while exp_w.More():
            w_cnt += 1
            exp_w.Next()
        face_wire_counts[idx_f] = w_cnt

        seen_e_local: set[int] = set()
        exp_e = TopExp_Explorer(f_obj, TopAbs_EDGE)
        while exp_e.More():
            cur_e = exp_e.Current()
            e_idx = edge_map.FindIndex(cur_e)
            if e_idx > 0:
                edge_to_faces[e_idx].add(idx_f)
                if e_idx not in seen_e_local:
                    seen_e_local.add(e_idx)
                    face_edges_list[idx_f].append(TopoDS.Edge_s(cur_e))
            exp_e.Next()

    adjacent_pairs: set[tuple[int, int]] = set()
    adj_neighbors: list[set[int]] = [set() for _ in range(n_faces)]
    for f_set in edge_to_faces:
        if len(f_set) < 2:
            continue
        f_sorted = sorted(f_set)
        for ia in range(len(f_sorted)):
            u_i = f_sorted[ia]
            for ib in range(ia + 1, len(f_sorted)):
                v_i = f_sorted[ib]
                adjacent_pairs.add((u_i, v_i))
                adj_neighbors[u_i].add(v_i)
                adj_neighbors[v_i].add(u_i)

    face_counts: dict[str, int] = {
        "Plane": 0,
        "Cylinder": 0,
        "Cone": 0,
        "Torus": 0,
        "BSpline": 0,
        "Other": 0,
    }

    def _get_face_area(rec_f: dict[str, Any]) -> float:
        cached_a = rec_f.get("area_mm2")
        if cached_a is not None:
            return float(cached_a)
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(rec_f["face"], props)
        val_a = float(props.Mass())
        rec_f["area_mm2"] = val_a
        return val_a

    def _get_f_cls2d(rec_f: dict[str, Any]) -> Any:
        fc = rec_f.get("f_cls2d")
        if fc is None:
            fc = BRepTopAdaptor_FClass2d(rec_f["face"], 1e-5)
            rec_f["f_cls2d"] = fc
        return fc

    _uv_grid_3 = np.array([0.2, 0.5, 0.8], dtype=np.float64)
    face_records: list[dict[str, Any]] = []
    for idx_f, face in enumerate(faces_list):
        surf = BRepAdaptor_Surface(face, True)
        stype = surf.GetType()
        if stype == GeomAbs_Plane:
            kind_str = "Plane"
        elif stype == GeomAbs_Cylinder:
            kind_str = "Cylinder"
        elif stype == GeomAbs_Cone:
            kind_str = "Cone"
        elif stype == GeomAbs_Torus:
            kind_str = "Torus"
        elif stype == GeomAbs_BSplineSurface:
            kind_str = "BSpline"
        else:
            kind_str = "Other"
        face_counts[kind_str] += 1

        bf = BRepGProp_Face(face)
        u0, u1, v0, v1 = bf.Bounds()
        n_wires_f = face_wire_counts[idx_f]
        uniq_edges_f = face_edges_list[idx_f]

        # Fast-path detection for untrimmed rectangular-UV Cylinder & Plane faces (O(1) analytic area & UV sampling)
        is_untrimmed_cyl = False
        is_rect_plane = False
        if kind_str == "Cylinder" and n_wires_f == 1 and len(uniq_edges_f) <= 4:
            cyl_tmp = surf.Cylinder()
            c_ax_dir = cyl_tmp.Axis().Direction()
            all_iso = True
            for ed_f in uniq_edges_f:
                ac_e = BRepAdaptor_Curve(ed_f)
                ct_e = ac_e.GetType()
                if ct_e == GeomAbs_Circle:
                    if abs(ac_e.Circle().Axis().Direction().Dot(c_ax_dir)) < 0.9999:
                        all_iso = False
                        break
                elif ct_e == GeomAbs_Line:
                    if abs(ac_e.Line().Direction().Dot(c_ax_dir)) < 0.9999:
                        all_iso = False
                        break
                else:
                    all_iso = False
                    break
            is_untrimmed_cyl = all_iso
        elif kind_str == "Plane" and n_wires_f == 1 and len(uniq_edges_f) == 4:
            pln_tmp = surf.Plane()
            px_dir = pln_tmp.XAxis().Direction()
            py_dir = pln_tmp.YAxis().Direction()
            all_ortho_lines = True
            for ed_f in uniq_edges_f:
                ac_e = BRepAdaptor_Curve(ed_f)
                if ac_e.GetType() != GeomAbs_Line:
                    all_ortho_lines = False
                    break
                ld_e = ac_e.Line().Direction()
                if max(abs(ld_e.Dot(px_dir)), abs(ld_e.Dot(py_dir))) < 0.9999:
                    all_ortho_lines = False
                    break
            is_rect_plane = all_ortho_lines

        f_cls2d_cached: Any | None = None
        area_mm2: float | None = None
        cyl_extra: dict[str, Any] | None = None

        if is_untrimmed_cyl:
            cyl = surf.Cylinder()
            pos_c = cyl.Position()
            c_loc = pos_c.Location()
            c_dir = pos_c.Direction()
            x_dir = pos_c.XDirection()
            y_dir = pos_c.YDirection()
            ax_org = np.array([c_loc.X(), c_loc.Y(), c_loc.Z()], dtype=np.float64)
            c_dir_raw = np.array([c_dir.X(), c_dir.Y(), c_dir.Z()], dtype=np.float64)
            x_dir_np = np.array([x_dir.X(), x_dir.Y(), x_dir.Z()], dtype=np.float64)
            y_dir_np = np.array([y_dir.X(), y_dir.Y(), y_dir.Z()], dtype=np.float64)
            ax_dir = _canonicalize_axis_dir(c_dir_raw)
            rad = float(cyl.Radius())

            # Single midpoint normal call establishes exact outward B-Rep orientation (concave vs convex)
            u_mid = 0.5 * (u0 + u1)
            v_mid = 0.5 * (v0 + v1)
            p_gp = gp_Pnt()
            n_gp = gp_Vec()
            bf.Normal(u_mid, v_mid, p_gp, n_gp)
            nm = max(n_gp.Magnitude(), 1e-12)
            mid_pt_chk = np.array([p_gp.X(), p_gp.Y(), p_gp.Z()], dtype=np.float64)
            mid_nrm_chk = np.array([n_gp.X() / nm, n_gp.Y() / nm, n_gp.Z() / nm], dtype=np.float64)
            rad_mid_out = math.cos(u_mid) * x_dir_np + math.sin(u_mid) * y_dir_np
            is_concave = bool(float(np.dot(mid_nrm_chk, rad_mid_out)) < 0.0)
            nrm_sign = -1.0 if is_concave else 1.0

            u_vals = u0 + _uv_grid_3 * (u1 - u0)
            v_vals = v0 + _uv_grid_3 * (v1 - v0)
            cos_u = np.cos(u_vals)
            sin_u = np.sin(u_vals)
            rad_dirs_u = cos_u[:, None] * x_dir_np[None, :] + sin_u[:, None] * y_dir_np[None, :]  # (3, 3)
            nrms_u = nrm_sign * rad_dirs_u  # (3, 3)
            pts_grid = (
                ax_org[None, None, :]
                + rad * rad_dirs_u[:, None, :]
                + v_vals[None, :, None] * c_dir_raw[None, None, :]
            )  # (3, 3, 3)
            sample_pts_np = pts_grid.reshape(9, 3)
            sample_nrms_np = np.repeat(nrms_u, 3, axis=0)
            uv_samples = [(sample_pts_np[k], sample_nrms_np[k]) for k in range(9)]
            mid_pt = sample_pts_np[4]
            mid_nrm = sample_nrms_np[4]
            area_mm2 = rad * abs(float(u1 - u0)) * abs(float(v1 - v0))
            sweep_deg = math.degrees(abs(float(u1 - u0)))
            s0 = float(np.dot(ax_org + float(v0) * c_dir_raw, ax_dir))
            s1 = float(np.dot(ax_org + float(v1) * c_dir_raw, ax_dir))
            cyl_extra = {
                "cyl_axis_origin": ax_org,
                "cyl_axis_dir": ax_dir,
                "cyl_axis_raw": c_dir_raw,
                "cyl_radius_mm": rad,
                "is_concave": is_concave,
                "is_untrimmed_cyl": True,
                "cyl_u_pts_mid_v": ax_org[None, :] + rad * rad_dirs_u + v_mid * c_dir_raw[None, :],
                "cyl_u_nrms": nrms_u,
                "cyl_v_offsets_from_mid": v_vals - v_mid,
                "sweep_deg": sweep_deg,
                "axial_span": (min(s0, s1), max(s0, s1)),
            }
        elif is_rect_plane:
            pln_obj = surf.Plane()
            p_gp = gp_Pnt()
            n_gp = gp_Vec()
            u_mid, v_mid = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
            bf.Normal(u_mid, v_mid, p_gp, n_gp)
            nm = max(n_gp.Magnitude(), 1e-12)
            mid_nrm = np.array([n_gp.X() / nm, n_gp.Y() / nm, n_gp.Z() / nm], dtype=np.float64)
            p_loc = pln_obj.Location()
            px_d = pln_obj.XAxis().Direction()
            py_d = pln_obj.YAxis().Direction()
            org_p = np.array([p_loc.X(), p_loc.Y(), p_loc.Z()], dtype=np.float64)
            ux_p = np.array([px_d.X(), px_d.Y(), px_d.Z()], dtype=np.float64)
            uy_p = np.array([py_d.X(), py_d.Y(), py_d.Z()], dtype=np.float64)
            u_vals = u0 + _uv_grid_3 * (u1 - u0)
            v_vals = v0 + _uv_grid_3 * (v1 - v0)
            pts_grid = (
                org_p[None, None, :]
                + u_vals[:, None, None] * ux_p[None, None, :]
                + v_vals[None, :, None] * uy_p[None, None, :]
            )
            sample_pts_np = pts_grid.reshape(9, 3)
            sample_nrms_np = np.repeat(mid_nrm[None, :], 9, axis=0)
            uv_samples = [(sample_pts_np[k], mid_nrm) for k in range(9)]
            mid_pt = sample_pts_np[4]
            area_mm2 = abs(float(u1 - u0)) * abs(float(v1 - v0))
        else:
            f_cls2d_cached = BRepTopAdaptor_FClass2d(face, 1e-5)
            uv_samples = []
            for fu in (0.2, 0.5, 0.8):
                u_s = u0 + fu * (u1 - u0)
                for fv in (0.2, 0.5, 0.8):
                    v_s = v0 + fv * (v1 - v0)
                    if f_cls2d_cached.Perform(gp_Pnt2d(u_s, v_s)) == TopAbs_IN:
                        p_gp = gp_Pnt()
                        n_gp = gp_Vec()
                        bf.Normal(u_s, v_s, p_gp, n_gp)
                        nm = n_gp.Magnitude()
                        if nm > 1e-12:
                            p_arr = np.array([p_gp.X(), p_gp.Y(), p_gp.Z()], dtype=np.float64)
                            n_arr = np.array([n_gp.X() / nm, n_gp.Y() / nm, n_gp.Z() / nm], dtype=np.float64)
                            uv_samples.append((p_arr, n_arr))

            if not uv_samples:
                # Denser fallback scan for narrow perforated rings / thin annular plates
                for fu in (0.04, 0.12, 0.28, 0.5, 0.72, 0.88, 0.96):
                    u_s = u0 + fu * (u1 - u0)
                    for fv in (0.04, 0.12, 0.28, 0.5, 0.72, 0.88, 0.96):
                        v_s = v0 + fv * (v1 - v0)
                        if f_cls2d_cached.Perform(gp_Pnt2d(u_s, v_s)) == TopAbs_IN:
                            p_gp = gp_Pnt()
                            n_gp = gp_Vec()
                            bf.Normal(u_s, v_s, p_gp, n_gp)
                            nm = n_gp.Magnitude()
                            if nm > 1e-12:
                                p_arr = np.array([p_gp.X(), p_gp.Y(), p_gp.Z()], dtype=np.float64)
                                n_arr = np.array([n_gp.X() / nm, n_gp.Y() / nm, n_gp.Z() / nm], dtype=np.float64)
                                uv_samples.append((p_arr, n_arr))
                            if len(uv_samples) >= 8:
                                break
                    if len(uv_samples) >= 8:
                        break

            if not uv_samples:
                p_gp = gp_Pnt()
                n_gp = gp_Vec()
                bf.Normal(0.5 * (u0 + u1), 0.5 * (v0 + v1), p_gp, n_gp)
                nm = max(n_gp.Magnitude(), 1e-12)
                uv_samples.append(
                    (
                        np.array([p_gp.X(), p_gp.Y(), p_gp.Z()], dtype=np.float64),
                        np.array([n_gp.X() / nm, n_gp.Y() / nm, n_gp.Z() / nm], dtype=np.float64),
                    )
                )

            mid_pt, mid_nrm = uv_samples[len(uv_samples) // 2]
            sample_pts_np = np.vstack([sp for sp, _ in uv_samples])
            sample_nrms_np = np.vstack([sn for _, sn in uv_samples])

        fbox = Bnd_Box()
        BRepBndLib.Add_s(face, fbox, True)
        bx0, by0, bz0, bx1, by1, bz1 = fbox.Get()

        rec: dict[str, Any] = {
            "index": idx_f,
            "face": face,
            "surf": surf,
            "bf": bf,
            "f_cls2d": f_cls2d_cached,
            "kind": kind_str,
            "is_rect_plane": is_rect_plane,
            "mid_pt": mid_pt,
            "mid_nrm": mid_nrm,
            "samples": uv_samples,
            "sample_pts_np": sample_pts_np,
            "sample_nrms_np": sample_nrms_np,
            "bbox": (float(bx0), float(by0), float(bz0), float(bx1), float(by1), float(bz1)),
            "area_mm2": area_mm2,
            "u_bounds": (float(u0), float(u1)),
            "v_bounds": (float(v0), float(v1)),
        }

        if kind_str == "Cylinder":
            if cyl_extra is not None:
                rec.update(cyl_extra)
            else:
                cyl = surf.Cylinder()
                c_loc = cyl.Axis().Location()
                c_dir = cyl.Axis().Direction()
                ax_org = np.array([c_loc.X(), c_loc.Y(), c_loc.Z()], dtype=np.float64)
                c_dir_raw = np.array([c_dir.X(), c_dir.Y(), c_dir.Z()], dtype=np.float64)
                ax_dir = _canonicalize_axis_dir(c_dir_raw)
                rad = float(cyl.Radius())
                foot_mid = ax_org + float(np.dot(mid_pt - ax_org, ax_dir)) * ax_dir
                radial_out = mid_pt - foot_mid
                rn = math.sqrt(float(np.dot(radial_out, radial_out)))
                is_concave = bool(rn > 1e-9 and float(np.dot(mid_nrm, radial_out / rn)) < -0.25)
                sweep_deg = math.degrees(abs(float(u1 - u0)))
                p_v0 = ax_org + float(v0) * c_dir_raw
                p_v1 = ax_org + float(v1) * c_dir_raw
                s0 = float(np.dot(p_v0, ax_dir))
                s1 = float(np.dot(p_v1, ax_dir))
                rec.update(
                    {
                        "cyl_axis_origin": ax_org,
                        "cyl_axis_dir": ax_dir,
                        "cyl_axis_raw": c_dir_raw,
                        "cyl_radius_mm": rad,
                        "is_concave": is_concave,
                        "is_untrimmed_cyl": False,
                        "sweep_deg": sweep_deg,
                        "axial_span": (min(s0, s1), max(s0, s1)),
                    }
                )
        elif kind_str == "Torus":
            tor = surf.Torus()
            minor_r = float(tor.MinorRadius())
            c_loc = tor.Axis().Location()
            c_dir = tor.Axis().Direction()
            ax_org = np.array([c_loc.X(), c_loc.Y(), c_loc.Z()], dtype=np.float64)
            ax_dir = _canonicalize_axis_dir(np.array([c_dir.X(), c_dir.Y(), c_dir.Z()], dtype=np.float64))
            u_m, v_m = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
            dv = min(0.25, 0.35 * abs(v1 - v0))
            pa_gp, pb_gp = gp_Pnt(), gp_Pnt()
            na_gp, nb_gp = gp_Vec(), gp_Vec()
            bf.Normal(u_m, max(v0, v_m - dv), pa_gp, na_gp)
            bf.Normal(u_m, min(v1, v_m + dv), pb_gp, nb_gp)
            chord_mid = np.array(
                [0.5 * (pa_gp.X() + pb_gp.X()), 0.5 * (pa_gp.Y() + pb_gp.Y()), 0.5 * (pa_gp.Z() + pb_gp.Z())],
                dtype=np.float64,
            )
            is_concave_t = not _point_inside_solid(chord_mid, tol=1e-5) and float(np.dot(chord_mid - mid_pt, mid_nrm)) > 1e-6
            rec.update(
                {
                    "torus_minor_radius_mm": minor_r,
                    "is_concave": is_concave_t,
                    "sweep_deg": math.degrees(abs(float(v1 - v0))),
                    "cyl_axis_origin": ax_org,
                    "cyl_axis_dir": ax_dir,
                }
            )
        face_records.append(rec)

    # 1. Cluster coaxial concave cylindrical faces into unified holes vs concave corner fillets via O(H) spatial hash
    hole_clusters: list[dict[str, Any]] = []
    hole_grid: dict[tuple[int, int, int, int], list[dict[str, Any]]] = defaultdict(list)
    concave_fillets: list[dict[str, Any]] = []

    for rec in face_records:
        if rec["kind"] == "Cylinder" and rec.get("is_concave"):
            ax_d = rec["cyl_axis_dir"]
            foot = _axis_perp_foot(rec["cyl_axis_origin"], ax_d)
            rec["cyl_foot"] = foot
            rad = float(rec["cyl_radius_mm"])
            qf0 = int(math.floor(float(foot[0]) * 20.0))
            qf1 = int(math.floor(float(foot[1]) * 20.0))
            qf2 = int(math.floor(float(foot[2]) * 20.0))
            qr = int(math.floor(rad * 100.0))
            matched = False
            seen_cl_ids: set[int] = set()
            for dx_h in (-1, 0, 1):
                for dy_h in (-1, 0, 1):
                    for dz_h in (-1, 0, 1):
                        for dr_h in (-1, 0, 1):
                            b_list = hole_grid.get((qf0 + dx_h, qf1 + dy_h, qf2 + dz_h, qr + dr_h))
                            if not b_list:
                                continue
                            for cl in b_list:
                                cid_obj = id(cl)
                                if cid_obj in seen_cl_ids:
                                    continue
                                seen_cl_ids.add(cid_obj)
                                df_cl = cl["foot"] - foot
                                if (
                                    float(np.dot(cl["axis_dir"], ax_d)) >= 0.999
                                    and float(np.dot(df_cl, df_cl)) <= 1e-4
                                    and abs(cl["radius_mm"] - rad) <= 1e-3
                                ):
                                    cl["face_indices"].append(rec["index"])
                                    cl["sweep_deg"] += float(rec["sweep_deg"])
                                    cl["s_min"] = min(cl["s_min"], rec["axial_span"][0])
                                    cl["s_max"] = max(cl["s_max"], rec["axial_span"][1])
                                    matched = True
                                    break
                            if matched:
                                break
                        if matched:
                            break
                    if matched:
                        break
                if matched:
                    break
            if not matched:
                new_cl = {
                    "axis_dir": ax_d,
                    "foot": foot,
                    "radius_mm": rad,
                    "face_indices": [rec["index"]],
                    "sweep_deg": float(rec["sweep_deg"]),
                    "s_min": float(rec["axial_span"][0]),
                    "s_max": float(rec["axial_span"][1]),
                }
                hole_clusters.append(new_cl)
                hole_grid[(qf0, qf1, qf2, qr)].append(new_cl)
        elif rec["kind"] == "Torus" and rec.get("is_concave"):
            if float(rec["torus_minor_radius_mm"]) < 100.0 and float(rec["sweep_deg"]) < 210.0:
                concave_fillets.append(
                    {
                        "face_index": rec["index"],
                        "radius_mm": float(rec["torus_minor_radius_mm"]),
                        "point_mm": rec["mid_pt"],
                        "normal": rec["mid_nrm"],
                        "bbox": rec["bbox"],
                    }
                )

    true_holes: list[dict[str, Any]] = []
    blind_floor_face_to_hole: dict[int, dict[str, Any]] = {}
    face_to_hole_id: dict[int, int] = {}
    for cl in hole_clusters:
        if cl["sweep_deg"] >= 210.0:
            # Find any floor face (Plane or Cone) sharing an edge with this hole's cylindrical faces and normal aligned with axis
            floor_faces: list[int] = []
            cl_face_set = set(cl["face_indices"])
            max_plane_floor_area = math.pi * (cl["radius_mm"] ** 2) * 1.35 + 1e-2
            max_cone_floor_area = math.pi * (cl["radius_mm"] ** 2) * 2.5 + 1e-2
            for f_cyl_idx in cl["face_indices"]:
                for idx_other in adj_neighbors[f_cyl_idx]:
                    if idx_other in cl_face_set:
                        continue
                    other_rec = face_records[idx_other]
                    if other_rec["kind"] == "Plane":
                        align = abs(float(np.dot(other_rec["mid_nrm"], cl["axis_dir"])))
                        if align >= 0.92:
                            ob = other_rec["bbox"]
                            # Quick AABB span upper bound before computing exact trimmed surface area
                            span_xy_max = max(ob[3] - ob[0], ob[4] - ob[1], ob[5] - ob[2])
                            if span_xy_max <= 2.4 * cl["radius_mm"] + 0.5 and _get_face_area(other_rec) <= max_plane_floor_area:
                                floor_faces.append(idx_other)
                    elif other_rec["kind"] == "Cone":
                        if _get_face_area(other_rec) <= max_cone_floor_area:
                            floor_faces.append(idx_other)
            cl["floor_face_indices"] = sorted(set(floor_faces))
            cl["is_blind"] = len(cl["floor_face_indices"]) > 0
            h_cid = len(true_holes)
            true_holes.append(cl)
            for f_cyl_idx in cl["face_indices"]:
                face_to_hole_id[f_cyl_idx] = h_cid
            for ff_idx in cl["floor_face_indices"]:
                blind_floor_face_to_hole[ff_idx] = cl
        else:
            # Partial concave cylindrical face (< 210 deg total sweep) -> internal corner fillet!
            f0_rec = face_records[cl["face_indices"][0]]
            concave_fillets.append(
                {
                    "face_index": f0_rec["index"],
                    "radius_mm": float(cl["radius_mm"]),
                    "point_mm": f0_rec["mid_pt"],
                    "normal": f0_rec["mid_nrm"],
                    "axis_dir": cl["axis_dir"],
                    "foot": cl["foot"],
                    "s_min": cl["s_min"],
                    "s_max": cl["s_max"],
                    "bbox": f0_rec["bbox"],
                }
            )

    violations: list[dict[str, Any]] = []
    patches: list[dict[str, Any]] = []
    measured_walls: list[float] = []
    measured_floors: list[float] = []
    measured_lds: list[float] = []
    measured_radii: list[float] = []

    # 2. Vectorized NumPy broad-phase AABB + normal opposition + parallel analytic pruning, followed by
    #    analytic CYL-CYL / PLN-PLN exact thickness fast-paths & `BRepExtrema_DistShapeShape` fallback
    wall_cap = float(min_wall_mm) * 1.05
    floor_cap = max(float(min_wall_mm), float(min_floor_mm)) * 1.05

    def _bbox_min_gap(b1: tuple[float, ...], b2: tuple[float, ...]) -> float:
        dx = max(0.0, b1[0] - b2[3], b2[0] - b1[3])
        dy = max(0.0, b1[1] - b2[4], b2[1] - b1[4])
        dz = max(0.0, b1[2] - b2[5], b2[2] - b1[5])
        return math.sqrt(dx * dx + dy * dy + dz * dz)

    def _outward_normal_at_point_on_face(rec_f: dict[str, Any], p_xyz: np.ndarray) -> np.ndarray:
        if rec_f["kind"] == "Plane":
            return rec_f["mid_nrm"]
        if rec_f["kind"] == "Cylinder":
            foot_p = rec_f["cyl_axis_origin"] + float(np.dot(p_xyz - rec_f["cyl_axis_origin"], rec_f["cyl_axis_dir"])) * rec_f["cyl_axis_dir"]
            rad_v = p_xyz - foot_p
            rn_v = math.sqrt(float(np.dot(rad_v, rad_v)))
            if rn_v > 1e-9:
                u_rad = rad_v / rn_v
                return -u_rad if rec_f.get("is_concave") else u_rad
        s_pts = rec_f["sample_pts_np"]
        diff_s = s_pts - p_xyz[None, :]
        best_idx = int(np.argmin(np.einsum("ij,ij->i", diff_s, diff_s)))
        return rec_f["sample_nrms_np"][best_idx]

    def _verify_candidate_wall_segment(
        rec_i: dict[str, Any],
        rec_j: dict[str, Any],
        dist_expect: float,
        cand_pairs_in: Sequence[tuple[np.ndarray, np.ndarray]],
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
        lateral_targets = [
            rec_i["mid_pt"],
            *[sp for sp, _ in rec_i["samples"][:4]],
            *[sp for sp, _ in rec_j["samples"][:4]],
        ]
        for c_p1, c_p2 in cand_pairs_in:
            vec_12 = c_p2 - c_p1
            v_len = math.sqrt(float(np.dot(vec_12, vec_12)))
            if abs(v_len - dist_expect) > 1e-3 or v_len <= 1e-5:
                continue
            u_12 = vec_12 / v_len
            n1 = _outward_normal_at_point_on_face(rec_i, c_p1)
            n2 = _outward_normal_at_point_on_face(rec_j, c_p2)
            if float(np.dot(u_12, n1)) > -0.45 or float(np.dot(-u_12, n2)) > -0.45:
                continue
            if float(np.dot(n1, n2)) > -0.45:
                continue

            eps_r = min(1e-3, 0.05 * v_len)
            shifts_to_try: list[tuple[np.ndarray, bool]] = [(np.zeros(3, dtype=np.float64), False)]
            in_shift_avg = 0.02 * ((rec_i["mid_pt"] - c_p1) + (rec_j["mid_pt"] - c_p2)) * 0.5
            in_shift_avg -= float(np.dot(in_shift_avg, u_12)) * u_12
            if float(np.dot(in_shift_avg, in_shift_avg)) > 1e-14:
                shifts_to_try.append((in_shift_avg, True))
            for lt in lateral_targets:
                d_lat = lt - c_p1
                d_lat -= float(np.dot(d_lat, u_12)) * u_12
                d_mag_sq = float(np.dot(d_lat, d_lat))
                if d_mag_sq > 1e-10:
                    d_mag = math.sqrt(d_mag_sq)
                    shifts_to_try.append((min(0.02, 0.25 * d_mag) * (d_lat / d_mag), True))

            for sh_vec, req_opp_hit in shifts_to_try:
                p1_try = c_p1 + sh_vec
                p2_try = c_p2 + sh_vec
                mid_try = 0.5 * (p1_try + p2_try)
                if not _point_inside_solid(mid_try, tol=1e-5):
                    continue
                ray_start = p1_try + eps_r * u_12
                lin_chk = gp_Lin(
                    gp_Pnt(float(ray_start[0]), float(ray_start[1]), float(ray_start[2])),
                    gp_Dir(float(u_12[0]), float(u_12[1]), float(u_12[2])),
                )
                isec.Perform(lin_chk, 0.0, v_len + 0.05)
                has_early_exit = False
                has_opp_hit = False
                if isec.IsDone():
                    for kh in range(1, isec.NbPnt() + 1):
                        w_t = float(isec.WParameter(kh))
                        if eps_r < w_t < v_len - 3.0 * eps_r:
                            has_early_exit = True
                            break
                        if abs(w_t - (v_len - eps_r)) <= max(5e-3, 4.0 * eps_r):
                            has_opp_hit = True
                if has_early_exit:
                    continue
                if req_opp_hit and not has_opp_hit:
                    continue
                return (p1_try, p2_try, n1, n2)
        return None

    candidate_pair_indices: list[tuple[int, int]] = []
    bboxes_arr = (
        np.array([r["bbox"] for r in face_records], dtype=np.float64)
        if n_faces > 0
        else np.zeros((0, 6), dtype=np.float64)
    )
    if n_faces >= 2:
        b0, b1, b2, b3, b4, b5 = (
            bboxes_arr[:, 0],
            bboxes_arr[:, 1],
            bboxes_arr[:, 2],
            bboxes_arr[:, 3],
            bboxes_arr[:, 4],
            bboxes_arr[:, 5],
        )
        dx_m = np.maximum(0.0, np.maximum(b0[:, None] - b3[None, :], b0[None, :] - b3[:, None]))
        dy_m = np.maximum(0.0, np.maximum(b1[:, None] - b4[None, :], b1[None, :] - b4[:, None]))
        dz_m = np.maximum(0.0, np.maximum(b2[:, None] - b5[None, :], b2[None, :] - b5[:, None]))
        gap_sq_m = dx_m * dx_m + dy_m * dy_m + dz_m * dz_m

        is_floor_arr = np.array([idx in blind_floor_face_to_hole for idx in range(n_faces)], dtype=bool)
        cap_sq_m = np.where(is_floor_arr[:, None] | is_floor_arr[None, :], floor_cap * floor_cap, wall_cap * wall_cap)
        valid_m = np.triu(gap_sq_m <= cap_sq_m, k=1)

        if adjacent_pairs:
            adj_arr = np.array(list(adjacent_pairs), dtype=np.intp)
            valid_m[adj_arr[:, 0], adj_arr[:, 1]] = False

        hole_id_arr = np.array([face_to_hole_id.get(idx, -(idx + 1)) for idx in range(n_faces)], dtype=np.int64)
        same_hole_m = (hole_id_arr[:, None] >= 0) & (hole_id_arr[:, None] == hole_id_arr[None, :])
        valid_m &= ~same_hole_m

        is_plane_arr = np.array([r["kind"] == "Plane" for r in face_records], dtype=bool)
        is_cyl_arr = np.array([r["kind"] == "Cylinder" for r in face_records], dtype=bool)
        mid_nrms_arr = np.vstack([r["mid_nrm"] for r in face_records])

        cand_i_arr, cand_j_arr = np.nonzero(valid_m)
        if cand_i_arr.size > 0:
            keep_cand = np.ones(cand_i_arr.shape[0], dtype=bool)

            # Prune non-opposing Plane-Plane pairs (`dot(n_i, n_j) > -0.55`)
            pp_m = is_plane_arr[cand_i_arr] & is_plane_arr[cand_j_arr]
            if np.any(pp_m):
                pp_idx = np.flatnonzero(pp_m)
                pp_dots = np.einsum("ij,ij->i", mid_nrms_arr[cand_i_arr[pp_idx]], mid_nrms_arr[cand_j_arr[pp_idx]])
                keep_cand[pp_idx[pp_dots > -0.55]] = False

            # Prune orthogonal Plane-Cylinder pairs (`|dot(n_pln, ax_cyl)| >= 0.92` => `dot(n_pln, n_cyl) >= -0.392 > -0.45`)
            pc_m = keep_cand & ((is_plane_arr[cand_i_arr] & is_cyl_arr[cand_j_arr]) | (is_cyl_arr[cand_i_arr] & is_plane_arr[cand_j_arr]))
            if np.any(pc_m):
                pc_idx = np.flatnonzero(pc_m)
                for k_pc in pc_idx.tolist():
                    ii_p = int(cand_i_arr[k_pc])
                    jj_p = int(cand_j_arr[k_pc])
                    n_pln_c = mid_nrms_arr[ii_p] if is_plane_arr[ii_p] else mid_nrms_arr[jj_p]
                    ax_cyl_c = face_records[jj_p]["cyl_axis_dir"] if is_plane_arr[ii_p] else face_records[ii_p]["cyl_axis_dir"]
                    if abs(float(np.dot(n_pln_c, ax_cyl_c))) >= 0.92:
                        keep_cand[k_pc] = False

            # Prune distant parallel Cylinder-Cylinder pairs
            cc_m = keep_cand & is_cyl_arr[cand_i_arr] & is_cyl_arr[cand_j_arr]
            if np.any(cc_m):
                cc_idx = np.flatnonzero(cc_m)
                gi = cand_i_arr[cc_idx]
                gj = cand_j_arr[cc_idx]
                ax_i = np.vstack([face_records[int(ci)]["cyl_axis_dir"] for ci in gi])
                ax_j = np.vstack([face_records[int(cj)]["cyl_axis_dir"] for cj in gj])
                par_m = np.einsum("ij,ij->i", ax_i, ax_j) >= 0.9999
                if np.any(par_m):
                    p_sub = cc_idx[par_m]
                    gi_p = cand_i_arr[p_sub]
                    gj_p = cand_j_arr[p_sub]
                    ax_p = ax_i[par_m]
                    org_i = np.vstack([face_records[int(ci)]["cyl_axis_origin"] for ci in gi_p])
                    org_j = np.vstack([face_records[int(cj)]["cyl_axis_origin"] for cj in gj_p])
                    ri_v = np.array([face_records[int(ci)]["cyl_radius_mm"] for ci in gi_p], dtype=np.float64)
                    rj_v = np.array([face_records[int(cj)]["cyl_radius_mm"] for cj in gj_p], dtype=np.float64)
                    ci_conc = np.array([bool(face_records[int(ci)].get("is_concave")) for ci in gi_p], dtype=bool)
                    cj_conc = np.array([bool(face_records[int(cj)].get("is_concave")) for cj in gj_p], dtype=bool)
                    d_org = org_i - org_j
                    proj_s = np.einsum("ij,ij->i", d_org, ax_p)
                    perp_v = d_org - proj_s[:, None] * ax_p
                    d_ax = np.sqrt(np.einsum("ij,ij->i", perp_v, perp_v))
                    pair_cap_c = np.where(is_floor_arr[gi_p] | is_floor_arr[gj_p], floor_cap, wall_cap)
                    both_conc = ci_conc & cj_conc
                    ext_far = d_ax > (ri_v + rj_v + pair_cap_c)
                    nest_far = (~both_conc) & (d_ax + np.minimum(ri_v, rj_v) < np.maximum(ri_v, rj_v)) & (
                        (np.maximum(ri_v, rj_v) - np.minimum(ri_v, rj_v) - d_ax) > pair_cap_c
                    )
                    prune_c = ext_far | nest_far
                    if np.any(prune_c):
                        keep_cand[p_sub[prune_c]] = False

            cand_i_arr = cand_i_arr[keep_cand]
            cand_j_arr = cand_j_arr[keep_cand]
            candidate_pair_indices = list(zip(cand_i_arr.tolist(), cand_j_arr.tolist()))

    for i, j in candidate_pair_indices:
        rec_i = face_records[i]
        rec_j = face_records[j]
        is_floor_pair = (i in blind_floor_face_to_hole) or (j in blind_floor_face_to_hole)
        pair_cap = floor_cap if is_floor_pair else wall_cap

        dist: float | None = None
        verified_wall: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None

        # Analytic Fast-Path A: Parallel untrimmed 360-deg Cylinder-Cylinder (concentric, eccentric, or side-by-side holes)
        if (
            rec_i["kind"] == "Cylinder"
            and rec_j["kind"] == "Cylinder"
            and rec_i.get("is_untrimmed_cyl")
            and rec_j.get("is_untrimmed_cyl")
            and abs(float(rec_i["sweep_deg"]) - 360.0) <= 1e-2
            and abs(float(rec_j["sweep_deg"]) - 360.0) <= 1e-2
            and float(np.dot(rec_i["cyl_axis_dir"], rec_j["cyl_axis_dir"])) >= 0.999999
        ):
            ax_u = rec_i["cyl_axis_dir"]
            s_ov0 = max(rec_i["axial_span"][0], rec_j["axial_span"][0])
            s_ov1 = min(rec_i["axial_span"][1], rec_j["axial_span"][1])
            if s_ov1 - s_ov0 > 1e-3:
                f_i = rec_i.get("cyl_foot")
                if f_i is None:
                    f_i = _axis_perp_foot(rec_i["cyl_axis_origin"], ax_u)
                f_j = rec_j.get("cyl_foot")
                if f_j is None:
                    f_j = _axis_perp_foot(rec_j["cyl_axis_origin"], ax_u)
                df_ij = f_j - f_i
                d_axes = math.sqrt(float(np.dot(df_ij, df_ij)))
                r_i = float(rec_i["cyl_radius_mm"])
                r_j = float(rec_j["cyl_radius_mm"])
                s_mid_ov = 0.5 * (s_ov0 + s_ov1)
                c_pairs_cyl: list[tuple[np.ndarray, np.ndarray]] = []
                cand_dist_cyl: float | None = None

                if rec_i["is_concave"] and rec_j["is_concave"] and d_axes > r_i + r_j + 1e-5:
                    cand_dist_cyl = d_axes - (r_i + r_j)
                    if cand_dist_cyl > pair_cap:
                        continue
                    u_ij = df_ij / d_axes
                    c_pairs_cyl.append((f_i + s_mid_ov * ax_u + r_i * u_ij, f_j + s_mid_ov * ax_u - r_j * u_ij))
                elif bool(rec_i["is_concave"]) != bool(rec_j["is_concave"]):
                    i_outer = not bool(rec_i["is_concave"])
                    r_out = r_i if i_outer else r_j
                    r_in = r_j if i_outer else r_i
                    if r_out > r_in + d_axes + 1e-5:
                        cand_dist_cyl = r_out - r_in - d_axes
                        if cand_dist_cyl > pair_cap:
                            continue
                        if d_axes > 1e-7:
                            u_thin = (df_ij if i_outer else -df_ij) / d_axes
                            rad_cands = [u_thin]
                        else:
                            ref_perp = np.array([1.0, 0.0, 0.0], dtype=np.float64) if abs(ax_u[0]) < 0.9 else np.array([0.0, 1.0, 0.0], dtype=np.float64)
                            u1_p = ref_perp - float(np.dot(ref_perp, ax_u)) * ax_u
                            u1_p /= math.sqrt(float(np.dot(u1_p, u1_p)))
                            u2_p = np.cross(ax_u, u1_p)
                            rad_cands = [u1_p, -u1_p, u2_p, -u2_p]
                        for u_rc in rad_cands:
                            p_i_c = f_i + s_mid_ov * ax_u + r_i * u_rc
                            p_j_c = f_j + s_mid_ov * ax_u + r_j * u_rc
                            c_pairs_cyl.append((p_i_c, p_j_c))

                if cand_dist_cyl is not None and c_pairs_cyl:
                    vw_cyl = _verify_candidate_wall_segment(rec_i, rec_j, cand_dist_cyl, c_pairs_cyl)
                    if vw_cyl is not None:
                        dist = cand_dist_cyl
                        verified_wall = vw_cyl

        # Analytic Fast-Path B: Anti-parallel Plane-Plane exact normal distance & direct UV sample projection
        elif (
            rec_i["kind"] == "Plane"
            and rec_j["kind"] == "Plane"
            and float(np.dot(rec_i["mid_nrm"], rec_j["mid_nrm"])) <= -0.999999
        ):
            n_i = rec_i["mid_nrm"]
            signed_d = float(np.dot(rec_j["mid_pt"] - rec_i["mid_pt"], -n_i))
            if signed_d <= 1e-5 or signed_d > pair_cap:
                continue
            pln_j = rec_j["surf"].Plane()
            pln_i = rec_i["surf"].Plane()
            fc_j = None if rec_j["is_rect_plane"] else _get_f_cls2d(rec_j)
            fc_i = None if rec_i["is_rect_plane"] else _get_f_cls2d(rec_i)
            uj0, uj1 = rec_j["u_bounds"]
            vj0, vj1 = rec_j["v_bounds"]
            ui0, ui1 = rec_i["u_bounds"]
            vi0, vi1 = rec_i["v_bounds"]

            c_pairs_pln: list[tuple[np.ndarray, np.ndarray]] = []
            for sp_i, sn_i in rec_i["samples"]:
                p_proj_j = sp_i - signed_d * sn_i
                u_pj, v_pj = ElSLib.Parameters_s(pln_j, gp_Pnt(float(p_proj_j[0]), float(p_proj_j[1]), float(p_proj_j[2])))
                if uj0 - 1e-5 <= u_pj <= uj1 + 1e-5 and vj0 - 1e-5 <= v_pj <= vj1 + 1e-5:
                    if fc_j is None or fc_j.Perform(gp_Pnt2d(u_pj, v_pj)) == TopAbs_IN:
                        c_pairs_pln.append((sp_i, p_proj_j))
            for sp_j, sn_j in rec_j["samples"]:
                p_proj_i = sp_j - signed_d * sn_j
                u_pi, v_pi = ElSLib.Parameters_s(pln_i, gp_Pnt(float(p_proj_i[0]), float(p_proj_i[1]), float(p_proj_i[2])))
                if ui0 - 1e-5 <= u_pi <= ui1 + 1e-5 and vi0 - 1e-5 <= v_pi <= vi1 + 1e-5:
                    if fc_i is None or fc_i.Perform(gp_Pnt2d(u_pi, v_pi)) == TopAbs_IN:
                        c_pairs_pln.append((p_proj_i, sp_j))

            if c_pairs_pln:
                vw_pln = _verify_candidate_wall_segment(rec_i, rec_j, signed_d, c_pairs_pln)
                if vw_pln is not None:
                    dist = signed_d
                    verified_wall = vw_pln

        # Exact BRepExtrema fallback for general / conical / BSpline / trimmed / staggered faces
        if verified_wall is None:
            ext = BRepExtrema_DistShapeShape(rec_i["face"], rec_j["face"])
            if not ext.IsDone() or ext.NbSolution() < 1:
                continue
            dist_ext = float(ext.Value())
            if dist_ext <= 1e-5 or dist_ext > pair_cap:
                continue

            n_sol = ext.NbSolution()
            cand_pairs: list[tuple[np.ndarray, np.ndarray]] = []
            pts1 = np.array(
                [[ext.PointOnShape1(k).X(), ext.PointOnShape1(k).Y(), ext.PointOnShape1(k).Z()] for k in range(1, n_sol + 1)],
                dtype=np.float64,
            )
            pts2 = np.array(
                [[ext.PointOnShape2(k).X(), ext.PointOnShape2(k).Y(), ext.PointOnShape2(k).Z()] for k in range(1, n_sol + 1)],
                dtype=np.float64,
            )
            diff_ext = pts2 - pts1
            d_pairs = np.sqrt(np.einsum("ij,ij->i", diff_ext, diff_ext))
            co_min = np.abs(d_pairs - dist_ext) <= 1e-3
            if int(np.sum(co_min)) >= 2:
                m_p1 = pts1[co_min].mean(axis=0)
                m_p2 = pts2[co_min].mean(axis=0)
                dm_v = m_p2 - m_p1
                if abs(math.sqrt(float(np.dot(dm_v, dm_v))) - dist_ext) <= 1e-3:
                    cand_pairs.append((m_p1, m_p2))
            for k_sol in range(n_sol):
                if abs(float(d_pairs[k_sol]) - dist_ext) <= 1e-3:
                    cand_pairs.append((pts1[k_sol], pts2[k_sol]))
            if not cand_pairs:
                cand_pairs.append((pts1[0], pts2[0]))

            if (
                rec_i["kind"] == "Plane"
                and rec_j["kind"] == "Plane"
                and float(np.dot(rec_i["mid_nrm"], rec_j["mid_nrm"])) <= -0.995
            ):
                for sp_i, sn_i in rec_i["samples"]:
                    cand_pairs.append((sp_i, sp_i - dist_ext * sn_i))
                for sp_j, sn_j in rec_j["samples"]:
                    cand_pairs.append((sp_j - dist_ext * sn_j, sp_j))

            verified_wall = _verify_candidate_wall_segment(rec_i, rec_j, dist_ext, cand_pairs)
            if verified_wall is None:
                continue
            dist = dist_ext

        assert dist is not None
        p1, p2, n1, n2 = verified_wall

        if is_floor_pair:
            measured_floors.append(dist)
            if dist < min_floor_mm - 1e-5:
                fl_idx = i if i in blind_floor_face_to_hole else j
                bk_idx = j if fl_idx == i else i
                hc_ref = blind_floor_face_to_hole[fl_idx]
                p_fl = p1 if fl_idx == i else p2
                p_bk = p2 if fl_idx == i else p1
                n_fl = n1 if fl_idx == i else n2
                feat_id = f"blind_hole_floor_{fl_idx}_{bk_idx}"
                delta = round(min_floor_mm - dist + 0.25, 4)
                violations.append(
                    {
                        "rule_id": "BLIND_HOLE_THIN_FLOOR",
                        "code": "BLIND_HOLE_THIN_FLOOR",
                        "severity": "error",
                        "feature_id": feat_id,
                        "measured_mm": round(dist, 4),
                        "threshold_mm": round(min_floor_mm, 4),
                        "witness_points_mm": [[round(float(c), 4) for c in p_fl], [round(float(c), 4) for c in p_bk]],
                        "message_zh": (
                            f"盲孔底面余厚仅 {dist:.4f} mm < 最小孔底厚度阈值 {min_floor_mm:g} mm，钻削轴向力易顶穿底面。"
                        ),
                    }
                )
                patches.append(
                    {
                        "patch_id": f"patch_{len(patches) + 1:02d}",
                        "target_feature": feat_id,
                        "patch_type": "thicken_blind_hole_floor",
                        "param_delta_mm": delta,
                        "expected_resolved_rule": "BLIND_HOLE_THIN_FLOOR",
                        "current_mm": round(dist, 4),
                        "target_mm": round(min_floor_mm, 4),
                        "geometry_hint": {
                            "hole_axis_origin_mm": [round(float(c), 5) for c in hc_ref["foot"]],
                            "hole_axis_dir": [round(float(c), 6) for c in n_fl],
                            "hole_radius_mm": round(float(hc_ref["radius_mm"]), 5),
                            "floor_point_mm": [round(float(c), 5) for c in p_fl],
                            "back_point_mm": [round(float(c), 5) for c in p_bk],
                        },
                    }
                )
        else:
            measured_walls.append(dist)
            if dist < min_wall_mm - 1e-5:
                feat_id = f"thin_wall_{i}_{j}"
                delta = round(min_wall_mm - dist + 0.25, 4)
                choose_i = (
                    True
                    if (rec_i["kind"] == "Plane" and rec_j["kind"] != "Plane")
                    else (
                        False
                        if (rec_j["kind"] == "Plane" and rec_i["kind"] != "Plane")
                        else (_get_face_area(rec_i) >= _get_face_area(rec_j))
                    )
                )
                ext_rec = rec_i if choose_i else rec_j
                ext_pt = p1 if choose_i else p2
                ext_nrm = n1 if choose_i else n2
                violations.append(
                    {
                        "rule_id": "THIN_WALL_3D",
                        "code": "THIN_WALL_3D",
                        "severity": "error",
                        "feature_id": feat_id,
                        "measured_mm": round(dist, 4),
                        "threshold_mm": round(min_wall_mm, 4),
                        "witness_points_mm": [[round(float(c), 4) for c in p1], [round(float(c), 4) for c in p2]],
                        "message_zh": (
                            f"三维实体对向表面 ({rec_i['kind']}#{i} ↔ {rec_j['kind']}#{j}) 最小净壁厚仅 "
                            f"{dist:.4f} mm < 最小壁厚阈值 {min_wall_mm:g} mm。"
                        ),
                    }
                )
                patches.append(
                    {
                        "patch_id": f"patch_{len(patches) + 1:02d}",
                        "target_feature": feat_id,
                        "patch_type": "thicken_wall",
                        "param_delta_mm": delta,
                        "expected_resolved_rule": "THIN_WALL_3D",
                        "current_mm": round(dist, 4),
                        "target_mm": round(min_wall_mm, 4),
                        "geometry_hint": {
                            "face_kind": ext_rec["kind"],
                            "face_bbox_mm": [round(float(c), 5) for c in ext_rec["bbox"]],
                            "witness_point_mm": [round(float(c), 5) for c in ext_pt],
                            "outward_normal": [round(float(c), 6) for c in ext_nrm],
                        },
                    }
                )

    # 3. Deep cylindrical holes (`DEEP_HOLE_LD_RATIO`)
    for h_idx, hc in enumerate(true_holes):
        diam = 2.0 * float(hc["radius_mm"])
        depth = float(hc["s_max"] - hc["s_min"])
        if diam <= 1e-6 or depth <= 1e-5:
            continue
        ld = depth / diam
        measured_lds.append(ld)
        if ld > max_hole_ld + 1e-5:
            feat_id = f"deep_hole_{h_idx + 1}"
            target_depth = round(0.90 * max_hole_ld * diam, 4)
            depth_reduce = round(max(0.1, depth - target_depth), 4)
            target_diam = round(depth / (0.90 * max_hole_ld), 4)
            diam_increase = round(max(0.1, target_diam - diam), 4)
            p_bot = hc["foot"] + float(hc["s_min"]) * hc["axis_dir"]
            p_top = hc["foot"] + float(hc["s_max"]) * hc["axis_dir"]
            violations.append(
                {
                    "rule_id": "DEEP_HOLE_LD_RATIO",
                    "code": "DEEP_HOLE_LD_RATIO",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_value": round(ld, 4),
                    "measured_mm": round(depth, 4),
                    "hole_diameter_mm": round(diam, 4),
                    "hole_depth_mm": round(depth, 4),
                    "ld_ratio": round(ld, 4),
                    "threshold_mm": round(max_hole_ld * diam, 4),
                    "max_hole_ld": round(max_hole_ld, 4),
                    "witness_points_mm": [[round(float(c), 4) for c in p_bot], [round(float(c), 4) for c in p_top]],
                    "message_zh": (
                        f"深孔 (⌀{diam:.3g} × 深{depth:.3g} mm) 长径比 L/D={ld:.2f} > 最大阈值 {max_hole_ld:g}，易发生钻头偏斜与排屑卡断。"
                    ),
                }
            )
            # Determine which end is closed (if blind) so plug-from-bottom heals cleanly
            floor_end = "s_min"
            if hc["floor_face_indices"]:
                fl_pt = face_records[hc["floor_face_indices"][0]]["mid_pt"]
                s_fl = float(np.dot(fl_pt, hc["axis_dir"]))
                if abs(s_fl - hc["s_max"]) < abs(s_fl - hc["s_min"]):
                    floor_end = "s_max"
            patches.append(
                {
                    "patch_id": f"patch_{len(patches) + 1:02d}",
                    "target_feature": feat_id,
                    "patch_type": "reduce_hole_ld_ratio",
                    "param_delta_mm": -depth_reduce if hc["is_blind"] else diam_increase,
                    "expected_resolved_rule": "DEEP_HOLE_LD_RATIO",
                    "suggested_depth_delta_mm": -depth_reduce,
                    "suggested_diameter_delta_mm": diam_increase,
                    "geometry_hint": {
                        "is_blind": bool(hc["is_blind"]),
                        "floor_end": floor_end,
                        "axis_foot_mm": [round(float(c), 5) for c in hc["foot"]],
                        "axis_dir": [round(float(c), 6) for c in hc["axis_dir"]],
                        "s_min": round(float(hc["s_min"]), 5),
                        "s_max": round(float(hc["s_max"]), 5),
                        "radius_mm": round(float(hc["radius_mm"]), 5),
                        "depth_reduce_mm": depth_reduce,
                        "target_radius_mm": round(0.5 * target_diam, 5),
                    },
                }
            )

    # 4. Small concave internal corner fillet radii (`INTERNAL_CORNER_RADIUS`)
    for cf_idx, cf in enumerate(concave_fillets):
        r_val = float(cf["radius_mm"])
        measured_radii.append(r_val)
        if min_internal_radius_mm > 0.0 and r_val < min_internal_radius_mm - 1e-5:
            feat_id = f"internal_fillet_{cf_idx + 1}"
            delta_r = round(min_internal_radius_mm - r_val + 0.15, 4)
            violations.append(
                {
                    "rule_id": "INTERNAL_CORNER_RADIUS",
                    "code": "INTERNAL_CORNER_RADIUS",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_mm": round(r_val, 4),
                    "threshold_mm": round(min_internal_radius_mm, 4),
                    "witness_points_mm": [[round(float(c), 4) for c in cf["point_mm"]]],
                    "message_zh": (
                        f"内凹圆角半径 R={r_val:.4f} mm < 最小刀具内圆角阈值 R{min_internal_radius_mm:g} mm，标准立铣刀无法清根。"
                    ),
                }
            )
            patches.append(
                {
                    "patch_id": f"patch_{len(patches) + 1:02d}",
                    "target_feature": feat_id,
                    "patch_type": "enlarge_internal_corner_radius",
                    "param_delta_mm": delta_r,
                    "expected_resolved_rule": "INTERNAL_CORNER_RADIUS",
                    "current_mm": round(r_val, 4),
                    "target_mm": round(min_internal_radius_mm, 4),
                    "geometry_hint": {
                        "point_mm": [round(float(c), 5) for c in cf["point_mm"]],
                        "normal": [round(float(c), 6) for c in cf["normal"]],
                        "axis_dir": [round(float(c), 6) for c in cf.get("axis_dir", tool_np)],
                        "s_min": round(float(cf.get("s_min", cf["bbox"][2])), 5),
                        "s_max": round(float(cf.get("s_max", cf["bbox"][5])), 5),
                        "current_radius_mm": round(r_val, 5),
                        "target_radius_mm": round(min_internal_radius_mm + 0.15, 5),
                        "bbox_mm": [round(float(c), 5) for c in cf["bbox"]],
                    },
                }
            )

    # 5. 3-axis CNC Undercuts (`CNC_UNDERCUT_3AXIS`) via `IntCurvesFace_ShapeIntersector` along ±tool_axis
    dir_pos = gp_Dir(float(tool_np[0]), float(tool_np[1]), float(tool_np[2]))
    dir_neg = gp_Dir(float(-tool_np[0]), float(-tool_np[1]), float(-tool_np[2]))

    ref_perp_t = (
        np.array([1.0, 0.0, 0.0], dtype=np.float64)
        if abs(float(tool_np[0])) < 0.9
        else np.array([0.0, 1.0, 0.0], dtype=np.float64)
    )
    u_p1 = ref_perp_t - float(np.dot(ref_perp_t, tool_np)) * tool_np
    u_p1 /= math.sqrt(float(np.dot(u_p1, u_p1)))
    u_p2 = np.cross(tool_np, u_p1)

    uv_grid: dict[int, list[int]] = {}
    uv_grid_get = uv_grid.get
    oversized_uv_faces: list[int] = []
    inv_uv_cell = 1.0 / 16.0
    fu0_l: list[float] = []
    fu1_l: list[float] = []
    fv0_l: list[float] = []
    fv1_l: list[float] = []
    fs0_l: list[float] = []
    fs1_l: list[float] = []
    f_pos_pln: list[bool] = []
    f_neg_pln: list[bool] = []

    if bboxes_arr.shape[0] > 0:
        # Exact intervals of every face AABB projected onto `(u_p1, u_p2, tool_np)` via support function
        b_min_xyz = bboxes_arr[:, :3]
        b_max_xyz = bboxes_arr[:, 3:]

        t_pos_mask = tool_np >= 0.0
        fs0_arr = np.sum(np.where(t_pos_mask[None, :], b_min_xyz, b_max_xyz) * tool_np[None, :], axis=1)
        fs1_arr = np.sum(np.where(t_pos_mask[None, :], b_max_xyz, b_min_xyz) * tool_np[None, :], axis=1)
        s_part_min = float(np.min(fs0_arr))
        s_part_max = float(np.max(fs1_arr))

        u1_pos_m = u_p1 >= 0.0
        u2_pos_m = u_p2 >= 0.0
        uv_pad = 0.05
        fu0_arr = np.sum(np.where(u1_pos_m[None, :], b_min_xyz, b_max_xyz) * u_p1[None, :], axis=1) - uv_pad
        fu1_arr = np.sum(np.where(u1_pos_m[None, :], b_max_xyz, b_min_xyz) * u_p1[None, :], axis=1) + uv_pad
        fv0_arr = np.sum(np.where(u2_pos_m[None, :], b_min_xyz, b_max_xyz) * u_p2[None, :], axis=1) - uv_pad
        fv1_arr = np.sum(np.where(u2_pos_m[None, :], b_max_xyz, b_min_xyz) * u_p2[None, :], axis=1) + uv_pad

        fu0_l = fu0_arr.tolist()
        fu1_l = fu1_arr.tolist()
        fv0_l = fv0_arr.tolist()
        fv1_l = fv1_arr.tolist()
        fs0_l = fs0_arr.tolist()
        fs1_l = fs1_arr.tolist()

        cu0_l = np.floor(fu0_arr * inv_uv_cell).astype(np.int64).tolist()
        cu1_l = np.floor(fu1_arr * inv_uv_cell).astype(np.int64).tolist()
        cv0_l = np.floor(fv0_arr * inv_uv_cell).astype(np.int64).tolist()
        cv1_l = np.floor(fv1_arr * inv_uv_cell).astype(np.int64).tolist()

        for f_i, rec_f in enumerate(face_records):
            if rec_f["kind"] == "Plane":
                dp_f = float(np.dot(rec_f["mid_nrm"], tool_np))
                f_pos_pln.append(dp_f >= 0.9999)
                f_neg_pln.append(dp_f <= -0.9999)
            else:
                f_pos_pln.append(False)
                f_neg_pln.append(False)

            c0u, c1u = cu0_l[f_i], cu1_l[f_i]
            c0v, c1v = cv0_l[f_i], cv1_l[f_i]
            if c0u == c1u and c0v == c1v:
                k_uv = (c0u << 32) | (c0v & 0xFFFFFFFF)
                b_uv = uv_grid_get(k_uv)
                if b_uv is None:
                    uv_grid[k_uv] = [f_i]
                else:
                    b_uv.append(f_i)
            elif (c1u - c0u + 1) * (c1v - c0v + 1) > 36:
                oversized_uv_faces.append(f_i)
            else:
                for gu in range(c0u, c1u + 1):
                    gu_sh = gu << 32
                    for gv in range(c0v, c1v + 1):
                        k_uv = gu_sh | (gv & 0xFFFFFFFF)
                        b_uv = uv_grid_get(k_uv)
                        if b_uv is None:
                            uv_grid[k_uv] = [f_i]
                        else:
                            b_uv.append(f_i)
    else:
        s_part_min, s_part_max = -1e9, 1e9

    def _cyl_generator_has_open_end(qu: float, qv: float, s_c0: float, s_c1: float, self_idx: int) -> bool:
        """Exact topological & AABB half-space certificate that +tool_np or -tool_np exits unoccluded."""
        open_pos = True
        open_neg = True
        for f_o in oversized_uv_faces:
            if f_o == self_idx:
                continue
            if qu < fu0_l[f_o] or qu > fu1_l[f_o] or qv < fv0_l[f_o] or qv > fv1_l[f_o]:
                continue
            f_s0 = fs0_l[f_o]
            f_s1 = fs1_l[f_o]
            if open_pos:
                if f_s1 > s_c1 + 1e-4 or not (f_s1 <= s_c0 + 1e-4 or (f_s0 >= s_c1 - 1e-4 and f_pos_pln[f_o])):
                    open_pos = False
            if open_neg:
                if f_s0 < s_c0 - 1e-4 or not (f_s0 >= s_c1 - 1e-4 or (f_s1 <= s_c0 + 1e-4 and f_neg_pln[f_o])):
                    open_neg = False
            if not open_pos and not open_neg:
                return False

        b_cell = uv_grid_get((math.floor(qu * inv_uv_cell) << 32) | (math.floor(qv * inv_uv_cell) & 0xFFFFFFFF))
        if b_cell:
            for f_o in b_cell:
                if f_o == self_idx:
                    continue
                if qu < fu0_l[f_o] or qu > fu1_l[f_o] or qv < fv0_l[f_o] or qv > fv1_l[f_o]:
                    continue
                f_s0 = fs0_l[f_o]
                f_s1 = fs1_l[f_o]
                if open_pos:
                    if f_s1 > s_c1 + 1e-4 or not (f_s1 <= s_c0 + 1e-4 or (f_s0 >= s_c1 - 1e-4 and f_pos_pln[f_o])):
                        open_pos = False
                if open_neg:
                    if f_s0 < s_c0 - 1e-4 or not (f_s0 >= s_c1 - 1e-4 or (f_s1 <= s_c0 + 1e-4 and f_neg_pln[f_o])):
                        open_neg = False
                if not open_pos and not open_neg:
                    return False
        return True

    def _uv_axial_bounds_at(qu: float, qv: float) -> tuple[float, float]:
        """Return `(min_s0, max_s1)` across all face AABBs covering `(qu, qv)`."""
        min_s = 1e18
        max_s = -1e18
        for f_o in oversized_uv_faces:
            if fu0_l[f_o] <= qu <= fu1_l[f_o] and fv0_l[f_o] <= qv <= fv1_l[f_o]:
                if fs0_l[f_o] < min_s:
                    min_s = fs0_l[f_o]
                if fs1_l[f_o] > max_s:
                    max_s = fs1_l[f_o]
        b_cell = uv_grid_get((math.floor(qu * inv_uv_cell) << 32) | (math.floor(qv * inv_uv_cell) & 0xFFFFFFFF))
        if b_cell:
            for f_o in b_cell:
                if fu0_l[f_o] <= qu <= fu1_l[f_o] and fv0_l[f_o] <= qv <= fv1_l[f_o]:
                    if fs0_l[f_o] < min_s:
                        min_s = fs0_l[f_o]
                    if fs1_l[f_o] > max_s:
                        max_s = fs1_l[f_o]
        return min_s, max_s

    def _ray_occluded(origin_xyz: np.ndarray, gp_d: Any) -> bool:
        lin = gp_Lin(gp_Pnt(float(origin_xyz[0]), float(origin_xyz[1]), float(origin_xyz[2])), gp_d)
        isec.Perform(lin, 1e-3, 1e6)
        if not isec.IsDone():
            return False
        for k_hit in range(1, isec.NbPnt() + 1):
            if float(isec.WParameter(k_hit)) > 1e-3:
                return True
        return False

    undercut_face_samples: list[dict[str, Any]] = []
    for rec in face_records:
        # Fast-path 1: Exterior extreme planes facing directly outward into empty half-space along ±tool_axis
        if rec["kind"] == "Plane":
            dp_pln = float(np.dot(rec["mid_nrm"], tool_np))
            s_pln = float(np.dot(rec["mid_pt"], tool_np))
            if dp_pln >= 0.999999 and s_pln >= s_part_max - 1e-4:
                continue
            if dp_pln <= -0.999999 and s_pln <= s_part_min + 1e-4:
                continue

        eps_off = 0.02
        if rec["kind"] == "Cylinder":
            eps_off = min(0.02, 0.2 * float(rec["cyl_radius_mm"]))

        f_uc_pts: list[np.ndarray] = []

        # Fast-path 2: Untrimmed cylinder parallel to `tool_axis` -> 2D projected open-mouth pruning + 3 co-linear generator queries
        if (
            rec["kind"] == "Cylinder"
            and rec.get("is_untrimmed_cyl")
            and abs(float(np.dot(rec["cyl_axis_dir"], tool_np))) >= 0.999999
        ):
            s_sign_raw = float(np.dot(rec["cyl_axis_raw"], tool_np))
            c_org = rec["cyl_axis_origin"]
            c_raw = rec["cyl_axis_raw"]
            vb0, vb1 = rec["v_bounds"]
            sv0 = float(np.dot(c_org + vb0 * c_raw, tool_np))
            sv1 = float(np.dot(c_org + vb1 * c_raw, tool_np))
            s_c0 = sv0 if sv0 <= sv1 else sv1
            s_c1 = sv1 if sv0 <= sv1 else sv0
            self_f_idx = int(rec["index"])
            u_pts_mid = rec["cyl_u_pts_mid_v"]  # (3, 3)
            u_nrms = rec["cyl_u_nrms"]  # (3, 3)
            v_offs = rec["cyl_v_offsets_from_mid"] * s_sign_raw  # (3,)
            sp_all_9 = rec["sample_pts_np"]
            for ku in range(3):
                p_air_m = u_pts_mid[ku] + eps_off * u_nrms[ku]
                qu_m = float(np.dot(p_air_m, u_p1))
                qv_m = float(np.dot(p_air_m, u_p2))
                if _cyl_generator_has_open_end(qu_m, qv_m, s_c0, s_c1, self_f_idx):
                    continue
                lin_g = gp_Lin(gp_Pnt(float(p_air_m[0]), float(p_air_m[1]), float(p_air_m[2])), dir_pos)
                isec.Perform(lin_g, -1e6, 1e6)
                if not isec.IsDone() or isec.NbPnt() == 0:
                    continue
                max_w = -1e18
                min_w = 1e18
                for kh in range(1, isec.NbPnt() + 1):
                    w_val = float(isec.WParameter(kh))
                    if w_val > max_w:
                        max_w = w_val
                    if w_val < min_w:
                        min_w = w_val
                for kv in range(3):
                    dv_w = float(v_offs[kv])
                    if max_w > dv_w + 1e-3 and min_w < dv_w - 1e-3:
                        f_uc_pts.append(sp_all_9[ku * 3 + kv])
        else:
            for sp, sn in rec["samples"]:
                p_air = sp + eps_off * sn
                dot_pos = float(np.dot(sn, tool_np))
                dot_neg = -dot_pos
                qu_s = float(np.dot(p_air, u_p1))
                qv_s = float(np.dot(p_air, u_p2))
                s_air = float(np.dot(p_air, tool_np))
                min_s_uv, max_s_uv = _uv_axial_bounds_at(qu_s, qv_s)
                if dot_pos >= -1e-3 and max_s_uv <= s_air + 1e-3:
                    continue
                if dot_neg >= -1e-3 and min_s_uv >= s_air - 1e-3:
                    continue
                if dot_pos >= -1e-3 and dot_neg >= -1e-3:
                    # Single bidirectional BVH line query when surface normal is orthogonal to `tool_axis`
                    lin_bi = gp_Lin(gp_Pnt(float(p_air[0]), float(p_air[1]), float(p_air[2])), dir_pos)
                    isec.Perform(lin_bi, -1e6, 1e6)
                    if not isec.IsDone() or isec.NbPnt() == 0:
                        continue
                    occ_pos = False
                    occ_neg = False
                    for kh in range(1, isec.NbPnt() + 1):
                        wv = float(isec.WParameter(kh))
                        if wv > 1e-3:
                            occ_pos = True
                        elif wv < -1e-3:
                            occ_neg = True
                        if occ_pos and occ_neg:
                            f_uc_pts.append(sp)
                            break
                    continue
                acc_pos = (dot_pos >= -1e-3) and (not _ray_occluded(p_air, dir_pos))
                if acc_pos:
                    continue
                acc_neg = (dot_neg >= -1e-3) and (not _ray_occluded(p_air, dir_neg))
                if acc_neg:
                    continue
                f_uc_pts.append(sp)
        if f_uc_pts:
            f_arr = np.vstack(f_uc_pts)
            all_samples_uc = len(f_uc_pts) == len(rec["samples"])
            if all_samples_uc:
                local_bbox = rec["bbox"]
            else:
                s_lo = f_arr.min(axis=0)
                s_hi = f_arr.max(axis=0)
                local_bbox = (
                    float(s_lo[0]),
                    float(s_lo[1]),
                    float(s_lo[2]),
                    float(s_hi[0]),
                    float(s_hi[1]),
                    float(s_hi[2]),
                )
            undercut_face_samples.append(
                {
                    "face_index": int(rec["index"]),
                    "points": f_arr,
                    "all_uc": all_samples_uc,
                    "bbox": local_bbox,
                }
            )

    undercut_clusters: list[list[dict[str, Any]]] = []
    if undercut_face_samples:
        n_uf = len(undercut_face_samples)
        uf_parent = list(range(n_uf))

        def _uf_find(x: int) -> int:
            while uf_parent[x] != x:
                uf_parent[x] = uf_parent[uf_parent[x]]
                x = uf_parent[x]
            return x

        def _uf_union(a: int, b: int) -> None:
            ra, rb = _uf_find(a), _uf_find(b)
            if ra != rb:
                uf_parent[rb] = ra

        cluster_gap_tol = max(8.0, 2.0 * float(min_wall_mm))
        for ia in range(n_uf):
            fa = undercut_face_samples[ia]["face_index"]
            ba = undercut_face_samples[ia]["bbox"]
            for ib in range(ia + 1, n_uf):
                fb = undercut_face_samples[ib]["face_index"]
                bb = undercut_face_samples[ib]["bbox"]
                pair_f = (min(fa, fb), max(fa, fb))
                if (pair_f in adjacent_pairs and _bbox_min_gap(ba, bb) <= cluster_gap_tol * 2.0) or (
                    _bbox_min_gap(ba, bb) <= cluster_gap_tol
                ):
                    _uf_union(ia, ib)

        grouped_uc: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for idx_u, item_u in enumerate(undercut_face_samples):
            grouped_uc[_uf_find(idx_u)].append(item_u)
        undercut_clusters = sorted(
            grouped_uc.values(),
            key=lambda cl: (min(it["bbox"][0] for it in cl), min(it["bbox"][1] for it in cl), min(it["bbox"][2] for it in cl)),
        )

        whole_box = Bnd_Box()
        BRepBndLib.Add_s(shape, whole_box)
        wx0, wy0, wz0, wx1, wy1, wz1 = whole_box.Get()

        for c_idx, cl_items in enumerate(undercut_clusters, start=1):
            uc_arr = np.vstack([it["points"] for it in cl_items])
            ux0 = min(it["bbox"][0] for it in cl_items)
            uy0 = min(it["bbox"][1] for it in cl_items)
            uz0 = min(it["bbox"][2] for it in cl_items)
            ux1 = max(it["bbox"][3] for it in cl_items)
            uy1 = max(it["bbox"][4] for it in cl_items)
            uz1 = max(it["bbox"][5] for it in cl_items)
            witness_pt = uc_arr[0]
            overhang_span = round(max(ux1 - ux0, uy1 - uy0, uz1 - uz0), 4)
            feat_id = f"cnc_undercut_{c_idx}"
            violations.append(
                {
                    "rule_id": "CNC_UNDERCUT_3AXIS",
                    "code": "CNC_UNDERCUT_3AXIS",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_mm": overhang_span,
                    "threshold_mm": 0.0,
                    "undercut_face_count": len(cl_items),
                    "witness_points_mm": [[round(float(c), 4) for c in pt] for pt in uc_arr[:4]],
                    "message_zh": (
                        f"沿三轴主轴方向 ±({u_tool[0]:g},{u_tool[1]:g},{u_tool[2]:g}) 检测到独立倒扣区 #{c_idx} "
                        f"({len(cl_items)} 个内凹/T型槽倒扣面)，标准三轴立铣无法直接加工（需改为直通敞口槽或采用 T 型铣刀/五轴工序）。"
                    ),
                }
            )
            patches.append(
                {
                    "patch_id": f"patch_{len(patches) + 1:02d}",
                    "target_feature": feat_id,
                    "patch_type": "remove_cnc_undercut",
                    "param_delta_mm": overhang_span,
                    "expected_resolved_rule": "CNC_UNDERCUT_3AXIS",
                    "geometry_hint": {
                        "undercut_bbox_mm": [round(ux0, 5), round(uy0, 5), round(uz0, 5), round(ux1, 5), round(uy1, 5), round(uz1, 5)],
                        "part_bbox_mm": [round(wx0, 5), round(wy0, 5), round(wz0, 5), round(wx1, 5), round(wy1, 5), round(wz1, 5)],
                        "sample_points_mm": [[round(float(c), 5) for c in pt] for pt in uc_arr],
                        "witness_point_mm": [round(float(c), 5) for c in witness_pt],
                        "tool_axis": [float(c) for c in u_tool],
                    },
                }
            )

    face_classification = {**face_counts, "total_faces": len(face_records)}
    return {
        "engine": "ocp_brep",
        "ocp_available": True,
        "face_classification": face_classification,
        "measured_min_wall_mm": round(min(measured_walls), 4) if measured_walls else None,
        "measured_min_floor_mm": round(min(measured_floors), 4) if measured_floors else None,
        "measured_max_hole_ld": round(max(measured_lds), 4) if measured_lds else None,
        "measured_min_internal_radius_mm": round(min(measured_radii), 4) if measured_radii else None,
        "undercut_count": len(undercut_clusters),
        "violations": violations,
        "remediation_patches": patches,
    }


def _load_fallback_mesh(step_or_shape: Any) -> Any:
    from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh, load_3d_mesh_from_file
    from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
    from cad_skill_core.modeling3d.models import Model3DSpec

    if isinstance(step_or_shape, SolidMesh3D):
        return step_or_shape
    if isinstance(step_or_shape, (str, Path)):
        p = Path(step_or_shape).expanduser().resolve(strict=True)
        try:
            return load_3d_mesh_from_file(p)
        except Exception:
            if p.suffix.lower() in {".step", ".stp"}:
                from cad_skill_core.modeling3d.step_hlr import _extract_analytic_step_fallback_mesh

                return _extract_analytic_step_fallback_mesh(p)
            raise
    if isinstance(step_or_shape, Model3DSpec):
        return build_solid_mesh(step_or_shape.solid)
    if isinstance(step_or_shape, Mapping):
        if "vertices" in step_or_shape and "faces" in step_or_shape:
            v = np.asarray(step_or_shape["vertices"], dtype=np.float64)
            f = np.asarray(step_or_shape["faces"], dtype=np.int32)
            return _weld_triangles_to_mesh(v[f])
        if "solid" in step_or_shape:
            mspec = Model3DSpec.model_validate(step_or_shape)
            return build_solid_mesh(mspec.solid)
    raise TypeError(
        f"unsupported 3D input type {type(step_or_shape).__name__} for mesh_fallback DFM analysis"
    )


def _mesh_aabb_pairs(
    lo: np.ndarray,
    hi: np.ndarray,
    tri_min: np.ndarray,
    tri_max: np.ndarray,
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield exact inclusive ray-box overlaps in bounded 2D or 3D blocks."""
    if not len(lo) or not len(tri_min):
        return
    # Sort nearby rays together so entire strips of triangles can be excluded
    # before broadcasting. A ray belongs to exactly one block, even at a seam.
    axis = int(np.ptp(lo, axis=0).argmax())
    order = np.argsort(lo[:, axis])
    for start in range(0, len(order), 128):
        block = order[start:start + 128]
        left = lo[block[0], axis]
        right = hi[block, axis].max()
        ids = np.flatnonzero((tri_max[:, axis] >= left) & (tri_min[:, axis] <= right))
        if not ids.size:
            continue
        t_lo = np.ascontiguousarray(tri_min[ids].T)
        t_hi = np.ascontiguousarray(tri_max[ids].T)
        chunk = max(1, 65536 // ids.size)
        for offset in range(0, len(block), chunk):
            rays = block[offset:offset + chunk]
            lower, upper = lo[rays], hi[rays]
            overlaps = (t_hi[0] >= lower[:, 0, None]) & (t_lo[0] <= upper[:, 0, None])
            for k in range(1, lo.shape[1]):
                overlaps &= (t_hi[k] >= lower[:, k, None]) & (t_lo[k] <= upper[:, k, None])
            ri, ti = np.nonzero(overlaps)
            if ri.size:
                yield rays[ri], ids[ti]


def _first_mesh_ray_hits(
    origins: np.ndarray,
    directions: np.ndarray,
    v0: np.ndarray,
    e1: np.ndarray,
    e2: np.ndarray,
    tri_min: np.ndarray,
    tri_max: np.ndarray,
    *,
    ray_cap: float,
    t_min: float = 1e-3,
) -> np.ndarray:
    """Nearest positive Möller–Trumbore hit per sample, or infinity for a miss."""
    first = np.full(len(origins), np.inf)
    ends = origins + ray_cap * directions
    lo = np.minimum(origins, ends) - 1e-3
    hi = np.maximum(origins, ends) + 1e-3
    # Bound the broadcast mask and gather only overlapping ray/triangle pairs.
    # The cap limits candidate boxes, not distances on a slanted triangle.
    for ri, ti in _mesh_aabb_pairs(lo, hi, tri_min, tri_max):
        h = np.cross(directions[ri], e2[ti])
        a = np.einsum("ij,ij->i", e1[ti], h)
        valid = np.abs(a) > 1e-10
        if not valid.any():
            continue
        ri, ti = ri[valid], ti[valid]
        f = 1.0 / a[valid]
        s = origins[ri] - v0[ti]
        u = f * np.einsum("ij,ij->i", s, h[valid])
        u_ok = (u >= -1e-5) & (u <= 1.0 + 1e-5)
        if not u_ok.any():
            continue
        ri, ti, f = ri[u_ok], ti[u_ok], f[u_ok]
        q = np.cross(s[u_ok], e1[ti])
        v = f * np.einsum("ij,ij->i", directions[ri], q)
        v_ok = (v >= -1e-5) & (u[u_ok] + v <= 1.0 + 1e-5)
        if not v_ok.any():
            continue
        t = f[v_ok] * np.einsum("ij,ij->i", e2[ti[v_ok]], q[v_ok])
        # Shared-edge double hits cannot change the first sorted distance.
        forward = t > t_min
        np.minimum.at(first, ri[v_ok][forward], t[forward])
    return first


def _fit_circle_2d_kasa(pts_2d: np.ndarray) -> tuple[float, float, float, float] | None:
    """Algebraic Kåsa circle fit returning `(cx, cy, r, max_radial_residual)`."""
    if pts_2d.shape[0] < 3:
        return None
    x = pts_2d[:, 0]
    y = pts_2d[:, 1]
    A = np.column_stack([2.0 * x, 2.0 * y, np.ones_like(x)])
    b = x * x + y * y
    try:
        sol, _, rank, _ = np.linalg.lstsq(A, b, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if rank < 3:
        return None
    cx, cy, c0 = float(sol[0]), float(sol[1]), float(sol[2])
    r2 = c0 + cx * cx + cy * cy
    if r2 <= 1e-10 or r2 > 1e10:
        return None
    r = math.sqrt(r2)
    radii = np.hypot(x - cx, y - cy)
    res = float(np.max(np.abs(radii - r)))
    return cx, cy, r, res


def _analyze_with_mesh_fallback(
    mesh: Any,
    *,
    min_wall_mm: float,
    min_floor_mm: float,
    max_hole_ld: float,
    min_internal_radius_mm: float,
    u_tool: tuple[float, float, float],
) -> dict[str, Any]:
    verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int32)
    tris = verts[faces]
    v0 = tris[:, 0, :]
    e1 = tris[:, 1, :] - v0
    e2 = tris[:, 2, :] - v0
    raw_cross = np.cross(e1, e2)
    areas = 0.5 * np.linalg.norm(raw_cross, axis=1)
    fnorms = raw_cross / np.maximum(2.0 * areas[:, None], 1e-12)
    t_centers = tris.mean(axis=1)
    tool_np = np.asarray(u_tool, dtype=np.float64)

    # Ensure outward face normals on closed mesh (`signed_volume > 0`)
    signed_vol = float(np.sum(np.einsum("ij,ij->i", v0, raw_cross))) / 6.0
    if signed_vol < -1e-6:
        fnorms = -fnorms

    # Group coplanar patches & detect cylindrical strips perpendicular to principal axes (tool_axis, X, Y, Z)
    plane_patches: dict[tuple[int, int, int, int], list[int]] = defaultdict(list)
    normal_keys = np.rint(fnorms * 50.0).astype(np.int32).tolist()
    for ti in range(faces.shape[0]):
        if areas[ti] <= 1e-8:
            continue
        n = fnorms[ti]
        d = float(np.dot(n, t_centers[ti]))
        nx, ny, nz = normal_keys[ti]
        key = (nx, ny, nz, round(d * 20))
        plane_patches[key].append(ti)

    # Detect concave cylindrical features along candidate axes (tool_axis and cardinal X, Y, Z)
    cand_axes: list[np.ndarray] = [_canonicalize_axis_dir(tool_np)]
    for card in ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)):
        ca = _canonicalize_axis_dir(np.asarray(card, dtype=np.float64))
        if all(abs(float(np.dot(ca, ex))) < 0.99 for ex in cand_axes):
            cand_axes.append(ca)

    cyl_tri_indices: set[int] = set()
    true_holes: list[dict[str, Any]] = []
    concave_fillets: list[dict[str, Any]] = []

    # Build undirected edge -> triangle adjacency to identify connected lateral strips
    edge_tris: dict[tuple[int, int], list[int]] = defaultdict(list)
    face_ids = faces.tolist()
    for ti, (ia, ib, ic) in enumerate(face_ids):
        for u_v, v_v in ((ia, ib), (ib, ic), (ic, ia)):
            ek = (u_v, v_v) if u_v < v_v else (v_v, u_v)
            edge_tris[ek].append(ti)

    for ax in cand_axes:
        ref = np.array([1.0, 0.0, 0.0]) if abs(ax[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        u_b = ref - float(np.dot(ref, ax)) * ax
        u_b /= np.linalg.norm(u_b)
        v_b = np.cross(ax, u_b)

        lat_mask = (np.abs(fnorms @ ax) <= 0.06) & (areas > 1e-6)
        lat_idxs = [int(i) for i in np.flatnonzero(lat_mask) if int(i) not in cyl_tri_indices]
        lat_set = set(lat_idxs)
        visited: set[int] = set()

        for seed in lat_idxs:
            if seed in visited:
                continue
            comp: list[int] = []
            stack = [seed]
            visited.add(seed)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                ia, ib, ic = face_ids[cur]
                for u_v, v_v in ((ia, ib), (ib, ic), (ic, ia)):
                    ek = (u_v, v_v) if u_v < v_v else (v_v, u_v)
                    for nb in edge_tris[ek]:
                        if nb in lat_set and nb not in visited:
                            # Smooth dihedral transition (< 42 deg) for polygonalized cylinder facets
                            if float(np.dot(fnorms[cur], fnorms[nb])) >= 0.74:
                                visited.add(nb)
                                stack.append(nb)
            if len(comp) < 4:
                continue
            comp_v_ids = np.unique(faces[comp].ravel())
            pts_3d = verts[comp_v_ids]
            pts_2d = np.column_stack([pts_3d @ u_b, pts_3d @ v_b])
            # Deduplicate 2D projected vertices (top & bottom ring share same (u, v))
            q2d = np.round(pts_2d * 1000.0).astype(np.int64)
            _, uniq_idx = np.unique(q2d, axis=0, return_index=True)
            uniq_2d = pts_2d[uniq_idx]
            if uniq_2d.shape[0] < 4:
                continue
            fit = _fit_circle_2d_kasa(uniq_2d)
            if fit is None:
                continue
            cx, cy, rad, res = fit
            if rad <= 0.05 or res > max(0.06, 0.03 * rad):
                continue
            center_3d = cx * u_b + cy * v_b
            comp_tc = t_centers[comp]
            comp_n = fnorms[comp]
            proj_tc_2d = np.column_stack([comp_tc @ u_b - cx, comp_tc @ v_b - cy])
            rad_len = np.maximum(np.hypot(proj_tc_2d[:, 0], proj_tc_2d[:, 1]), 1e-9)
            n_2d = np.column_stack([comp_n @ u_b, comp_n @ v_b])
            inward_score = float(np.mean((proj_tc_2d[:, 0] * n_2d[:, 0] + proj_tc_2d[:, 1] * n_2d[:, 1]) / rad_len))
            is_concave = inward_score < -0.35
            cyl_tri_indices.update(comp)
            if not is_concave:
                continue

            angs = np.sort(np.arctan2(uniq_2d[:, 1] - cy, uniq_2d[:, 0] - cx))
            gaps = np.diff(np.append(angs, angs[0] + 2.0 * math.pi))
            max_gap = float(np.max(gaps))
            sweep_deg = 360.0 - math.degrees(max_gap) if uniq_2d.shape[0] >= 8 else math.degrees(float(angs[-1] - angs[0]))
            s_vals = pts_3d @ ax
            s_min, s_max = float(s_vals.min()), float(s_vals.max())
            foot = _axis_perp_foot(center_3d, ax)

            if sweep_deg >= 210.0:
                true_holes.append(
                    {
                        "axis_dir": ax,
                        "foot": foot,
                        "radius_mm": rad,
                        "s_min": s_min,
                        "s_max": s_max,
                        "tri_indices": comp,
                    }
                )
            else:
                mid_idx = comp[len(comp) // 2]
                cb_min = pts_3d.min(axis=0)
                cb_max = pts_3d.max(axis=0)
                concave_fillets.append(
                    {
                        "radius_mm": rad,
                        "point_mm": t_centers[mid_idx],
                        "normal": fnorms[mid_idx],
                        "axis_dir": ax,
                        "s_min": s_min,
                        "s_max": s_max,
                        "bbox": (float(cb_min[0]), float(cb_min[1]), float(cb_min[2]), float(cb_max[0]), float(cb_max[1]), float(cb_max[2])),
                    }
                )

    # Identify blind-hole floor triangles (planar triangles adjacent/inside hole radius at s_min or s_max)
    blind_floor_tris: dict[int, dict[str, Any]] = {}
    if true_holes:
        non_cyl_mask = np.ones(faces.shape[0], dtype=bool)
        if cyl_tri_indices:
            non_cyl_mask[np.fromiter(cyl_tri_indices, dtype=np.intp)] = False
        non_cyl_idxs = np.flatnonzero(non_cyl_mask)
        fn_nc = fnorms[non_cyl_idxs]
        tc_nc = t_centers[non_cyl_idxs]
        for hc in true_holes:
            ax = hc["axis_dir"]
            foot = hc["foot"]
            rad = hc["radius_mm"]
            align_m = np.abs(fn_nc @ ax) >= 0.92
            floor_found = False
            floor_end = "s_min"
            if align_m.any():
                c_idxs = non_cyl_idxs[align_m]
                c_tc = tc_nc[align_m]
                s_tc = c_tc @ ax
                near_end = (np.abs(s_tc - hc["s_min"]) <= 0.15) | (np.abs(s_tc - hc["s_max"]) <= 0.15)
                if near_end.any():
                    c_idxs = c_idxs[near_end]
                    c_tc = c_tc[near_end]
                    s_tc = s_tc[near_end]
                    perp_v = (c_tc - s_tc[:, None] * ax[None, :]) - foot[None, :]
                    in_r = np.einsum("ij,ij->i", perp_v, perp_v) <= (rad + 0.15) ** 2
                    if in_r.any():
                        floor_found = True
                        for k_f in np.flatnonzero(in_r).tolist():
                            ti_f = int(c_idxs[k_f])
                            blind_floor_tris[ti_f] = hc
                            s_val_f = float(s_tc[k_f])
                            floor_end = "s_max" if abs(s_val_f - hc["s_max"]) < abs(s_val_f - hc["s_min"]) else "s_min"
            hc["is_blind"] = floor_found
            hc["floor_end"] = floor_end

    violations: list[dict[str, Any]] = []
    patches: list[dict[str, Any]] = []
    measured_walls: list[float] = []
    measured_floors: list[float] = []
    measured_lds: list[float] = []
    measured_radii: list[float] = []

    # Evaluate wall thickness & blind-hole floor thickness via inward solid ray casting (`-fnorm`)
    # Representative samples per planar patch + per cylindrical hole
    sample_items: list[tuple[np.ndarray, np.ndarray, dict[str, Any] | None, list[int]]] = []
    for _, p_tris in plane_patches.items():
        hc_fl = next((blind_floor_tris[ti] for ti in p_tris if ti in blind_floor_tris), None)
        # Pick up to 4 well-spaced triangles in patch
        step_k = max(1, len(p_tris) // 4)
        for ti in p_tris[::step_k][:4]:
            sample_items.append((t_centers[ti], fnorms[ti], hc_fl, p_tris))
    for hc in true_holes:
        t_list = hc["tri_indices"]
        step_k = max(1, len(t_list) // 8)
        for ti in t_list[::step_k][:8]:
            sample_items.append((t_centers[ti], fnorms[ti], None, t_list))

    best_floor_hit: tuple[float, np.ndarray, np.ndarray, np.ndarray, dict[str, Any]] | None = None
    best_wall_hit: tuple[float, np.ndarray, np.ndarray, np.ndarray, list[int]] | None = None

    tri_min_3d = tris.min(axis=1)
    tri_max_3d = tris.max(axis=1)
    mesh_ray_cap = max(float(min_wall_mm), float(min_floor_mm)) * 4.0 + 2.0

    sample_pts = np.asarray([item[0] for item in sample_items]).reshape(-1, 3)
    inward = -np.asarray([item[1] for item in sample_items]).reshape(-1, 3)
    first_hits = _first_mesh_ray_hits(
        sample_pts + 1e-4 * inward, inward, v0, e1, e2, tri_min_3d, tri_max_3d, ray_cap=mesh_ray_cap
    )
    # Preserve sample order when multiple witnesses have identical thickness.
    for idx in np.flatnonzero(np.isfinite(first_hits)):
        sp, sn, hc_fl, patch_indices = sample_items[idx]
        dist = float(first_hits[idx]) + 1e-4
        p_opp = sp + dist * inward[idx]
        if hc_fl is not None:
            measured_floors.append(dist)
            if dist < min_floor_mm - 1e-4 and (best_floor_hit is None or dist < best_floor_hit[0]):
                best_floor_hit = (dist, sp, p_opp, sn, hc_fl)
        else:
            measured_walls.append(dist)
            if dist < min_wall_mm - 1e-4 and (best_wall_hit is None or dist < best_wall_hit[0]):
                best_wall_hit = (dist, sp, p_opp, sn, patch_indices)

    if best_wall_hit is not None:
        w_dist, p1, p2, n1, patch_indices = best_wall_hit
        # Only the governing wall needs a patch bounding box for remediation.
        p_pts = verts[np.unique(faces[patch_indices].ravel())]
        pb = [*p_pts.min(axis=0), *p_pts.max(axis=0)]
        delta = round(min_wall_mm - w_dist + 0.25, 4)
        violations.append(
            {
                "rule_id": "THIN_WALL_3D",
                "code": "THIN_WALL_3D",
                "severity": "error",
                "feature_id": "thin_wall_mesh_1",
                "measured_mm": round(w_dist, 4),
                "threshold_mm": round(min_wall_mm, 4),
                "witness_points_mm": [[round(float(c), 4) for c in p1], [round(float(c), 4) for c in p2]],
                "message_zh": f"三维网格实测最小净壁厚仅 {w_dist:.4f} mm < 最小壁厚阈值 {min_wall_mm:g} mm。",
            }
        )
        patches.append(
            {
                "patch_id": f"patch_{len(patches) + 1:02d}",
                "target_feature": "thin_wall_mesh_1",
                "patch_type": "thicken_wall",
                "param_delta_mm": delta,
                "expected_resolved_rule": "THIN_WALL_3D",
                "current_mm": round(w_dist, 4),
                "target_mm": round(min_wall_mm, 4),
                "geometry_hint": {
                    "face_kind": "Plane",
                    "face_bbox_mm": [round(float(c), 5) for c in pb],
                    "witness_point_mm": [round(float(c), 5) for c in p1],
                    "outward_normal": [round(float(c), 6) for c in n1],
                },
            }
        )

    if best_floor_hit is not None:
        f_dist, pf1, pf2, nf1, hc_fl = best_floor_hit
        delta_f = round(min_floor_mm - f_dist + 0.25, 4)
        violations.append(
            {
                "rule_id": "BLIND_HOLE_THIN_FLOOR",
                "code": "BLIND_HOLE_THIN_FLOOR",
                "severity": "error",
                "feature_id": "blind_hole_floor_mesh_1",
                "measured_mm": round(f_dist, 4),
                "threshold_mm": round(min_floor_mm, 4),
                "witness_points_mm": [[round(float(c), 4) for c in pf1], [round(float(c), 4) for c in pf2]],
                "message_zh": f"盲孔底面余厚仅 {f_dist:.4f} mm < 最小孔底厚度阈值 {min_floor_mm:g} mm。",
            }
        )
        patches.append(
            {
                "patch_id": f"patch_{len(patches) + 1:02d}",
                "target_feature": "blind_hole_floor_mesh_1",
                "patch_type": "thicken_blind_hole_floor",
                "param_delta_mm": delta_f,
                "expected_resolved_rule": "BLIND_HOLE_THIN_FLOOR",
                "current_mm": round(f_dist, 4),
                "target_mm": round(min_floor_mm, 4),
                "geometry_hint": {
                    "hole_axis_origin_mm": [round(float(c), 5) for c in hc_fl["foot"]],
                    "hole_axis_dir": [round(float(c), 6) for c in nf1],
                    "hole_radius_mm": round(float(hc_fl["radius_mm"]), 5),
                    "floor_point_mm": [round(float(c), 5) for c in pf1],
                    "back_point_mm": [round(float(c), 5) for c in pf2],
                },
            }
        )

    for h_idx, hc in enumerate(true_holes):
        diam = 2.0 * float(hc["radius_mm"])
        depth = float(hc["s_max"] - hc["s_min"])
        if diam <= 1e-6 or depth <= 1e-5:
            continue
        ld = depth / diam
        measured_lds.append(ld)
        if ld > max_hole_ld + 1e-4:
            feat_id = f"deep_hole_{h_idx + 1}"
            target_depth = round(0.90 * max_hole_ld * diam, 4)
            depth_reduce = round(max(0.1, depth - target_depth), 4)
            target_diam = round(depth / (0.90 * max_hole_ld), 4)
            diam_increase = round(max(0.1, target_diam - diam), 4)
            p_bot = hc["foot"] + float(hc["s_min"]) * hc["axis_dir"]
            p_top = hc["foot"] + float(hc["s_max"]) * hc["axis_dir"]
            violations.append(
                {
                    "rule_id": "DEEP_HOLE_LD_RATIO",
                    "code": "DEEP_HOLE_LD_RATIO",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_value": round(ld, 4),
                    "measured_mm": round(depth, 4),
                    "hole_diameter_mm": round(diam, 4),
                    "hole_depth_mm": round(depth, 4),
                    "ld_ratio": round(ld, 4),
                    "threshold_mm": round(max_hole_ld * diam, 4),
                    "max_hole_ld": round(max_hole_ld, 4),
                    "witness_points_mm": [[round(float(c), 4) for c in p_bot], [round(float(c), 4) for c in p_top]],
                    "message_zh": f"深孔 (⌀{diam:.3g} × 深{depth:.3g} mm) 长径比 L/D={ld:.2f} > {max_hole_ld:g}。",
                }
            )
            patches.append(
                {
                    "patch_id": f"patch_{len(patches) + 1:02d}",
                    "target_feature": feat_id,
                    "patch_type": "reduce_hole_ld_ratio",
                    "param_delta_mm": -depth_reduce if hc.get("is_blind") else diam_increase,
                    "expected_resolved_rule": "DEEP_HOLE_LD_RATIO",
                    "geometry_hint": {
                        "is_blind": bool(hc.get("is_blind")),
                        "floor_end": hc.get("floor_end", "s_min"),
                        "axis_foot_mm": [round(float(c), 5) for c in hc["foot"]],
                        "axis_dir": [round(float(c), 6) for c in hc["axis_dir"]],
                        "s_min": round(float(hc["s_min"]), 5),
                        "s_max": round(float(hc["s_max"]), 5),
                        "radius_mm": round(float(hc["radius_mm"]), 5),
                        "depth_reduce_mm": depth_reduce,
                        "target_radius_mm": round(0.5 * target_diam, 5),
                    },
                }
            )

    for cf_idx, cf in enumerate(concave_fillets):
        r_val = float(cf["radius_mm"])
        measured_radii.append(r_val)
        if min_internal_radius_mm > 0.0 and r_val < min_internal_radius_mm - 1e-4:
            feat_id = f"internal_fillet_{cf_idx + 1}"
            delta_r = round(min_internal_radius_mm - r_val + 0.15, 4)
            violations.append(
                {
                    "rule_id": "INTERNAL_CORNER_RADIUS",
                    "code": "INTERNAL_CORNER_RADIUS",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_mm": round(r_val, 4),
                    "threshold_mm": round(min_internal_radius_mm, 4),
                    "witness_points_mm": [[round(float(c), 4) for c in cf["point_mm"]]],
                    "message_zh": f"内凹圆角半径 R={r_val:.4f} mm < 最小刀具内圆角阈值 R{min_internal_radius_mm:g} mm。",
                }
            )
            patches.append(
                {
                    "patch_id": f"patch_{len(patches) + 1:02d}",
                    "target_feature": feat_id,
                    "patch_type": "enlarge_internal_corner_radius",
                    "param_delta_mm": delta_r,
                    "expected_resolved_rule": "INTERNAL_CORNER_RADIUS",
                    "geometry_hint": {
                        "point_mm": [round(float(c), 5) for c in cf["point_mm"]],
                        "normal": [round(float(c), 6) for c in cf["normal"]],
                        "axis_dir": [round(float(c), 6) for c in cf["axis_dir"]],
                        "s_min": round(float(cf["s_min"]), 5),
                        "s_max": round(float(cf["s_max"]), 5),
                        "current_radius_mm": round(r_val, 5),
                        "target_radius_mm": round(min_internal_radius_mm + 0.15, 5),
                        "bbox_mm": [round(float(c), 5) for c in cf["bbox"]],
                    },
                }
            )

    # 3-axis CNC Undercut check along ±tool_axis on mesh triangles (vectorized 2D tool-frame projection)
    uc_pts: list[np.ndarray] = []
    uc_tris: list[int] = []
    valid_t_idx = np.flatnonzero(areas > 1e-6)
    if valid_t_idx.size > 0:
        ref_t = np.array([1.0, 0.0, 0.0], dtype=np.float64) if abs(tool_np[0]) < 0.9 else np.array([0.0, 1.0, 0.0], dtype=np.float64)
        u_t = ref_t - float(np.dot(ref_t, tool_np)) * tool_np
        u_t /= np.linalg.norm(u_t)
        v_t = np.cross(tool_np, u_t)

        # Only triangles non-parallel to `tool_np` can occlude a `±tool_np` ray
        nv_mask = (np.abs(fnorms @ tool_np) > 1e-7) & (areas > 1e-8)
        nv_tris = tris[nv_mask]
        p_air_all = t_centers[valid_t_idx] + 0.02 * fnorms[valid_t_idx]
        dot_tool = fnorms[valid_t_idx] @ tool_np

        if nv_tris.shape[0] == 0:
            occl_pos = np.zeros(valid_t_idx.size, dtype=bool)
            occl_neg = np.zeros(valid_t_idx.size, dtype=bool)
        else:
            tu = nv_tris @ u_t  # (T_nv, 3)
            tv = nv_tris @ v_t
            tw = nv_tris @ tool_np
            tu_min, tu_max = tu.min(axis=1), tu.max(axis=1)
            tv_min, tv_max = tv.min(axis=1), tv.max(axis=1)
            au, av, aw = tu[:, 0], tv[:, 0], tw[:, 0]
            e1u, e1v, e1w = tu[:, 1] - au, tv[:, 1] - av, tw[:, 1] - aw
            e2u, e2v, e2w = tu[:, 2] - au, tv[:, 2] - av, tw[:, 2] - aw
            det_2d = e1u * e2v - e1v * e2u
            det_ok = np.abs(det_2d) > 1e-10

            pu = p_air_all @ u_t
            pv = p_air_all @ v_t
            pw = p_air_all @ tool_np
            occl_pos = np.zeros(valid_t_idx.size, dtype=bool)
            occl_neg = np.zeros(valid_t_idx.size, dtype=bool)
            if np.any(det_ok):
                au, av, aw = au[det_ok], av[det_ok], aw[det_ok]
                e1u, e1v, e1w = e1u[det_ok], e1v[det_ok], e1w[det_ok]
                e2u, e2v, e2w = e2u[det_ok], e2v[det_ok], e2w[det_ok]
                inv_det_2d = 1.0 / det_2d[det_ok]
                tu_min, tu_max = tu_min[det_ok], tu_max[det_ok]
                tv_min, tv_max = tv_min[det_ok], tv_max[det_ok]
                uv = np.column_stack((pu, pv))
                lower = np.column_stack((tu_min, tv_min)) - 1e-5
                upper = np.column_stack((tu_max, tv_max)) + 1e-5
                for ri, tj in _mesh_aabb_pairs(uv, uv, lower, upper):
                    du = pu[ri] - au[tj]
                    dv = pv[ri] - av[tj]
                    id_j = inv_det_2d[tj]
                    bu = (du * e2v[tj] - dv * e2u[tj]) * id_j
                    bv = (e1u[tj] * dv - e1v[tj] * du) * id_j
                    in_tri = (bu >= -1e-5) & (bv >= -1e-5) & ((bu + bv) <= 1.0 + 1e-5)
                    if not np.any(in_tri):
                        continue
                    ri_h = ri[in_tri]
                    tj_h = tj[in_tri]
                    w_hit = aw[tj_h] + bu[in_tri] * e1w[tj_h] + bv[in_tri] * e2w[tj_h]
                    dw = w_hit - pw[ri_h]
                    if np.any(dw > 1e-3):
                        occl_pos[ri_h[dw > 1e-3]] = True
                    if np.any(dw < -1e-3):
                        occl_neg[ri_h[dw < -1e-3]] = True

        acc_pos_all = (dot_tool >= -1e-3) & (~occl_pos)
        acc_neg_all = (-dot_tool >= -1e-3) & (~occl_neg)
        uc_mask = (~acc_pos_all) & (~acc_neg_all)
        for idx_uc in np.flatnonzero(uc_mask).tolist():
            ti_orig = int(valid_t_idx[idx_uc])
            uc_pts.append(t_centers[ti_orig])
            uc_tris.append(ti_orig)

    mesh_uc_clusters: list[tuple[list[int], list[np.ndarray]]] = []
    if uc_pts:
        n_ut = len(uc_tris)
        ut_parent = list(range(n_ut))

        def _ut_find(x: int) -> int:
            while ut_parent[x] != x:
                ut_parent[x] = ut_parent[ut_parent[x]]
                x = ut_parent[x]
            return x

        def _ut_union(a: int, b: int) -> None:
            ra, rb = _ut_find(a), _ut_find(b)
            if ra != rb:
                ut_parent[rb] = ra

        tri_boxes = [
            (
                float(tris[ti, :, 0].min()),
                float(tris[ti, :, 1].min()),
                float(tris[ti, :, 2].min()),
                float(tris[ti, :, 0].max()),
                float(tris[ti, :, 1].max()),
                float(tris[ti, :, 2].max()),
            )
            for ti in uc_tris
        ]
        gap_thr = max(8.0, 2.0 * float(min_wall_mm))
        for ia in range(n_ut):
            ba = tri_boxes[ia]
            for ib in range(ia + 1, n_ut):
                bb = tri_boxes[ib]
                dx = max(0.0, ba[0] - bb[3], bb[0] - ba[3])
                dy = max(0.0, ba[1] - bb[4], bb[1] - ba[4])
                dz = max(0.0, ba[2] - bb[5], bb[2] - ba[5])
                if dx * dx + dy * dy + dz * dz <= gap_thr * gap_thr:
                    _ut_union(ia, ib)

        grp_t: dict[int, tuple[list[int], list[np.ndarray]]] = {}
        for idx_t in range(n_ut):
            r_id = _ut_find(idx_t)
            if r_id not in grp_t:
                grp_t[r_id] = ([], [])
            grp_t[r_id][0].append(uc_tris[idx_t])
            grp_t[r_id][1].append(uc_pts[idx_t])

        mesh_uc_clusters = sorted(
            grp_t.values(),
            key=lambda item: tuple(float(c) for c in np.vstack(item[1]).min(axis=0)),
        )
        wx0, wy0, wz0 = (float(c) for c in verts.min(axis=0))
        wx1, wy1, wz1 = (float(c) for c in verts.max(axis=0))
        for c_idx, (c_tris, c_pts) in enumerate(mesh_uc_clusters, start=1):
            uc_v = verts[np.unique(faces[c_tris].ravel())]
            ux0, uy0, uz0 = (float(c) for c in uc_v.min(axis=0))
            ux1, uy1, uz1 = (float(c) for c in uc_v.max(axis=0))
            overhang_span = round(max(ux1 - ux0, uy1 - uy0, uz1 - uz0), 4)
            feat_id = f"cnc_undercut_{c_idx}"
            violations.append(
                {
                    "rule_id": "CNC_UNDERCUT_3AXIS",
                    "code": "CNC_UNDERCUT_3AXIS",
                    "severity": "error",
                    "feature_id": feat_id,
                    "measured_mm": overhang_span,
                    "threshold_mm": 0.0,
                    "undercut_face_count": len(c_tris),
                    "witness_points_mm": [[round(float(c), 4) for c in pt] for pt in c_pts[:4]],
                    "message_zh": (
                        f"沿三轴主轴方向 ±({u_tool[0]:g},{u_tool[1]:g},{u_tool[2]:g}) 检测到独立内凹/T型槽倒扣区 #{c_idx}，三轴立铣无法直接成形。"
                    ),
                }
            )
            patches.append(
                {
                    "patch_id": f"patch_undercut_{c_idx:02d}",
                    "target_feature": feat_id,
                    "patch_type": "remove_cnc_undercut",
                    "param_delta_mm": overhang_span,
                    "expected_resolved_rule": "CNC_UNDERCUT_3AXIS",
                    "geometry_hint": {
                        "undercut_bbox_mm": [round(ux0, 5), round(uy0, 5), round(uz0, 5), round(ux1, 5), round(uy1, 5), round(uz1, 5)],
                        "part_bbox_mm": [round(wx0, 5), round(wy0, 5), round(wz0, 5), round(wx1, 5), round(wy1, 5), round(wz1, 5)],
                        "sample_points_mm": [[round(float(c), 5) for c in pt] for pt in c_pts],
                        "witness_point_mm": [round(float(c), 5) for c in c_pts[0]],
                        "tool_axis": [float(c) for c in u_tool],
                    },
                }
            )

    face_classification = {
        "Plane": len(plane_patches),
        "Cylinder": len(true_holes) + len(concave_fillets),
        "Cone": 0,
        "Torus": 0,
        "BSpline": 0,
        "Other": 0,
        "total_faces": len(plane_patches) + len(true_holes) + len(concave_fillets),
    }
    return {
        "engine": "mesh_fallback",
        "ocp_available": False,
        "face_classification": face_classification,
        "measured_min_wall_mm": round(min(measured_walls), 4) if measured_walls else None,
        "measured_min_floor_mm": round(min(measured_floors), 4) if measured_floors else None,
        "measured_max_hole_ld": round(max(measured_lds), 4) if measured_lds else None,
        "measured_min_internal_radius_mm": round(min(measured_radii), 4) if measured_radii else None,
        "undercut_count": len(mesh_uc_clusters),
        "violations": violations,
        "remediation_patches": patches,
    }


_last_brep = local()


def _brep_snapshot(shape: Any) -> bytes | None:
    """Capture geometry, topology, placement and triangulation, including in-place edits."""
    try:
        from OCP.BinTools import BinTools

        stream = BytesIO()
        BinTools.Write_s(shape, stream)
        data = stream.getvalue()
    except Exception:
        # Some OCP builds and surface types cannot write binary B-Reps.
        return None
    return data if 0 < len(data) <= 4 * 1024 * 1024 else None


def analyze_brep_dfm(
    step_or_shape: Any,
    *,
    min_wall_mm: float = 1.5,
    min_floor_mm: float = 1.5,
    max_hole_ld: float = 6.0,
    min_internal_radius_mm: float = 1.0,
    tool_axis: Sequence[float] = (0.0, 0.0, 1.0),
) -> dict[str, Any]:
    """Run 3D B-Rep feature-level DFM analysis (`cad-brep-dfm-report/v1`) with CI-safe mesh fallback."""
    _validate_dfm_thresholds(
        min_wall_mm=min_wall_mm,
        min_floor_mm=min_floor_mm,
        max_hole_ld=max_hole_ld,
        min_internal_radius_mm=min_internal_radius_mm,
    )
    u_tool = _normalize_tool_axis(tool_axis)
    ocp_ok = _is_ocp_available()

    core: dict[str, Any] | None = None
    if ocp_ok:
        shape = _load_ocp_shape(step_or_shape)
        if shape is not None:
            options = {
                "min_wall_mm": float(min_wall_mm),
                "min_floor_mm": float(min_floor_mm),
                "max_hole_ld": float(max_hole_ld),
                "min_internal_radius_mm": float(min_internal_radius_mm),
                "u_tool": u_tool,
            }
            # Keep just one private result per thread. Compare the complete binary
            # snapshot on every in-memory call; never retain a mutable shape.
            snapshot = _brep_snapshot(shape) if shape is step_or_shape else None
            previous = getattr(_last_brep, "entry", None)
            if snapshot is not None and previous is not None and previous[:2] == (options, snapshot):
                core = deepcopy(previous[2])
            else:
                core = _analyze_with_ocp_brep(shape, **options)
                if snapshot is not None:
                    _last_brep.entry = (options, snapshot, deepcopy(core))

    if core is None:
        mesh = _load_fallback_mesh(step_or_shape)
        core = _analyze_with_mesh_fallback(
            mesh,
            min_wall_mm=float(min_wall_mm),
            min_floor_mm=float(min_floor_mm),
            max_hole_ld=float(max_hole_ld),
            min_internal_radius_mm=float(min_internal_radius_mm),
            u_tool=u_tool,
        )
        # Preserve accurate `ocp_available` flag even if caller passed a `SolidMesh3D` directly
        core["ocp_available"] = bool(ocp_ok)

    violations = core["violations"]
    passed = len(violations) == 0
    return {
        "schema": "cad-brep-dfm-report/v1",
        "schema_version": "cad-brep-dfm-report/v1",
        "status": "passed" if passed else "failed",
        "passed": passed,
        "engine": core["engine"],
        "ocp_available": core["ocp_available"],
        "tool_axis": [round(float(c), 6) for c in u_tool],
        "thresholds": {
            "min_wall_mm": float(min_wall_mm),
            "min_floor_mm": float(min_floor_mm),
            "max_hole_ld": float(max_hole_ld),
            "min_internal_radius_mm": float(min_internal_radius_mm),
        },
        "face_classification": core["face_classification"],
        "measured_min_wall_mm": core["measured_min_wall_mm"],
        "measured_min_floor_mm": core["measured_min_floor_mm"],
        "measured_max_hole_ld": core["measured_max_hole_ld"],
        "measured_min_internal_radius_mm": core["measured_min_internal_radius_mm"],
        "undercut_count": core["undercut_count"],
        "violation_count": len(violations),
        "issue_count": len(violations),
        "violations": violations,
        "issues": violations,
        "remediation_patches": core["remediation_patches"],
    }


def _heal_2d_dxf_with_patches(
    dxf_target: Path | str | ezdxf.document.Drawing,
    patches: Sequence[Mapping[str, Any]],
    *,
    output_path: Path | str | None = None,
    min_wall_thickness_mm: float = 2.0,
    min_edge_margin_ratio: float = 1.2,
    max_hole_ld_ratio: float = 8.0,
) -> dict[str, Any]:
    from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm

    if isinstance(dxf_target, ezdxf.document.Drawing):
        doc = dxf_target
        src_path = None
        if output_path is not None:
            cand_out = Path(output_path).expanduser().resolve()
            out_p = (cand_out / "remediated.dxf") if cand_out.is_dir() else cand_out
        else:
            fd, tmp_name = tempfile.mkstemp(suffix=".dxf", prefix="healed_2d_")
            os.close(fd)
            out_p = Path(tmp_name)
    else:
        src_path = Path(dxf_target).expanduser().resolve(strict=True)
        doc = ezdxf.readfile(src_path)
        if output_path is not None:
            cand_out = Path(output_path).expanduser().resolve()
            out_p = (cand_out / "remediated.dxf") if cand_out.is_dir() else cand_out
        else:
            out_p = src_path

    applied: list[dict[str, Any]] = []
    margin = 0.08  # small positive margin to avoid exact boundary float equality

    def _apply_round(round_patches: Sequence[Mapping[str, Any]]) -> int:
        # Group by target_handle and pick governing (largest required_wall_gain_mm) patch per handle per round
        by_handle: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for p in round_patches:
            th = str(p.get("target_handle") or "").strip().upper()
            if th:
                by_handle[th].append(p)

        changed = 0
        for hnd, plist in by_handle.items():
            ent = doc.entitydb.get(hnd)
            if ent is None or not getattr(ent, "is_alive", True):
                continue
            gov = max(plist, key=lambda item: float(item.get("required_wall_gain_mm") or abs(float(item.get("param_delta_mm") or 0.0))))
            dt = ent.dxftype()
            shift = gov.get("suggested_center_shift_mm")
            r_delta = gov.get("suggested_radius_delta_mm")
            action = str(gov.get("action") or "")

            if dt in {"CIRCLE", "ARC"}:
                if shift and len(shift) >= 2 and (abs(float(shift[0])) > 1e-6 or abs(float(shift[1])) > 1e-6):
                    sx, sy = float(shift[0]), float(shift[1])
                    smag = math.hypot(sx, sy)
                    ux, uy = (sx / smag, sy / smag) if smag > 1e-9 else (0.0, 0.0)
                    c = ent.dxf.center
                    ent.dxf.center = (float(c.x) + sx + ux * margin, float(c.y) + sy + uy * margin, float(c.z))
                    applied.append({"handle": hnd, "op": "shift_center", "dx_mm": round(sx + ux * margin, 4), "dy_mm": round(sy + uy * margin, 4)})
                    changed += 1
                elif r_delta is not None and abs(float(r_delta)) > 1e-6:
                    rd = float(r_delta)
                    step = rd + (margin if rd > 0 else -margin)
                    new_r = max(0.5, float(ent.dxf.radius) + step)
                    ent.dxf.radius = new_r
                    applied.append({"handle": hnd, "op": "adjust_radius", "new_radius_mm": round(new_r, 4)})
                    changed += 1
            elif dt == "ELLIPSE":
                if shift and len(shift) >= 2 and (abs(float(shift[0])) > 1e-6 or abs(float(shift[1])) > 1e-6):
                    sx, sy = float(shift[0]), float(shift[1])
                    smag = math.hypot(sx, sy)
                    ux, uy = (sx / smag, sy / smag) if smag > 1e-9 else (0.0, 0.0)
                    c = ent.dxf.center
                    ent.dxf.center = (float(c.x) + sx + ux * margin, float(c.y) + sy + uy * margin, float(c.z))
                    applied.append({"handle": hnd, "op": "shift_ellipse_center", "dx_mm": round(sx + ux * margin, 4), "dy_mm": round(sy + uy * margin, 4)})
                    changed += 1
                elif r_delta is not None and abs(float(r_delta)) > 1e-6 and float(r_delta) < 0:
                    maj = ent.dxf.major_axis
                    maj_len = math.hypot(float(maj.x), float(maj.y))
                    if maj_len > 1.0:
                        scale_f = max(0.25, (maj_len + float(r_delta) - margin) / maj_len)
                        ent.dxf.major_axis = (float(maj.x) * scale_f, float(maj.y) * scale_f, float(maj.z))
                        applied.append({"handle": hnd, "op": "scale_ellipse", "factor": round(scale_f, 4), "action": action})
                        changed += 1
        return changed

    out_p.parent.mkdir(parents=True, exist_ok=True)
    if src_path is None or out_p != src_path:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".dxf", dir=out_p.parent, delete=False, encoding="utf-8") as tf_init:
            tmp_init = Path(tf_init.name)
        try:
            save_dxf(doc, tmp_init)
            os.replace(tmp_init, out_p)
        finally:
            tmp_init.unlink(missing_ok=True)

    initial_audit = audit_mechanical_dfm(
        dxf_path=out_p,
        min_wall_thickness_mm=min_wall_thickness_mm,
        min_edge_margin_ratio=min_edge_margin_ratio,
        max_hole_ld_ratio=max_hole_ld_ratio,
    )
    active_patches = list(patches)
    if not active_patches and src_path is not None:
        active_patches = list(initial_audit.get("remediation_patches", []))

    before_count = len(active_patches)
    reaudit = initial_audit
    for _ in range(4):
        if not active_patches:
            break
        n_chg = _apply_round(active_patches)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".dxf", dir=out_p.parent, delete=False, encoding="utf-8") as tf:
            tmp_f = Path(tf.name)
        try:
            save_dxf(doc, tmp_f)
            os.replace(tmp_f, out_p)
        finally:
            tmp_f.unlink(missing_ok=True)
        reaudit = audit_mechanical_dfm(
            dxf_path=out_p,
            min_wall_thickness_mm=min_wall_thickness_mm,
            min_edge_margin_ratio=min_edge_margin_ratio,
            max_hole_ld_ratio=max_hole_ld_ratio,
        )
        active_patches = list(reaudit.get("remediation_patches", []))
        if reaudit["issue_count"] == 0 or n_chg == 0:
            break
    else:
        reaudit = audit_mechanical_dfm(
            dxf_path=out_p,
            min_wall_thickness_mm=min_wall_thickness_mm,
            min_edge_margin_ratio=min_edge_margin_ratio,
            max_hole_ld_ratio=max_hole_ld_ratio,
        )

    passed = reaudit["issue_count"] == 0
    return {
        "schema": "cad-dfm-remediation-result/v1",
        "target_kind": "dxf_2d",
        "status": "passed" if passed else "failed",
        "passed": passed,
        "applied_patch_count": len(applied),
        "applied_patches": applied,
        "before_violation_count": before_count,
        "after_violation_count": int(reaudit["issue_count"]),
        "remaining_violations": reaudit["issues"],
        "output_path": str(out_p),
        "reaudit_report": reaudit,
    }


def _heal_ocp_brep_shape(
    shape: Any,
    patches: Sequence[Mapping[str, Any]],
    *,
    min_wall_mm: float,
    min_floor_mm: float,
    max_hole_ld: float,
    min_internal_radius_mm: float,
    tool_axis: Sequence[float],
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    cur_shape = shape
    applied: list[dict[str, Any]] = []
    before_count = len(patches)

    for p in patches:
        ptype = str(p.get("patch_type") or "")
        hint = dict(p.get("geometry_hint") or {})
        delta = abs(float(p.get("param_delta_mm") or 0.0))

        if ptype == "thicken_wall" and "face_bbox_mm" in hint and "outward_normal" in hint:
            fb = [float(x) for x in hint["face_bbox_mm"]]
            nrm = np.asarray(hint["outward_normal"], dtype=np.float64)
            nrm /= max(float(np.linalg.norm(nrm)), 1e-12)
            # Thicken along outward normal by `delta` across the face's bounding box
            dom = int(np.argmax(np.abs(nrm)))
            sign = 1.0 if nrm[dom] >= 0.0 else -1.0
            pad = 0.0
            bx0, by0, bz0, bx1, by1, bz1 = fb
            coords_lo = [bx0 - pad, by0 - pad, bz0 - pad]
            coords_hi = [bx1 + pad, by1 + pad, bz1 + pad]
            w_pt = [float(x) for x in hint.get("witness_point_mm", [(bx0 + bx1) * 0.5, (by0 + by1) * 0.5, (bz0 + bz1) * 0.5])]
            if sign > 0:
                coords_lo[dom] = w_pt[dom] - 0.15
                coords_hi[dom] = w_pt[dom] + delta
            else:
                coords_lo[dom] = w_pt[dom] - delta
                coords_hi[dom] = w_pt[dom] + 0.15
            dx, dy, dz = max(0.2, coords_hi[0] - coords_lo[0]), max(0.2, coords_hi[1] - coords_lo[1]), max(0.2, coords_hi[2] - coords_lo[2])
            slab = BRepPrimAPI_MakeBox(gp_Pnt(coords_lo[0], coords_lo[1], coords_lo[2]), dx, dy, dz).Shape()
            fused = BRepAlgoAPI_Fuse(cur_shape, slab)
            if fused.IsDone():
                cur_shape = fused.Shape()
                applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "delta_mm": round(delta, 4)})

        elif ptype == "thicken_blind_hole_floor" and "floor_point_mm" in hint and "hole_axis_dir" in hint:
            rad = float(hint.get("hole_radius_mm", 2.0))
            ax_d = np.asarray(hint["hole_axis_dir"], dtype=np.float64)
            ax_d /= max(float(np.linalg.norm(ax_d)), 1e-12)
            foot = np.asarray(hint.get("hole_axis_origin_mm", hint["floor_point_mm"]), dtype=np.float64)
            fl_pt = np.asarray(hint["floor_point_mm"], dtype=np.float64)
            # Project floor point onto hole axis and extrude plug into hole cavity (`+ax_d`, since floor outward normal points into cavity)
            s_fl = float(np.dot(fl_pt - foot, ax_d))
            plug_base = foot + (s_fl - 0.1) * ax_d
            plug = BRepPrimAPI_MakeCylinder(
                gp_Ax2(gp_Pnt(float(plug_base[0]), float(plug_base[1]), float(plug_base[2])), gp_Dir(float(ax_d[0]), float(ax_d[1]), float(ax_d[2]))),
                rad + 0.05,
                delta + 0.1,
            ).Shape()
            fused = BRepAlgoAPI_Fuse(cur_shape, plug)
            if fused.IsDone():
                cur_shape = fused.Shape()
                applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "delta_mm": round(delta, 4)})

        elif ptype == "reduce_hole_ld_ratio" and "axis_foot_mm" in hint and "axis_dir" in hint:
            ax_d = np.asarray(hint["axis_dir"], dtype=np.float64)
            ax_d /= max(float(np.linalg.norm(ax_d)), 1e-12)
            foot = np.asarray(hint["axis_foot_mm"], dtype=np.float64)
            s_min, s_max = float(hint["s_min"]), float(hint["s_max"])
            rad = float(hint["radius_mm"])
            if hint.get("is_blind"):
                red = float(hint.get("depth_reduce_mm") or delta)
                if hint.get("floor_end") == "s_max":
                    p_base = foot + (s_max - red) * ax_d
                    plug_len = red + 0.15
                else:
                    p_base = foot + (s_min - 0.15) * ax_d
                    plug_len = red + 0.15
                plug = BRepPrimAPI_MakeCylinder(
                    gp_Ax2(gp_Pnt(float(p_base[0]), float(p_base[1]), float(p_base[2])), gp_Dir(float(ax_d[0]), float(ax_d[1]), float(ax_d[2]))),
                    rad + 0.05,
                    plug_len,
                ).Shape()
                fused = BRepAlgoAPI_Fuse(cur_shape, plug)
                if fused.IsDone():
                    cur_shape = fused.Shape()
                    applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "depth_reduced_mm": round(red, 4)})
            else:
                new_r = float(hint.get("target_radius_mm") or (rad + 0.5 * delta))
                p_base = foot + (s_min - 0.5) * ax_d
                bore_tool = BRepPrimAPI_MakeCylinder(
                    gp_Ax2(gp_Pnt(float(p_base[0]), float(p_base[1]), float(p_base[2])), gp_Dir(float(ax_d[0]), float(ax_d[1]), float(ax_d[2]))),
                    new_r,
                    (s_max - s_min) + 1.0,
                ).Shape()
                cut_op = BRepAlgoAPI_Cut(cur_shape, bore_tool)
                if cut_op.IsDone():
                    cur_shape = cut_op.Shape()
                    applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "new_diameter_mm": round(2.0 * new_r, 4)})

        elif ptype == "enlarge_internal_corner_radius" and "point_mm" in hint and "normal" in hint:
            pt = np.asarray(hint["point_mm"], dtype=np.float64)
            nrm = np.asarray(hint["normal"], dtype=np.float64)
            nrm /= max(float(np.linalg.norm(nrm)), 1e-12)
            ax_d = np.asarray(hint.get("axis_dir", tool_axis), dtype=np.float64)
            ax_d /= max(float(np.linalg.norm(ax_d)), 1e-12)
            # Project nrm perpendicular to fillet axis
            n_perp = nrm - float(np.dot(nrm, ax_d)) * ax_d
            n_perp /= max(float(np.linalg.norm(n_perp)), 1e-12)
            r_old = float(hint.get("current_radius_mm", 0.5))
            r_new = float(hint.get("target_radius_mm", min_internal_radius_mm + 0.2))
            # Old fillet center is C_old = pt + r_old * n_perp; 90-deg corner apex is V_apex = C_old - sqrt(2)*r_old*n_perp
            # Use a tiny 0.02 mm secant overlap so cut_cyl intersects both pocket walls transversely without tangent-plane grazing slivers
            c_old = pt + r_old * n_perp
            v_apex = c_old - math.sqrt(2.0) * r_old * n_perp
            v_apex_solid = v_apex - 0.15 * math.sqrt(2.0) * n_perp
            c_new = v_apex + math.sqrt(2.0) * (r_new - 0.02) * n_perp
            foot_apex = _axis_perp_foot(v_apex_solid, ax_d)
            foot_cnew = _axis_perp_foot(c_new, ax_d)
            s_lo = float(hint.get("s_min", pt[2]))
            s_hi = float(hint.get("s_max", pt[2] + 10.0))
            span_s = max(0.2, s_hi - s_lo)
            # Build tangent corner fillet wedge = Box(V_apex .. C_new along s_lo..s_hi) MINUS Cylinder(C_new, r_new)
            p_a = foot_apex + s_lo * ax_d
            p_b = foot_cnew + s_hi * ax_d
            bx_lo = np.minimum(p_a, p_b)
            bx_hi = np.maximum(p_a, p_b)
            # Ensure non-zero thickness along all 3 world axes when axis-aligned
            box_dx = max(0.2, float(bx_hi[0] - bx_lo[0]))
            box_dy = max(0.2, float(bx_hi[1] - bx_lo[1]))
            box_dz = max(0.2, float(bx_hi[2] - bx_lo[2]))
            corner_box = BRepPrimAPI_MakeBox(
                gp_Pnt(float(bx_lo[0]), float(bx_lo[1]), float(bx_lo[2])),
                box_dx,
                box_dy,
                box_dz,
            ).Shape()
            p_cyl = foot_cnew + (s_lo - 0.5) * ax_d
            cut_cyl = BRepPrimAPI_MakeCylinder(
                gp_Ax2(
                    gp_Pnt(float(p_cyl[0]), float(p_cyl[1]), float(p_cyl[2])),
                    gp_Dir(float(ax_d[0]), float(ax_d[1]), float(ax_d[2])),
                ),
                r_new,
                span_s + 1.0,
            ).Shape()
            wedge_op = BRepAlgoAPI_Cut(corner_box, cut_cyl)
            if wedge_op.IsDone():
                fuse_op = BRepAlgoAPI_Fuse(cur_shape, wedge_op.Shape())
                if fuse_op.IsDone():
                    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain

                    unif = ShapeUpgrade_UnifySameDomain(fuse_op.Shape(), True, True, False)
                    unif.Build()
                    cur_shape = unif.Shape()
                    applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "new_radius_mm": round(r_new, 4)})

        elif ptype == "remove_cnc_undercut" and "undercut_bbox_mm" in hint and "part_bbox_mm" in hint:
            ub = [float(x) for x in hint["undercut_bbox_mm"]]
            wb = [float(x) for x in hint["part_bbox_mm"]]
            t_ax = _normalize_tool_axis(hint.get("tool_axis", tool_axis))
            dom = int(np.argmax(np.abs(t_ax)))
            # Use the actual undercut sample points bbox if available for surgical lip opening
            spts = np.asarray(hint.get("sample_points_mm") or [hint.get("witness_point_mm", ub[:3])], dtype=np.float64)
            sx0, sy0, sz0 = (float(c) for c in spts.min(axis=0))
            sx1, sy1, sz1 = (float(c) for c in spts.max(axis=0))
            lo = [min(ub[0], sx0), min(ub[1], sy0), min(ub[2], sz0)]
            hi = [max(ub[3], sx1), max(ub[4], sy1), max(ub[5], sz1)]
            # Check whether opening toward +dom or -dom keeps outer side walls >= min_wall_mm (or cleanly breaks through open ends)
            other_axes = [k for k in (0, 1, 2) if k != dom]
            margin_sides_ok = all(
                ((lo[k] - wb[k]) >= min_wall_mm + 0.1 or (lo[k] - wb[k]) <= 0.05)
                and ((wb[k + 3] - hi[k]) >= min_wall_mm + 0.1 or (wb[k + 3] - hi[k]) <= 0.05)
                for k in other_axes
            )
            if margin_sides_ok:
                # Open the overhanging T-slot lip straight to the nearest exterior setup face along tool_axis
                dist_to_top = abs(wb[dom + 3] - hi[dom])
                dist_to_bot = abs(lo[dom] - wb[dom])
                cut_lo = list(lo)
                cut_hi = list(hi)
                for k in other_axes:
                    if (lo[k] - wb[k]) <= 0.05:
                        cut_lo[k] = wb[k] - 0.5
                    if (wb[k + 3] - hi[k]) <= 0.05:
                        cut_hi[k] = wb[k + 3] + 0.5
                if dist_to_top <= dist_to_bot:
                    cut_hi[dom] = wb[dom + 3] + 1.0
                else:
                    cut_lo[dom] = wb[dom] - 1.0
                cutter = BRepPrimAPI_MakeBox(
                    gp_Pnt(cut_lo[0], cut_lo[1], cut_lo[2]),
                    max(0.2, cut_hi[0] - cut_lo[0]),
                    max(0.2, cut_hi[1] - cut_lo[1]),
                    max(0.2, cut_hi[2] - cut_lo[2]),
                ).Shape()
                cut_op = BRepAlgoAPI_Cut(cur_shape, cutter)
                if cut_op.IsDone():
                    cur_shape = cut_op.Shape()
                    applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "strategy": "open_overhang_neck_3axis"})
            else:
                # Fill the recessed undercut cavity locally within part bounds so no occluded overhang remains
                fill_lo = [max(wb[k], lo[k] - 0.05) for k in range(3)]
                fill_hi = [min(wb[k + 3], hi[k] + 0.05) for k in range(3)]
                filler = BRepPrimAPI_MakeBox(
                    gp_Pnt(fill_lo[0], fill_lo[1], fill_lo[2]),
                    max(0.2, fill_hi[0] - fill_lo[0]),
                    max(0.2, fill_hi[1] - fill_lo[1]),
                    max(0.2, fill_hi[2] - fill_lo[2]),
                ).Shape()
                fuse_op = BRepAlgoAPI_Fuse(cur_shape, filler)
                if fuse_op.IsDone():
                    cur_shape = fuse_op.Shape()
                    applied.append({"target_feature": p.get("target_feature"), "patch_type": ptype, "strategy": "fill_undercut_recess"})

    out_str: str | None = None
    if output_path is not None:
        raw_out_p = Path(output_path).expanduser().resolve()
        eff_out_p = (raw_out_p / "remediated.step") if raw_out_p.is_dir() else raw_out_p
        out_p = _write_ocp_shape_to_step(cur_shape, eff_out_p)
        out_str = str(out_p)
        reaudit = analyze_brep_dfm(
            out_p,
            min_wall_mm=min_wall_mm,
            min_floor_mm=min_floor_mm,
            max_hole_ld=max_hole_ld,
            min_internal_radius_mm=min_internal_radius_mm,
            tool_axis=tool_axis,
        )
    else:
        reaudit = analyze_brep_dfm(
            cur_shape,
            min_wall_mm=min_wall_mm,
            min_floor_mm=min_floor_mm,
            max_hole_ld=max_hole_ld,
            min_internal_radius_mm=min_internal_radius_mm,
            tool_axis=tool_axis,
        )

    passed = reaudit["violation_count"] == 0
    return {
        "schema": "cad-dfm-remediation-result/v1",
        "target_kind": "brep_3d",
        "status": "passed" if passed else "failed",
        "passed": passed,
        "healed_shape": cur_shape if output_path is None else None,
        "applied_patch_count": len(applied),
        "applied_patches": applied,
        "before_violation_count": before_count,
        "after_violation_count": int(reaudit["violation_count"]),
        "remaining_violations": reaudit["violations"],
        "output_path": out_str,
        "reaudit_report": reaudit,
    }


def apply_dfm_remediation_patches(
    target: Any,
    patches: Sequence[Mapping[str, Any]],
    *,
    mode: str = "auto",
    output_path: Path | str | None = None,
    min_wall_mm: float = 1.5,
    min_floor_mm: float = 1.5,
    max_hole_ld: float = 6.0,
    min_internal_radius_mm: float = 1.0,
    tool_axis: Sequence[float] = (0.0, 0.0, 1.0),
    min_wall_thickness_mm: float = 2.0,
    min_edge_margin_ratio: float = 1.2,
    max_hole_ld_ratio: float = 8.0,
) -> dict[str, Any]:
    """Apply machine-executable DFM remediation patches to 2D DXF, 3D Fixture/Spec configs, or 3D STEP/B-Rep solids."""
    mode_aliases = {
        "auto": "auto",
        "dxf_2d": "dxf_2d",
        "2d_dxf": "dxf_2d",
        "dxf": "dxf_2d",
        "parametric_3d": "parametric_3d",
        "3d_fixture": "parametric_3d",
        "fixture": "parametric_3d",
        "brep_3d": "brep_3d",
        "3d_brep": "brep_3d",
        "step": "brep_3d",
    }
    mode = mode_aliases.get(str(mode).strip().lower(), str(mode))
    if mode not in {"auto", "dxf_2d", "parametric_3d", "brep_3d"}:
        raise ValueError(f"unsupported remediation mode: {mode!r}")

    # 1. 2D DXF path or ezdxf Drawing
    if mode == "dxf_2d" or isinstance(target, ezdxf.document.Drawing) or (
        isinstance(target, (str, Path)) and Path(target).suffix.lower() == ".dxf"
    ):
        return _heal_2d_dxf_with_patches(
            target,
            patches,
            output_path=output_path,
            min_wall_thickness_mm=min_wall_thickness_mm,
            min_edge_margin_ratio=min_edge_margin_ratio,
            max_hole_ld_ratio=max_hole_ld_ratio,
        )

    # 2. 3D Parametric `DrillingJigConfig` or fixture config mapping
    from cad_skill_core.modeling3d.fixture_change_engine import (
        DrillingJigConfig,
        apply_fixture_dfm_remediation_patches,
    )

    if isinstance(target, DrillingJigConfig) or (
        isinstance(target, Mapping)
        and (
            "hole_pitch_x" in target
            or "bushing_bore_diameter" in target
            or "base_thickness" in target
            or target.get("assembly_family") == "drilling_jig"
        )
    ):
        return apply_fixture_dfm_remediation_patches(
            target,
            patches,
            output_dir=output_path,
            min_wall_mm=min_wall_mm,
            min_floor_mm=min_floor_mm,
            max_hole_ld=max_hole_ld,
        )

    # 3. Generic 2D/3D spec dict with `suggested_parameter_updates` or feature parameters
    if isinstance(target, Mapping) and "vertices" not in target:
        from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm

        updated = dict(target)
        applied_spec: list[dict[str, Any]] = []
        for p in patches:
            for k, v in (p.get("suggested_parameter_updates") or {}).items():
                updated[str(k)] = v
                applied_spec.append({"parameter": str(k), "new_value": v})
            rule = str(p.get("expected_resolved_rule") or p.get("issue_code") or "")
            delta = float(p.get("param_delta_mm") or p.get("required_wall_gain_mm") or 0.0)
            if rule in {"THIN_WALL_3D", "DFM_THIN_WALL_RISK"} and "wall_thickness_mm" in updated:
                updated["wall_thickness_mm"] = round(max(float(updated["wall_thickness_mm"]) + abs(delta), min_wall_mm), 4)
                applied_spec.append({"parameter": "wall_thickness_mm", "new_value": updated["wall_thickness_mm"]})
            if rule == "BLIND_HOLE_THIN_FLOOR" and "floor_thickness_mm" in updated:
                updated["floor_thickness_mm"] = round(max(float(updated["floor_thickness_mm"]) + abs(delta), min_floor_mm), 4)
                applied_spec.append({"parameter": "floor_thickness_mm", "new_value": updated["floor_thickness_mm"]})
        reaudit_s = audit_mechanical_dfm(
            spec_dict=updated,
            min_wall_thickness_mm=min_wall_thickness_mm,
            max_hole_ld_ratio=max_hole_ld_ratio,
        )
        return {
            "schema": "cad-dfm-remediation-result/v1",
            "target_kind": "parametric_spec",
            "status": "passed" if reaudit_s["issue_count"] == 0 else "failed",
            "passed": reaudit_s["issue_count"] == 0,
            "updated_spec": updated,
            "applied_patch_count": len(applied_spec),
            "applied_patches": applied_spec,
            "before_violation_count": len(patches),
            "after_violation_count": int(reaudit_s["issue_count"]),
            "remaining_violations": reaudit_s["issues"],
            "output_path": str(output_path) if output_path is not None else None,
            "reaudit_report": reaudit_s,
        }

    # 4. Direct 3D OCP B-Rep `.step` / `TopoDS_Shape` healing
    if _is_ocp_available():
        shape = _load_ocp_shape(target)
        if shape is not None:
            res_brep = _heal_ocp_brep_shape(
                shape,
                patches,
                min_wall_mm=min_wall_mm,
                min_floor_mm=min_floor_mm,
                max_hole_ld=max_hole_ld,
                min_internal_radius_mm=min_internal_radius_mm,
                tool_axis=tool_axis,
                output_path=output_path,
            )
            res_brep.pop("healed_shape", None)
            return res_brep

    raise ValueError(
        f"cannot apply DFM remediation patches to {type(target).__name__} in current environment (ocp_available={_is_ocp_available()})"
    )


__all__ = ["analyze_brep_dfm", "apply_dfm_remediation_patches"]
