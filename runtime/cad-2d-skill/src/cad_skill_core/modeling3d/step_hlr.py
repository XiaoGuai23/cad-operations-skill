"""First-angle hidden-line projections of external STEP geometry, in millimetres."""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
from ezdxf import bbox


from ._projection_output import publish_projection_dxf
from .step_brep import read_step


def _draw_edge(model, edge, layer, tolerance):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Line, GeomAbs_Circle
    from OCP.GCPnts import GCPnts_QuasiUniformDeflection

    curve = BRepAdaptor_Curve(edge)
    first, last = curve.FirstParameter(), curve.LastParameter()
    start = curve.Value(first)
    end = curve.Value(last)
    attributes = {"layer": layer}
    kind = curve.GetType()
    if kind == GeomAbs_Line:
        return model.add_line(start.Coord()[:2], end.Coord()[:2], dxfattribs=attributes)
    if kind == GeomAbs_Circle:
        circle = curve.Circle()
        center = circle.Location().Coord()[:2]
        if math.isclose(last - first, math.tau, abs_tol=1e-9):
            return model.add_circle(center, circle.Radius(), dxfattribs=attributes)
        start_angle = math.degrees(math.atan2(start.Y() - center[1], start.X() - center[0]))
        end_angle = math.degrees(math.atan2(end.Y() - center[1], end.X() - center[0]))
        if circle.Axis().Direction().Z() < 0:
            start_angle, end_angle = end_angle, start_angle
        return model.add_arc(center, circle.Radius(), start_angle, end_angle, dxfattribs=attributes)

    samples = GCPnts_QuasiUniformDeflection(curve, tolerance)
    if not samples.IsDone() or samples.NbPoints() < 2:
        raise ValueError(f"OpenCASCADE could not discretize a projected {kind} edge")
    points = [samples.Value(i).Coord()[:2] for i in range(1, samples.NbPoints() + 1)]
    return model.add_lwpolyline(points, dxfattribs=attributes)


def _exact_hlr_compounds(shape, axes, view, *, include_tangent):
    """Keep the projector fixed and retry a failed HLR update on fresh topology."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
    from OCP.HLRAlgo import HLRAlgo_Projector
    from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopTools import TopTools_IndexedMapOfShape

    faces = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    source = shape
    retry = None
    for attempt in range(2):
        algorithm = HLRBRep_Algo()
        algorithm.Add(source)
        algorithm.Projector(HLRAlgo_Projector(axes))
        algorithm.Update()
        data = algorithm.DataStructure()
        if data is None or not data.NbEdges():
            reason = "empty_update"
        elif data.NbFaces() != faces.Extent():
            reason = "incomplete_face_set"
        else:
            algorithm.Hide()
            result = HLRBRep_HLRToShape(algorithm)
            visible = (result.VCompound(), result.OutLineVCompound())
            hidden = (result.HCompound(), result.OutLineHCompound())
            if include_tangent:
                visible += (result.Rg1LineVCompound(),)
                hidden += (result.Rg1LineHCompound(),)
            if any(c is not None and not c.IsNull() and TopExp_Explorer(c, TopAbs_EDGE).More() for c in visible):
                return visible, hidden, retry
            reason = "no_visible_edges"
        if attempt:
            break
        # OCCT can silently discard an entire shape on a zero-length
        # outline trim. Rebuild only topological objects, sharing every
        # geometric carrier. Neither the input nor the camera is moved.
        copy = BRepBuilderAPI_Copy(shape, False, False)
        if not copy.IsDone() or copy.Shape().IsNull():
            raise ValueError(f"OpenCASCADE could not copy topology for the {view} view")
        source = copy.Shape()
        retry = {"method": "copy_topology", "reason": reason, "face_count": faces.Extent()}
    raise ValueError(f"OpenCASCADE failed to project the {view} view after topology retry ({reason})")


def _draw_view(doc, shape, view, direction, x_direction, tolerance):
    from OCP.BRepLib import BRepLib
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axes = gp_Ax2(gp_Pnt(), gp_Dir(*direction), gp_Dir(*x_direction))
    visible, hidden, retry = _exact_hlr_compounds(shape, axes, view, include_tangent=False)
    # Emit visible strokes last so they take precedence over coincident hidden edges.
    classes = (
        ("HIDDEN", "HIDDEN", 25, hidden),
        ("VISIBLE", "CONTINUOUS", 50, visible),
    )
    entities = []
    counts = {}
    model = doc.modelspace()
    for name, linetype, weight, compounds in classes:
        layer = f"{view}_{name}"
        doc.layers.add(layer, linetype=linetype, lineweight=weight)
        before = len(entities)
        for compound in compounds:
            if compound.IsNull():
                continue
            BRepLib.BuildCurves3d_s(compound)
            edges = TopExp_Explorer(compound, TopAbs_EDGE)
            while edges.More():
                edge = TopoDS.Edge_s(edges.Current())
                entities.append(_draw_edge(model, edge, layer, tolerance))
                edges.Next()
        counts[name.lower()] = len(entities) - before
    if not counts['visible']:
        raise ValueError(f"OpenCASCADE produced no visible edges for the {view} view")
    if retry is not None:
        counts["hlr_retry"] = retry
    return entities, counts


def _read_projection_step(source: Path):
    """Keep legacy surface-only models, omit construction axes on checked solids."""
    shape = read_step(source)
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from .step_integrity import validate_step_shape, validate_step_source

    if not TopExp_Explorer(shape, TopAbs_SOLID).More():
        return shape, False
    validate_step_source(source)
    checked = validate_step_shape(shape)
    return checked, checked is not shape


def project_step(source: Path, output: Path, chord_tolerance: float = 0.05) -> dict:
    """Project one STEP model into three aligned, editable DXF views."""
    source = Path(source).expanduser().resolve(strict=True)
    output = Path(output).expanduser()
    if source.suffix.lower() not in {".step", ".stp"} or output.suffix.lower() != ".dxf":
        raise ValueError("project-step requires a .step/.stp source and a .dxf output")
    if not math.isfinite(chord_tolerance) or chord_tolerance <= 0:
        raise ValueError("chord tolerance must be a positive finite number in mm")
    shape, auxiliary_omitted = _read_projection_step(source)
    doc = ezdxf.new("R2010", units=ezdxf.units.MM)
    doc.linetypes.add("HIDDEN", pattern=[3.0, 2.0, -1.0], description="Hidden edges")
    directions = (
        ("FRONT", (0, -1, 0), (1, 0, 0)),
        ("TOP", (0, 0, 1), (1, 0, 0)),
        ("LEFT", (-1, 0, 0), (0, -1, 0)),
    )
    geometry = {}
    counts = {}
    bounds = {}
    for view, normal, horizontal in directions:
        geometry[view], counts[view] = _draw_view(doc, shape, view, normal, horizontal, chord_tolerance)
        bounds[view] = bbox.extents(geometry[view])

    front, top, left = (bounds[name] for name in ("FRONT", "TOP", "LEFT"))
    gap = max(5.0, 0.15 * max(front.size.x, front.size.y, top.size.y))
    for entity in geometry["TOP"]:
        entity.translate(0, front.extmin.y - top.extmax.y - gap, 0)
    for entity in geometry["LEFT"]:
        entity.translate(front.extmax.x - left.extmin.x + gap, 0, 0)

    drawing_bounds = bbox.extents(doc.modelspace())
    doc.set_modelspace_vport(
        height=1.1 * max(drawing_bounds.size.x, drawing_bounds.size.y),
        center=drawing_bounds.center.vec2,
    )
    output = publish_projection_dxf(doc, output)
    return {
        "status": "passed",
        "backend": "OpenCASCADE",
        "projection": "first-angle",
        "units": "mm",
        "views": counts,
        "output": str(output),
        "auxiliary_geometry_omitted": auxiliary_omitted,
        "chord_tolerance_mm": chord_tolerance,
    }


# ---------------------------------------------------------------------------
# Wave 9 Pillar 3: Analytic OCP HLR & Section-Cut Native Curve/Hatch Engine
# ---------------------------------------------------------------------------

from collections import defaultdict  # noqa: E402
from collections.abc import Mapping, Sequence  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
from typing import Any  # noqa: E402

import numpy as np  # noqa: E402


def _is_analytic_hlr_ocp_available() -> bool:
    """Dynamically check OCP HLR + Boolean availability, respecting `sys.modules['OCP'] = None`."""
    if "OCP" in sys.modules and sys.modules["OCP"] is None:
        return False
    try:
        import OCP  # noqa: F401
        from OCP.BRepAdaptor import BRepAdaptor_Curve  # noqa: F401
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut  # noqa: F401
        from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape  # noqa: F401

        return True
    except Exception:
        return False


_VIEW_AXES_SPEC: dict[str, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    "front": ((0.0, -1.0, 0.0), (1.0, 0.0, 0.0)),
    "top": ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),
    "left": ((-1.0, 0.0, 0.0), (0.0, -1.0, 0.0)),
    "right": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
    "back": ((0.0, 1.0, 0.0), (-1.0, 0.0, 0.0)),
    "bottom": ((0.0, 0.0, -1.0), (1.0, 0.0, 0.0)),
    "iso": ((1.0, -1.0, 1.0), (1.0, 1.0, 0.0)),
}


_VIEW_ALIASES: dict[str, str] = {
    "left_side": "left",
    "left-side": "left",
    "right_side": "right",
    "right-side": "right",
    "plan": "top",
    "elevation": "front",
    "rear": "back",
    "isometric": "iso",
}


def _normalize_view_key(view_key: str) -> str:
    raw = str(view_key).strip().lower()
    return _VIEW_ALIASES.get(raw, raw)


def validate_step_operands(base: Path, tool: Path) -> None:
    if any(path.suffix.lower() in {".catpart", ".catproduct"} for path in (base, tool)):
        raise ValueError("布尔运算需要两个 STEP 文件，请先将 CATPart / CATProduct 转换为 STEP 或 STP。")


def normalize_projection_options(
    views: Sequence[str], section_mode: str, y_plane: float | None
) -> tuple[tuple[str, ...], str, float | None]:
    """Validate a front-section request before either projection pipeline starts."""
    ordered = tuple(dict.fromkeys(_normalize_view_key(v) for v in views if str(v).strip()))
    if not ordered:
        raise ValueError("views must contain at least one view name")
    for view in ordered:
        if view not in _VIEW_AXES_SPEC:
            raise ValueError(f"unsupported HLR view: {view!r}")
    if section_mode not in {"none", "full", "half"}:
        raise ValueError("section_mode must be none, full or half")
    if section_mode != "none" and "front" not in ordered:
        raise ValueError("section_mode requires the front view (剖切必须包含主视图 front)")
    if y_plane is not None:
        if isinstance(y_plane, bool) or not math.isfinite(y_plane):
            raise ValueError("y_plane must be a finite coordinate in mm")
        if section_mode == "none":
            raise ValueError("y_plane requires section_mode=full or half")
        y_plane = float(y_plane)
    return ordered, section_mode, y_plane


def _view_orthonormal_basis(view_key: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return `(u_right, v_up, n_toward_viewer)` unit vectors matching `gp_Ax2(origin, N, Vx)`."""
    vnorm = _normalize_view_key(view_key)
    if vnorm not in _VIEW_AXES_SPEC:
        raise ValueError(f"unsupported analytic HLR view {view_key!r}; expected one of {sorted(_VIEW_AXES_SPEC)}")
    n_raw, x_raw = _VIEW_AXES_SPEC[vnorm]
    n_vec = np.asarray(n_raw, dtype=np.float64)
    n_vec /= float(np.linalg.norm(n_vec))
    u_vec = np.asarray(x_raw, dtype=np.float64)
    u_vec = u_vec - float(np.dot(u_vec, n_vec)) * n_vec
    u_vec /= float(np.linalg.norm(u_vec))
    v_vec = np.cross(n_vec, u_vec)
    v_vec /= float(np.linalg.norm(v_vec))
    return u_vec, v_vec, n_vec


