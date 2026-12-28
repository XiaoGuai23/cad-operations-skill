"""Readback checks independent of the gear generator and its model coordinates."""
from __future__ import annotations

import json

import ezdxf
import pytest

from cad_skill_core.inspection.gear_contours import audit_gear_contours


def drawing():
    doc = ezdxf.new("R2010", setup=["linetypes"])
    for name in ("OUTLINE", "HATCH", "DIM", "粗实线", "标注线", "OFF", "FROZEN", "NOPLOT"):
        doc.layers.add(name)
    doc.layers.add("CENTER", linetype="CENTER")
    doc.layers.get("OFF").off()
    doc.layers.get("FROZEN").freeze()
    doc.layers.get("NOPLOT").dxf.plot = 0
    return doc


def section(space, *, vertical=False, shaft=False, hub=24, key=0, hole_sides=(-1, 1), flat=False,
            origin=(171.25, -212.5), outlines="OUTLINE", hatch=True, edge_paths=False):
    """Make the material independently of its projected edges for mutation tests."""
    def xy(a, r):
        x, y = (r, a) if vertical else (a, r)
        return (origin[0] + x, origin[1] + y)

    def line(a, r, b, s, layer=outlines):
        return space.add_line(xy(a, r), xy(b, s), dxfattribs={"layer": layer})

    def material(vertices):
        pts = [xy(a, r) for a, r in vertices]
        space.add_lwpolyline(pts, close=True, dxfattribs={"layer": outlines})
        if hatch:
            pattern = space.add_hatch(dxfattribs={"layer": "HATCH"})
            pattern.set_pattern_fill("ANSI31", scale=1.0)
            if edge_paths:
                path = pattern.paths.add_edge_path()
                for p, q in zip(pts, pts[1:] + pts[:1]):
                    path.add_line(p, q)
            else:
                pattern.paths.add_polyline_path(pts, is_closed=True)

    edges = {"rim": [], "web": [], "bore": []}
    line(-51, 0, 51, 0, "CENTER")
    for sign in (-1, 1):
        bore = -14 if sign == -1 else 14 + key
        if flat:
            material([(-24, bore), (24, bore), (24, sign*72.5), (-24, sign*72.5)])
        else:
            rim = [(-24, 72.5), (24, 72.5), (24, 60), (6, 60)]
            inner = [(6, 30), (hub, 30), (hub, abs(bore)), (-hub, abs(bore)), (-hub, 30), (-6, 30)]
            lip = [(-6, 60), (-24, 60)]
            if sign in hole_sides:
                material([(a, r*sign) for a, r in rim + [(6, 52), (-6, 52)] + lip])
                material([(a, r*sign) for a, r in inner + [(-6, 38), (6, 38)]])
                for a in (-6, 6):
                    edges["web"].append(line(a, 52*sign, a, 38*sign))
            else:
                material([(a, r*sign) for a, r in rim + inner + lip])
            for a in (-24, 24):
                exposed_to = 30 if hub >= 24 else (14 if shaft else 0)
                edges["rim"].append(line(a, sign*exposed_to, a, sign*60))
        for a in (-24, 24):
            line(a, sign*72.5, a, sign*77)
        line(24, sign*77, -24, sign*77)
        line(-26, sign*75, 26, sign*75, "CENTER")
        if shaft:
            for side in (-1, 1):
                line(side*hub, sign*14, side*46, sign*14)
            if key:
                line(sign*hub, 14, sign*hub, 14+key)
        else:
            edges["bore"].append(line(sign*hub, -14, sign*hub, 14+key))
    if key:
        line(-hub, 14, hub, 14)
    return edges


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("shaft", [False, True])
@pytest.mark.parametrize("hub", [20, 24, 29])
@pytest.mark.parametrize("holes,key", [((-1, 1), 0), ((1,), 3), ((), 0)])
def test_normal_sections_and_missing_edges(vertical, shaft, hub, holes, key):
    doc = drawing()
    msp = doc.modelspace()
    groups = section(msp, vertical=vertical, shaft=shaft, hub=hub, hole_sides=holes, key=key)
    report = audit_gear_contours(doc)
    assert report["status"] == "passed", report
    assert report["detected"] == 1
    info = report["sections"][0]
    assert info["view"] == ("assembly" if shaft else "part")
    assert info["axis"] == ("vertical" if vertical else "horizontal")
    assert info["origin"] == pytest.approx([171.25, -212.5])
    for edges in groups.values():
        for e in edges:
            msp.delete_entity(e)
    result = audit_gear_contours(doc)
    assert result["status"] == "failed", result
    codes = [i["code"] for i in result["issues"]]
    assert codes.count("GEAR_RIM_CONTOUR_MISSING") == 4
    assert codes.count("GEAR_WEB_HOLE_CONTOUR_MISSING") == 2*len(holes)
    assert codes.count("GEAR_BORE_CONTOUR_MISSING") == (0 if shaft else 2)
    assert all(i["section_index"] == 1 and len(i["start"]) == len(i["end"]) == 2 for i in result["issues"])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.parametrize("edge_paths,hatch", [(True, True), (False, False)])
