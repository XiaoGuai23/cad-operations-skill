"""First-angle hidden-line projections of external STEP geometry, in millimetres."""

from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf import bbox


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


def _draw_view(doc, shape, view, direction, x_direction, tolerance):
    from OCP.BRepLib import BRepLib
    from OCP.HLRAlgo import HLRAlgo_Projector
    from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axes = gp_Ax2(gp_Pnt(), gp_Dir(*direction), gp_Dir(*x_direction))
    algorithm = HLRBRep_Algo()
    algorithm.Add(shape)
    algorithm.Projector(HLRAlgo_Projector(axes))
    algorithm.Update()
    algorithm.Hide()
    result = HLRBRep_HLRToShape(algorithm)
    # Emit visible strokes last so they take precedence over coincident hidden edges.
    classes = (
        ("HIDDEN", "HIDDEN", 25, (result.HCompound(), result.OutLineHCompound())),
        ("VISIBLE", "CONTINUOUS", 50, (result.VCompound(), result.OutLineVCompound())),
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
    return entities, counts


def project_step(source: Path, output: Path, chord_tolerance: float = 0.05) -> dict:
    """Project one STEP model into three aligned, editable DXF views."""
    source = Path(source).expanduser().resolve(strict=True)
    output = Path(output).expanduser().resolve()
    if source.suffix.lower() not in {".step", ".stp"} or output.suffix.lower() != ".dxf":
        raise ValueError("project-step requires a .step/.stp source and a .dxf output")
    if not math.isfinite(chord_tolerance) or chord_tolerance <= 0:
        raise ValueError("chord tolerance must be a positive finite number in mm")
    shape = read_step(source)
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
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".step-hlr-", dir=output.parent) as temporary:
        staged = Path(temporary) / "views.dxf"
        doc.saveas(staged)
        staged.replace(output)
    return {
        "status": "passed",
        "backend": "OpenCASCADE",
        "projection": "first-angle",
        "units": "mm",
        "views": counts,
        "output": str(output),
        "chord_tolerance_mm": chord_tolerance,
    }
