"""Generated solids and meshes for bounded CATIA surface correspondence checks."""

import json

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_surface as surface


def _tetra():
    vertices = np.array([[0, 0, 0], [6, 0, 0], [0, 7, 0], [0, 0, 8]], dtype=float)
    return vertices[[[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]]]


def test_point_face_edge_and_corner_distances_are_winding_independent():
    triangle = np.array([[0, 0, 0], [2, 0, 0], [0, 2, 0]], dtype=float)
    points = np.array([[0.5, 0.5, 3], [1, -2, 0], [-1, -1, 1], [2, 2, 0]], dtype=float)
    for tri in (triangle, triangle[::-1]):
        values = surface._distances_squared(points, np.repeat(tri[None], len(points), axis=0))
        np.testing.assert_allclose(values, [9, 4, 3, 2])


def test_box_pruning_matches_brute_force_per_sample():
    from cad_skill_core.modeling3d.assembly_mates import _point_to_triangles_min_dist_mm

    triangles = np.random.default_rng(8).random((131, 3, 3))
    source = _tetra() / 10
    brute = max(_point_to_triangles_min_dist_mm(p[None], triangles) for p in surface._samples(source))
    actual = surface._directed(source, triangles, brute + 1e-8, "test")
    assert actual["max_distance_mm"] == pytest.approx(brute)
    with pytest.raises(ValueError, match="exceeds"):
        surface._directed(source, triangles, brute / 2, "test")


def test_reverse_direction_rejects_extra_geometry_without_registration(monkeypatch, tmp_path):
    triangles = _tetra()
    monkeypatch.setattr(surface, "_mesh_step", lambda _: (triangles, 0))
    stepped = tmp_path / "local.step"
    near = triangles + [0.05, 0, 0]
    result = surface.check_surface_samples(stepped, near)
    assert result["max_distance_mm"] == pytest.approx(0.05)
    assert result["limit_mm"] == 0.10 and not result["geometry_equivalence_verified"]
    assert result == surface.check_surface_samples(stepped, near)
    json.dumps(result, allow_nan=False)
    with pytest.raises(ValueError, match="reference_to_step"):
        surface.check_surface_samples(stepped, np.concatenate((triangles, triangles + [50, 0, 0])))


@pytest.mark.parametrize("fault", ["nan", "degenerate", "open", "nonmanifold", "shape", "duplicate"])
def test_invalid_stl_does_not_return_an_empty_or_partial_match(monkeypatch, tmp_path, fault):
    triangles = _tetra()
    if fault == "nan":
        triangles[0, 0, 0] = np.nan
    elif fault == "degenerate":
        triangles[0, 0] = triangles[0, 1]
    elif fault == "open":
        triangles = triangles[:-1]
    elif fault == "nonmanifold":
        triangles[1] = triangles[1, ::-1]
    elif fault == "shape":
        triangles = triangles.reshape(-1, 3)
    else:
        triangles = np.concatenate((triangles, triangles))
    monkeypatch.setattr(surface, "_mesh_step", lambda _: pytest.fail("must reject before meshing"))
    with pytest.raises(ValueError):
        surface.check_surface_samples(tmp_path / "local.step", triangles)


@pytest.mark.parametrize("budget", ["_MAX_TRIANGLES", "_MAX_BATCH_PAIRS", "_MAX_DISTANCE_PAIRS"])
def test_budget_exhaustion_rejects_instead_of_dropping_candidates(monkeypatch, tmp_path, budget):
    monkeypatch.setattr(surface, "_mesh_step", lambda _: (_tetra(), 0))
    monkeypatch.setattr(surface, budget, 2)
    with pytest.raises(ValueError, match="budget"):
        surface.check_surface_samples(tmp_path / "local.step", _tetra())


def _plate(path, x, y):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    shape = BRepPrimAPI_MakeBox(100, 60, 8).Shape()
    for cx, cy in [(x, y), (100 - x, 60 - y)]:
        cylinder = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(cx, cy, -1), gp_Dir(0, 0, 1)), 5, 10)
        shape = BRepAlgoAPI_Cut(shape, cylinder.Shape()).Shape()
    return _write_shape(path, shape)


def _write_shape(path, shape):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    process = writer.WS().TransferWriter().FinderProcess()
    process.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
    assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    with path.open("xb") as stream:
        assert writer.WriteStream(stream) == IFSelect_RetDone
    return path