def _parse_section_plane_spec(
    section_plane: Mapping[str, Any] | Sequence[Any] | float | int | None,
    views_norm: Sequence[str],
) -> dict[str, Any] | None:
    """Normalize `section_plane` into `{'origin': ndarray(3), 'normal': ndarray(3), 'target_view': str, 'explicit_side': bool}`."""
    if section_plane is None:
        return None
    default_view = "front" if "front" in views_norm else views_norm[0]
    if isinstance(section_plane, (int, float)) and not isinstance(section_plane, bool):
        y_val = float(section_plane)
        if not math.isfinite(y_val):
            raise ValueError("section_plane coordinate must be finite")
        return {
            "origin": np.array([0.0, y_val, 0.0], dtype=np.float64),
            "normal": np.array([0.0, -1.0, 0.0], dtype=np.float64),
            "target_view": default_view,
            "explicit_keep_positive": False,
        }
    if isinstance(section_plane, Mapping):
        raw_orig = section_plane.get("origin", section_plane.get("point", (0.0, 0.0, 0.0)))
        raw_norm = section_plane.get("normal", section_plane.get("direction", (0.0, -1.0, 0.0)))
        orig = np.asarray(raw_orig, dtype=np.float64)
        norm = np.asarray(raw_norm, dtype=np.float64)
        if orig.shape != (3,) or norm.shape != (3,) or not (np.all(np.isfinite(orig)) and np.all(np.isfinite(norm))):
            raise ValueError("section_plane origin and normal must be finite 3D vectors")
        n_len = float(np.linalg.norm(norm))
        if n_len <= 1e-12:
            raise ValueError("section_plane normal must be non-zero")
        norm = norm / n_len
        raw_t_view = str(section_plane.get("target_view") or section_plane.get("view") or "").strip().lower()
        t_view = _normalize_view_key(raw_t_view) if raw_t_view else ""
        if not t_view:
            # Pick the requested view whose viewing normal best aligns with `±norm`
            best_v = default_view
            best_dot = -1.0
            for cand_v in views_norm:
                _, _, vn = _view_orthonormal_basis(cand_v)
                d = abs(float(np.dot(vn, norm)))
                if d > best_dot:
                    best_dot = d
                    best_v = cand_v
            t_view = best_v
        return {
            "origin": orig,
            "normal": norm,
            "target_view": t_view,
            "explicit_keep_positive": bool(section_plane.get("keep_positive_normal_side", False)),
        }
    if isinstance(section_plane, Sequence) and len(section_plane) == 2:
        orig = np.asarray(section_plane[0], dtype=np.float64)
        norm = np.asarray(section_plane[1], dtype=np.float64)
        if orig.shape != (3,) or norm.shape != (3,) or not (np.all(np.isfinite(orig)) and np.all(np.isfinite(norm))):
            raise ValueError("section_plane tuple must be ((ox, oy, oz), (nx, ny, nz))")
        n_len = float(np.linalg.norm(norm))
        if n_len <= 1e-12:
            raise ValueError("section_plane normal must be non-zero")
        norm = norm / n_len
        best_v = default_view
        best_dot = -1.0
        for cand_v in views_norm:
            _, _, vn = _view_orthonormal_basis(cand_v)
            d = abs(float(np.dot(vn, norm)))
            if d > best_dot:
                best_dot = d
                best_v = cand_v
        return {
            "origin": orig,
            "normal": norm,
            "target_view": best_v,
            "explicit_keep_positive": False,
        }
    raise TypeError(f"unsupported section_plane specification: {type(section_plane).__name__}")


def _ensure_dxf_projection_layers(doc: ezdxf.document.Drawing, view_upper: str) -> dict[str, str]:
    if "HIDDEN" not in doc.linetypes:
        doc.linetypes.add("HIDDEN", pattern=[3.0, 2.0, -1.0], description="Hidden edges")
    if "CENTER" not in doc.linetypes:
        doc.linetypes.add("CENTER", pattern=[8.0, 5.0, -1.5, 1.0, -1.5], description="Center lines")
    layers_cfg = {
        "visible": (f"{view_upper}_VISIBLE", "CONTINUOUS", 50, 7),
        "hidden": (f"{view_upper}_HIDDEN", "HIDDEN", 25, 8),
        "hatch": (f"{view_upper}_SECTION_HATCH", "CONTINUOUS", 18, 3),
    }
    out: dict[str, str] = {}
    for key, (lname, ltype, lw, col) in layers_cfg.items():
        if lname not in doc.layers:
            doc.layers.add(lname, linetype=ltype, lineweight=lw, color=col)
        out[key] = lname
    return out


def _normalize_hatch_pattern_name(hatch_pattern: str) -> str:
    hp = str(hatch_pattern or "ANSI31").strip().upper()
    if hp in {"GB_STEEL", "STEEL", "METAL", "GB-STEEL"}:
        return "ANSI31"
    return hp or "ANSI31"


def _projected_circle_interval_deg(curve, circle, first: float, last: float) -> tuple[float, float]:
    """Use the projected circle's frame and trim, independent of edge orientation."""
    sweep = last - first
    radius = circle.Radius()
    if not math.isfinite(sweep) or sweep <= 0.0:
        raise ValueError("Invalid projected circle trim")
    if sweep >= math.tau - min(1e-6, 1e-6 / radius):
        return 0.0, 360.0
    # A midpoint test with a fixed angular epsilon can invert very short
    # clockwise trims into near-complete circles. DXF always sweeps CCW.
    start = curve.Value(first if circle.Axis().Direction().Z() >= 0.0 else last)
    center = circle.Location()
    angle = math.degrees(math.atan2(start.Y() - center.Y(), start.X() - center.X())) % 360.0
    return angle, angle + math.degrees(sweep)


def _merge_angular_intervals_deg(intervals: list[tuple[float, float]], tol_deg: float = 1e-2) -> list[tuple[float, float]]:
    """Merge CCW angular intervals `(start_deg, end_deg)` on `[0, 360)`; returns `[ (0.0, 360.0) ]` if full circle."""
    if not intervals:
        return []
    pieces: list[tuple[float, float]] = []
    for a0, a1 in intervals:
        s = a0 % 360.0
        e = a1 % 360.0
        span = (e - s) % 360.0
        if span <= 1e-6 and abs(a1 - a0) >= 360.0 - tol_deg:
            return [(0.0, 360.0)]
        if s + span <= 360.0 + 1e-9:
            pieces.append((s, min(360.0, s + span)))
        else:
            pieces.append((s, 360.0))
            pieces.append((0.0, (s + span) - 360.0))
    pieces.sort(key=lambda item: item[0])
    merged: list[tuple[float, float]] = [pieces[0]]
    for ns, ne in pieces[1:]:
        cs, ce = merged[-1]
        if ns <= ce + tol_deg:
            merged[-1] = (cs, max(ce, ne))
        else:
            merged.append((ns, ne))
    covered = sum(ce - cs for cs, ce in merged)
    if covered >= 360.0 - 2.0 * tol_deg:
        return [(0.0, 360.0)]
    # Re-stitch wrap-around arc across 360/0 boundary
    if len(merged) >= 2 and merged[0][0] <= tol_deg and merged[-1][1] >= 360.0 - tol_deg:
        wrap_s = merged[-1][0]
        wrap_e = merged[0][1]
        merged = [(wrap_s, wrap_e), *merged[1:-1]]
    return merged


