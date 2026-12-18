"""Dimension the solid even when a tessellation misses the quadrant extrema."""

import math

import pytest

from cad_skill_core.modeling3d.hlr_projector import (
    _StepEdgeHints, _dimension_envelope, _solid_step_bounds, build_hlr_multi_view_entities,
)
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


class _Envelope:
    def __init__(self, bounds):
        self._bounds = bounds

    def actual_bbox_mm(self):
        return self._bounds


def test_off_origin_model_dimensions_use_all_six_corroborated_solid_extrema():
    mesh = _Envelope((12.002, 23.01, 35., 32.911, 43.9, 107.))
    expected = (12., 23., 35., 32.91545, 43.91545, 107.)
    bounds, proof = _dimension_envelope(mesh, _StepEdgeHints(solid_bounds_mm=expected))
    assert bounds == expected
    assert proof["source"] == "step_solid_bounds" and proof["step_bounds_status"] == "corroborated"
    assert proof["max_boundary_delta_mm"] == pytest.approx(.01545)
    assert proof["mesh_bounds_mm"] == list(mesh.actual_bbox_mm())
    assert proof["step_bounds_mm"] == list(expected)


@pytest.mark.parametrize("bad,reason", [
    ((0., 0., 0., 10., 8., math.nan), "invalid"),
    ((0., 0., 0., 10., 8., math.inf), "invalid"),
    ((0., 0., 0., 10., 8.), "invalid"),
    ((0., 0., 0., 10., 0., 12.), "invalid"),
    ((0., 0., 0., 10., 8., 11.999), "mesh_mismatch"),
    ((-1., 0., 0., 9., 8., 12.), "mesh_mismatch"),
    ((0., 0., 0., 10., 8., 12.03), "mesh_mismatch"),
])
def test_unsupported_or_inconsistent_extrema_retain_original_mesh_and_flag_discrepancy(bad, reason):
    mesh = _Envelope((0., 0., 0., 10., 8., 12.))
    bounds, proof = _dimension_envelope(mesh, _StepEdgeHints(solid_bounds_mm=bad))
    assert bounds == mesh.actual_bbox_mm()
    assert proof["source"] == "projected_mesh" and proof["step_bounds_status"] == reason


@pytest.mark.parametrize("is_assembly", [True, False])
def test_dimensions_measure_corroborated_extents_without_rescaling_geometry(is_assembly):
    mesh = build_solid_mesh(Box3D(kind="box", source_id="test", width=20.91, depth=20.89, height=72.))
    kwargs = dict(source_id="test", is_assembly=is_assembly)
    original = build_hlr_multi_view_entities(mesh, **kwargs)
    bounds = list(mesh.actual_bbox_mm())
    bounds[3] += .00545
    bounds[4] += .02545
    report = {}
    result = build_hlr_multi_view_entities(
        mesh, **kwargs, step_hints=_StepEdgeHints(solid_bounds_mm=tuple(bounds)), dimension_report=report,
    )
    assert original[:3] == result[:3]
    assert [d["value"] for d in original[3]] == [20.91, 72., 20.89]
    assert [d["value"] for d in result[3]] == [20.92, 72., 20.92]
    assert all(d["origin"] == "derived" for d in result[3])
    assert report["envelope"]["source"] == "step_solid_bounds"


def test_shape_envelope_ignores_axes_and_preserves_world_coordinates():
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt

    builder = BRep_Builder()
    compound = TopoDS_Compound()
    builder.MakeCompound(compound)
    builder.Add(compound, BRepBuilderAPI_MakeEdge(gp_Pnt(-1e7, 0, 1), gp_Pnt(1e7, 0, 1)).Edge())
    assert _solid_step_bounds(compound) is None
    axis = gp_Ax2(gp_Pnt(25., 35., -1.), gp_Dir(0, 0, 1))
    builder.Add(compound, BRepPrimAPI_MakeCylinder(axis, 10.457725, 72.).Shape())
    assert _solid_step_bounds(compound) == pytest.approx((14.542275, 24.542275, -1., 35.457725, 45.457725, 71.))
    builder.Add(compound, BRepPrimAPI_MakeBox(gp_Pnt(-11., 25., 27.), 10., 12., 70.).Shape())
    assert _solid_step_bounds(compound) == pytest.approx((-11., 24.542275, -1., 35.457725, 45.457725, 97.))
    builder.Add(compound, BRepBuilderAPI_MakeFace(gp_Pln(), -1., 1., -1., 1.).Face())
    assert _solid_step_bounds(compound) is None
