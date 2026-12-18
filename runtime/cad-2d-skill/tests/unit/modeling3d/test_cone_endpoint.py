"""Exercise translated analytic cone tips without requiring third-party models."""
import math

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_surface as surface


def _cone(offset=(104., 107., 112.)):
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Trsf, gp_Vec

    shape = BRepPrimAPI_MakeCone(0, 4, 3, math.pi).Shape()
    BRepMesh_IncrementalMesh(shape, 0.01, False, 0.2, False)
    tr = gp_Trsf()
    tr.SetTranslation(gp_Vec(*offset))
    face = TopoDS.Face_s(TopExp_Explorer(shape, TopAbs_FACE).Current().Moved(TopLoc_Location(tr)))
    mesh = BRep_Tool.Triangulation_s(face, TopLoc_Location())
    points = np.array([mesh.Node(i+1).Transformed(tr).Coord() for i in range(mesh.NbNodes())])
    rows = np.array([mesh.Triangle(i+1).Get() for i in range(mesh.NbTriangles())]) - 1
    edges = TopExp_Explorer(face, TopAbs_EDGE)
    while edges.More():
        edge = TopoDS.Edge_s(edges.Current())
        if BRep_Tool.Degenerated_s(edge):
            poly = BRep_Tool.PolygonOnTriangulation_s(edge, mesh, face.Location())
            return face, mesh, points, rows, edge, (poly.Node(1), poly.Node(2))
        edges.Next()
    pytest.fail("missing pole edge")


def _trim(fixture, first=0., last=-2.04e-14, *, update_sides=True):
    from OCP.BRep import BRep_Tool
    from OCP.BRepTools import BRepTools
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Dir2d, gp_Pnt2d, gp_Vec2d

    face, mesh, _, _, edge, nodes = fixture
    line = BRep_Tool.CurveOnSurface_s(edge, face, 0., 0.)
    line.SetLocation(gp_Pnt2d(0., first))
    line.SetDirection(gp_Dir2d(1., (last-first)/math.pi))
    for i, uv in zip(nodes, surface._edge_parameters(face, edge), strict=True):
        mesh.SetUVNode(i, gp_Pnt2d(*uv))
    if update_sides:
        edges = TopExp_Explorer(face, TopAbs_EDGE)
        while edges.More():
            side = TopoDS.Edge_s(edges.Current())
            low, high, start, _ = BRepTools.UVBounds_s(face, side)
            if low == high:
                height = first if low == 0. else last
                BRep_Tool.CurveOnSurface_s(side, face, 0., 0.).Translate(gp_Vec2d(0., height-start))
            edges.Next()


@pytest.mark.parametrize("reverse", [False, True])
def test_one_rounded_endpoint_does_not_move_or_remove_any_retained_triangle(reverse):
    fixture = _cone()
    from OCP.BRepAdaptor import BRepAdaptor_Surface

    face, mesh, points, rows, _, nodes = fixture
    wanted = surface._face_triangles(face, mesh, points, rows)
    delta = -2.042810365310288e-14
    _trim(fixture, *((delta, 0.) if reverse else (0., delta)))
    surf = BRepAdaptor_Surface(face)
    end = mesh.UVNode(nodes[int(not reverse)]).Coord()
    assert 8 * math.ulp(5.) < abs(end[1]) <= 2 * math.ulp(104.)
    assert 0 < math.dist(surf.Cone().Apex().Coord(), surf.Value(*end).Coord()) <= 2 * math.ulp(104.)
    before = tuple(mesh.UVNode(i).Coord() for i in nodes)
    np.testing.assert_array_equal(surface._face_triangles(face, mesh, points, rows), wanted)
    assert before == tuple(mesh.UVNode(i).Coord() for i in nodes)