@pytest.mark.parametrize(("x", "y"), [(30, 40), (30.5, 20), (30.05, 20)])
def test_shifted_or_mirrored_holes_preserve_mass_properties_but_fail_surface_screen(tmp_path, x, y):
    from cad_skill_core.modeling3d.catia_input import _solid_evidence

    left = _plate(tmp_path / "original.step", 30, 20)
    right = _plate(tmp_path / "variant.step", x, y)
    first, second = _solid_evidence(left), _solid_evidence(right)
    for key in ("volume_mm3", "bbox_mm", "surface_mm2", "centroid_mm"):
        np.testing.assert_allclose(first[key], second[key], atol=1e-6)
    with pytest.raises(ValueError, match="Surface sample exceeds"):
        surface.check_surface_samples(left, right)


def test_equal_parts_independently_exported_are_sampled_only(tmp_path, monkeypatch):
    left = _plate(tmp_path / "left.step", 30, 20)
    right = _plate(tmp_path / "right.step", 30, 20)
    report = surface.check_surface_samples(left, right)
    assert report["status"] == "sampled_match"
    assert report["omitted_pole_triangles"] == {"step": 0, "reference": 0}
    assert report["max_distance_mm"] < 1e-8 and report["limit_mm"] == 0.04
    assert report["geometry_equivalence_verified"] is False
    for direction in ("step_to_reference", "reference_to_step"):
        assert 0 < report[direction]["sample_count"] <= 4096
    json.dumps(report, allow_nan=False)
    monkeypatch.setattr(surface, "_MAX_TRIANGLES", 4)
    with pytest.raises(ValueError, match="face count exceeds"):
        surface.check_surface_samples(left, right)


