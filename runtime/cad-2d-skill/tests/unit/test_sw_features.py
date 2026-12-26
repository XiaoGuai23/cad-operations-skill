"""Regression tests for editable part history, independent of SOLIDWORKS and COM."""

from __future__ import annotations

import json
from copy import deepcopy
from importlib.util import find_spec
from math import pi

import numpy as np
import pytest

from cad_skill_core.modeling3d.sw_features import (
    MAX_BYTES,
    ModelError,
    compile_features,
    examples,
    read_json,
    rebuild,
)

requires_kernel = pytest.mark.skipif(find_spec("manifold3d") is None, reason="requires manifold3d")


def _plate(*features):
    base = dict(id="base", name="底板", op="boss", profile="rect", width=100, height=60, depth=10)
    return dict(schema="cad-skill.sw/1", units="mm", name="底板测试", features=[base, *features])


def _hole(**changes):
    return dict(id="hole", name="通孔", op="cut", profile="circle", diameter=8, through=True) | changes


def _grid(**changes):
    return dict(kind="grid", nx=2, ny=1, pitch_x=40, pitch_y=20) | changes


def _disk(diameter):
    return pi * diameter**2 / 4


def _rounded(width, height, radius):
    return width * height - (4 - pi) * radius**2


# Independent analytic volumes. Counterbores remove the annulus above the pilot
# hole only. A blind pocket does not add a through hole to the mesh topology.
_CASES = {
    "flange": (
        (-85, -85, 0, 85, 85, 50),
        9,
        _disk(170) * 18 + _disk(92) * 26 + _disk(78) * 6 - _disk(54) * 50
        - 8 * (_disk(12) * 12 + _disk(20) * 6),
    ),
    "shaft": (
        (-33, -33, 0, 33, 33, 132),
        1,
        sum((_disk(d) - _disk(18)) * length for d, length in [(44, 32), (66, 16), (54, 56), (36, 28)]),
    ),
    "fixture": (
        (-75, -48, 0, 75, 48, 36),
        5,
        _rounded(150, 96, 8) * 16 + _disk(58) * 20 - _disk(30) * 36
        - 4 * (_disk(10) * 8 + _disk(17) * 8),
    ),
    "slot": (
        (-75, -48, 0, 75, 48, 14),
        5,
        (_rounded(150, 96, 12) - (82 - 22) * 22 - _disk(22) - 4 * _disk(12)) * 14,
    ),
    "bracket": (
        (-65, -35, 0, 65, 35, 14),
        2,
        (130 * 70 - 27**2 - 2 * _disk(14)) * 14 - _rounded(48, 36, 6) * 7,
    ),
}


def _assert_closed(vertices, faces, through_count):
    assert np.isfinite(vertices).all()
    assert faces.min() >= 0 and faces.max() < len(vertices)
    a, b, c = vertices[faces].swapaxes(0, 1)
    assert np.all(np.linalg.norm(np.cross(b - a, c - a), axis=1) > 1e-10)
    # Each directed edge must occur once with one oppositely oriented mate.
    edges = np.concatenate([faces[:, (0, 1)], faces[:, (1, 2)], faces[:, (2, 0)]]).astype(np.int64)
    forward = np.sort(edges[:, 0] * len(vertices) + edges[:, 1])
    reverse = np.sort(edges[:, 1] * len(vertices) + edges[:, 0])
    assert np.all(np.diff(forward) > 0)
    np.testing.assert_array_equal(forward, reverse)
    assert len(vertices) - len(edges) // 2 + len(faces) == 2 - 2 * through_count