@pytest.mark.parametrize("fault", [
    "mesh_u", "mesh_v", "mesh_copy", "mesh_xyz", "pole_xyz", "generator", "shift_both",
    "positive", "nonfinite", "over_ulp", "over_3d", "absolute_bound", "unrelated_axis",
    "missing_neighbor", "wrong_direction", "budget", "paired_u", "missing_side_evidence",
])
def test_rounded_endpoint_must_still_meet_all_guards(monkeypatch, fault):
    offset = {"absolute_bound": (5000., 5000., 5000.), "unrelated_axis": (104., 5000., 112.)}
    fixture = _cone(**({"offset": offset[fault]} if fault in offset else {}))
    from OCP.gp import gp_Pnt, gp_Pnt2d

    face, mesh, points, rows, _, nodes = fixture
    _trim(fixture, update_sides=fault != "missing_side_evidence")
    tips = np.array(nodes)-1
    seam, = np.flatnonzero(np.isin(rows, tips).sum(axis=1) == 2)
    radial, = [i for i in rows[seam] if i not in tips]
    if fault in ("mesh_u", "mesh_v", "nonfinite"):
        i = nodes[1]
        u, v = mesh.UVNode(i).Coord()
        if fault == "mesh_u":
            u = math.nextafter(u, math.inf)
        elif fault == "mesh_v":
            v = math.nextafter(v, -math.inf)
        else:
            v = math.nan
        mesh.SetUVNode(i, gp_Pnt2d(u, v))
    elif fault == "mesh_copy":
        mesh = mesh.Copy()
    elif fault == "mesh_xyz":
        mesh.SetNode(nodes[1], gp_Pnt(2e-14, 0, 0))
    elif fault == "pole_xyz":
        points[tips, 0] = np.nextafter(points[tips, 0], math.inf)
    elif fault == "generator":
        points[radial, 0] = math.nextafter(points[radial, 0], math.inf)
    elif fault == "shift_both":
        _trim(fixture, -1e-14, -2e-14)
    elif fault == "paired_u":
        from OCP.BRep import BRep_Tool
        from OCP.gp import gp_Vec2d
        edge = fixture[4]
        BRep_Tool.CurveOnSurface_s(edge, face, 0., 0.).Translate(gp_Vec2d(.001, 0.))
        for i, uv in zip(nodes, surface._edge_parameters(face, edge), strict=True):
            mesh.SetUVNode(i, gp_Pnt2d(*uv))
    elif fault == "positive":
        _trim(fixture, 0., 2e-14)
    elif fault == "over_ulp":
        _trim(fixture, 0., -3e-14)
    elif fault == "over_3d":
        from OCP.BRepAdaptor import BRepAdaptor_Surface
        _trim(fixture, 0., -2.75e-14)
        surf = BRepAdaptor_Surface(face)
        uv = mesh.UVNode(nodes[1]).Coord()
        assert abs(uv[1]) < 2 * math.ulp(104.) < math.dist(surf.Cone().Apex().Coord(), surf.Value(*uv).Coord())
    elif fault == "absolute_bound":
        _trim(fixture, 0., -1.3e-12)
    elif fault == "unrelated_axis":
        _trim(fixture, 0., -1.0e-13)
    elif fault in ("missing_neighbor", "wrong_direction"):
        near = np.flatnonzero((rows == tips[0]).any(axis=1) & (rows == radial).any(axis=1)
                              & (np.arange(len(rows)) != seam))
        if fault == "missing_neighbor":
            rows = np.delete(rows, near, axis=0)
        else:
            rows[near] = rows[near, ::-1]
    elif fault == "budget":
        monkeypatch.setattr(surface, "_MAX_CONE_DEGENERACIES", 1)
    with pytest.raises(ValueError):
        surface._face_triangles(face, mesh, points, rows)


@pytest.mark.parametrize("rounded", [False, True])
def test_distinct_topological_vertices_cannot_share_tip_coordinates(rounded):
    fixture = _cone()
    from OCP.BRep import BRep_Builder, BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.TopAbs import TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    face, mesh, points, rows, edge, _ = fixture
    if rounded:
        _trim(fixture)
    vertices = TopExp_Explorer(edge, TopAbs_VERTEX)
    original = TopoDS.Vertex_s(vertices.Current())
    vertices.Next()
    end = TopoDS.Vertex_s(vertices.Current())
    assert original.IsSame(end)
    other = BRepBuilderAPI_MakeVertex(BRep_Tool.Pnt_s(end)).Vertex()
    assert not original.IsSame(other) and BRep_Tool.Pnt_s(original).Coord() == BRep_Tool.Pnt_s(other).Coord()
    edge.Free(True)
    builder = BRep_Builder()
    builder.Remove(edge, end)
    builder.Add(edge, other.Oriented(end.Orientation()))
    with pytest.raises(ValueError, match="apex"):
        surface._face_triangles(face, mesh, points, rows)
