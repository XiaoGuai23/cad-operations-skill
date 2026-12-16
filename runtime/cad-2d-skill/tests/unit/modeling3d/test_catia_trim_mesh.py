"""Conservative proof of separately tessellated plane/cylinder trims."""

import math

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_trim_mesh as trim
from cad_skill_core.modeling3d.catia_stl import UnpairedSTLEdges, fit_catia_stl_placement


def _wedge(*, split=1e-4, off_surface=0.0):
    # Radius 2 cylinder under the inclined plane z = 3 + x/2.
    u = np.linspace(0., math.pi / 2, 9)
    v = u.copy()
    v[1:-1] += split
    bottom = np.stack([2 * np.cos(u), 2 * np.sin(u), 0 * u], axis=1)
    top = np.stack([2 * np.cos(u), 2 * np.sin(u), 3 + np.cos(u)], axis=1)
    rim = np.stack([2 * np.cos(v), 2 * np.sin(v), 3 + np.cos(v)], axis=1)
    rim[2, 2] += off_surface
    p, q = np.zeros(3), [0., 0., 3.]
    faces = [[p, bottom[0], top[0]], [p, top[0], q], [p, q, top[-1]], [p, top[-1], bottom[-1]]]
    for j in range(len(u) - 1):
        faces.extend([[q, top[j], top[j+1]], [p, bottom[j+1], bottom[j]],
                      [bottom[j], bottom[j+1], rim[j+1]], [bottom[j], rim[j+1], rim[j]]])
    return np.array(faces)


@pytest.fixture
def native(monkeypatch):
    gp = pytest.importorskip("OCP.gp")
    z = gp.gp_Dir(0, 0, 1)
    axis = gp.gp_Ax2(gp.gp_Pnt(0, 0, 3), gp.gp_Dir(-1, 0, 2), gp.gp_Dir(2, 0, 1))
    ellipse = gp.gp_Elips(axis, math.sqrt(5), 2)
    plane = gp.gp_Pln(gp.gp_Ax3(axis))
    cylinder = gp.gp_Cylinder(gp.gp_Ax3(gp.gp_Pnt(), z), 2)
    records = [(4, ellipse, 0., math.pi / 2, plane, 1, cylinder, 1)]
    monkeypatch.setattr(trim, "_ellipses", lambda step: records)
    return records


def test_requires_native_evidence_and_leaves_both_vertex_sets_intact(native):
    t = _wedge()
    total = t + [13, -2, 1]
    original = t.copy(), total.copy()
    with pytest.raises(UnpairedSTLEdges):
        fit_catia_stl_placement(t, total)
    fit = trim.fit_split_trims(None, t, total, 1e-4)
    check = fit["local_trim_check"]
    assert check["coordinates_modified"] is False
    arc, = check["trims"]
    assert arc["edge_index"] == 4 and arc["half_edges"] == 16
    assert arc["max_curve_residual_mm"] < 1e-10 and 0.0001 < arc["max_split_mm"] < 0.0003
    assert fit["max_error_mm"] < 1e-10
    assert np.array_equal(t, original[0]) and np.array_equal(total, original[1])
    pose = dict(fit, evidence="native_prdbagrep_and_stl", native_world_transform_4x4=fit["world_transform_4x4"])
    assert trim.verify_placed_trims(None, total, pose)["trims"][0]["edge_index"] == 4
    pose["native_world_transform_4x4"][2][3] += 0.00008
    with pytest.raises(ValueError):
        trim.verify_placed_trims(None, total, pose)


@pytest.mark.parametrize("fault", ["ambiguous", "unbound", "wrong_orientation", "gap", "off_curve", "hole",
                                    "missing_vertex", "mirror", "duplicate", "mismatched_mesh", "shuffled"])
def test_no_welding_or_fitting_away_incorrect_evidence(native, fault):
    local = _wedge(split=.001 if fault == "gap" else .0001, off_surface=.00004 if fault == "off_curve" else 0.)
    if fault == "ambiguous":
        native.append((5, *native[0][1:]))
    elif fault == "unbound":
        native.clear()
    elif fault == "wrong_orientation":
        native[0] = (*native[0][:-1], -1)
    elif fault == "hole":
        local = local[1:]
    elif fault == "missing_vertex":
        local[2, 0, 2] += 1e-8
    elif fault == "duplicate":
        local = np.concatenate([local, local[:1]])
    target = local.copy()
    if fault == "mirror":
        target[:, :, 0] *= -1
    elif fault == "mismatched_mesh":
        target = _wedge(split=0.)
    elif fault == "shuffled":
        target = np.roll(target, 2, axis=0)
    with pytest.raises(ValueError):
        trim.fit_split_trims(None, local, target, 1e-4)


def test_different_native_edge_cannot_confirm_same_open_cycle():
    a = {"trims": [{"edge_index": 3, "half_edges": 4}]}
    for edge, size in ((9, 4), (3, 6)):
        with pytest.raises(ValueError):
            trim._same_trims(a, {"trims": [{"edge_index": edge, "half_edges": size}]})
