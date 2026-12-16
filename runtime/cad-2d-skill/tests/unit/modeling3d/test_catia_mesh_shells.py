"""Bound mesh shell topology to STEP shells before assembly placement."""

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_stl as stl
from tests.unit.modeling3d.test_catia_trim_mesh import _wedge, native as native_trim


def _box(origin=(0., 0., 0.), size=(2., 3., 4.)):
    corners = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0],
                        [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]])
    vertices = np.asarray(origin, float) + corners * size
    return vertices[[[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7],
                     [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5],
                     [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]]


def _step(tmp_path, *, cavity=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    shape = BRepPrimAPI_MakeBox(2., 3., 4.).Shape()
    if cavity:
        inner = BRepPrimAPI_MakeBox(gp_Pnt(.5, .5, .5), 1., 2., 3.).Shape()
        shape = BRepAlgoAPI_Cut(shape, inner).Shape()
    writer = STEPControl_Writer()
    assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    path = tmp_path / "native.step"
    assert writer.Write(str(path)) == IFSelect_RetDone
    return path


def test_internal_lamina_fails_even_when_volume_and_surface_samples_pass(tmp_path):
    from cad_skill_core.modeling3d.catia_surface import check_surface_samples

    step = _step(tmp_path)
    outer, extra = _box(), _box((.2, .2, .02), (1.6, 2.6, .02))
    triangles = np.vstack([outer, extra])
    assert 1.6 * 2.6 * .02 / 24 < .005
    assert check_surface_samples(step, triangles)["status"] == "sampled_match"
    assert stl.check_mesh_shells(step, outer)["mesh_shell_count"] == 1
    with pytest.raises(ValueError, match="shell count"):
        stl.check_mesh_shells(step, triangles)


def test_inner_shell_requires_native_cavity_and_opposite_winding(tmp_path):
    step = _step(tmp_path, cavity=True)
    outer, inner = _box(), _box((.5, .5, .5), (1., 2., 3.))
    with pytest.raises(ValueError, match="shell count"):
        stl.check_mesh_shells(step, outer)
    with pytest.raises(ValueError, match="winding"):
        stl.check_mesh_shells(step, np.vstack([outer, inner]))
    proof = stl.check_mesh_shells(step, np.vstack([inner[:, ::-1], outer]))
    assert proof["native_shell_count"] == proof["mesh_shell_count"] == 2
    assert proof["inward_shell_count"] == 1


def test_two_closed_solids_can_have_interleaved_faces(monkeypatch):
    monkeypatch.setattr(stl, "_native_shell_volumes", lambda _: np.array([24., 24.]))
    triangles = np.stack([_box(), _box((3., 0., 0.))], axis=1).reshape(-1, 3, 3)
    result = stl.check_mesh_shells(None, triangles)
    assert result["mesh_shell_count"] == 2 and result["inward_shell_count"] == 0
    assert result["coordinates_modified"] is result["geometry_equivalence_verified"] is False
    assert "native_trim_check" not in result


def test_distinct_fans_at_a_common_vertex_are_not_a_manifold(monkeypatch):
    monkeypatch.setattr(stl, "_native_shell_volumes", lambda _: np.array([24., 24.]))
    pinched = np.vstack([_box(), _box((2., 3., 4.))])
    stl._ordered_shell(pinched)
    with pytest.raises(ValueError, match="incident fan"):
        stl.check_mesh_shells(None, pinched)


def test_native_trim_is_used_only_for_connectivity(native_trim, monkeypatch):
    monkeypatch.setattr(stl, "_native_shell_volumes", lambda _: np.array([1.]))
    raw = _wedge()
    previous = raw.copy()
    result = stl.check_mesh_shells(None, raw)
    assert result["mesh_shell_count"] == 1 and result["native_trim_check"]["trims"]
    assert result["native_trim_check"]["coordinates_modified"] is False
    np.testing.assert_array_equal(raw, previous)
    with pytest.raises(ValueError):
        stl.check_mesh_shells(None, _wedge(off_surface=.00004))
    with pytest.raises(ValueError):
        stl.check_mesh_shells(None, raw[1:])


@pytest.mark.parametrize("fault", ["duplicate", "winding", "reversed", "zero"])
def test_invalid_mesh_cannot_pass_by_shell_count(monkeypatch, fault):
    monkeypatch.setattr(stl, "_native_shell_volumes", lambda _: np.array([24.]))
    triangles = _box()
    if fault == "duplicate":
        triangles = np.vstack([triangles, triangles[0:1]])
    elif fault == "winding":
        triangles[0] = triangles[0, ::-1]
    elif fault == "reversed":
        triangles = triangles[:, ::-1]
    else:
        triangles[0, 0] = triangles[0, 1]
    with pytest.raises(ValueError):
        stl.check_mesh_shells(None, triangles)
