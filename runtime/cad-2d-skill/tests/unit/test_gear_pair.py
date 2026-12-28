"""Projection of two actually mounted wheels, both face orientations and overlap limits."""
from __future__ import annotations

import ezdxf
import pytest

from cad_skill_core.geometry.gear_pair import MountedGear, draw_gear_pair_section
from cad_skill_core.geometry.gear_section import SpurGearParameters, draw_gear_section
from cad_skill_core.inspection.gear_review import review_gears


def mounted(*, axis="vertical", sign=1, width=52, offset=0, distance=130):
    def point(radial, along):
        return (radial, along) if axis == "vertical" else (along, radial)

    pinion = SpurGearParameters(module_mm=4, teeth=24, face_width=width, bore_diameter=30)
    wheel = SpurGearParameters(
        module_mm=4, teeth=41, face_width=60, bore_diameter=40,
        hub_width=68, hub_diameter=68, rim_inner_diameter=128, web_thickness=16,
        web_hole_count=6, web_hole_diameter=10, web_hole_pcd=98,
    )
    return (MountedGear(pinion, point(0, offset), (-70, 70)),
            MountedGear(wheel, point(sign * distance, 0), (-82, 76)))


@pytest.mark.parametrize("axis", ["vertical", "horizontal"])
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("width, offset, expected", [
    (60, 0, []), (68, 0, []), (52, 0, [(-30, -26), (26, 30)]),
    (60, 10, [(-30, -20)]), (52, -18, [(8, 30)]),
])
def test_projected_tip_is_clipped_only_over_actual_contact(axis, sign, width, offset, expected):
    doc = ezdxf.new("R2018")
    axes = mounted(axis=axis, sign=sign, width=width, offset=offset)
    entities = draw_gear_pair_section(doc.modelspace(), *axes, axis=axis)
    assert all(e.dxf.color == 256 for e in entities)
    r = 0 if axis == "vertical" else 1
    def spans(layer, radius):
        return sorted(tuple(sorted((e.dxf.start[1-r], e.dxf.end[1-r]))) for e in entities
                      if e.dxftype() == "LINE" and e.dxf.layer == layer
                      and e.dxf.start[r] == e.dxf.end[r] == radius * sign)
    assert spans("粗实线", 44) == expected  # rear wheel's inward tooth tip
    assert spans("粗实线", 52) == [(offset-width/2, offset+width/2)]
    assert len(spans("中心线", 48)) == 1
    assert len({e.dxf.pattern_angle for e in entities if e.dxftype() == "HATCH"}) == 2
    review = review_gears(doc, expected_count=2)
    assert review["status"] == "passed", review
    assert [s["view"] for s in review["sections"]] == ["assembly", "assembly"]


def test_exposed_part_of_a_hidden_tip_is_still_checked():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    draw_gear_pair_section(msp, *mounted())
    exposed = next(e for e in msp.query('LINE[layer=="粗实线"]') if e.dxf.start.x == e.dxf.end.x == 44)
    msp.delete_entity(exposed)
    result = review_gears(doc)
    assert result["status"] == "failed"
    assert [i["code"] for i in result["issues"]] == ["GEAR_TIP_CONTOUR_MISSING"]


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("width,offset", [(52, 0), (60, 0), (68, 0), (60, 10), (52, -18)])
def test_two_complete_tip_lines_cannot_both_be_visible_in_the_mesh(axis, sign, width, offset):
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for gear in mounted(axis=axis, sign=sign, width=width, offset=offset):
        draw_gear_section(msp, gear.params, origin=gear.origin, axis=axis, shaft_span=gear.shaft_span)
    result = review_gears(doc, expected_count=2)
    assert result["detected"] == 2
    assert result["status"] == "pending_confirmation", result
    along = 1 if axis == "vertical" else 0
    assert len(result["issues"]) == 2
    for issue in result["issues"]:
        assert issue["severity"] == "pending" and "啮合" in issue["message_zh"]
        assert issue["start"][along] == max(-30, offset - width/2)
        assert issue["end"][along] == min(30, offset + width/2)


def test_extra_tip_fragment_inside_mesh_is_not_a_valid_exposed_tip():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    draw_gear_pair_section(msp, *mounted())
    extra = msp.add_line((44, 9), (44, -5), dxfattribs={"layer": "粗实线"})
    result = review_gears(doc, expected_count=2)
    assert result["status"] == "pending_confirmation", result
    assert {(i["start"][1], i["end"][1]) for i in result["issues"]} == {(-5, 9)}
    extra.dxf.layer = "虚线"
    assert review_gears(doc, expected_count=2)["status"] == "passed"


def test_occlusion_does_not_hide_an_omitted_clearance_at_both_ends():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    draw_gear_pair_section(msp, *mounted(width=60))
    clearances = [e for e in msp.query('LINE[layer=="粗实线"]') if {e.dxf.start.x, e.dxf.end.x} == {52, 53}]
    assert len(clearances) == 2
    for e in clearances:
        msp.delete_entity(e)
    result = review_gears(doc, expected_count=2)
    assert result["status"] == "failed"
    assert [i["code"] for i in result["issues"]] == ["GEAR_TOOTH_END_CONTOUR_MISSING"] * 2
    assert {i["start"][1] for i in result["issues"]} == {-30, 30}


@pytest.mark.parametrize("fault", ["distance", "width", "module", "shaft"])
def test_uncertain_mating_geometry_is_never_written(fault):
    doc = ezdxf.new("R2018")
    front, rear = mounted(distance=145 if fault == "distance" else 130, offset=70 if fault == "width" else 0)
    if fault == "module":
        front = MountedGear(SpurGearParameters(module_mm=3, teeth=32), front.origin, front.shaft_span)
    if fault == "shaft":
        rear = MountedGear(rear.params, rear.origin, (-26, 40))
    with pytest.raises(ValueError):
        draw_gear_pair_section(doc.modelspace(), front, rear)
    assert len(doc.modelspace()) == 0
