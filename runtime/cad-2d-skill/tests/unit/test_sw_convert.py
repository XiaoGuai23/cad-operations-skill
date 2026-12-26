"""Tests for Model3DSpec -> editable feature history. No CAD session required."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from math import cos, pi, sin

import pytest

from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Model3DSpec
from cad_skill_core.modeling3d.sw_convert import convert_model3d


def _source(kind: str, **params) -> dict:
    return {
        "project": {"name": "测试零件", "units": "mm"},
        "body": {"kind": kind, "source_id": "src", **params},
        "provenance": [{"id": "src", "file": "drawing.dxf", "locator": "1"}],
    }


def _features(source: dict) -> list[dict]:
    before = deepcopy(source)
    model = convert_model3d(source)
    assert source == before
    assert set(model) == {"schema", "units", "name", "features"}
    assert model["schema"] == "cad-skill.sw/1" and model["units"] == "mm"
    assert json.loads(json.dumps(model, allow_nan=False)) == model
    features = model["features"]
    assert 1 <= len(features) <= 64
    assert [f["id"] for f in features] == [f"f{i + 1}" for i in range(len(features))]
    assert len({f["name"] for f in features}) == len(features)
    for f in features:
        assert re.fullmatch(r"[a-zA-Z0-9\u4e00-\u9fff _.-]{1,36}", f["name"])
        if f.get("through"):
            assert f["op"] == "cut" and "depth" not in f and "support" not in f
    assert features[0]["op"] == "boss" and "support" not in features[0]
    return features


def test_box_xy_and_extrusion_are_distinct_axes():
    src = _source("box", width=105, depth=61, height=9, through_holes=[[-20, 11, 9], [18, -12, 6]])
    plate, *holes = _features(src)
    assert (plate["profile"], plate["width"], plate["height"], plate["depth"]) == ("rect", 105, 61, 9)
    assert [(h["x"], h["y"], h["diameter"]) for h in holes] == [(-20, 11, 9), (18, -12, 6)]
    assert all(h["profile"] == "circle" and h["through"] for h in holes)
    src["project"]["name"] = "  .测/试#零件_" + "A" * 50
    name = convert_model3d(src)["name"]
    assert len(name) == 36 and name.startswith("测_试_零件_")
    src["project"]["name"] = "@?*."
    assert convert_model3d(src)["name"] == "零件"


@pytest.mark.parametrize("bore", [0, 8])
def test_cylinder_solid_or_hollow(bore):
    features = _features(_source("cylinder", outer_diameter=40, height=19, bore_diameter=bore))
    assert len(features) == 1 + bool(bore)
    assert (features[0]["profile"], features[0]["diameter"], features[0]["depth"]) == ("circle", 40, 19)
    if bore:
        assert features[1]["through"] and features[1]["diameter"] == bore


def test_flange_hub_is_additional_height_and_bore_crosses_both():
    src = _source("flange_3d", outer_diameter=140, thickness=15, bore_diameter=40, hub_height=18,
                  hub_diameter=72, bolt_circle_diameter=108, hole_count=6, hole_diameter=12)
    base, hub, bore, holes = _features(src)
    assert (base["diameter"], base["depth"]) == (140, 15)
    assert (hub["support"], hub["diameter"], hub["depth"]) == (base["id"], 72, 18)
    assert bore["through"] and bore["diameter"] == 40
    assert holes["through"] and holes["diameter"] == 12
    assert holes["pattern"] == {"kind": "polar", "count": 6, "pcd": 108, "angle": 0}
    # Compare the history with the original kernel's analytic volume, including
    # the bore through the hub and the bolt holes through just the base.
    volume = pi / 4 * (
        (base["diameter"] ** 2 - bore["diameter"] ** 2 - holes["pattern"]["count"] * holes["diameter"] ** 2)
        * base["depth"] + (hub["diameter"] ** 2 - bore["diameter"] ** 2) * hub["depth"]
    )
    assert volume == pytest.approx(build_solid_mesh(Model3DSpec.model_validate(src)).expected_volume_mm3)


def test_one_bolt_hole_is_on_positive_x_without_a_pattern():
    src = _source("flange_3d", outer_diameter=110, thickness=7, bolt_circle_diameter=80,
                  hole_count=1, hole_diameter=8)
    _, hole = _features(src)
    assert (hole["x"], hole["y"], hole["diameter"]) == (40, 0, 8)
    assert "pattern" not in hole


def test_shaft_uses_length_diameter_pairs_and_keeps_equal_steps_editable():
    steps = [[11, 20], [12, 30], [18, 30], [7, 15]]
    src = _source("stepped_shaft_3d", steps=steps, bore_diameter=6)
    *segments, bore = _features(src)
    assert [[s["depth"], s["diameter"]] for s in segments] == steps
    assert [s.get("support") for s in segments] == [None, "f1", "f2", "f3"]
    assert bore["through"] and bore["diameter"] == 6
    mesh = build_solid_mesh(Model3DSpec.model_validate(src))
    assert mesh.expected_bbox_mm[-1] == sum(s["depth"] for s in segments)
    assert mesh.expected_volume_mm3 == pytest.approx(
        sum(pi / 4 * (s["diameter"] ** 2 - bore["diameter"] ** 2) * s["depth"] for s in segments)
    )


def test_bracket_uses_total_slot_length_and_centered_four_hole_grid():
    src = _source("slotted_bracket_3d", width=124, height=81, thickness=10, corner_radius=9,
                  slot_length=53, slot_width=17, hole_diameter=8, hole_inset=13)
    plate, slot, mount = _features(src)
    assert (plate["width"], plate["height"], plate["depth"], plate["radius"]) == (124, 81, 10, 9)
    assert (slot["profile"], slot["width"], slot["height"], slot["through"]) == ("slot", 53, 17, True)
    assert mount["pattern"] == {"kind": "grid", "nx": 2, "ny": 2, "pitch_x": 98, "pitch_y": 55}
    assert (mount["x"], mount["y"], mount["diameter"]) == (0, 0, 8)
    del src["body"]["hole_diameter"]
    assert len(_features(src)) == 2


def test_compound_supports_are_parallel_and_counterbore_starts_on_base():
    src = _source(
        "compound_3d", width=145, depth=105, base_height=18, corner_radius=5,
        bosses=[
            {"kind": "cylinder_boss", "x": -32, "y": 16, "height": 20, "diameter": 30, "bore_diameter": 8},
            {"kind": "box_boss", "x": 36, "y": 15, "height": 13, "width": 28, "depth": 20},
        ],
        through_holes=[[9, -26, 10]],
        counterbores=[{"x": -29, "y": -24, "through_diameter": 7, "cbore_diameter": 14, "cbore_depth": 5}],
    )
    base, cyl, rect, bore, hole, pilot, recess = _features(src)
    assert (base["width"], base["height"], base["depth"], base["radius"]) == (145, 105, 18, 5)
    assert cyl["support"] == rect["support"] == recess["support"] == base["id"]
    assert (cyl["x"], cyl["y"], cyl["diameter"], cyl["depth"]) == (-32, 16, 30, 20)
    assert (rect["x"], rect["y"], rect["width"], rect["height"], rect["depth"]) == (36, 15, 28, 20, 13)
    assert [(f["x"], f["y"], f["diameter"]) for f in (bore, hole, pilot)] == [
        (-32, 16, 8), (9, -26, 10), (-29, -24, 7)
    ]
    assert recess["counterbore_of"] == pilot["id"] and recess["diameter"] == 14
    assert not {"x", "y", "pattern"}.intersection(recess)
    from cad_skill_core.modeling3d.sw_features import compile_features
    model = convert_model3d(src)
    assert compile_features(model)[-1]["centers"] == [[-29, -24]]
    model["features"][-2]["x"] += 3
    assert compile_features(model)[-1]["centers"] == [[-26, -24]]
    assert all(f["through"] for f in (bore, hole, pilot))
    assert recess["through"] is False and recess["depth"] == 5


def test_compound_round_base_does_not_use_default_rectangular_dimensions():
    src = _source("compound_3d", base_shape="cylinder", outer_diameter=96, base_height=13)
    (base,) = _features(src)
    assert (base["profile"], base["diameter"], base["depth"]) == ("circle", 96, 13)
    assert "width" not in base and "height" not in base


def test_polygon_closed_clockwise_inputs_become_separate_ccw_sketches():
    outer = [[-4, 0], [-4, 16], [6, 16], [6, 10], [16, 10], [16, 0], [-4, 0]]
    left = [[-2, 11], [0, 13], [2, 11]]
    right = [[7, 3], [12, 3], [12, 7], [7, 7]]
    src = _source("extrude_polygon", outer_loop=outer, inner_loops=[left, right], height=11)
    base, h1, h2 = _features(src)
    assert base["profile"] == "polygon" and base["depth"] == 11
    assert base["points"] == [outer[0], *reversed(outer[1:-1])]
    assert h1["points"] == [left[0], left[2], left[1]]
    assert h2["points"] == right and h1["through"] and h2["through"]
    h2["points"][0][0] = 500
    assert src["body"]["inner_loops"][1][0][0] == 7


@pytest.mark.parametrize("loop", [
    [[0, 0], [4, 4], [0, 5], [6, 0]],  # crossing with nonzero signed area
    [[0, 0], [2, 0], [1, 0], [0, 3]],  # adjacent overlap
    [[0, 0], [2, 0], [2, 3], [2, 0], [0, 3]],
    [[0, 0], [2, 0], [4, 0]],
    [[0, 0], [2, 0], [0, 0]],
    [[0, 0], [0.001, 0], [0, 1]],
    [[0, 0], [50001, 0], [0, 1]],
    [[cos(i * 2 * pi / 129), sin(i * 2 * pi / 129)] for i in range(129)],
])
def test_rejects_non_simple_degenerate_or_oversized_polygons(loop):
    with pytest.raises(ValueError, match="外轮廓"):
        convert_model3d(_source("extrude_polygon", outer_loop=loop, height=10))


@pytest.mark.parametrize("holes", [
    [[[20, 1], [21, 2], [20, 3]]],
    [[[0, 1], [2, 1], [2, 3]]],
    [[[2, 7], [7, 2], [2, 2]]],  # all vertices inside but an edge crosses the notch
    [[[1, 1], [6, 1], [1, 6]], [[1.5, 1.5], [2, 1.5], [2, 2]]],
    [[[1, 1], [3, 1], [2, 3]], [[3, 1], [6, 1], [4, 3]]],
    [[[1, 1], [4, 1], [1, 4]], [[0.5, 2], [2, 0.5], [3, 3]]],
])
def test_rejects_outside_touching_nested_or_crossing_holes(holes):
    outer = [[0, 0], [10, 0], [10, 4], [4, 4], [4, 10], [0, 10]]
    with pytest.raises(ValueError, match="内轮廓"):
        convert_model3d(_source("extrude_polygon", outer_loop=outer, inner_loops=holes, height=10))


@pytest.mark.parametrize("validation", [
    {"missing": ["height"]},
    {"conflicts": ["3D geometric constraint violation"]},
    {"readiness": "incomplete"},
    {"readiness": "schematic_only"},
    {"unconfirmed_mating_params": ["width"]},
    {"parameter_provenance": [
        {"name": "width", "value": 100, "label_zh": "宽", "label_en": "Width",
         "origin": "system_assumed", "affects_mating": True}
    ]},
])
def test_rejects_placeholder_geometry_and_unconfirmed_fit(validation):
    src = _source("box", width=100, depth=60, height=20)
    src["validation"] = validation
    with pytest.raises(ValueError):
        convert_model3d(src)


@pytest.mark.parametrize("source, reason", [
    ({}, "body"),
    (_source("box", width=10, depth=10), "height"),
    (_source("box", width=10, depth=10, height=True), "height"),
    (_source("box", width=10, depth=10, height=4, rotation=90), "rotation"),
    (_source("box", width=10, depth=10, height=4, through_holes=[[0, 0, 2], [1, 0, 2]]), "overlap"),
    (_source("flange_3d", outer_diameter=80), "thickness"),
    (_source("flange_3d", outer_diameter=80, thickness=8, hub_diameter=45), "hub_height"),
    (_source("flange_3d", outer_diameter=80, thickness=8, bolt_circle_diameter=55), "hole_count"),
    (_source("slotted_bracket_3d", width=120, height=80, thickness=10), "slot_length"),
    (_source("slotted_bracket_3d", width=130, height=90, thickness=10, corner_radius=40,
             slot_length=45, slot_width=12, hole_inset=8, hole_diameter=6), "圆角"),
    (_source("slotted_bracket_3d", width=130, height=90, thickness=10, corner_radius=8,
             slot_length=12.0000001, slot_width=12), "槽长"),
    (_source("compound_3d", width=120, depth=80, base_height=12, corner_radius=39.9999999), "圆角"),
    (_source("compound_3d", width=110, depth=75), "base_height"),
    (_source("compound_3d", base_shape="cylinder", outer_diameter=44, base_height=10, corner_radius=3),
     "corner_radius"),
    (_source("cylinder", height=1, outer_diameter=50001), "50000"),
    (_source("cylinder", height=0.005, outer_diameter=20), "0.01"),
    (_source("cylinder", height=10, outer_diameter=float("nan")), "finite"),
    (_source("sweep_3d", path_points=[[0, 0, 0], [0, 0, 100]]), "不支持"),
    (_source("stepped_shaft_3d", steps=[[25000, 15], [25001, 20]]), "总高度"),
    (_source("stepped_shaft_3d", steps=[[7, 20]] * 64, bore_diameter=4), "64"),
    (_source("flange_3d", outer_diameter=200, thickness=6, hole_count=65, hole_diameter=3,
             bolt_circle_diameter=160), "64"),
])
def test_rejects_missing_ambiguous_unsupported_and_invalid_geometry(source, reason):
    with pytest.raises(ValueError, match=reason):
        convert_model3d(source)


def test_preserves_provenance_and_unit_validation():
    src = _source("box", width=50, depth=40, height=11)
    src["body"]["source_id"] = "unknown"
    with pytest.raises(ValueError, match="source_id"):
        convert_model3d(src)
    src["body"]["source_id"] = "src"
    src["project"]["units"] = "inch"
    with pytest.raises(ValueError, match="units"):
        convert_model3d(src)


def test_feature_and_hole_count_boundaries_are_inclusive():
    assert len(_features(_source("stepped_shaft_3d", steps=[[1, 10]] * 64))) == 64
    assert len(_features(_source("stepped_shaft_3d", steps=[[25000, 15], [25000, 20]]))) == 2
    src = _source("flange_3d", outer_diameter=200, thickness=6, hole_count=64, hole_diameter=3,
                  bolt_circle_diameter=160)
    assert _features(src)[1]["pattern"]["count"] == 64