def test_chinese_layers_through_hole_and_non_hatched_profiles(edge_paths, hatch, flat):
    doc = drawing()
    groups = section(doc.modelspace(), key=3, flat=flat, outlines="粗实线", edge_paths=edge_paths, hatch=hatch)
    assert audit_gear_contours(doc)["status"] == "passed"
    groups["bore"][0].dxf.layer = "标注线"
    report = audit_gear_contours(doc)
    assert report["status"] == "failed"
    assert [i["code"] for i in report["issues"]] == ["GEAR_BORE_CONTOUR_MISSING"]


@pytest.mark.parametrize("layer", ["DIM", "CENTER", "OFF", "FROZEN", "NOPLOT", "HATCH", "Defpoints"])
def test_hidden_or_annotative_edge_is_no_proof_of_visible_contour(layer):
    doc = drawing()
    groups = section(doc.modelspace())
    for e in groups["rim"]:
        e.dxf.layer = layer
    report = audit_gear_contours(doc)
    assert report["status"] == "failed"
    assert len(report["issues"]) == 4


def test_split_collinear_intervals_and_real_gap():
    doc = drawing()
    msp = doc.modelspace()
    edge = section(msp)["rim"][0]
    start, end = edge.dxf.start, edge.dxf.end
    mid = start.lerp(end)
    msp.delete_entity(edge)
    msp.add_line(mid, start, dxfattribs={"layer": "OUTLINE"})
    half = msp.add_polyline2d([mid, end], dxfattribs={"layer": "OUTLINE"})
    assert audit_gear_contours(doc)["status"] == "passed"
    half.vertices[0].dxf.location = mid.lerp(end, 0.05)
    bad = audit_gear_contours(doc)
    assert bad["status"] == "failed"
    assert bad["issues"][0]["code"] == "GEAR_RIM_CONTOUR_MISSING"


def test_shaft_mask_and_repeated_rotated_blocks():
    doc = drawing()
    msp = doc.modelspace()
    block = doc.blocks.new("wheel")
    section(block, origin=(0, 0), shaft=True, outlines="0")
    block.add_line((-24, -14), (-24, 14))
    msp.add_blockref("wheel", (0, 0), dxfattribs={"layer": "粗实线"})
    msp.add_blockref("wheel", (260, 50), dxfattribs={"rotation": 90, "layer": "粗实线"})
    msp.add_blockref("wheel", (840, 50), dxfattribs={"layer": "OFF"})
    report = audit_gear_contours(doc)
    assert report["detected"] == 2
    assert report["status"] == "failed"
    assert [i["code"] for i in report["issues"]] == ["GEAR_SHAFT_CROSSING"]*2
    assert {s["axis"] for s in report["sections"]} == {"vertical", "horizontal"}