def _polygon_area_2d_abs(pts: Sequence[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * abs(acc)


def _shape_from_step_or_mesh_ocp(step_or_shape: Any) -> Any:
    """Resolve `step_or_shape` into an OpenCASCADE `TopoDS_Shape`."""
    from OCP.TopoDS import TopoDS_Shape

    if isinstance(step_or_shape, TopoDS_Shape):
        return step_or_shape
    if isinstance(step_or_shape, (str, Path)):
        p = Path(step_or_shape).expanduser().resolve(strict=True)
        if p.suffix.lower() in {".step", ".stp"}:
            from .step_integrity import validate_step_shape, validate_step_source

            validate_step_source(p)
            return validate_step_shape(read_step(p))
        from .hlr_projector import load_3d_mesh_from_file

        mesh_loaded = load_3d_mesh_from_file(p)
        return _solid_mesh_to_ocp_shape(mesh_loaded)
    from .mesh_kernel import SolidMesh3D

    if isinstance(step_or_shape, SolidMesh3D):
        return _solid_mesh_to_ocp_shape(step_or_shape)
    raise TypeError(f"unsupported step_or_shape input for OCP analytic HLR: {type(step_or_shape).__name__}")


def _solid_mesh_to_ocp_shape(mesh: Any) -> Any:
    """Build a sewed `TopoDS_Shape` solid/shell from a `SolidMesh3D`."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakePolygon, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing
    from OCP.TopoDS import TopoDS
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopExp import TopExp_Explorer
    from OCP.gp import gp_Pnt

    sew = BRepBuilderAPI_Sewing(1e-4)
    verts = mesh.vertices
    for i0, i1, i2 in mesh.faces:
        p0 = gp_Pnt(float(verts[int(i0), 0]), float(verts[int(i0), 1]), float(verts[int(i0), 2]))
        p1 = gp_Pnt(float(verts[int(i1), 0]), float(verts[int(i1), 1]), float(verts[int(i1), 2]))
        p2 = gp_Pnt(float(verts[int(i2), 0]), float(verts[int(i2), 1]), float(verts[int(i2), 2]))
        poly = BRepBuilderAPI_MakePolygon(p0, p1, p2, True)
        if poly.IsDone():
            fc = BRepBuilderAPI_MakeFace(poly.Wire(), True)
            if fc.IsDone():
                sew.Add(fc.Face())
    sew.Perform()
    sewed = sew.SewedShape()
    exp = TopExp_Explorer(sewed, TopAbs_SHELL)
    if exp.More():
        sol = BRepBuilderAPI_MakeSolid(TopoDS.Shell_s(exp.Current()))
        if sol.IsDone():
            return sol.Solid()
    return sewed


def _project_with_ocp_hlr(
    doc: ezdxf.document.Drawing,
    shape: Any,
    views_norm: list[str],
    sec_spec: dict[str, Any] | None,
    chord_tolerance_mm: float,
    hatch_pattern: str,
) -> tuple[dict[str, dict[str, Any]], bool]:
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepLib import BRepLib
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeHalfSpace
    from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
    from OCP.GCPnts import GCPnts_QuasiUniformDeflection
    from OCP.GeomAbs import (
        GeomAbs_BSplineCurve,
        GeomAbs_BezierCurve,
        GeomAbs_Circle,
        GeomAbs_Ellipse,
        GeomAbs_Line,
        GeomAbs_Plane,
    )
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt

    msp = doc.modelspace()
    dxf_hatch_pat = _normalize_hatch_pattern_name(hatch_pattern)
    section_applied = False
    sectioned_shape = None
    sec_remove_dir: np.ndarray | None = None

    if sec_spec is not None:
        _, _, target_vn = _view_orthonormal_basis(sec_spec["target_view"])
        n_plane = sec_spec["normal"]
        if sec_spec["explicit_keep_positive"]:
            remove_dir = -n_plane
        elif abs(float(np.dot(n_plane, target_vn))) > 1e-3:
            # Remove the viewer-side half-space so the exposed cut plane faces toward the target view camera
            remove_dir = n_plane if float(np.dot(n_plane, target_vn)) > 0.0 else -n_plane
        else:
            remove_dir = n_plane
        sec_remove_dir = remove_dir / float(np.linalg.norm(remove_dir))
        orig = sec_spec["origin"]
        pln = gp_Pln(
            gp_Pnt(float(orig[0]), float(orig[1]), float(orig[2])),
            gp_Dir(float(sec_remove_dir[0]), float(sec_remove_dir[1]), float(sec_remove_dir[2])),
        )
        pln_face = BRepBuilderAPI_MakeFace(pln).Face()
        ref_in_removed = orig + 100.0 * sec_remove_dir
        half_space = BRepPrimAPI_MakeHalfSpace(
            pln_face,
            gp_Pnt(float(ref_in_removed[0]), float(ref_in_removed[1]), float(ref_in_removed[2])),
        ).Solid()
        cut_op = BRepAlgoAPI_Cut(shape, half_space)
        if cut_op.IsDone() and not cut_op.Shape().IsNull():
            sectioned_shape = cut_op.Shape()
            section_applied = True

    view_entities: dict[str, list[Any]] = {}
    view_reports: dict[str, dict[str, Any]] = {}

    for vkey in views_norm:
        v_upper = vkey.upper()
        layers = _ensure_dxf_projection_layers(doc, v_upper)
        u_ax, v_ax, n_ax = _view_orthonormal_basis(vkey)
        use_sec = bool(section_applied and sec_spec is not None and vkey == sec_spec["target_view"])
        active_shape = sectioned_shape if use_sec else shape

        ents_this_view: list[Any] = []
        type_counts: dict[str, int] = defaultdict(int)
        circles_meta: list[dict[str, Any]] = []
        arcs_meta: list[dict[str, Any]] = []
        ellipses_meta: list[dict[str, Any]] = []
        hatches_meta: list[dict[str, Any]] = []
        vis_count = 0
        hid_count = 0
        hatch_count = 0

        # 1. Emit exact planar section HATCH entities on cutting plane when active for this view
        if use_sec and sec_spec is not None and sec_remove_dir is not None:
            orig_p = sec_spec["origin"]
            fexp = TopExp_Explorer(active_shape, TopAbs_FACE)
            while fexp.More():
                fc = TopoDS.Face_s(fexp.Current())
                surf = BRepAdaptor_Surface(fc, True)
                if surf.GetType() == GeomAbs_Plane:
                    gpln = surf.Plane()
                    ax_d = gpln.Axis().Direction()
                    f_norm = np.array([ax_d.X(), ax_d.Y(), ax_d.Z()], dtype=np.float64)
                    if fc.Orientation() == TopAbs_REVERSED:
                        f_norm = -f_norm
                    # Sample face interior/location distance to section plane
                    u_mid = 0.5 * (surf.FirstUParameter() + surf.LastUParameter())
                    v_mid = 0.5 * (surf.FirstVParameter() + surf.LastVParameter())
                    pmid = surf.Value(u_mid, v_mid)
                    p_vec = np.array([pmid.X(), pmid.Y(), pmid.Z()], dtype=np.float64)
                    dist_pln = abs(float(np.dot(p_vec - orig_p, sec_remove_dir)))
                    align = float(np.dot(f_norm, sec_remove_dir))
                    if dist_pln <= 1e-3 and align >= 0.995:
                        outer_w = BRepTools.OuterWire_s(fc)
                        wires_all = [outer_w]
                        wexp = TopExp_Explorer(fc, TopAbs_WIRE)
                        while wexp.More():
                            w_cur = TopoDS.Wire_s(wexp.Current())
                            if not w_cur.IsSame(outer_w):
                                wires_all.append(w_cur)
                            wexp.Next()

                        hatch_ent = msp.add_hatch(dxfattribs={"layer": layers["hatch"]})
                        hatch_ent.set_pattern_fill(dxf_hatch_pat, color=256, scale=1.0)
                        loop_count = 0
                        face_area_2d = 0.0
                        for w_idx, wire in enumerate(wires_all):
                            pts_2d: list[tuple[float, float]] = []
                            w_iter = BRepTools_WireExplorer(wire, fc)
                            while w_iter.More():
                                ed = w_iter.Current()
                                ca = BRepAdaptor_Curve(ed)
                                f_p, l_p = ca.FirstParameter(), ca.LastParameter()
                                rev = ed.Orientation() == TopAbs_REVERSED
                                if ca.GetType() == GeomAbs_Line:
                                    p_s = ca.Value(l_p if rev else f_p)
                                    p_e = ca.Value(f_p if rev else l_p)
                                    for gp_pt in (p_s, p_e):
                                        pv3 = np.array([gp_pt.X(), gp_pt.Y(), gp_pt.Z()], dtype=np.float64)
                                        xy = (float(np.dot(pv3, u_ax)), float(np.dot(pv3, v_ax)))
                                        if not pts_2d or math.hypot(xy[0] - pts_2d[-1][0], xy[1] - pts_2d[-1][1]) > 1e-5:
                                            pts_2d.append(xy)
                                else:
                                    n_seg = 48
                                    ts = np.linspace(l_p, f_p, n_seg) if rev else np.linspace(f_p, l_p, n_seg)
                                    for t_v in ts:
                                        gp_pt = ca.Value(float(t_v))
                                        pv3 = np.array([gp_pt.X(), gp_pt.Y(), gp_pt.Z()], dtype=np.float64)
                                        xy = (float(np.dot(pv3, u_ax)), float(np.dot(pv3, v_ax)))
                                        if not pts_2d or math.hypot(xy[0] - pts_2d[-1][0], xy[1] - pts_2d[-1][1]) > 1e-5:
                                            pts_2d.append(xy)
                                w_iter.Next()
                            if len(pts_2d) >= 2 and math.hypot(pts_2d[0][0] - pts_2d[-1][0], pts_2d[0][1] - pts_2d[-1][1]) <= 1e-4:
                                pts_2d.pop()
                            if len(pts_2d) >= 3:
                                b_flags = (
                                    ezdxf.const.BOUNDARY_PATH_EXTERNAL
                                    if w_idx == 0
                                    else ezdxf.const.BOUNDARY_PATH_OUTERMOST
                                )
                                hatch_ent.paths.add_polyline_path(pts_2d, is_closed=True, flags=b_flags)
                                loop_area = _polygon_area_2d_abs(pts_2d)
                                face_area_2d += loop_area if w_idx == 0 else -loop_area
                                loop_count += 1
                        if loop_count > 0:
                            ents_this_view.append(hatch_ent)
                            hatch_count += 1
                            type_counts["HATCH"] += 1
                            hatches_meta.append(
                                {
                                    "view": vkey,
                                    "pattern": dxf_hatch_pat,
                                    "requested_pattern": hatch_pattern,
                                    "loop_count": loop_count,
                                    "area_mm2": round(max(0.0, face_area_2d), 4),
                                    "layer": layers["hatch"],
                                }
                            )
                        else:
                            msp.delete_entity(hatch_ent)
                fexp.Next()

        # 2. Analytic OCP HLR projection (`HLRBRep_Algo` + `HLRBRep_HLRToShape`)
        axes = gp_Ax2(
            gp_Pnt(0.0, 0.0, 0.0),
            gp_Dir(float(n_ax[0]), float(n_ax[1]), float(n_ax[2])),
            gp_Dir(float(u_ax[0]), float(u_ax[1]), float(u_ax[2])),
        )
        visible, hidden, retry = _exact_hlr_compounds(active_shape, axes, vkey, include_tangent=True)

        compound_groups = (
            ("visible", layers["visible"], visible),
            ("hidden", layers["hidden"], hidden),
        )
        visible_full_circles: set[tuple[int, int, int]] = set()
        visible_lines_set: set[tuple[int, int, int, int]] = set()

        for grp_kind, layer_name, compounds in compound_groups:
            circle_buckets: dict[tuple[int, int, int], list[tuple[float, float, float, float, float]]] = defaultdict(list)
            other_edges: list[Any] = []

            for comp in compounds:
                if comp is None or comp.IsNull():
                    continue
                BRepLib.BuildCurves3d_s(comp)
                eexp = TopExp_Explorer(comp, TopAbs_EDGE)
                while eexp.More():
                    edge = TopoDS.Edge_s(eexp.Current())
                    ca = BRepAdaptor_Curve(edge)
                    f_p, l_p = float(ca.FirstParameter()), float(ca.LastParameter())
                    if ca.GetType() == GeomAbs_Circle:
                        circ = ca.Circle()
                        cx = float(circ.Location().X())
                        cy = float(circ.Location().Y())
                        rad = float(circ.Radius())
                        if rad > 1e-6:
                            bkey = (int(round(cx * 1e4)), int(round(cy * 1e4)), int(round(rad * 1e4)))
                            a_s, a_e = _projected_circle_interval_deg(ca, circ, f_p, l_p)
                            circle_buckets[bkey].append((cx, cy, rad, a_s, a_e))
                    else:
                        other_edges.append(edge)
                    eexp.Next()

            # Bound the physical gap bridged at a seam even on large-radius profiles.
            for items in circle_buckets.values():
                cx_avg = sum(it[0] for it in items) / len(items)
                cy_avg = sum(it[1] for it in items) / len(items)
                r_avg = sum(it[2] for it in items) / len(items)
                merged_ivs = _merge_angular_intervals_deg(
                    [(it[3], it[4]) for it in items], tol_deg=min(1e-2, math.degrees(1e-6 / r_avg))
                )
                for a0, a1 in merged_ivs:
                    if a0 == 0.0 and a1 == 360.0:
                        ck_full = (int(round(cx_avg * 1e3)), int(round(cy_avg * 1e3)), int(round(r_avg * 1e3)))
                        if grp_kind == "hidden" and ck_full in visible_full_circles:
                            continue
                        if grp_kind == "visible":
                            visible_full_circles.add(ck_full)
                        ent = msp.add_circle((cx_avg, cy_avg), r_avg, dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["CIRCLE"] += 1
                        circles_meta.append(
                            {
                                "local_center": [round(cx_avg, 6), round(cy_avg, 6)],
                                "center": [round(cx_avg, 6), round(cy_avg, 6)],
                                "radius": round(r_avg, 6),
                                "layer": layer_name,
                                "visibility": grp_kind,
                                "_entity": ent,
                            }
                        )
                        if grp_kind == "visible":
                            vis_count += 1
                        else:
                            hid_count += 1
                    else:
                        ent = msp.add_arc((cx_avg, cy_avg), r_avg, a0, a1, dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["ARC"] += 1
                        arcs_meta.append(
                            {
                                "local_center": [round(cx_avg, 6), round(cy_avg, 6)],
                                "center": [round(cx_avg, 6), round(cy_avg, 6)],
                                "radius": round(r_avg, 6),
                                "start_angle_deg": round(a0, 5),
                                "end_angle_deg": round(a1, 5),
                                "layer": layer_name,
                                "visibility": grp_kind,
                                "_entity": ent,
                            }
                        )
                        if grp_kind == "visible":
                            vis_count += 1
                        else:
                            hid_count += 1

            # Emit `LINE`, `ELLIPSE`, and `SPLINE` entities
            seen_lines: set[tuple[int, int, int, int]] = set()
            for edge in other_edges:
                ca = BRepAdaptor_Curve(edge)
                f_p, l_p = float(ca.FirstParameter()), float(ca.LastParameter())
                p_s = ca.Value(f_p)
                p_e = ca.Value(l_p)
                sx, sy = float(p_s.X()), float(p_s.Y())
                ex, ey = float(p_e.X()), float(p_e.Y())
                ckind = ca.GetType()

                if ckind == GeomAbs_Line:
                    if math.hypot(ex - sx, ey - sy) <= 1e-5:
                        continue
                    p_lo, p_hi = sorted(((int(round(sx * 1e4)), int(round(sy * 1e4))), (int(round(ex * 1e4)), int(round(ey * 1e4)))))
                    lkey = (p_lo[0], p_lo[1], p_hi[0], p_hi[1])
                    if lkey in seen_lines or (grp_kind == "hidden" and lkey in visible_lines_set):
                        continue
                    seen_lines.add(lkey)
                    if grp_kind == "visible":
                        visible_lines_set.add(lkey)
                    ent = msp.add_line((sx, sy), (ex, ey), dxfattribs={"layer": layer_name})
                    ents_this_view.append(ent)
                    type_counts["LINE"] += 1
                elif ckind == GeomAbs_Ellipse:
                    el = ca.Ellipse()
                    cx = float(el.Location().X())
                    cy = float(el.Location().Y())
                    maj_r = float(el.MajorRadius())
                    min_r = float(el.MinorRadius())
                    if maj_r <= 1e-6 or min_r <= 1e-6:
                        if math.hypot(ex - sx, ey - sy) > 1e-5:
                            ent = msp.add_line((sx, sy), (ex, ey), dxfattribs={"layer": layer_name})
                            ents_this_view.append(ent)
                            type_counts["LINE"] += 1
                        else:
                            continue
                    elif abs(maj_r - min_r) <= 1e-6:
                        if abs((l_p - f_p) - math.tau) <= 1e-6:
                            ent = msp.add_circle((cx, cy), maj_r, dxfattribs={"layer": layer_name})
                            type_counts["CIRCLE"] += 1
                        else:
                            a_s = math.degrees(math.atan2(sy - cy, sx - cx)) % 360.0
                            a_e = math.degrees(math.atan2(ey - cy, ex - cx)) % 360.0
                            if el.Axis().Direction().Z() < 0.0:
                                a_s, a_e = a_e, a_s
                            ent = msp.add_arc((cx, cy), maj_r, a_s, a_e, dxfattribs={"layer": layer_name})
                            type_counts["ARC"] += 1
                        ents_this_view.append(ent)
                    else:
                        xdir = el.XAxis().Direction()
                        maj_vec = (maj_r * float(xdir.X()), maj_r * float(xdir.Y()), 0.0)
                        ratio = max(1e-6, min(1.0, min_r / maj_r))
                        if abs((l_p - f_p) - math.tau) <= 1e-6:
                            sp_param, ep_param = 0.0, math.tau
                        elif el.Axis().Direction().Z() >= 0.0:
                            sp_param, ep_param = f_p, l_p
                        else:
                            # Flip parameter direction so CCW DXF ellipse matches reversed Z-axis OCP ellipse
                            sp_param, ep_param = math.tau - l_p, math.tau - f_p
                        ent = msp.add_ellipse(
                            center=(cx, cy, 0.0),
                            major_axis=maj_vec,
                            ratio=ratio,
                            start_param=sp_param,
                            end_param=ep_param,
                            dxfattribs={"layer": layer_name},
                        )
                        ents_this_view.append(ent)
                        type_counts["ELLIPSE"] += 1
                        ellipses_meta.append(
                            {
                                "local_center": [round(cx, 6), round(cy, 6)],
                                "center": [round(cx, 6), round(cy, 6)],
                                "major_radius": round(maj_r, 6),
                                "minor_radius": round(min_r, 6),
                                "ratio": round(ratio, 6),
                                "layer": layer_name,
                                "visibility": grp_kind,
                                "_entity": ent,
                            }
                        )
                elif ckind in (GeomAbs_BSplineCurve, GeomAbs_BezierCurve):
                    samples = GCPnts_QuasiUniformDeflection(ca, max(1e-4, float(chord_tolerance_mm)))
                    if samples.IsDone() and samples.NbPoints() >= 2:
                        pts = [(float(samples.Value(i).X()), float(samples.Value(i).Y())) for i in range(1, samples.NbPoints() + 1)]
                    else:
                        pts = [(float(ca.Value(t).X()), float(ca.Value(t).Y())) for t in np.linspace(f_p, l_p, 16)]
                    # Deduplicate consecutive near-identical points
                    clean_pts: list[tuple[float, float]] = []
                    for pt in pts:
                        if not clean_pts or math.hypot(pt[0] - clean_pts[-1][0], pt[1] - clean_pts[-1][1]) > 1e-5:
                            clean_pts.append(pt)
                    if len(clean_pts) < 2:
                        continue
                    # Check if edge-on projected curve is actually a straight line within 1e-5 mm
                    lx = clean_pts[-1][0] - clean_pts[0][0]
                    ly = clean_pts[-1][1] - clean_pts[0][1]
                    llen = math.hypot(lx, ly)
                    is_collinear = False
                    if llen > 1e-5:
                        max_dev = max(
                            abs((px - clean_pts[0][0]) * (-ly) + (py - clean_pts[0][1]) * lx) / llen
                            for px, py in clean_pts[1:-1]
                        ) if len(clean_pts) > 2 else 0.0
                        is_collinear = max_dev <= 1e-5
                    if is_collinear:
                        p_lo, p_hi = sorted(
                            (
                                (int(round(clean_pts[0][0] * 1e4)), int(round(clean_pts[0][1] * 1e4))),
                                (int(round(clean_pts[-1][0] * 1e4)), int(round(clean_pts[-1][1] * 1e4))),
                            )
                        )
                        lkey = (p_lo[0], p_lo[1], p_hi[0], p_hi[1])
                        if lkey in seen_lines:
                            continue
                        seen_lines.add(lkey)
                        ent = msp.add_line(clean_pts[0], clean_pts[-1], dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["LINE"] += 1
                    elif len(clean_pts) >= 4:
                        ent = msp.add_spline(fit_points=[(px, py, 0.0) for px, py in clean_pts], degree=3, dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["SPLINE"] += 1
                    else:
                        ent = msp.add_lwpolyline(clean_pts, dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["LWPOLYLINE"] += 1
                else:
                    samples = GCPnts_QuasiUniformDeflection(ca, max(1e-4, float(chord_tolerance_mm)))
                    if samples.IsDone() and samples.NbPoints() >= 2:
                        pts = [(float(samples.Value(i).X()), float(samples.Value(i).Y())) for i in range(1, samples.NbPoints() + 1)]
                        ent = msp.add_lwpolyline(pts, dxfattribs={"layer": layer_name})
                        ents_this_view.append(ent)
                        type_counts["LWPOLYLINE"] += 1
                    else:
                        continue

                if grp_kind == "visible":
                    vis_count += 1
                else:
                    hid_count += 1

        view_entities[vkey] = ents_this_view
        view_reports[vkey] = {
            "visible_count": vis_count,
            "hidden_count": hid_count,
            "section_hatch_count": hatch_count,
            "entity_counts_by_type": dict(type_counts),
            "circles": circles_meta,
            "arcs": arcs_meta,
            "ellipses": ellipses_meta,
            "section_hatches": hatches_meta,
            "_entities": ents_this_view,
        }
        if retry is not None:
            view_reports[vkey]["hlr_retry"] = retry

    return view_reports, section_applied


def _fit_circle_kasa(pts: np.ndarray) -> tuple[float, float, float, float] | None:
    """Exact algebraic Kåsa least-squares circle fit returning `(cx, cy, r, max_radial_err)`."""
    if pts.shape[0] < 3:
        return None
    x = pts[:, 0]
    y = pts[:, 1]
    a_mat = np.column_stack([2.0 * x, 2.0 * y, np.ones_like(x)])
    rhs = x * x + y * y
    try:
        sol, _, rank, _ = np.linalg.lstsq(a_mat, rhs, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if rank < 3:
        return None
    cx, cy, c0 = float(sol[0]), float(sol[1]), float(sol[2])
    r2 = c0 + cx * cx + cy * cy
    if not math.isfinite(r2) or r2 <= 1e-8:
        return None
    r = math.sqrt(r2)
    rad_err = float(np.max(np.abs(np.hypot(x - cx, y - cy) - r)))
    return cx, cy, r, rad_err


def _slice_mesh_against_plane(
    mesh: Any,
    origin: np.ndarray,
    remove_dir: np.ndarray,
) -> tuple[Any, list[tuple[np.ndarray, np.ndarray]]]:
    """Clip `mesh` to `(P - origin) · remove_dir <= 0`, returning `(clipped_mesh, cut_segments_3d)`."""
    from .hlr_projector import _weld_triangles_to_mesh

    verts = mesh.vertices
    faces = mesh.faces
    sd_raw = (verts - origin[None, :]) @ remove_dir
    # Simulation-of-Simplicity symbolic perturbation (`1e-5 mm`) for exact manifold degree-2 section loops
    sd_cut = np.where(np.abs(sd_raw) <= 2e-5, -2e-5, sd_raw)
    if np.all(sd_cut <= 0.0) and np.any(sd_raw > -1e-4):
        sd_cut = sd_raw + 2e-5
    eps = 1e-7

    kept_tris: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    cut_segs: list[tuple[np.ndarray, np.ndarray]] = []

    for i0, i1, i2 in faces:
        p = [verts[int(i0)], verts[int(i1)], verts[int(i2)]]
        d = [float(sd_raw[int(i0)]), float(sd_raw[int(i1)]), float(sd_raw[int(i2)])]
        dc = [float(sd_cut[int(i0)]), float(sd_cut[int(i1)]), float(sd_cut[int(i2)])]

        # Collect straddling intersection segment using perturbed signed distances
        plane_pts: list[np.ndarray] = []
        for k in range(3):
            ka, kb = k, (k + 1) % 3
            da, db = dc[ka], dc[kb]
            if (da < 0.0 and db > 0.0) or (da > 0.0 and db < 0.0):
                t = da / (da - db)
                pt_int = p[ka] + t * (p[kb] - p[ka])
                # Project exact point onto true cutting plane
                pt_int = pt_int - float(np.dot(pt_int - origin, remove_dir)) * remove_dir
                plane_pts.append(pt_int)
        if len(plane_pts) == 2 and float(np.linalg.norm(plane_pts[1] - plane_pts[0])) > 1e-5:
            cut_segs.append((plane_pts[0], plane_pts[1]))

        # Sutherland-Hodgman polygon clip against `d <= eps`
        poly = list(zip(p, d))
        clipped: list[np.ndarray] = []
        for k in range(3):
            ca_p, ca_d = poly[k]
            cb_p, cb_d = poly[(k + 1) % 3]
            a_in = ca_d <= eps
            b_in = cb_d <= eps
            if a_in and b_in:
                clipped.append(cb_p)
            elif a_in and not b_in:
                t = ca_d / (ca_d - cb_d)
                clipped.append(ca_p + t * (cb_p - ca_p))
            elif (not a_in) and b_in:
                t = ca_d / (ca_d - cb_d)
                clipped.append(ca_p + t * (cb_p - ca_p))
                clipped.append(cb_p)
        if len(clipped) >= 3:
            p0 = clipped[0]
            for k in range(1, len(clipped) - 1):
                if float(np.linalg.norm(np.cross(clipped[k] - p0, clipped[k + 1] - p0))) > 1e-10:
                    kept_tris.append((p0, clipped[k], clipped[k + 1]))

    if not kept_tris:
        return mesh, []
    return _weld_triangles_to_mesh(np.asarray(kept_tris, dtype=np.float64)), cut_segs


def _chain_2d_segments_to_loops(segs_2d: list[tuple[tuple[float, float], tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    if not segs_2d:
        return []
    qkey = lambda pt: (int(round(pt[0] * 1000.0)), int(round(pt[1] * 1000.0)))
    adj: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (pa, pb) in enumerate(segs_2d):
        adj[qkey(pa)].append(idx)
        adj[qkey(pb)].append(idx)

    used: set[int] = set()
    loops: list[list[tuple[float, float]]] = []
    for s_idx in range(len(segs_2d)):
        if s_idx in used:
            continue
        pa, pb = segs_2d[s_idx]
        start_k = qkey(pa)
        cur_k = qkey(pb)
        used.add(s_idx)
        pts = [pa, pb]
        while cur_k != start_k and len(pts) < 4096:
            cands = [ci for ci in adj[cur_k] if ci not in used]
            if not cands:
                break
            nxt = cands[0]
            used.add(nxt)
            qa, qb = segs_2d[nxt]
            if qkey(qa) == cur_k:
                pts.append(qb)
                cur_k = qkey(qb)
            else:
                pts.append(qa)
                cur_k = qkey(qa)
        if cur_k == start_k and len(pts) >= 4:
            pts_closed = pts[:-1]
            if _polygon_area_2d_abs(pts_closed) > 1e-3:
                loops.append(pts_closed)
    return loops


def _extract_analytic_step_fallback_mesh(step_path: Path | str) -> Any:
    """Synthesize a clean `SolidMesh3D` from AP214/AP203 `ADVANCED_FACE` STEP entities when OCP is absent."""
    from .hlr_projector import _weld_triangles_to_mesh
    from .mesh_kernel import _ear_clip_ring, _signed_area_2d
    from .step_xcaf import _parse_step_entities_map

    p_step = Path(step_path).expanduser().resolve(strict=True)
    raw = p_step.read_text(encoding="utf-8", errors="replace")
    raw_ents = _parse_step_entities_map(raw)
    ents: dict[int, tuple[str, str]] = {}
    ent_call_re = re.compile(r"^([A-Z0-9_]+)\s*\((.*)\)\Z", flags=re.DOTALL | re.IGNORECASE)
    for eid, rhs in raw_ents.items():
        mc = ent_call_re.match(rhs)
        if mc is not None:
            ents[eid] = (mc.group(1).upper(), mc.group(2))

    pts3: dict[int, np.ndarray] = {}
    dirs3: dict[int, np.ndarray] = {}
    verts_pt: dict[int, int] = {}
    for eid, (etype, args) in ents.items():
        if etype == "CARTESIAN_POINT":
            cm = re.search(r"\(\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*\)", args)
            if cm:
                pts3[eid] = np.array([float(cm.group(1)), float(cm.group(2)), float(cm.group(3))], dtype=np.float64)
        elif etype == "DIRECTION":
            cm = re.search(r"\(\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*,\s*([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)\s*\)", args)
            if cm:
                v = np.array([float(cm.group(1)), float(cm.group(2)), float(cm.group(3))], dtype=np.float64)
                vn = float(np.linalg.norm(v))
                dirs3[eid] = v / vn if vn > 1e-12 else np.array([0.0, 0.0, 1.0])
        elif etype == "VERTEX_POINT":
            refs = [int(x) for x in re.findall(r"#(\d+)", args)]
            if refs:
                verts_pt[eid] = refs[-1]

    axes3: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for eid, (etype, args) in ents.items():
        if etype == "AXIS2_PLACEMENT_3D":
            refs = [int(x) for x in re.findall(r"#(\d+)", args)]
            if refs and refs[0] in pts3:
                orig = pts3[refs[0]]
                z_d = dirs3.get(refs[1], np.array([0.0, 0.0, 1.0])) if len(refs) >= 2 else np.array([0.0, 0.0, 1.0])
                x_d = dirs3.get(refs[2], np.array([1.0, 0.0, 0.0])) if len(refs) >= 3 else np.array([1.0, 0.0, 0.0])
                x_d = x_d - float(np.dot(x_d, z_d)) * z_d
                xn = float(np.linalg.norm(x_d))
                if xn <= 1e-12:
                    ref = np.array([1.0, 0.0, 0.0]) if abs(z_d[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
                    x_d = ref - float(np.dot(ref, z_d)) * z_d
                    xn = float(np.linalg.norm(x_d))
                x_d = x_d / xn
                axes3[eid] = (orig, z_d, x_d)

    def _unwrap_curve_geom_id(gid: int) -> int:
        seen_g: set[int] = set()
        while gid in ents and gid not in seen_g and ents[gid][0] in {"SURFACE_CURVE", "SEAM_CURVE"}:
            seen_g.add(gid)
            g_refs = [int(x) for x in re.findall(r"#(\d+)", ents[gid][1])]
            if not g_refs:
                break
            gid = g_refs[0]
        return gid

    def _sample_edge_curve(ec_id: int, oriented_forward: bool) -> list[np.ndarray]:
        if ec_id not in ents:
            return []
        _, ec_args = ents[ec_id]
        refs = [int(x) for x in re.findall(r"#(\d+)", ec_args)]
        if len(refs) < 3:
            return []
        v1_id, v2_id, raw_geom_id = refs[0], refs[1], refs[2]
        geom_id = _unwrap_curve_geom_id(raw_geom_id)
        ec_same = ".F." not in ec_args.upper()
        p1 = pts3.get(verts_pt.get(v1_id, -1))
        p2 = pts3.get(verts_pt.get(v2_id, -1))
        if geom_id in ents and ents[geom_id][0] == "CIRCLE":
            c_args = ents[geom_id][1]
            c_refs = [int(x) for x in re.findall(r"#(\d+)", c_args)]
            rad_m = re.findall(r"([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)", re.sub(r"#\d+", "", c_args))
            if c_refs and c_refs[0] in axes3 and rad_m:
                orig, z_d, x_d = axes3[c_refs[0]]
                y_d = np.cross(z_d, x_d)
                r = float(rad_m[-1])
                if p1 is None or p2 is None or float(np.linalg.norm(p1 - p2)) <= 1e-6:
                    angles = np.linspace(0.0, math.tau, 65)
                else:
                    a1 = math.atan2(float(np.dot(p1 - orig, y_d)), float(np.dot(p1 - orig, x_d)))
                    a2 = math.atan2(float(np.dot(p2 - orig, y_d)), float(np.dot(p2 - orig, x_d)))
                    if ec_same:
                        span = (a2 - a1) % math.tau
                        if span <= 1e-6:
                            span = math.tau
                        angles = np.linspace(a1, a1 + span, max(16, int(math.ceil(64.0 * span / math.tau)) + 1))
                    else:
                        span = (a1 - a2) % math.tau
                        if span <= 1e-6:
                            span = math.tau
                        angles = np.linspace(a1, a1 - span, max(16, int(math.ceil(64.0 * span / math.tau)) + 1))
                pts = [orig + r * (math.cos(float(ang)) * x_d + math.sin(float(ang)) * y_d) for ang in angles]
                return pts if oriented_forward else list(reversed(pts))
        if p1 is not None and p2 is not None:
            return [p1, p2] if oriented_forward else [p2, p1]
        return []

    tris_out: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for eid, (etype, args) in ents.items():
        if etype not in {"ADVANCED_FACE", "FACE_SURFACE"}:
            continue
        refs = [int(x) for x in re.findall(r"#(\d+)", args)]
        if len(refs) < 2:
            continue
        surf_id = refs[-1]
        bound_ids = refs[:-1]
        surf_type, surf_args = ents.get(surf_id, ("", ""))

        loops_3d: list[list[np.ndarray]] = []
        for bid in bound_ids:
            b_type, b_args = ents.get(bid, ("", ""))
            if b_type not in {"FACE_OUTER_BOUND", "FACE_BOUND"}:
                continue
            b_refs = [int(x) for x in re.findall(r"#(\d+)", b_args)]
            if not b_refs:
                continue
            lp_id = b_refs[0]
            lp_type, lp_args = ents.get(lp_id, ("", ""))
            if lp_type != "EDGE_LOOP":
                continue
            oe_ids = [int(x) for x in re.findall(r"#(\d+)", lp_args)]
            ring_pts: list[np.ndarray] = []
            for oe_id in oe_ids:
                oe_type, oe_args = ents.get(oe_id, ("", ""))
                if oe_type != "ORIENTED_EDGE":
                    continue
                oe_refs = [int(x) for x in re.findall(r"#(\d+)", oe_args)]
                if not oe_refs:
                    continue
                ec_id = oe_refs[-1]
                fwd = ".F." not in oe_args.upper()
                seg_pts = _sample_edge_curve(ec_id, fwd)
                for sp in seg_pts:
                    if not ring_pts or float(np.linalg.norm(sp - ring_pts[-1])) > 1e-5:
                        ring_pts.append(sp)
            if len(ring_pts) >= 2 and float(np.linalg.norm(ring_pts[0] - ring_pts[-1])) <= 1e-4:
                ring_pts.pop()
            if len(ring_pts) >= 3:
                loops_3d.append(ring_pts)

        if not loops_3d:
            continue
        if surf_type == "CYLINDRICAL_SURFACE":
            s_refs = [int(x) for x in re.findall(r"#(\d+)", surf_args)]
            rad_m = re.findall(r"([+-]?\d+(?:\.\d*)?(?:[Ee][+-]?\d+)?)", re.sub(r"#\d+", "", surf_args))
            if s_refs and s_refs[0] in axes3 and rad_m:
                orig, z_d, x_d = axes3[s_refs[0]]
                y_d = np.cross(z_d, x_d)
                r_cyl = float(rad_m[-1])
                all_lp_pts = [pt for lp in loops_3d for pt in lp]
                if all_lp_pts:
                    hs = [float(np.dot(pt - orig, z_d)) for pt in all_lp_pts]
                    h0, h1 = min(hs), max(hs)
                    if h1 - h0 > 1e-6:
                        pt_angs = sorted(
                            math.atan2(float(np.dot(pt - orig, y_d)), float(np.dot(pt - orig, x_d))) % math.tau
                            for pt in all_lp_pts
                        )
                        max_gap = 0.0
                        max_gap_idx = 0
                        for idx_a in range(len(pt_angs)):
                            a_cur = pt_angs[idx_a]
                            a_nxt = pt_angs[idx_a + 1] if idx_a + 1 < len(pt_angs) else (pt_angs[0] + math.tau)
                            gap_a = a_nxt - a_cur
                            if gap_a > max_gap:
                                max_gap = gap_a
                                max_gap_idx = idx_a
                        if len(pt_angs) >= 2 and max_gap > math.radians(30.0):
                            a_start = pt_angs[(max_gap_idx + 1) % len(pt_angs)]
                            arc_span = max(1e-4, math.tau - max_gap)
                            n_seg = max(8, int(math.ceil(64.0 * arc_span / math.tau)))
                            angs = np.linspace(a_start, a_start + arc_span, n_seg + 1, endpoint=True)
                            for k in range(n_seg):
                                ca0, sa0 = math.cos(float(angs[k])), math.sin(float(angs[k]))
                                ca1, sa1 = math.cos(float(angs[k + 1])), math.sin(float(angs[k + 1]))
                                p00 = orig + h0 * z_d + r_cyl * (ca0 * x_d + sa0 * y_d)
                                p10 = orig + h0 * z_d + r_cyl * (ca1 * x_d + sa1 * y_d)
                                p01 = orig + h1 * z_d + r_cyl * (ca0 * x_d + sa0 * y_d)
                                p11 = orig + h1 * z_d + r_cyl * (ca1 * x_d + sa1 * y_d)
                                tris_out.append((p00, p10, p11))
                                tris_out.append((p00, p11, p01))
                        else:
                            n_seg = 64
                            angs = np.linspace(0.0, math.tau, n_seg, endpoint=False)
                            for k in range(n_seg):
                                ca0, sa0 = math.cos(float(angs[k])), math.sin(float(angs[k]))
                                ca1, sa1 = math.cos(float(angs[(k + 1) % n_seg])), math.sin(float(angs[(k + 1) % n_seg]))
                                p00 = orig + h0 * z_d + r_cyl * (ca0 * x_d + sa0 * y_d)
                                p10 = orig + h0 * z_d + r_cyl * (ca1 * x_d + sa1 * y_d)
                                p01 = orig + h1 * z_d + r_cyl * (ca0 * x_d + sa0 * y_d)
                                p11 = orig + h1 * z_d + r_cyl * (ca1 * x_d + sa1 * y_d)
                                tris_out.append((p00, p10, p11))
                                tris_out.append((p00, p11, p01))
                        continue
        if surf_type == "PLANE":
            s_refs = [int(x) for x in re.findall(r"#(\d+)", surf_args)]
            if s_refs and s_refs[0] in axes3:
                orig, z_d, x_d = axes3[s_refs[0]]
                y_d = np.cross(z_d, x_d)
                from .mesh_kernel import _signed_area_2d, _triangulate_polygon_with_holes

                proj_loops = [
                    [(float(np.dot(p - orig, x_d)), float(np.dot(p - orig, y_d))) for p in lp]
                    for lp in loops_3d
                ]
                proj_loops.sort(key=_polygon_area_2d_abs, reverse=True)
                outer_2d = proj_loops[0]
                if _signed_area_2d(outer_2d) < 0.0:
                    outer_2d = list(reversed(outer_2d))
                holes_2d = []
                for h_lp in proj_loops[1:]:
                    holes_2d.append(list(reversed(h_lp)) if _signed_area_2d(h_lp) > 0.0 else h_lp)
                try:
                    pts_2d_all, tri_idxs = _triangulate_polygon_with_holes(outer_2d, holes_2d)
                    for i0, i1, i2 in tri_idxs:
                        pa = orig + pts_2d_all[i0][0] * x_d + pts_2d_all[i0][1] * y_d
                        pb = orig + pts_2d_all[i1][0] * x_d + pts_2d_all[i1][1] * y_d
                        pc = orig + pts_2d_all[i2][0] * x_d + pts_2d_all[i2][1] * y_d
                        tris_out.append((pa, pb, pc))
                    continue
                except Exception:
                    pass
        # Generic fan fallback for single loop
        lp0 = loops_3d[0]
        try:
            # Project onto best-fit plane
            c0 = np.mean(lp0, axis=0)
            _, _, vh = np.linalg.svd(np.asarray(lp0) - c0, full_matrices=False)
            ux, uy = vh[0], vh[1]
            ring2 = [(float(np.dot(p - c0, ux)), float(np.dot(p - c0, uy))) for p in lp0]
            if _signed_area_2d(ring2) < 0.0:
                ring2 = [(-rx, ry) for rx, ry in ring2]
            for i0, i1, i2 in _ear_clip_ring(list(range(len(ring2))), ring2):
                tris_out.append((lp0[i0], lp0[i1], lp0[i2]))
        except Exception:
            for k in range(1, len(lp0) - 1):
                tris_out.append((lp0[0], lp0[k], lp0[k + 1]))

    if not tris_out:
        raise ValueError(f"could not synthesize fallback mesh from analytic STEP '{p_step.name}'")
    from .step_integrity import analytic_fallback_scale_mm

    return _weld_triangles_to_mesh(np.asarray(tris_out, dtype=np.float64) * analytic_fallback_scale_mm(p_step))


def _load_fallback_mesh(step_or_shape: Any) -> Any:
    from .hlr_projector import load_3d_mesh_from_file
    from .mesh_kernel import SolidMesh3D

    if isinstance(step_or_shape, SolidMesh3D):
        return step_or_shape
    if isinstance(step_or_shape, (str, Path)):
        p = Path(step_or_shape).expanduser().resolve(strict=True)
        return load_3d_mesh_from_file(p)
    raise TypeError(f"cannot project {type(step_or_shape).__name__} when OCP is unavailable")


def _extract_circles_and_arcs_kasa(
    segs: list[tuple[float, float, float, float]],
) -> tuple[
    list[tuple[float, float, float]],
    list[tuple[float, float, float, float, float]],
    list[tuple[float, float, float, float]],
]:
    """Fit exact `(cx, cy, r)` circles and `(cx, cy, r, a0, a1)` arcs from polygonalized mesh chains."""
    if len(segs) < 6:
        return [], [], segs

    pt_key = lambda x, y: (int(round(x * 100.0)), int(round(y * 100.0)))
    adj: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(segs):
        adj[pt_key(x1, y1)].append(idx)
        adj[pt_key(x2, y2)].append(idx)

    used: set[int] = set()
    circles: list[tuple[float, float, float]] = []
    arcs: list[tuple[float, float, float, float, float]] = []

    # 1. Closed circle chains (degree-2 vertices)
    for s_idx in range(len(segs)):
        if s_idx in used:
            continue
        x1, y1, x2, y2 = segs[s_idx]
        k1, k2 = pt_key(x1, y1), pt_key(x2, y2)
        if len(adj[k1]) != 2 or len(adj[k2]) != 2:
            continue
        chain = [s_idx]
        pts_chain = [(x1, y1), (x2, y2)]
        cur_k = k2
        closed_ok = False
        while len(chain) < 2048:
            nxts = [si for si in adj[cur_k] if si not in chain]
            if not nxts:
                closed_ok = cur_k == k1 and len(chain) >= 10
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
            if cur_k == k1 and len(chain) >= 10:
                closed_ok = True
                break
        if not closed_ok:
            continue
        arr = np.asarray(pts_chain[:-1], dtype=np.float64)
        seg_lens = np.hypot(np.diff(pts_chain, axis=0)[:, 0], np.diff(pts_chain, axis=0)[:, 1])
        med_len = float(np.median(seg_lens))
        if med_len <= 1e-6 or float(np.max(seg_lens)) > 2.2 * med_len:
            continue
        fit = _fit_circle_kasa(arr)
        if fit is None:
            continue
        cx, cy, r, err = fit
        if r >= 0.5 and err <= max(0.02, 0.005 * r):
            circles.append((cx, cy, r))
            used.update(chain)

    rem = [s for idx, s in enumerate(segs) if idx not in used]
    return circles, arcs, rem


def _project_with_mesh_fallback(
    doc: ezdxf.document.Drawing,
    mesh: Any,
    views_norm: list[str],
    sec_spec: dict[str, Any] | None,
    hatch_pattern: str,
) -> tuple[dict[str, dict[str, Any]], bool]:
    from .hlr_projector import (
        _coalesce_collinear_2d,
        _extract_feature_and_silhouette_edges,
        _loop_inside_loop,
        _orient_loops_by_nesting,
        _sanitize_non_degenerate_faces,
    )

    msp = doc.modelspace()
    dxf_hatch_pat = _normalize_hatch_pattern_name(hatch_pattern)
    section_applied = False
    sec_mesh = mesh
    cut_segs_3d: list[tuple[np.ndarray, np.ndarray]] = []
    sec_remove_dir: np.ndarray | None = None

    if sec_spec is not None:
        _, _, target_vn = _view_orthonormal_basis(sec_spec["target_view"])
        n_plane = sec_spec["normal"]
        if sec_spec["explicit_keep_positive"]:
            remove_dir = -n_plane
        elif abs(float(np.dot(n_plane, target_vn))) > 1e-3:
            remove_dir = n_plane if float(np.dot(n_plane, target_vn)) > 0.0 else -n_plane
        else:
            remove_dir = n_plane
        sec_remove_dir = remove_dir / float(np.linalg.norm(remove_dir))
        sec_mesh, cut_segs_3d = _slice_mesh_against_plane(mesh, sec_spec["origin"], sec_remove_dir)
        section_applied = len(cut_segs_3d) > 0

    view_reports: dict[str, dict[str, Any]] = {}

    for vkey in views_norm:
        v_upper = vkey.upper()
        layers = _ensure_dxf_projection_layers(doc, v_upper)
        u_ax, v_ax, n_ax = _view_orthonormal_basis(vkey)
        use_sec = bool(section_applied and sec_spec is not None and vkey == sec_spec["target_view"])
        cur_mesh = sec_mesh if use_sec else mesh

        ents_this_view: list[Any] = []
        type_counts: dict[str, int] = defaultdict(int)
        circles_meta: list[dict[str, Any]] = []
        arcs_meta: list[dict[str, Any]] = []
        ellipses_meta: list[dict[str, Any]] = []
        hatches_meta: list[dict[str, Any]] = []
        vis_count = 0
        hid_count = 0
        hatch_count = 0

        if use_sec and cut_segs_3d:
            segs_2d = [
                (
                    (float(np.dot(pa, u_ax)), float(np.dot(pa, v_ax))),
                    (float(np.dot(pb, u_ax)), float(np.dot(pb, v_ax))),
                )
                for pa, pb in cut_segs_3d
            ]
            loops_2d = _chain_2d_segments_to_loops(segs_2d)
            if loops_2d:
                classified_loops = _orient_loops_by_nesting(loops_2d)
                for idx_lp, (depth_lp, outer_lp) in enumerate(classified_loops):
                    if depth_lp % 2 != 0:
                        continue
                    direct_holes = [
                        lp_h
                        for j_idx, (d_h, lp_h) in enumerate(classified_loops)
                        if j_idx != idx_lp and d_h == depth_lp + 1 and _loop_inside_loop(lp_h, outer_lp)
                    ]
                    hatch_ent = msp.add_hatch(dxfattribs={"layer": layers["hatch"]})
                    hatch_ent.set_pattern_fill(dxf_hatch_pat, color=256, scale=1.0)
                    hatch_ent.paths.add_polyline_path(
                        outer_lp,
                        is_closed=True,
                        flags=ezdxf.const.BOUNDARY_PATH_EXTERNAL,
                    )
                    island_area = _polygon_area_2d_abs(outer_lp)
                    for h_lp in direct_holes:
                        hatch_ent.paths.add_polyline_path(
                            h_lp,
                            is_closed=True,
                            flags=ezdxf.const.BOUNDARY_PATH_OUTERMOST,
                        )
                        island_area -= _polygon_area_2d_abs(h_lp)
                    ents_this_view.append(hatch_ent)
                    hatch_count += 1
                    type_counts["HATCH"] += 1
                    hatches_meta.append(
                        {
                            "view": vkey,
                            "pattern": dxf_hatch_pat,
                            "requested_pattern": hatch_pattern,
                            "loop_count": 1 + len(direct_holes),
                            "area_mm2": round(max(0.0, island_area), 4),
                            "layer": layers["hatch"],
                        }
                    )

        verts = cur_mesh.vertices
        faces, fnorms = _sanitize_non_degenerate_faces(verts, cur_mesh.faces)
        proj_u = verts @ u_ax
        proj_v = verts @ v_ax
        proj_w = verts @ n_ax

        front_mask = (fnorms @ n_ax) >= -1e-6
        occ_faces = faces[front_mask] if np.any(front_mask) else faces
        tu = proj_u[occ_faces]
        tv = proj_v[occ_faces]
        tw = proj_w[occ_faces]
        ax_all, bx_all, cx_all = tu[:, 0], tu[:, 1], tu[:, 2]
        ay_all, by_all, cy_all = tv[:, 0], tv[:, 1], tv[:, 2]
        det_all = (by_all - cy_all) * (ax_all - cx_all) + (cx_all - bx_all) * (ay_all - cy_all)
        valid_occ = np.abs(det_all) > 1e-10
        occ_faces = occ_faces[valid_occ]
        tu, tv, tw = tu[valid_occ], tv[valid_occ], tw[valid_occ]
        ax_all, bx_all, cx_all = ax_all[valid_occ], bx_all[valid_occ], cx_all[valid_occ]
        ay_all, by_all, cy_all = ay_all[valid_occ], by_all[valid_occ], cy_all[valid_occ]
        inv_det_all = 1.0 / det_all[valid_occ]
        tw_max_all = tw.max(axis=1)

        w_span = max(float(proj_w.max() - proj_w.min()), 1.0)
        depth_eps = min(0.12, max(0.02, 1e-3 * w_span))

        edges = _extract_feature_and_silhouette_edges(verts, faces, fnorms, n_ax)
        vis_segs: list[tuple[float, float, float, float]] = []
        hid_segs: list[tuple[float, float, float, float]] = []

        for va, vb in edges:
            ua, va_2d, wa = float(proj_u[va]), float(proj_v[va]), float(proj_w[va])
            ub, vb_2d, wb = float(proj_u[vb]), float(proj_v[vb]), float(proj_w[vb])
            l2d = math.hypot(ub - ua, vb_2d - va_2d)
            if l2d <= 0.05:
                continue
            n_sub = 1 if l2d <= 2.0 else min(64, max(3, int(math.ceil(l2d / 1.5))))
            tm = (np.arange(n_sub, dtype=np.float64) + 0.5) / n_sub
            qu = ua + tm * (ub - ua)
            qv = va_2d + tm * (vb_2d - va_2d)
            qw = wa + tm * (wb - wa) + depth_eps
            occluded = np.zeros(n_sub, dtype=bool)
            if occ_faces.shape[0] > 0:
                du = qu[:, None] - cx_all[None, :]
                dv = qv[:, None] - cy_all[None, :]
                in_f = tw_max_all[None, :] > qw[:, None]
                l1 = ((by_all - cy_all)[None, :] * du + (cx_all - bx_all)[None, :] * dv) * inv_det_all[None, :]
                l2 = ((cy_all - ay_all)[None, :] * du + (ax_all - cx_all)[None, :] * dv) * inv_det_all[None, :]
                l3 = 1.0 - l1 - l2
                hit = in_f & (l1 >= -1e-4) & (l2 >= -1e-4) & (l3 >= -1e-4)
                same_e = (
                    ((occ_faces[:, 0] == va) | (occ_faces[:, 1] == va) | (occ_faces[:, 2] == va))
                    & ((occ_faces[:, 0] == vb) | (occ_faces[:, 1] == vb) | (occ_faces[:, 2] == vb))
                )
                hit[:, same_e] = False
                w_occ = l1 * tw[:, 0][None, :] + l2 * tw[:, 1][None, :] + l3 * tw[:, 2][None, :]
                occluded = np.any(hit & (w_occ > qw[:, None]), axis=1)

            vis_flags = ~occluded
            run_v = bool(vis_flags[0])
            t0 = 0.0
            for k in range(1, n_sub):
                if bool(vis_flags[k]) != run_v:
                    t1 = k / n_sub
                    seg = (ua + t0 * (ub - ua), va_2d + t0 * (vb_2d - va_2d), ua + t1 * (ub - ua), va_2d + t1 * (vb_2d - va_2d))
                    (vis_segs if run_v else hid_segs).append(seg)
                    run_v = bool(vis_flags[k])
                    t0 = t1
            seg = (ua + t0 * (ub - ua), va_2d + t0 * (vb_2d - va_2d), ub, vb_2d)
            (vis_segs if run_v else hid_segs).append(seg)

        vis_fb_circles: set[tuple[int, int, int]] = set()
        for grp_kind, raw_segs, layer_name in (
            ("visible", vis_segs, layers["visible"]),
            ("hidden", hid_segs, layers["hidden"]),
        ):
            circles, arcs, rem_s = _extract_circles_and_arcs_kasa(raw_segs)
            merged_l = _coalesce_collinear_2d(rem_s)
            for cx, cy, r in circles:
                ck_fb = (int(round(cx * 50.0)), int(round(cy * 50.0)), int(round(r * 50.0)))
                if grp_kind == "hidden" and ck_fb in vis_fb_circles:
                    continue
                if grp_kind == "visible":
                    vis_fb_circles.add(ck_fb)
                ent = msp.add_circle((cx, cy), r, dxfattribs={"layer": layer_name})
                ents_this_view.append(ent)
                type_counts["CIRCLE"] += 1
                circles_meta.append(
                    {
                        "local_center": [round(cx, 6), round(cy, 6)],
                        "center": [round(cx, 6), round(cy, 6)],
                        "radius": round(r, 6),
                        "layer": layer_name,
                        "visibility": grp_kind,
                        "_entity": ent,
                    }
                )
                if grp_kind == "visible":
                    vis_count += 1
                else:
                    hid_count += 1
            for cx, cy, r, a0, a1 in arcs:
                ent = msp.add_arc((cx, cy), r, a0, a1, dxfattribs={"layer": layer_name})
                ents_this_view.append(ent)
                type_counts["ARC"] += 1
                arcs_meta.append(
                    {
                        "local_center": [round(cx, 6), round(cy, 6)],
                        "center": [round(cx, 6), round(cy, 6)],
                        "radius": round(r, 6),
                        "start_angle_deg": round(a0, 5),
                        "end_angle_deg": round(a1, 5),
                        "layer": layer_name,
                        "visibility": grp_kind,
                        "_entity": ent,
                    }
                )
                if grp_kind == "visible":
                    vis_count += 1
                else:
                    hid_count += 1
            for x1, y1, x2, y2 in merged_l:
                ent = msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": layer_name})
                ents_this_view.append(ent)
                type_counts["LINE"] += 1
                if grp_kind == "visible":
                    vis_count += 1
                else:
                    hid_count += 1

        view_reports[vkey] = {
            "visible_count": vis_count,
            "hidden_count": hid_count,
            "section_hatch_count": hatch_count,
            "entity_counts_by_type": dict(type_counts),
            "circles": circles_meta,
            "arcs": arcs_meta,
            "ellipses": ellipses_meta,
            "section_hatches": hatches_meta,
            "_entities": ents_this_view,
        }

    return view_reports, section_applied


def _layout_projected_views_first_angle(view_reports: dict[str, dict[str, Any]]) -> None:
    """Arrange projected DXF views in non-overlapping GB/T first-angle positions around `front`."""
    extents_map: dict[str, Any] = {}
    for vkey, rep in view_reports.items():
        ents = rep["_entities"]
        if ents:
            extents_map[vkey] = bbox.extents(ents)

    if len(extents_map) <= 1:
        for vkey, rep in view_reports.items():
            ext = extents_map.get(vkey)
            rep["bbox_mm"] = (
                [round(float(ext.extmin.x), 4), round(float(ext.extmin.y), 4), round(float(ext.extmax.x), 4), round(float(ext.extmax.y), 4)]
                if ext is not None
                else [0.0, 0.0, 0.0, 0.0]
            )
        return

    anchor_key = "front" if "front" in extents_map else next(iter(extents_map))
    anchor_ext = extents_map[anchor_key]
    max_span = max(max(float(e.size.x), float(e.size.y), 1.0) for e in extents_map.values())
    gap = max(8.0, 0.18 * max_span)

    def _shift_view(vkey: str, dx: float, dy: float) -> None:
        if dx == 0.0 and dy == 0.0:
            return
        rep = view_reports[vkey]
        for ent in rep["_entities"]:
            ent.translate(dx, dy, 0.0)
        for meta_list in (rep["circles"], rep["arcs"], rep["ellipses"]):
            for item in meta_list:
                item["center"] = [round(float(item["center"][0]) + dx, 6), round(float(item["center"][1]) + dy, 6)]

    right_cursor_x = float(anchor_ext.extmax.x)
    left_cursor_x = float(anchor_ext.extmin.x)
    bottom_cursor_y = float(anchor_ext.extmin.y)
    top_cursor_y = float(anchor_ext.extmax.y)

    for vkey, ext in extents_map.items():
        if vkey == anchor_key:
            continue
        if vkey == "top":
            dy = bottom_cursor_y - float(ext.extmax.y) - gap
            _shift_view(vkey, 0.0, dy)
            bottom_cursor_y = float(ext.extmin.y) + dy
        elif vkey == "bottom":
            dy = top_cursor_y - float(ext.extmin.y) + gap
            _shift_view(vkey, 0.0, dy)
            top_cursor_y = float(ext.extmax.y) + dy
        elif vkey == "left":
            # First-angle: left view is placed to the right of front view
            dx = right_cursor_x - float(ext.extmin.x) + gap
            _shift_view(vkey, dx, 0.0)
            right_cursor_x = float(ext.extmax.x) + dx
        elif vkey == "right":
            # First-angle: right view is placed to the left of front view
            dx = left_cursor_x - float(ext.extmax.x) - gap
            _shift_view(vkey, dx, 0.0)
            left_cursor_x = float(ext.extmin.x) + dx
        else:
            dx = right_cursor_x - float(ext.extmin.x) + gap
            dy = float(anchor_ext.extmin.y) - float(ext.extmin.y)
            _shift_view(vkey, dx, dy)
            right_cursor_x = float(ext.extmax.x) + dx

    for vkey, rep in view_reports.items():
        ents = rep["_entities"]
        if ents:
            ext = bbox.extents(ents)
            rep["bbox_mm"] = [
                round(float(ext.extmin.x), 4),
                round(float(ext.extmin.y), 4),
                round(float(ext.extmax.x), 4),
                round(float(ext.extmax.y), 4),
            ]
        else:
            rep["bbox_mm"] = [0.0, 0.0, 0.0, 0.0]


def _mesh_half_front(doc, mesh, y_plane: float, hatch_pattern: str) -> dict[str, Any]:
    """Emit the regular right half-section in the model frame used by analytic HLR."""
    from .hlr_projector import slice_mesh_section_front

    entities = slice_mesh_section_front(mesh, source_id="step", y_plane=y_plane, half_section=True)
    xmin, _, zmin, *_ = mesh.actual_bbox_mm()
    layers = _ensure_dxf_projection_layers(doc, "FRONT")
    doc.layers.add("FRONT_CENTER", linetype="CENTER", lineweight=18, color=4)
    layer_map = {"OUTLINE": layers["visible"], "HIDDEN": layers["hidden"], "CENTER": "FRONT_CENTER"}
    msp = doc.modelspace()
    drawn, hatches, circles = [], [], []
    counts: dict[str, int] = defaultdict(int)
    pattern = _normalize_hatch_pattern_name(hatch_pattern)

    def world(point):
        return point[0] + xmin, point[1] + zmin

    for item in entities:
        if item.kind == "hatch":
            ent = msp.add_hatch(dxfattribs={"layer": layers["hatch"]})
            ent.set_pattern_fill(pattern, color=256, scale=1.0)
            ent.paths.add_polyline_path([world(p) for p in item.boundary], is_closed=True,
                                        flags=ezdxf.const.BOUNDARY_PATH_EXTERNAL)
            hatches.append({
                "view": "front", "layer": layers["hatch"], "pattern": pattern,
                "requested_pattern": hatch_pattern, "loop_count": 1,
                "area_mm2": round(_polygon_area_2d_abs(item.boundary), 4),
            })
        elif item.kind == "line":
            ent = msp.add_line(world(item.start), world(item.end), dxfattribs={"layer": layer_map[item.layer]})
        elif item.kind == "circular" and item.sweep == 360:
            center = list(world(item.center))
            layer = layer_map[item.layer]
            ent = msp.add_circle(center, item.radius, dxfattribs={"layer": layer})
            circles.append({"center": center, "local_center": center, "radius": item.radius,
                            "layer": layer, "visibility": "hidden" if item.layer == "HIDDEN" else "visible"})
        else:
            raise ValueError(f"unsupported half-section entity: {item.kind}")
        counts[ent.dxftype()] += 1
        drawn.append(ent)
    return {
        "visible_count": sum(e.layer == "OUTLINE" for e in entities),
        "hidden_count": sum(e.layer == "HIDDEN" for e in entities),
        "section_hatch_count": len(hatches), "entity_counts_by_type": dict(counts),
        "circles": circles, "arcs": [], "ellipses": [], "section_hatches": hatches, "_entities": drawn,
    }


def project_step_analytic_views(
    step_or_shape: Path | str | Any,
    *,
    views: Sequence[str] = ("front", "top", "right"),
    section_plane: Mapping[str, Any] | Sequence[Any] | float | None = None,
    section_mode: str = "none",
    y_plane: float | None = None,
    scale: str = "auto",
    sheet_size: str | None = None,
    project_name: str | None = None,
    drawing_number: str | None = None,
    output_dxf_path: Path | str | None = None,
    chord_tolerance_mm: float = 0.02,
    hatch_pattern: str = "ANSI31",
    reference_step_path: Path | str | None = None,
) -> dict[str, Any]:
    """Project a 3D STEP/B-Rep solid into multi-view native DXF curves (`CIRCLE`/`ARC`/`ELLIPSE`/`LINE`/`SPLINE`) + section `HATCH`."""
    if not math.isfinite(float(chord_tolerance_mm)) or float(chord_tolerance_mm) <= 0.0:
        raise ValueError("chord_tolerance_mm must be a positive finite number")
    if scale not in {"auto", "1:1"} or sheet_size not in {None, "A3"}:
        raise ValueError("Analytic DXF is 1:1 model space only. Use project-hlr for sheet size or scale.")
    if section_plane is not None and (section_mode != "none" or y_plane is not None):
        raise ValueError("section_plane cannot be combined with section_mode or y_plane")
    ordered, section_mode, y_plane = normalize_projection_options(views, section_mode, y_plane)
    if isinstance(step_or_shape, (str, Path)) and Path(step_or_shape).suffix.lower() in {".catpart", ".catproduct"}:
        from .catia_input import resolve_catia_source

        stage_parent = Path(output_dxf_path).parent if output_dxf_path is not None else None
        with resolve_catia_source(
            Path(step_or_shape), reference_step_path=reference_step_path, stage_parent=stage_parent,
        ) as (step_path, source_info):
            result = project_step_analytic_views(
                step_path, views=ordered, section_plane=section_plane, section_mode=section_mode,
                y_plane=y_plane, scale=scale, sheet_size=sheet_size, project_name=project_name,
                drawing_number=drawing_number, output_dxf_path=output_dxf_path,
                chord_tolerance_mm=chord_tolerance_mm, hatch_pattern=hatch_pattern,
            )
            result["source_import"] = source_info
            if source_info.get("review_required"):
                result["status"] = "partial"
                result.setdefault("warnings", []).extend(source_info.get("warnings", []))
            return result
    if reference_step_path is not None:
        raise ValueError("reference_step_path requires a native CATPart")
    views_norm = list(ordered)
    sec_spec = _parse_section_plane_spec(section_plane, views_norm)
    doc = ezdxf.new("R2010", units=ezdxf.units.MM)
    doc.header["$INSUNITS"] = 4
    for key, value in (("PROJECT_NAME", project_name), ("DRAWING_NUMBER", drawing_number)):
        if value:
            doc.ezdxf_metadata()[key] = value

    ocp_ok = _is_analytic_hlr_ocp_available()
    half = section_mode == "half"
    other_views = [v for v in views_norm if not (half and v == "front")]
    mesh_fb = _load_fallback_mesh(step_or_shape) if half or not ocp_ok else None
    shape = _shape_from_step_or_mesh_ocp(step_or_shape) if ocp_ok and other_views else None
    if section_mode != "none":
        if mesh_fb is not None:
            bounds = mesh_fb.actual_bbox_mm()
        else:
            from OCP.Bnd import Bnd_Box
            from OCP.BRepBndLib import BRepBndLib

            box = Bnd_Box()
            BRepBndLib.AddOptimal_s(shape, box, False, False)
            bounds = box.Get()
        ymin, ymax = float(bounds[1]), float(bounds[4])
        if y_plane is None:
            y_plane = (ymin + ymax) * 0.5
        if not ymin < y_plane < ymax:
            raise ValueError(f"y_plane={y_plane:g} mm must be inside the model Y range ({ymin:g}, {ymax:g})")
        if not half:
            sec_spec = _parse_section_plane_spec(y_plane, views_norm)

    if shape is not None:
        view_reports, sec_applied = _project_with_ocp_hlr(
            doc, shape, other_views, sec_spec, float(chord_tolerance_mm), hatch_pattern
        )
        engine_name = "ocp_hlr"
    else:
        view_reports, sec_applied = _project_with_mesh_fallback(
            doc, mesh_fb, other_views, sec_spec, hatch_pattern
        )
        engine_name = "mesh_fallback"

    view_engines = dict.fromkeys(other_views, engine_name)
    if half:
        view_reports["front"] = _mesh_half_front(doc, mesh_fb, y_plane, hatch_pattern)
        view_reports = {v: view_reports[v] for v in views_norm}
        view_engines["front"] = "mesh_fallback"
        if shape is not None:
            engine_name = "mixed"
    if section_mode != "none":
        sec_applied = bool(view_reports["front"]["section_hatch_count"])
        if not sec_applied:
            raise ValueError(f"No solid section produced at y_plane={y_plane:g} mm (剖切面未生成有效剖面)")
    for view in views_norm:
        report = view_reports.get(view)
        if not report or not report["visible_count"] or not report["_entities"]:
            raise ValueError(f"Projection produced no visible geometry for the {view} view")
    warnings = []
    if sheet_size == "A3":
        # Older clients send the default A3 unconditionally, including model-space commands.
        warnings.append("解析投影仅生成 1:1 模型空间 DXF，不含 A3 图框。需要图框时请选择 project-hlr。")
    if engine_name == "mesh_fallback":
        warnings.append("当前视图采用三角网格近似，弦差参数不代表网格视图的尺寸精度。")
    elif half:
        warnings.append("半剖主视图采用三角网格近似，其他视图采用解析投影。")
    _layout_projected_views_first_angle(view_reports)

    all_msp_ents = list(doc.modelspace())
    if all_msp_ents:
        drawing_bounds = bbox.extents(all_msp_ents)
        doc.set_modelspace_vport(
            height=max(10.0, 1.1 * max(float(drawing_bounds.size.x), float(drawing_bounds.size.y))),
            center=drawing_bounds.center.vec2,
        )

    auditor = doc.audit()
    audit_errors = len(auditor.errors)
    if audit_errors > 0:
        raise RuntimeError(f"projected analytic HLR DXF failed ezdxf audit with {audit_errors} error(s)")

    out_path_str: str | None = None
    if output_dxf_path is not None:
        out_p = Path(output_dxf_path).expanduser()
        if out_p.suffix.lower() != ".dxf":
            raise ValueError(f"output_dxf_path must have .dxf suffix, got {out_p.name!r}")
        out_path_str = str(publish_projection_dxf(doc, out_p))

    # Strip internal `_entities` / `_entity` handles before returning JSON-serializable report
    entity_summary: dict[str, int] = defaultdict(int)
    clean_views: dict[str, dict[str, Any]] = {}
    all_section_hatches: list[dict[str, Any]] = []
    for vkey, rep in view_reports.items():
        rep.pop("_entities", None)
        for mlist in (rep["circles"], rep["arcs"], rep["ellipses"]):
            for it in mlist:
                it.pop("_entity", None)
        for etype, cnt in rep["entity_counts_by_type"].items():
            entity_summary[etype] += int(cnt)
        all_section_hatches.extend(rep.get("section_hatches", []))
        clean_views[vkey] = rep
    entity_summary["total"] = sum(entity_summary.values())

    return {
        "schema": "cad-analytic-hlr-projection/v1",
        "schema_version": "cad-analytic-hlr-projection/v1",
        "status": "passed",
        "engine": engine_name,
        "ocp_available": ocp_ok,
        "view_engines": view_engines,
        "view_order": views_norm,
        "scale": "1:1",
        "output_kind": "model_space",
        "sheet_size": None,
        "project_name": project_name,
        "drawing_number": drawing_number,
        "section_mode": "custom" if section_plane is not None else section_mode,
        "y_plane_mm": y_plane,
        "warnings": warnings,
        "projection": "first-angle",
        "units": "mm",
        "section_applied": sec_applied,
        "section_hatches": all_section_hatches,
        "output_dxf_path": out_path_str,
        "chord_tolerance_mm": float(chord_tolerance_mm),
        "audit_error_count": audit_errors,
        "entity_summary": dict(entity_summary),
        "views": clean_views,
    }