@requires_kernel
@pytest.mark.parametrize("example", _CASES)
def test_example_is_closed_oriented_and_matches_theoretical_volume(example):
    source = examples()[example]
    before = deepcopy(source)
    part = rebuild(source)
    assert source == before and part.complete
    expected_bounds, holes, volume = _CASES[example]
    mesh, plan, preview = part.mesh, part.plan, part.preview()
    _assert_closed(mesh.vertices, mesh.faces, holes)
    assert mesh.actual_bbox_mm() == pytest.approx(expected_bounds, abs=1e-6)
    assert mesh.signed_volume_mm3() == pytest.approx(volume, rel=0.0005)
    assert plan["schema"] == "cad-skill.sw-native/1" and plan["units"] == "mm"
    assert plan["bounds"] == preview["bounds"] == pytest.approx(expected_bounds)
    assert plan["volume_mm3"] == pytest.approx(preview["volume_mm3"], rel=1e-9)
    assert preview["area_mm2"] > 0 and preview["complete"]
    assert np.allclose(preview["vertices"], mesh.vertices, atol=1e-8, rtol=0)
    np.testing.assert_array_equal(preview["faces"], mesh.faces)
    previous = 0
    for step, op, raw in zip(preview["steps"], plan["features"], source["features"], strict=True):
        assert step["id"] == op["id"] == raw["id"]
        assert step["count"] == len(op["centers"])
        assert step["volume_mm3"] == op["volume_mm3"]
        delta = step["volume_mm3"] - previous
        assert delta > 0 if op["op"] == "boss" else delta < 0
        previous = step["volume_mm3"]
    assert previous == plan["volume_mm3"]
    json.dumps([plan, preview], allow_nan=False)


@requires_kernel
def test_editing_base_depth_moves_chained_bosses_and_only_the_referenced_blind_cut():
    model = examples()["flange"]
    model["features"][0]["depth"] += 5
    model["features"][1]["depth"] -= 2
    part = rebuild(model)
    assert [(s["z"], s["top"]) for s in part.steps] == [
        (0, 23), (23, 47), (47, 53), (0, 0), (0, 0), (23, 17)
    ]
    expected = _CASES["flange"][2] + 5 * (_disk(170) - _disk(54) - 8 * _disk(12)) - 2 * (_disk(92) - _disk(54))
    assert part.plan["volume_mm3"] == pytest.approx(expected, rel=0.0005)
    assert part.mesh.actual_bbox_mm()[-1] == 53
    assert all(f["depth"] == 0 and f["support"] == "" for f in part.plan["features"] if f["through"])


@requires_kernel
def test_suppressed_branch_requires_suppressing_its_children_and_is_reversible():
    model = examples()["flange"]
    items = model["features"]
    items[1]["suppressed"] = True
    with pytest.raises(ModelError) as error:
        compile_features(model)
    assert error.value.feature_id == "f3"
    items[2]["suppressed"] = True
    part = rebuild(model)
    assert part.complete
    assert [s["id"] for s in part.steps] == [f["id"] for f in part.plan["features"]] == ["f1", "f4", "f5", "f6"]
    assert part.mesh.actual_bbox_mm()[-1] == 18
    items[1]["suppressed"] = items[2]["suppressed"] = False
    assert rebuild(model).mesh.actual_bbox_mm()[-1] == 50


@requires_kernel
def test_rollback_uses_raw_tree_position_skips_suppressed_and_ignores_broken_future():
    model = examples()["fixture"]
    model["features"][1]["suppressed"] = True
    model["features"][3]["diameter"] = -1
    prefix = rebuild(model, upto=3)
    assert not prefix.complete and not prefix.preview()["complete"]
    assert [s["id"] for s in prefix.steps] == ["f1", "f3"]
    assert prefix.plan["volume_mm3"] == pytest.approx((_rounded(150, 96, 8) - _disk(30)) * 16, rel=0.0005)
    with pytest.raises(ModelError) as error:
        rebuild(model)
    assert error.value.feature_id == "f4"
    model["features"][3]["diameter"] = 10
    assert rebuild(model, upto=len(model["features"])).complete