def test_no_gear_evidence_never_claims_a_clean_section():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, flat=True)
    for entity in list(msp.query('LINE[layer=="CENTER"]')):
        msp.delete_entity(entity)
    assert audit_gear_contours(doc)["status"] == "not_applicable"
    assert audit_gear_contours(doc, required=True)["status"] == "pending_confirmation"
    section(msp, origin=(-300, 240))
    assert audit_gear_contours(doc, expected_count=2)["status"] == "pending_confirmation"


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("hub", [24, 30])
def test_adjacent_equal_wheels_do_not_create_a_fictitious_wheel_between_them(vertical, hub):
    doc = drawing()
    msp = doc.modelspace()
    for r in (0, 210, 420):
        point = (r, 120) if vertical else (120, r)
        last = section(msp, vertical=vertical, shaft=True, hub=hub, origin=point)
    report = audit_gear_contours(doc)
    assert report["status"] == "passed"
    assert report["detected"] == 3
    msp.delete_entity(last["rim"][0])
    bad = audit_gear_contours(doc)
    assert bad["status"] == "failed" and len(bad["issues"]) == 1
    assert bad["issues"][0]["start"][0 if vertical else 1] > 300


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("shaft", [False, True])
def test_material_hatch_must_have_actual_visible_boundary(vertical, shaft):
    doc = drawing()
    msp = doc.modelspace()
    section(msp, vertical=vertical, shaft=shaft)
    boundary = next(iter(msp.query("LWPOLYLINE")))
    lines = list(boundary.virtual_entities())
    msp.delete_entity(boundary)
    missing = audit_gear_contours(doc)
    assert missing["status"] == "failed", missing
    assert len(missing["issues"]) == len(lines)
    assert all(i["code"] == "GEAR_MATERIAL_CONTOUR_MISSING" for i in missing["issues"])
    for line in lines:
        start, end = line.dxf.start, line.dxf.end
        mid = start.lerp(end)
        msp.add_line(mid, start, dxfattribs={"layer": "粗实线"})
        msp.add_line(mid, end, dxfattribs={"layer": "OUTLINE"})
    assert audit_gear_contours(doc)["status"] == "passed"


def test_no_profiles_quick_result_does_not_depend_on_line_count():
    doc = drawing()
    msp = doc.modelspace()
    for i in range(200):
        msp.add_line((0, i), (30, i), dxfattribs={"layer": "CENTER" if i % 2 else "OUTLINE"})
    assert audit_gear_contours(doc)["status"] == "not_applicable"
    assert audit_gear_contours(doc, required=True)["status"] == "pending_confirmation"


@pytest.mark.parametrize("hatch", [False, True])
def test_symmetric_bolt_holes_have_midlines_not_pitch_lines(hatch):
    doc = drawing()
    msp = doc.modelspace()
    section(msp, flat=True, hatch=hatch, origin=(0, 0))
    for line in msp.query('LINE[layer=="CENTER"]'):
        if abs(line.dxf.start.y) == 75:
            # A hole axis bisects the opening, unlike a conventional pitch
            # line between the addendum and the deeper dedendum.
            line.translate(0, -0.25 if line.dxf.start.y > 0 else 0.25, 0)
    assert audit_gear_contours(doc)["status"] == "not_applicable"
    assert audit_gear_contours(doc, required=True)["status"] == "pending_confirmation"


def test_partial_shaft_and_chamfer_trigger_review_instead_of_blind_closure():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, shaft=True, origin=(0, 0))
    msp.delete_entity(next(e for e in msp.query("LINE") if e.dxf.end.x == 46))
    assert audit_gear_contours(doc)["status"] == "pending_confirmation"

    doc = drawing()
    msp = doc.modelspace()
    edge = section(msp)["bore"][0]
    start = edge.dxf.start
    edge.dxf.start = start + (0, 1, 0)
    msp.add_line(edge.dxf.start, start + (1, 0, 0), dxfattribs={"layer": "OUTLINE"})
    assert audit_gear_contours(doc)["status"] == "pending_confirmation"


def test_minsert_scales_and_rotates_each_wheel_independently():
    doc = drawing()
    block = doc.blocks.new("section")
    section(block, origin=(0, 0), shaft=True, hub=29)
    msp = doc.modelspace()
    msp.add_blockref("section", (210, 80), dxfattribs={
        "rotation": 90, "xscale": -0.5, "yscale": 0.75, "column_count": 3,
        "column_spacing": 170, "row_count": 2, "row_spacing": 200,
    })
    report = audit_gear_contours(doc, expected_count=6)
    assert report["status"] == "passed" and report["detected"] == 6
    assert {s["view"] for s in report["sections"]} == {"assembly"}


def test_explicit_center_linetype_on_layer_zero_is_recognized():
    doc = drawing()
    section(doc.modelspace())
    for entity in doc.modelspace().query('LINE[layer=="CENTER"]'):
        entity.dxf.layer = "0"
        entity.dxf.linetype = "CENTER"
    assert audit_gear_contours(doc)["status"] == "passed"


