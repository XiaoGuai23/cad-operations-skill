"""Regular prism checks use independently generated solids and STL vertices."""

import json
import math

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_cylinder_mesh as cylinders
from cad_skill_core.modeling3d.catia_input import _solid_evidence


_GROOVED = [(0., 5., 2.), (5., 5.125, 1.5), (5.125, 6., 2.)]


def _step(path, profile, *, bore=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    shape = None
    for lo, hi, r in profile:
        axis = gp_Ax2(gp_Pnt(0, 0, lo), gp_Dir(0, 0, 1))
        part = BRepPrimAPI_MakeCylinder(axis, r, hi-lo).Shape()
        shape = part if shape is None else BRepAlgoAPI_Fuse(shape, part).Shape()
    if bore:
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(0.1, 7.).Shape()).Shape()
    writer = STEPControl_Writer()
    writer.WS().TransferWriter().FinderProcess().SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
    assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    with path.open("xb") as stream:
        assert writer.WriteStream(stream) == IFSelect_RetDone
    return path, _solid_evidence(path)


def _mesh(profile, n=32):
    angles = 0.21 + np.arange(n) * math.tau / n
    rings = [np.c_[r * np.cos(angles), r * np.sin(angles), np.full(n, h)]
             for lo, hi, r in profile for h in (lo, hi)]
    vertices = np.concatenate(rings)
    faces = []
    for j in range(len(rings)-1):
        for i in range(n):
            a, b = j*n + i, j*n + (i+1) % n
            faces.extend([(a, b, a+n), (a+n, b, b+n)])
    last = len(vertices) - n
    for i in range(1, n-1):
        faces.extend([(0, i+1, i), (last, last+i, last+i+1)])
    return vertices[faces].astype(np.float32).astype(float)


def _volume(t):
    a, b, c = t.transpose(1, 0, 2)
    return float(np.sum(a * np.cross(b, c)) / 6)


@pytest.mark.parametrize(("profile", "n"), [([(0., 7., 2.)], 36), (_GROOVED, 32)])
def test_chord_volume_is_derived_from_the_checked_profile_and_shell(tmp_path, profile, n):
    step, geometry = _step(tmp_path / "raw.step", profile)
    t = _mesh(profile, n)
    before = step.read_bytes(), t.copy()
    result = cylinders.check_round_mesh(step, t, geometry, _volume(t))
    assert result["sides_per_ring"] == n
    assert result["raw_volume_relative"] > 0.005
    assert result["corrected_volume_relative"] < 1e-7
    assert result["chord_volume_ratio"] == pytest.approx(math.sin(math.tau/n) / (math.tau/n))
    assert result["expected_prism_volume_mm3"] == pytest.approx(_volume(t))
    assert result["side_triangles"] == 2*n*len(profile)
    assert result["planar_triangles"] == len(t) - result["side_triangles"]
    assert result["vertex_count"] == 2*n*len(profile)
    assert len(result["segments"]) == len(profile)
    assert not result["geometry_equivalence_verified"]
    json.dumps(result, allow_nan=False)
    assert step.read_bytes() == before[0]
    np.testing.assert_array_equal(t, before[1])


@pytest.fixture(scope="module")
def grooved(tmp_path_factory):
    return _step(tmp_path_factory.mktemp("cylinders") / "part.step", _GROOVED)


def test_reversing_the_diagonal_on_each_side_quad_is_valid(grooved):
    step, evidence = grooved
    t = _mesh(_GROOVED)
    mask = t[:, :, 2] == 6
    co, si = math.cos(math.tau/32), math.sin(math.tau/32)
    t[mask, :2] = t[mask, :2] @ np.array([[co, si], [-si, co]])
    assert cylinders.check_round_mesh(step, t, evidence, _volume(t)) is not None


@pytest.mark.parametrize("fault", [
    "missing", "duplicate", "reverse", "inside_out", "shift", "twist", "nonregular",
    "groove", "bad_volume", "bad_area", "bad_face_count", "no_check", "nan",
])
def test_closed_shape_or_plausible_volume_alone_is_insufficient(grooved, fault):
    step, evidence = grooved
    g = dict(evidence)
    t = _mesh(_GROOVED)
    if fault == "missing":
        t = t[:-1]
    elif fault == "duplicate":
        t = np.concatenate([t, t[:1]])
    elif fault == "reverse":
        t[0] = t[0, ::-1]
    elif fault == "inside_out":
        t = t[:, ::-1]
    elif fault == "shift":
        t += [0., 0.0001, 0.]
    elif fault in ("twist", "nonregular"):
        # Same radii and axial heights, mismatched angular stations.
        mask = (t[:, :, 2] == 6) if fault == "twist" else (t == t[0, 0]).all(axis=2)
        angle = -math.tau/32 if fault == "twist" else 0.0001
        co, si = math.cos(angle), math.sin(angle)
        t[mask, :2] = t[mask, :2] @ np.array([[co, si], [-si, co]])
    elif fault == "groove":
        # Moving both shoulders preserves volume, height and both diameters.
        t[:, :, 2] += np.isin(t[:, :, 2], [5., 5.125]) * 0.001
    elif fault == "bad_area":
        g["surface_mm2"] *= 1.0001
    elif fault == "bad_face_count":
        g["face_count"] += 1
    elif fault == "no_check":
        g.pop("self_intersection_check")
    elif fault == "nan":
        t[0, 1, 1] = np.nan
    volume = _volume(t)
    if fault == "bad_volume":
        volume *= 1.0001
    assert cylinders.check_round_mesh(step, t, g, volume) is None


def test_coaxial_bore_is_outside_the_certified_solid_profile(tmp_path):
    step, g = _step(tmp_path / "bore.step", _GROOVED, bore=True)
    t = _mesh(_GROOVED)
    assert cylinders.check_round_mesh(step, t, g, _volume(t)) is None


def test_budget_is_checked_before_step_transfer(grooved, monkeypatch):
    step, g = grooved
    t = _mesh(_GROOVED)
    monkeypatch.setattr(cylinders, "_MAX_SIDES", 4)
    monkeypatch.setattr(cylinders, "read_step", lambda _: pytest.fail("oversized mesh"))
    assert cylinders.check_round_mesh(step, t, g, _volume(t)) is None
