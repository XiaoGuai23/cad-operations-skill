"""Shallow STEP folds must survive HLR without promoting mesh chords."""

import numpy as np
import pytest

from cad_skill_core.geometry.entities import LineEntity
from cad_skill_core.modeling3d.hlr_projector import (
    _has_only_analytic_step_faces,
    _extract_feature_and_silhouette_edges,
    _sanitize_non_degenerate_faces,
    _StepEdgeHints,
    _step_circle_arc,
    _step_edge_hints,
    build_hlr_multi_view_entities,
    load_3d_mesh_from_file,
)


@pytest.mark.parametrize("token", [b"advanced_face", b"poly_loop", b"faceted_brep"])
def test_step_face_scan_checks_tokens_across_chunks(tmp_path, token):
    path = tmp_path / "boundary.step"
    prefix = b"" if token == b"advanced_face" else b"ADVANCED_FACE()"
    path.write_bytes(prefix.ljust(64 * 1024 - 3) + token + b"()")
    assert _has_only_analytic_step_faces(path) == (token == b"advanced_face")


def _mesh(tmp_path, *shapes):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    for shape in shapes:
        assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    path = tmp_path / "fold.step"
    assert writer.Write(str(path)) == IFSelect_RetDone
    return path, load_3d_mesh_from_file(path)


@pytest.mark.parametrize("covered", [False, True])
def test_shallow_planar_step_fold_passes_through_normal_visibility_test(tmp_path, covered):
    pytest.importorskip("OCP")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    polygon = BRepBuilderAPI_MakePolygon()
    # A ~16.7 degree ramp and an extra coplanar split at x=4.
    for x, z in [(0, 0), (30, 0), (30, 7), (20, 7), (10, 10), (4, 10), (0, 10)]:
        polygon.Add(gp_Pnt(x, 0, z))
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    shapes = [BRepPrimAPI_MakePrism(face, gp_Vec(0, 15, 0)).Shape()]
    if covered:
        shapes.append(BRepPrimAPI_MakeBox(gp_Pnt(6, -1, 12), 18, 17, 2).Shape())
    path, mesh = _mesh(tmp_path, *shapes)

    def folds(hints):
        _, entities, _, _ = build_hlr_multi_view_entities(
            mesh, views=("top",), source_id="fold", step_hints=hints,
        )
        return sorted((e.start[0], e.layer) for e in entities if isinstance(e, LineEntity)
                      and e.start[0] == e.end[0] and e.start[0] in (4., 10., 20.))

    assert folds(_StepEdgeHints()) == []
    layer = "HIDDEN" if covered else "OUTLINE"
    hints = _step_edge_hints(path, mesh)
    assert hints.circle_arcs == ()
    assert folds(hints) == [(10., layer), (20., layer)]