@pytest.mark.parametrize("vertical", [False, True])
def test_key_seat_cannot_stand_in_for_an_interrupted_shaft(vertical):
    doc = drawing()
    msp = doc.modelspace()
    section(msp, vertical=vertical, shaft=True, key=3, origin=(0, 0))
    expected = {(14, -24), (14, 24)} if vertical else {(-24, 14), (24, 14)}
    line = next(e for e in msp.query("LINE") if {tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]} == expected)
    msp.delete_entity(line)
    result = audit_gear_contours(doc)
    assert result["status"] == "failed"
    assert [i["code"] for i in result["issues"]] == ["GEAR_SHAFT_CONTOUR_MISSING"]


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("side", [-1, 1])
@pytest.mark.parametrize("flat", [True, False])
def test_loose_keyway_needs_a_visible_edge_between_both_bore_mouths(vertical, side, flat):
    doc = drawing()
    block = doc.blocks.new("keyed")
    section(block, origin=(0, 0), key=3, flat=flat)
    key = next(e for e in block.query('LINE[layer=="OUTLINE"]')
               if e.dxf.start.y == e.dxf.end.y == 14)
    block.delete_entity(key)
    # The intersection of the keyway side with the far bore is a chord,
    # not necessarily positioned exactly at the nominal bore radius.
    radius = (14**2 - 4**2)**0.5
    doc.modelspace().add_blockref("keyed", (118, 60), dxfattribs={
        "rotation": 90 if vertical else 0, "yscale": side,
    })
    def edge(a, b, layer="OUTLINE"):
        return block.add_line((a, radius), (b, radius), dxfattribs={"layer": layer})
    for wrong in (edge(-24, 24, "DIM"), edge(-40, 40)):
        result = audit_gear_contours(doc, required=True)
        assert result["status"] == "pending_confirmation", result
        assert result["detected"] == 1 and "键槽" in result["issues"][0]["message_zh"]
        block.delete_entity(wrong)
    edge(0, -24)
    half = edge(24, 0)
    assert audit_gear_contours(doc, required=True)["status"] == "passed"
    half.dxf.end = (1, radius)
    assert audit_gear_contours(doc, required=True)["status"] == "pending_confirmation"
    block.delete_entity(half)
    assert audit_gear_contours(doc, required=True)["status"] == "pending_confirmation"


@pytest.mark.parametrize("prop, value", [("invisible", 1), ("linetype", "DASHED")])
def test_per_entity_visibility_and_linetype(prop, value):
    doc = drawing()
    edge = section(doc.modelspace())["rim"][0]
    setattr(edge.dxf, prop, value)
    report = audit_gear_contours(doc)
    assert [i["code"] for i in report["issues"]] == ["GEAR_RIM_CONTOUR_MISSING"]


def _tooth_edges(msp, vertical, side):
    """Find the fixture's outward ends and tip by their geometry."""
    r = 0 if vertical else 1
    tip = []
    sides = []
    for line in msp.query('LINE[layer=="OUTLINE"]'):
        bounds = sorted(side*p[r] for p in (line.dxf.start, line.dxf.end))
        if bounds == [77, 77]:
            tip.append(line)
        if bounds == [72.5, 77]:
            sides.append(line)
    return tip[0], sides


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("shaft", [False, True])
@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_exposed_tip_and_return_must_be_continuous(vertical, shaft, flat, short, partial):
    doc = drawing()
    msp = doc.modelspace()
    section(msp, vertical=vertical, shaft=shaft, flat=flat, origin=(0, 0))
    tip, ends = _tooth_edges(msp, vertical, -1)
    edge = ends[-1] if short else tip
    if partial:
        first, last = edge.dxf.start, edge.dxf.end
        edge.dxf.end = first.lerp(last, 0.46)
        msp.add_line(last, first.lerp(last, 0.54), dxfattribs={"layer": "粗实线"})
    else:
        msp.delete_entity(edge)
    result = audit_gear_contours(doc)
    assert result["status"] == "failed"
    expected = "GEAR_TOOTH_END_CONTOUR_MISSING" if short else "GEAR_TIP_CONTOUR_MISSING"
    assert [i["code"] for i in result["issues"]] == [expected]