def test_sphere_pole_seams_preserve_the_source_and_count_both_inputs(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeSphere

    left = _write_shape(tmp_path / "left.step", BRepPrimAPI_MakeSphere(5).Shape())
    right = _write_shape(tmp_path / "right.step", BRepPrimAPI_MakeSphere(5).Shape())
    source = left.read_bytes(), right.read_bytes()
    result = surface.check_surface_samples(left, right)
    assert result["omitted_pole_triangles"] == {"step": 2, "reference": 2}
    assert result["max_distance_mm"] < 1e-8 and result["limit_mm"] == 0.04
    assert source == (left.read_bytes(), right.read_bytes())
    json.dumps(result, allow_nan=False)


def test_genuine_pole_requires_distinct_indices_and_both_adjacent_triangles():
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeSphere
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    sphere = BRepPrimAPI_MakeSphere(5).Shape()
    BRepMesh_IncrementalMesh(sphere, 0.01, False, 0.2, False)
    face = TopoDS.Face_s(TopExp_Explorer(sphere, TopAbs_FACE).Current())
    tri = BRep_Tool.Triangulation_s(face, TopLoc_Location())
    points = np.array([tri.Node(i + 1).Coord() for i in range(tri.NbNodes())])
    indices = np.array([tri.Triangle(i + 1).Get() for i in range(tri.NbTriangles())]) - 1
    triangles = points[indices]
    mask = np.all(triangles == np.roll(triangles, -1, axis=1), axis=2)
    row, side = np.argwhere(mask)[0]
    assert len(surface._face_triangles(face, tri, points, indices)) == len(triangles) - 2
    with pytest.raises(ValueError, match="unsupported degenerate"):
        surface._face_triangles(face, tri, points, indices[[row]])
    with pytest.raises(ValueError, match="adjacent face coverage"):
        surface._face_triangles(face, tri, points, indices[[row, np.where(~mask.any(axis=1))[0][0]]])
    broken = indices.copy()
    broken[row, side] = indices[row, (side + 1) % 3]
    with pytest.raises(ValueError, match="unique spherical pole"):
        surface._face_triangles(face, tri, points, broken)
    shifted = points.copy()
    shifted[indices[row, [side, (side + 1) % 3]], 2] += 1e-10
    with pytest.raises(ValueError, match="unique spherical pole"):
        surface._face_triangles(face, tri, shifted, indices)


def test_nonfinite_nodes_and_coincident_points_outside_poles_are_not_repaired():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    shape = BRepPrimAPI_MakeBox(1, 2, 3).Shape()
    face = TopoDS.Face_s(TopExp_Explorer(shape, TopAbs_FACE).Current())
    points = np.array([[0., 0, 0], [1., 0, 0], [0., 1, 0], [0., 0, 0]])
    indices = np.array([[0, 1, 2], [0, 1, 3]])
    with pytest.raises(ValueError, match="unsupported degenerate"):
        surface._face_triangles(face, None, points, indices)
    points[3, 0] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        surface._face_triangles(face, None, points, indices)


def _half_mesh(kind):
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeSphere
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    shape = (BRepPrimAPI_MakeCone(0, 4, 3, np.pi) if kind == "cone"
             else BRepPrimAPI_MakeSphere(5, np.pi)).Shape()
    BRepMesh_IncrementalMesh(shape, 0.01, False, 0.2, False)
    face = TopoDS.Face_s(TopExp_Explorer(shape, TopAbs_FACE).Current())
    mesh = BRep_Tool.Triangulation_s(face, TopLoc_Location())
    points = np.array([mesh.Node(i + 1).Coord() for i in range(mesh.NbNodes())])
    indices = np.array([mesh.Triangle(i + 1).Get() for i in range(mesh.NbTriangles())]) - 1
    return face, mesh, points, indices


def test_conical_poles_and_generators_require_exact_source_data_and_two_sided_coverage(monkeypatch):
    face, mesh, points, indices = _half_mesh("cone")
    triangles = points[indices]
    apex = (points == [0, 0, 0]).all(axis=1)
    seam = np.flatnonzero(apex[indices].sum(axis=1) == 2)
    assert len(seam) == 1
    u, v = triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    degenerate = np.linalg.norm(np.cross(u, v), axis=1) < 1e-12
    assert degenerate.sum() > 1  # Also contains three distinct points on one generator.
    remaining = surface._face_triangles(face, mesh, points, indices)
    np.testing.assert_array_equal(remaining, triangles[~degenerate])

    row = indices[seam[0]]
    tip = row[apex[row]][0]
    other = row[~apex[row]][0]
    neighbor = np.flatnonzero(~degenerate & (indices == tip).any(axis=1) & (indices == other).any(axis=1))[0]
    with pytest.raises(ValueError, match="coverage"):
        surface._face_triangles(face, mesh, points, np.delete(indices, neighbor, axis=0))
    reversed_side = indices.copy()
    reversed_side[neighbor] = reversed_side[neighbor, ::-1]
    with pytest.raises(ValueError, match="coverage"):
        surface._face_triangles(face, mesh, points, reversed_side)
    shifted = points.copy()
    shifted[apex, 2] += 1e-10
    with pytest.raises(ValueError, match="apex"):
        surface._face_triangles(face, mesh, shifted, indices)
    repeated = indices.copy()
    repeated[seam[0], apex[row]] = tip
    with pytest.raises(ValueError, match="degenerate"):
        surface._face_triangles(face, mesh, points, repeated)
    with pytest.raises(ValueError, match="degenerate"):
        surface._face_triangles(face, mesh, points, np.vstack((indices, indices[degenerate])))
    monkeypatch.setattr(surface, "_MAX_CONE_DEGENERACIES", 1)
    with pytest.raises(ValueError, match="budget"):
        surface._face_triangles(face, mesh, points, indices)


def test_cone_screen_keeps_original_tolerance_and_reports_each_side(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone

    left = _write_shape(tmp_path / "half.step", BRepPrimAPI_MakeCone(0, 4, 3, np.pi).Shape())
    right = _write_shape(tmp_path / "same.step", BRepPrimAPI_MakeCone(0, 4, 3, np.pi).Shape())
    changed = _write_shape(tmp_path / "changed.step", BRepPrimAPI_MakeCone(0, 4, 3.2, np.pi).Shape())
    before = left.read_bytes(), right.read_bytes()
    result = surface.check_surface_samples(left, right)
    counts = result["omitted_pole_triangles"]
    assert counts["step"] == counts["reference"] > 1
    assert result["limit_mm"] == 0.04 and result["max_distance_mm"] < 1e-8
    assert result["geometry_equivalence_verified"] is False
    assert before == (left.read_bytes(), right.read_bytes())
    with pytest.raises(ValueError, match="Surface sample exceeds"):
        surface.check_surface_samples(left, changed)


@pytest.mark.parametrize("kind", ["cone", "sphere"])
def test_pole_roundoff_requires_original_mesh_edge_and_unchanged_vertices(kind):
    face, mesh, points, indices = _half_mesh(kind)
    from OCP.gp import gp_Pnt2d

    triangles = points[indices]
    equal = np.all(triangles == np.roll(triangles, -1, axis=1), axis=2)
    row, side = np.argwhere(equal)[0]
    tips = indices[row, [side, (side + 1) % 3]]
    reference = surface._face_triangles(face, mesh, points, indices)
    for i in tips:
        u, v = mesh.UVNode(int(i) + 1).Coord()
        shifted_v = 4 * np.spacing(5.) if kind == "cone" else np.nextafter(v, np.inf)
        mesh.SetUVNode(int(i) + 1, gp_Pnt2d(u, shifted_v))
    np.testing.assert_array_equal(surface._face_triangles(face, mesh, points, indices), reference)
    with pytest.raises(ValueError, match="original mesh edge"):
        surface._face_triangles(face, mesh.Copy(), points, indices)
    perturbed = points.copy()
    perturbed[tips, 0] += 1e-11
    with pytest.raises(ValueError, match="apex|unique spherical pole"):
        surface._face_triangles(face, mesh, perturbed, indices)
    for i in tips:
        u, v = mesh.UVNode(int(i) + 1).Coord()
        mesh.SetUVNode(int(i) + 1, gp_Pnt2d(u, v + 1e-11))
    with pytest.raises(ValueError, match="pole parameters"):
        surface._face_triangles(face, mesh, points, indices)


def test_spherical_degenerate_uv_line_requires_exact_reverse_edges_and_source_vertex():
    face, mesh, points, indices = _half_mesh("sphere")
    from OCP.BRep import BRep_Tool
    from OCP.gp import gp_Pnt2d, gp_Vec2d
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    expected = surface._face_triangles(face, mesh, points, indices)
    edges = TopExp_Explorer(face, TopAbs_EDGE)
    while edges.More():
        edge = TopoDS.Edge_s(edges.Current())
        if BRep_Tool.Degenerated_s(edge):
            break
        edges.Next()
    assert edges.More()
    polygon = BRep_Tool.PolygonOnTriangulation_s(edge, mesh, face.Location())
    first, second = polygon.Node(1), polygon.Node(2)
    line = BRep_Tool.CurveOnSurface_s(edge, face, 0., 0.)

    def move_trim(offset):
        line.Translate(gp_Vec2d(0., offset))
        for i in first, second:
            u, v = mesh.UVNode(i).Coord()
            mesh.SetUVNode(i, gp_Pnt2d(u, v + offset))

    move_trim(-np.sign(mesh.UVNode(first).Y()) * 1e-8)
    np.testing.assert_array_equal(surface._face_triangles(face, mesh, points, indices), expected)
    row, = np.flatnonzero((indices == first-1).any(axis=1) & (indices == second-1).any(axis=1))
    other, = [i for i in indices[row] if i not in (first-1, second-1)]
    neighbor, = np.flatnonzero((indices == first-1).any(axis=1) & (indices == other).any(axis=1)
                               & (np.arange(len(indices)) != row))
    broken = indices.copy()
    broken[neighbor] = broken[neighbor, ::-1]
    with pytest.raises(ValueError, match="directed adjacent face coverage"):
        surface._face_triangles(face, mesh, points, broken)
    move_trim(-np.sign(mesh.UVNode(first).Y()) * 1e-5)
    with pytest.raises(ValueError, match="pole parameters"):
        surface._face_triangles(face, mesh, points, indices)


def test_cone_pole_endpoint_rounding_still_requires_exact_apex():
    face, mesh, points, indices = _half_mesh("cone")
    from OCP.gp import gp_Pnt2d

    expected = surface._face_triangles(face, mesh, points, indices)
    tips = np.flatnonzero((points == 0).all(axis=1))
    i = max(int(i)+1 for i in tips)
    u, v = mesh.UVNode(i).Coord()
    mesh.SetUVNode(i, gp_Pnt2d(np.nextafter(u, np.inf), v))
    np.testing.assert_array_equal(surface._face_triangles(face, mesh, points, indices), expected)
    modified = points.copy()
    seam, = np.flatnonzero(np.isin(indices, tips).sum(axis=1) == 2)
    radial, = [node for node in indices[seam] if node not in tips]
    modified[radial, 0] = np.nextafter(modified[radial, 0], np.inf)
    with pytest.raises(ValueError, match="exact surface parameters"):
        surface._face_triangles(face, mesh, modified, indices)
    mesh.SetUVNode(i, gp_Pnt2d(u + 1e-11, v))
    with pytest.raises(ValueError, match="pole parameters"):
        surface._face_triangles(face, mesh, points, indices)


def test_cone_nodes_cannot_use_independent_rounded_longitudes():
    pytest.importorskip("OCP")
    from OCP.BRepAdaptor import BRepAdaptor_Surface

    face, _, _, _ = _half_mesh("cone")
    cone = BRepAdaptor_Surface(face)
    uv = {0: (1., 1.), 1: (1., 2.)}
    tips = [False, False]
    points = np.array([cone.Value(np.nextafter(u, np.inf), v).Coord() for u, v in uv.values()])
    assert surface._cone_generator_matches(cone, points, uv, tips)
    points[0] = cone.Value(np.nextafter(1., -np.inf), 1.).Coord()
    assert not surface._cone_generator_matches(cone, points, uv, tips)
    points[1, 2] += 1e-11
    assert not surface._cone_generator_matches(cone, points, uv, tips)