def test_cylinder_triangulation_and_non_step_inputs_do_not_supply_folds(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder

    path, mesh = _mesh(tmp_path, BRepPrimAPI_MakeCylinder(10, 20).Shape())
    hints = _step_edge_hints(path, mesh)
    assert not hints.folds and not hints.cones
    assert len(hints.circle_arcs) == 2  # Each full rim is shared by two faces.
    assert sorted(arc[0][2] for arc in hints.circle_arcs) == pytest.approx([0., 20.])
    for center, radius, axis, start, sweep in hints.circle_arcs:
        assert radius == pytest.approx(10.)
        assert abs(axis[2]) == pytest.approx(1.)
        assert np.linalg.norm(np.subtract(start, center)) == pytest.approx(radius)
        assert sweep == pytest.approx(2 * np.pi)
    assert _step_edge_hints(path.with_suffix(".stl"), mesh) == _StepEdgeHints()


@pytest.mark.parametrize("normal", [1, -1])
def test_step_arc_sweep_matches_increasing_parameter_across_zero(normal):
    pytest.importorskip("OCP")
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt
    from OCP.TopoDS import TopoDS

    frame = gp_Ax2(gp_Pnt(12, 14, 16), gp_Dir(0, 0, normal), gp_Dir(1, 0, 0))
    edge = BRepBuilderAPI_MakeEdge(gp_Circ(frame, 4.), 5.8, 6.72).Edge()
    curve = BRepAdaptor_Curve(TopoDS.Edge_s(edge.Reversed()))
    center, radius, axis, start, sweep = _step_circle_arc(curve)
    assert center == pytest.approx((12, 14, 16))
    assert radius == pytest.approx(4.)
    assert axis == pytest.approx((0., 0., normal))
    assert sweep == pytest.approx(.92)
    assert start == pytest.approx(curve.Value(5.8).Coord())
    radial = np.subtract(start, center)
    end = center + radial * np.cos(sweep) + np.cross(axis, radial) * np.sin(sweep)
    assert end == pytest.approx(curve.Value(6.72).Coord())


def test_step_arc_budget_or_error_discards_only_circle_evidence(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.Standard import Standard_ConstructionError
    from OCP.gp import gp_Pnt
    from cad_skill_core.modeling3d import hlr_projector

    path, mesh = _mesh(
        tmp_path, BRepPrimAPI_MakeBox(gp_Pnt(20, 0, 0), 4, 5, 6).Shape(),
        BRepPrimAPI_MakeCone(0, 5, 8).Shape(),
    )
    hints = _step_edge_hints(path, mesh)
    assert hints.folds and hints.cones and len(hints.circle_arcs) == 1
    assert hlr_projector._MAX_STEP_CIRCLE_ARCS == 8192
    for limit in (1, 0):
        monkeypatch.setattr(hlr_projector, "_MAX_STEP_CIRCLE_ARCS", limit)
        assert _step_edge_hints(path, mesh) == (hints if limit else hints._replace(circle_arcs=None))
    monkeypatch.setattr(hlr_projector, "_MAX_STEP_CIRCLE_ARCS", 1)

    def failed_arc(curve):
        raise Standard_ConstructionError("invalid circular parameter")

    monkeypatch.setattr(hlr_projector, "_step_circle_arc", failed_arc)
    assert _step_edge_hints(path, mesh) == hints._replace(circle_arcs=None)


def test_step_arc_rejects_invalid_ranges_and_nonfinite_coordinates():
    pytest.importorskip("OCP")
    from types import SimpleNamespace
    from OCP.gp import gp_Ax2, gp_Circ, gp_Pnt

    curve = SimpleNamespace(
        Circle=lambda: gp_Circ(gp_Ax2(), 2.),
        FirstParameter=lambda: 0.,
        Value=lambda t: gp_Pnt(2 * np.cos(t), 2 * np.sin(t), 0.),
    )
    for bad_sweep in (0., -1., 2 * np.pi + .01, np.nan, np.inf):
        curve.LastParameter = lambda: bad_sweep
        with pytest.raises(ValueError):
            _step_circle_arc(curve)
    curve.LastParameter = lambda: np.pi
    curve.Value = lambda t: gp_Pnt(2, np.nan, 0)
    with pytest.raises(ValueError, match="Non-finite"):
        _step_circle_arc(curve)


def test_split_cone_generator_requires_complete_mesh_and_step_evidence():
    # The two triangles at positive y have a midpoint on the generator,
    # while the triangle at negative y uses one side from apex to rim.
    def edges(*, view=(0, 0, 1), angle=.1, midpoint_y=0., off_cone=0., missing=False,
              wrong_winding=False, with_step=True):
        x, y = 2 * np.cos(angle), 2 * np.sin(angle)
        vertices = np.array([(0, 0, 0), (1, midpoint_y, 1), (2, 0, 2),
                             (x, y, 2), (x, -y, 2 + off_cone)])
        # Include the cap: at an open rim the boundary would be branched.
        tris = [[0, 1, 3], [1, 2, 3], [3, 2, 4], [2, 0, 4]]
        if wrong_winding:
            tris[-1].reverse()
        if missing:
            tris.pop(1)
        faces, normals = _sanitize_non_degenerate_faces(vertices, np.array(tris))
        cones = ((0, (0., 0., 1.), 2 ** -.5),) if with_step else ()
        result = _extract_feature_and_silhouette_edges(
            vertices, faces, normals, np.array(view), step_hints=_StepEdgeHints(cones=cones),
        )
        return set(result) & {(0, 1), (1, 2), (0, 2)}

    assert edges() == set()
    assert edges(view=(0, 1, 0)) == {(0, 1), (1, 2)}  # actual silhouette
    assert edges(angle=1.) == {(0, 1), (1, 2)}  # sharp crease
    assert edges(missing=True) == {(0, 1), (0, 2)}
    raw = {(0, 1), (1, 2), (0, 2)}
    assert edges(with_step=False) == raw
    assert edges(midpoint_y=1e-5) == raw
    assert edges(off_cone=1e-4) == raw
    assert edges(wrong_winding=True) == raw