def test_confirmed_returns_locate_two_missing_tips():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, origin=(0, 0))
    for sign in (-1, 1):
        tip, _ = _tooth_edges(msp, False, sign)
        msp.delete_entity(tip)
    result = audit_gear_contours(doc)
    assert [i["code"] for i in result["issues"]] == ["GEAR_TIP_CONTOUR_MISSING"]*2


@pytest.mark.parametrize("vertical", [False, True])
@pytest.mark.parametrize("flat", [False, True])
def test_mating_gear_occlusion_and_an_exposed_defect(vertical, flat):
    doc = drawing()
    msp = doc.modelspace()
    section(msp, shaft=True, vertical=vertical, origin=(0, 0), flat=flat)
    tip, ends = _tooth_edges(msp, vertical, 1)
    msp.delete_entity(tip)
    # The front tip at 150 - 77 masks the rear return beyond radius 73.
    # The clearance from 72.5 to 73 is still visible on both faces.
    for edge in ends:
        x, y = tuple(edge.dxf.end)[:2]
        edge.dxf.end = (73, y) if vertical else (x, 73)
    section(msp, shaft=True, vertical=vertical, origin=(150, 0) if vertical else (0, 150), flat=flat)
    good = audit_gear_contours(doc, expected_count=2)
    assert good["status"] == "passed" and good["detected"] == 2
    free_tip, _ = _tooth_edges(msp, vertical, -1)
    msp.delete_entity(free_tip)
    bad = audit_gear_contours(doc, expected_count=2)
    assert [i["code"] for i in bad["issues"]] == ["GEAR_TIP_CONTOUR_MISSING"]


def test_mating_gear_only_occludes_overlapping_face_width():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, shaft=True, origin=(0, 0))
    tip, _ = _tooth_edges(msp, False, 1)
    msp.delete_entity(tip)
    pinion = doc.blocks.new("other")
    section(pinion, shaft=True, origin=(0, 0))
    msp.add_blockref("other", (0, 150), dxfattribs={"xscale": 0.5})
    for sign in (-1, 1):
        visible_tip = msp.add_line((sign*24, 77), (sign*12, 77), dxfattribs={"layer": "OUTLINE"})
    good = audit_gear_contours(doc, expected_count=2)
    assert good["status"] == "passed" and good["detected"] == 2
    msp.delete_entity(visible_tip)
    bad = audit_gear_contours(doc, expected_count=2)
    assert len(bad["issues"]) == 1
    assert bad["issues"][0]["start"] == [12, 77]
    assert bad["issues"][0]["end"] == [24, 77]


def test_chamfered_tip_requires_review_instead_of_squaring_off():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, origin=(0, 0))
    tip, ends = _tooth_edges(msp, False, 1)
    tip.dxf.start = (23, 77)
    ends[-1].dxf.end = (24, 76)
    msp.add_line((23, 77), (24, 76), dxfattribs={"layer": "OUTLINE"})
    report = audit_gear_contours(doc)
    assert report["status"] == "pending_confirmation"
    assert all(i["severity"] == "pending" for i in report["issues"])


def test_absent_tooth_band_on_part_has_no_occlusion_exception():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, origin=(0, 0))
    tip, ends = _tooth_edges(msp, False, 1)
    for line in (tip, *ends):
        msp.delete_entity(line)
    report = audit_gear_contours(doc)
    codes = [i["code"] for i in report["issues"]]
    assert codes.count("GEAR_TIP_CONTOUR_MISSING") == 1
    assert codes.count("GEAR_TOOTH_END_CONTOUR_MISSING") == 2


def test_unconfirmed_assembly_occlusion_needs_review_even_with_a_nearby_loose_gear():
    doc = drawing()
    msp = doc.modelspace()
    section(msp, shaft=True, origin=(0, 0))
    tip, ends = _tooth_edges(msp, False, 1)
    for line in (tip, *ends):
        msp.delete_entity(line)
    assert audit_gear_contours(doc)["status"] == "pending_confirmation"
    # The neighbouring part has no shaft evidence. Its pitch happens to
    # coincide, but that cannot certify that it is masking the assembly.
    section(msp, shaft=False, origin=(0, 150))
    assert audit_gear_contours(doc)["status"] == "pending_confirmation"