def test_offsets_are_applied_once_and_patterns_expand_at_the_correct_angle():
    polygon = dict(id="poly", name="三角凸台", op="boss", profile="polygon", depth=4,
                   support="base", x=5, y=-3, points=[[0, 0], [6, 0], [0, 5]])
    polar = _hole(x=3, y=-2, pattern=dict(kind="polar", count=4, angle=90, pcd=32))
    grid = _hole(id="grid", name="孔组", x=-1, y=2, pattern=_grid(nx=3, ny=2, pitch_x=14))
    _, triangle, ring, rows = compile_features(_plate(polygon, polar, grid))
    assert triangle["points"] == [[5, -3], [11, -3], [5, 2]]
    assert triangle["centers"] == [[0, 0]]
    assert ring["centers"] == [[3, 14], [-13, -2], [3, -18], [19, -2]]
    assert rows["centers"] == [[-15, -8], [-1, -8], [13, -8], [-15, 12], [-1, 12], [13, 12]]


def test_round_trip_accepts_utf8_bom_but_rejects_duplicate_keys_malformed_and_oversize_files():
    model = examples()["fixture"]
    assert read_json(json.dumps(model, ensure_ascii=False).encode("utf-8-sig")) == model
    for raw in (b'{"body":{"x":1,"x":2}}', b"{", b"\xff", b"[]", b" " * MAX_BYTES + b"{}"):
        with pytest.raises(ModelError):
            read_json(raw)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "null"])
def test_malformed_pattern_cannot_silently_become_a_single_center_hole(token):
    raw = json.dumps(_plate(_hole(pattern="replace"))).replace('"replace"', token).encode()
    with pytest.raises(ModelError):
        compile_features(read_json(raw))


@pytest.mark.parametrize("patch", [
    {"schema": "cad-skill.sw-native/1"}, {"units": "inch"}, {"name": "A/B"},
    {"features": []}, {"features": [None] * 65}, {"path": "part.SLDPRT"},
])
def test_invalid_document(patch):
    with pytest.raises(ModelError):
        compile_features(_plate() | patch)


@pytest.mark.parametrize("patch", [
    {"suppressed": True}, {"op": "cut"}, {"through": True}, {"support": "base"},
    {"radius": 30}, {"radius": -1}, {"profile": "slot", "width": 60},
    {"profile": "slot", "width": 40}, {"pattern": _grid()},
])
def test_first_feature_must_be_an_enabled_boss_with_valid_profile(patch):
    model = _plate()
    model["features"][0].update(patch)
    with pytest.raises(ModelError) as error:
        compile_features(model)
    assert error.value.feature_id == "base"


@pytest.mark.parametrize("support", ["hole", "future", "blind"])
def test_blind_cut_cannot_reference_another_cut_a_future_boss_or_itself(support):
    blind = _hole(id="blind", name="盲孔", through=False, depth=3, support=support)
    later = dict(id="future", name="支承台", op="boss", profile="circle", diameter=40, depth=6, support="base")
    with pytest.raises(ModelError) as error:
        compile_features(_plate(_hole(), blind, later))
    assert error.value.feature_id == "blind"


@pytest.mark.parametrize("upto", [0, -1, True, 1.0, 2])
def test_rollback_is_a_nonempty_integer_prefix(upto):
    with pytest.raises(ModelError):
        compile_features(_plate(), upto=upto)


@pytest.mark.parametrize("patch", [
    {"id": "BASE"}, {"name": "底板"}, {"name": "a@b"}, {"id": "0bad"},
    {"diameter": True}, {"diameter": "8"}, {"x": float("nan")}, {"y": float("inf")},
    {"x": -50001}, {"diameter": 0.009}, {"through": 1}, {"suppressed": "false"},
    {"depth": 4}, {"through": False, "depth": 4}, {"support": "base"},
    {"through": False, "support": "base", "depth": 11},
    {"profile": "spline"}, {"width": 12}, {"angle": 30},
    {"pattern": _grid(nx=1)}, {"pattern": _grid(nx=9, ny=8)}, {"pattern": _grid(pitch_x=8)},
    {"pattern": _grid(nx=True)}, {"pattern": _grid(rotation=30)},
    {"pattern": dict(kind="polar", count=2, pcd=8)}, {"pattern": dict(kind="polar", count=8, pcd=20)},
    {"pattern": dict(kind="polar", count=65, pcd=200)}, {"pattern": dict(kind="polar", count=1, pcd=10)},
    {"pattern": dict(kind="polar", count=3, pcd=20), "x": 50000},
])
def test_invalid_features_and_overlapping_or_unbounded_patterns(patch):
    with pytest.raises(ModelError):
        compile_features(_plate(_hole(**patch)))


