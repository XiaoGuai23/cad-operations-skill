"""Preserve the physical sweep of circular trims in analytical model-space DXFs."""

import math

import pytest

from cad_skill_core.modeling3d.step_hlr import (
    _merge_angular_intervals_deg,
    _projected_circle_interval_deg,
)


def _curve(normal, first, sweep, radius):
    pytest.importorskip("OCP")
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

    frame = gp_Ax2(gp_Pnt(9.5, -3, 0), gp_Dir(0, 0, normal), gp_Dir(1, 0, 0))
    edge = BRepBuilderAPI_MakeEdge(gp_Circ(frame, radius), first, first + sweep).Edge()
    return BRepAdaptor_Curve(TopoDS.Edge_s(edge.Reversed()))


@pytest.mark.parametrize("normal", [-1, 1])
@pytest.mark.parametrize("first,sweep,radius", [
    (math.radians(64.752516665139), math.radians(0.00003395461698), 17.0),
    (math.radians(200.0182902724856), math.radians(0.0000898542753), 9.6),
    (math.tau - 3e-6, 6e-6, 100.0),
    (2.5, 4.8, 10.0),
    (0.5, math.tau - 0.0000002, 2000.0),
])
def test_native_projection_preserves_trim_and_direction(normal, first, sweep, radius):
    curve = _curve(normal, first, sweep, radius)
    interval = _projected_circle_interval_deg(curve, curve.Circle(), curve.FirstParameter(), curve.LastParameter())
    (start, end), = _merge_angular_intervals_deg([interval] * 3, tol_deg=min(1e-2, math.degrees(1e-6 / radius)))
    assert (start, end) != (0.0, 360.0)
    assert (end - start) % 360 == pytest.approx(math.degrees(sweep), abs=1e-10)
    for angle, t in zip((start, end), (first, first + sweep) if normal > 0 else (first + sweep, first)):
        x = 9.5 + radius * math.cos(math.radians(angle))
        y = -3 + radius * math.sin(math.radians(angle))
        assert (x, y) == pytest.approx(curve.Value(t).Coord()[:2], abs=1e-9)


@pytest.mark.parametrize("normal", [-1, 1])
def test_projected_complete_circle_still_coalesces(normal):
    curve = _curve(normal, 0.0, math.tau, 20.0)
    interval = _projected_circle_interval_deg(curve, curve.Circle(), curve.FirstParameter(), curve.LastParameter())
    assert _merge_angular_intervals_deg([interval]) == [(0.0, 360.0)]
    assert _merge_angular_intervals_deg([(225.0, 405.0), (45.0, 225.0)]) == [(0.0, 360.0)]


def test_legacy_step_projects_solids_without_auxiliary_axes(tmp_path):
    pytest.importorskip("OCP")
    import ezdxf
    from ezdxf import bbox
    from OCP.BRep import BRep_Builder
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Pnt
    from cad_skill_core.modeling3d.step_hlr import project_step

    compound = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(compound)
    builder.Add(compound, BRepPrimAPI_MakeBox(8, 19.4, 10).Shape())
    builder.Add(compound, BRepBuilderAPI_MakeEdge(gp_Pnt(-1e7, 0, 4), gp_Pnt(1e7, 0, 4)).Edge())
    writer = STEPControl_Writer()
    assert writer.Transfer(compound, STEPControl_AsIs) == IFSelect_RetDone
    src = tmp_path / "with_axis.step"
    assert writer.Write(str(src)) == IFSelect_RetDone
    original = src.read_bytes()
    report = project_step(src, tmp_path / "solid.dxf")
    assert src.read_bytes() == original
    assert report["auxiliary_geometry_omitted"] is True
    model = ezdxf.readfile(report["output"]).modelspace()
    for view, size in [("FRONT", (8, 10)), ("TOP", (8, 19.4)), ("LEFT", (19.4, 10))]:
        bounds = bbox.extents([e for e in model if e.dxf.layer.startswith(view)])
        assert tuple(bounds.size)[:2] == pytest.approx(size)


def test_legacy_surface_input_is_still_projectable(monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Pln
    from cad_skill_core.modeling3d import step_hlr

    surface = BRepBuilderAPI_MakeFace(gp_Pln(), 0, 10, 0, 6).Face()
    monkeypatch.setattr(step_hlr, "read_step", lambda _: surface)
    assert step_hlr._read_projection_step(None) == (surface, False)