def test_cross_feature_limits_use_expanded_contour_count_and_accumulated_height():
    groups = [_hole(id=f"g{i}", name=f"孔组{i}", pattern=_grid(nx=8, ny=8)) for i in range(4)]
    groups[-1]["pattern"] = _grid(nx=9, ny=7)
    assert sum(len(f["centers"]) for f in compile_features(_plate(*groups))) == 256
    groups[-1]["pattern"] = _grid(nx=8, ny=8)
    with pytest.raises(ModelError) as error:
        compile_features(_plate(*groups))
    assert error.value.feature_id == "g3"
    tall = dict(id="tall", name="支柱", op="boss", profile="circle", diameter=10, depth=50000, support="base")
    with pytest.raises(ModelError) as error:
        compile_features(_plate(tall))
    assert error.value.feature_id == "tall"


@pytest.mark.parametrize("points", [
    [[0, 0], [0, 4], [6, 0]],  # clockwise
    [[0, 0], [6, 0], [0, 4], [0, 0]],  # duplicated closing point
    [[0, 0], [6, 0], [3, 0], [3, 3]],  # collinear reversal
    [[0, 0], [6, 0], [2, 5], [3, 0], [0, 5]],  # non-adjacent edge contact
    [[0, 0], [6, 5], [0, 6], [3, 0]],  # self crossing despite positive signed area
    [[0, 0], [0.001, 0], [0, 5]],
    [[0, 0], [2, 4]],
    [[0, 0], [5, 0], [2, 4, 6]],
])
def test_rejects_ambiguous_or_degenerate_sketches(points):
    model = examples()["bracket"]
    model["features"][0]["points"] = points
    with pytest.raises(ModelError) as error:
        compile_features(model)
    assert error.value.feature_id == "f1"


@requires_kernel
@pytest.mark.parametrize("bad", [
    _hole(x=100),  # no material removed
    _hole(diameter=260),  # all material removed
    _hole(pattern=_grid(), x=42),  # one member misses stock
    _hole(pattern=_grid(), x=42, through=False, support="base", depth=4),
    dict(id="same", name="重复凸台", op="boss", profile="circle", diameter=20, depth=7),
    dict(id="float", name="悬空凸台", op="boss", profile="circle", diameter=10, depth=7, x=80, support="base"),
    dict(id="split", name="切断", op="cut", profile="rect", width=5, height=80, through=True),
])
def test_rebuild_requires_material_change_and_one_connected_solid(bad):
    with pytest.raises(ModelError) as error:
        rebuild(_plate(bad))
    assert error.value.feature_id == bad["id"]


@requires_kernel
def test_grouped_through_cut_cannot_reuse_a_previously_removed_hole():
    previous = _hole(x=20)
    pair = _hole(id="pair", name="孔组", pattern=_grid())
    with pytest.raises(ModelError) as error:
        rebuild(_plate(previous, pair))
    assert error.value.feature_id == "pair"


@requires_kernel
def test_multi_contour_boss_from_z_zero_can_grow_through_stock():
    boss = dict(id="pair", name="双柱", op="boss", profile="circle", diameter=8, depth=13, pattern=_grid())
    part = rebuild(_plate(boss))
    assert part.steps[-1]["count"] == 2
    assert part.plan["volume_mm3"] == pytest.approx(60000 + 2 * _disk(8) * 3, abs=0.1)
    assert part.mesh.actual_bbox_mm()[-1] == 13
