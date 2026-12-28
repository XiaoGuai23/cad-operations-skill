"""The drawing brief must preserve section geometry or surface a specific missing input."""
from __future__ import annotations

from math import hypot

import ezdxf
import pytest

from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.geometry.dxf_writer import _emit_entity
from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm

BASE = "直齿圆柱齿轮，模数4，齿数41，齿宽60，轴孔Φ40H7"
WEB = "轮毂外径Φ68，轮毂宽68，轮缘内径Φ128，腹板厚16"
HOLES = "减重孔6×Φ14，分布圆直径Φ98，首孔角0°"
DIMS = dict(hub_diameter=68, hub_width=68, rim_inner_diameter=128, web_thickness=16)
DRILL = dict(web_hole_count=6, web_hole_diameter=14, web_hole_pcd=98, web_hole_angle_deg=0)


def compile_lines(*lines, **kwargs):
    fragments = [
        SourceFragment(id=f"src-{n}", locator=f"line {n}", media_type="text/markdown",
                       file="gear.md", text=line, confidence=1.0)
        for n, line in enumerate(lines, 1)
    ]
    return compile_spec_from_fragments(fragments, **kwargs)


def check_web(spec, extra):
    assert spec.validation.readiness == "fit_ready", spec.validation.preflight_message_zh
    assert spec.project.drawing_type == "part"
    p = spec.geometry.parameters
    proof = {row.name: row for row in spec.validation.parameter_provenance}
    for key, value in dict(face_width=60, bore_diameter=40, **DIMS, **extra).items():
        assert p[key] == pytest.approx(value)
        assert proof[key].origin == "user_specified"
        assert proof[key].value == pytest.approx(value)
    assert spec.geometry.entities
    return proof


def test_chinese_gear_keeps_the_rim_bore_distinct_from_the_shaft_bore():
    spec = compile_lines(BASE, WEB, HOLES)
    proof = check_web(spec, DRILL)
    assert proof["rim_inner_diameter"].source_id == "src-2"
    assert proof["web_hole_count"].source_id == "src-3"
    assert spec.geometry.parameters["iso_tolerance_zones"]["bore_diameter"] == "H7"
    dims = {d.param_key: d for d in spec.dimensions}
    assert dims["bore_diameter"].value == 40
    assert dims["bore_diameter"].tolerance_upper is not None
    assert dims["web_hole_diameter"].value == 14
    assert dims["web_hole_diameter"].source_id == "src-3"


def test_gear_confirmed_parameters_use_the_same_geometry_as_the_brief():
    text = compile_lines(BASE, WEB, HOLES)
    confirmed = compile_lines(BASE, confirmed_parameters={**DIMS, **DRILL})
    check_web(confirmed, DRILL)
    assert text.geometry.entities == confirmed.geometry.entities


def test_gear_follow_up_and_chinese_quantities_honor_confirmations():
    spec = compile_lines(
        BASE, "齿轮腹板式，轮毂Φ68×68，轮缘内径Φ124",
        supplemental_text="辐板厚16，均布六个直径14的减重孔，孔距圆98，起始角0°",
        confirmed_parameters={"rim_inner_diameter": 128},
    )
    proof = check_web(spec, DRILL)
    assert proof["web_thickness"].source_file == "user-supplement.md"
    assert proof["web_hole_count"].source_file == "user-supplement.md"
    assert proof["rim_inner_diameter"].source_file == "confirmed-parameters"


def test_gear_table_preserves_parameter_names_and_units():
    spec = compile_lines(
        BASE, "轮缘内径 | 128", "| 轮毂直径 (cm) | 轮毂宽 | 腹板厚 |",
        "|---|---|---|", "| 6.8 | 68 | 16 |", "无减重孔",
    )
    check_web(spec, {})


def test_english_gear_and_keyway_fields():
    spec = compile_lines(
        "Spur gear module 4, teeth 41, face width 60, bore diameter 40",
        "Hub diameter 68, hub width 68, rim inner diameter 128, web thickness 16",
        "keyway width 12, keyway depth 3.3",
    )
    check_web(spec, dict(keyway_width=12, keyway_depth=3.3))


@pytest.mark.parametrize(("line", "field"), [
    ("轮毂直径68，轮缘内径128，腹板厚16", "hub_width"),
    ("轮毂直径68，轮毂宽68，腹板厚16", "rim_inner_diameter"),
    ("腹板式齿轮", "web_thickness"),
    (WEB + "，减重孔6×Φ14", "web_hole_pcd"),
    (WEB + "，减重孔径14，分布圆98", "web_hole_count"),
    (WEB + "，键槽宽12", "keyway_depth"),
])
def test_incomplete_gear_never_falls_back_to_a_plain_disk(line, field):
    spec = compile_lines(BASE, line)
    assert spec.validation.readiness == "incomplete"
    assert field in spec.validation.preflight_message_zh
    assert not spec.geometry.entities


def test_hub_dimensions_cannot_supply_missing_bore_or_face_width():
    spec = compile_lines("齿轮，模数4，齿数41", WEB)
    assert spec.validation.readiness == "incomplete"
    assert {"bore_diameter", "face_width"}.isdisjoint(spec.geometry.parameters)
    assert all(k in spec.validation.preflight_message_zh for k in ("bore_diameter", "face_width"))
    assert not spec.geometry.entities


def test_conflicting_web_thickness_is_reported_and_resolvable():
    conflict = compile_lines(BASE, WEB, "腹板厚12")
    assert conflict.validation.readiness == "incomplete"
    assert "web_thickness" in conflict.validation.preflight_message_zh
    assert not conflict.geometry.entities
    spec = compile_lines(BASE, WEB, "腹板厚12", supplemental_text="腹板厚16")
    check_web(spec, {})


def test_fractional_count_is_not_rounded():
    spec = compile_lines(BASE, WEB, confirmed_parameters={**DRILL, "web_hole_count": 6.4})
    assert spec.validation.readiness == "incomplete"
    assert not spec.geometry.entities


def test_unconfirmed_hole_orientation_is_not_silently_approved():
    spec = compile_lines(BASE, WEB, "腹板上均布6×Φ14，分布圆直径98")
    assert spec.validation.readiness == "schematic_only"
    assert "web_hole_angle_deg" in spec.validation.unconfirmed_mating_params


@pytest.mark.parametrize("title", [
    "齿轮总装图", "双级减速器装配图", "Gear assembly", "齿轮副啮合图", "双级减速器装配", "齿轮装配",
])
def test_gear_assembly_never_returns_a_single_spur_gear(title):
    spec = compile_lines(title, BASE, WEB, HOLES)
    assert spec.project.drawing_type == "assembly"
    assert spec.validation.readiness == "incomplete"
    assert "轴" in spec.validation.preflight_message_zh
    assert not spec.geometry.entities


def test_legacy_disk_and_flange_compilation_stay_available():
    disk = compile_lines("直齿轮，模数3，齿数28")
    assert disk.validation.unconfirmed_mating_params == ["face_width", "bore_diameter"]
    assert disk.geometry.entities
    flange = compile_lines("法兰，外径160，内径40，厚度15，4×Φ12，分布圆120")
    assert flange.validation.readiness == "fit_ready"
    assert flange.geometry.parameters["part_family"] == "flange"
    assert "web_hole_count" not in flange.geometry.parameters


def test_gearbox_flange_keeps_the_flange_holes_and_their_bolt_circle():
    dims = "外径160，内径40，厚度15，4×Φ12，分布圆120"
    flange = compile_lines("齿轮箱法兰，" + dims)
    plain = compile_lines("法兰，" + dims)
    assert flange.validation.readiness == "fit_ready"
    assert flange.geometry.parameters == plain.geometry.parameters
    assert flange.geometry.entities == plain.geometry.entities


@pytest.mark.parametrize(("title", "expected"), [
    ("齿轮箱端盖零件图", "bearing-cap"), ("齿轮泵端盖", "bearing-cap"),
    ("齿轮箱传动轴", "shaft steps"), ("齿轮传动轴", "shaft steps"),
    ("齿轮箱传动轴，配套的齿轮模数4，齿数41", "shaft steps"),
    ("齿轮轴，配套模数4，齿数41", "shaft steps"), ("齿轮轴承座", "compound-plate"),
    ("gearbox housing", "compound-plate"), ("gear pump shaft", "shaft steps"),
    ("Spur gear shaft, module 4, teeth 41", "shaft steps"),
])
def test_gear_related_components_are_not_standalone_gears(title, expected):
    spec = compile_lines(title)
    assert expected in " ".join(spec.validation.missing)
    assert spec.geometry.parameters.get("part_family") not in {"spur-gear", "gear-section", "gear-assembly"}


@pytest.mark.parametrize("title", ["齿轮箱总装图", "齿轮箱装配", "双级减速器装配图", "Gearbox assembly"])
def test_gearbox_assembly_cue_works_without_any_gear_dimensions(title):
    spec = compile_lines(title)
    assert spec.project.drawing_type == "assembly"
    assert spec.geometry.parameters["part_family"] == "gear-assembly"


@pytest.mark.parametrize("title", ["齿轮箱内低速大齿轮", "齿轮箱低速大轮", "齿轮泵中的主动齿轮", "齿轮轴孔Φ40", ""])
def test_gearbox_context_keeps_a_real_gear_or_strong_dimension_evidence(title):
    spec = compile_lines(title + "，模数4，齿数41，齿宽60，轴孔Φ40", WEB)
    check_web(spec, {})


@pytest.mark.parametrize("body", ["m=4，z=41，齿宽60，轴孔40", "Spur gear shaft bore 40, module 4, teeth 41, face width 60"])
def test_compact_gear_dimensions_and_english_shaft_bore(body):
    spec = compile_lines(body, WEB)
    check_web(spec, {})


def test_confirmed_gear_dimensions_do_not_reclassify_a_shaft():
    dims = {"module_mm": 4, "teeth": 41, "face_width_mm": 60, "bore_diameter_mm": 40}
    assert compile_lines("待补参数", confirmed_parameters=dims).geometry.parameters["part_family"] == "spur-gear"
    shaft = compile_lines("齿轮轴", confirmed_parameters=dims)
    assert "shaft steps" in " ".join(shaft.validation.missing)
    assert not shaft.geometry.entities


@pytest.mark.parametrize("kind", ["斜齿圆柱齿轮", "变位齿轮", "齿轮，法向模数4", "Helical gear", "profile-shifted gear"])
def test_special_gears_do_not_use_the_spur_diameter_formula(kind):
    spec = compile_lines(kind, "模数4，齿数41，齿宽60，轴孔40", WEB)
    assert spec.validation.readiness == "incomplete"
    assert all(k in spec.validation.preflight_message_zh for k in ("tip_diameter", "pitch_diameter", "root_diameter"))
    assert not spec.geometry.entities
    assert not any(p.origin == "derived" for p in spec.validation.parameter_provenance)


def test_explicit_diameters_override_normal_module_and_preserve_source():
    spec = compile_lines(
        "斜齿圆柱齿轮，法向模数4，齿数41，齿宽60，轴孔40",
        "齿顶圆直径Φ175.5，分度圆直径Φ167.5，齿根圆直径Φ157.5", WEB, HOLES,
    )
    proof = check_web(spec, DRILL)
    p = spec.geometry.parameters
    assert p["part_family"] == "gear-section"
    for name, value in {"tip_diameter": 175.5, "pitch_diameter": 167.5, "root_diameter": 157.5}.items():
        assert p[name + "_mm"] == value
        assert proof[name].origin == "user_specified"
        assert proof[name].source_id == "src-2"
        assert proof[name].formula is None


def test_explicit_dimensions_can_define_the_view_without_inventing_module_or_teeth():
    spec = compile_lines(
        "齿轮，齿宽60，轴孔40", WEB, part_family="gear-section",
        confirmed_parameters={"tip_diameter_mm": 172, "pitch_diameter_mm": 164, "root_diameter_mm": 154},
    )
    proof = check_web(spec, {})
    assert not {"module_mm", "teeth"} & proof.keys()
    assert proof["root_diameter"].source_file == "confirmed-parameters"


def test_supplemental_circle_diameters_complete_a_helical_gear():
    spec = compile_lines(
        "低速斜齿轮 齿宽60 轴孔40 齿顶圆172", WEB, supplemental_text="分度圆164，齿根圆154",
    )
    proof = check_web(spec, {})
    assert proof["pitch_diameter"].source_file == "user-supplement.md"


def test_a_contradictory_supplied_diameter_does_not_get_overwritten():
    spec = compile_lines(BASE, WEB, "齿顶圆直径Φ180")
    assert spec.validation.readiness == "incomplete"
    assert "tip_diameter" in spec.validation.preflight_message_zh
    assert not spec.geometry.entities


@pytest.mark.parametrize("instruction", [
    "按减速器总装图单独画低速大齿轮零件图", "根据总装图，画低速齿轮零件图", "按总装图 画低速齿轮零件图",
    "根据齿轮箱装配图, 绘制低速大齿轮零件图",
])
def test_part_from_an_assembly_reference_stays_a_part(instruction):
    spec = compile_lines(instruction, BASE, WEB, HOLES)
    check_web(spec, DRILL)


@pytest.mark.parametrize("description", ["无减重孔，无键槽", "不带腹板，不开键槽", "螺旋角β=0°，变位系数0"])
def test_explicitly_absent_features_do_not_require_invented_geometry(description):
    spec = compile_lines(BASE, description)
    assert spec.validation.readiness == "fit_ready"
    assert "web_thickness" not in spec.geometry.parameters


def test_rim_thickness_is_not_the_gear_face_width():
    spec = compile_lines("齿轮模数4，齿数41，轴孔40，轮缘厚13")
    assert spec.validation.readiness == "incomplete"
    assert "face_width" in spec.validation.preflight_message_zh
    assert "rim_inner_diameter" in spec.validation.preflight_message_zh


@pytest.mark.parametrize("description", ["6-8×Φ14", "6×Φ14或Φ12", "6或8个直径14的均布通孔"])
def test_ambiguous_web_holes_are_not_silently_resolved(description):
    spec = compile_lines(BASE, WEB, f"腹板孔{description}，分布圆直径98，首孔角0°")
    assert spec.validation.readiness == "incomplete"
    assert not spec.geometry.entities


@pytest.mark.parametrize(("axis", "expected"), [("X轴正向", 270), ("Y轴正向", 0), ("X轴负向", 90)])
def test_first_hole_direction_is_measured_from_the_upper_half_of_the_cut(axis, expected):
    spec = compile_lines(BASE, WEB, f"腹板孔6×Φ14，均布圆直径98，首孔位于端视图{axis}")
    check_web(spec, {**DRILL, "web_hole_angle_deg": expected})
    centers = [e.center for e in spec.geometry.entities if e.kind == "circular" and e.radius == 7]
    assert centers[0] == pytest.approx({270: (49, 0), 0: (0, 49), 90: (-49, 0)}[expected])


def test_english_known_circle_dimensions():
    spec = compile_lines("Gear tip diameter 172, pitch diameter 164, root diameter 154, face width 60, bore diameter 40")
    assert spec.validation.readiness == "fit_ready"
    assert spec.geometry.parameters["part_family"] == "gear-section"


def test_hole_quantity_can_precede_a_separate_diameter_callout():
    spec = compile_lines(BASE, WEB, "均布六个减重孔，孔径Φ14，分布圆98，首孔角0°")
    check_web(spec, DRILL)


@pytest.mark.parametrize("description", [
    "不带腹板", "不设轮毂", "无键槽，键槽宽12，键槽深3.3", "无减重孔，" + HOLES,
])
def test_excluded_features_cannot_coexist_with_positive_dimensions(description):
    spec = compile_lines(BASE, WEB, description)
    assert spec.validation.conflicts
    assert spec.validation.readiness == "incomplete"
    assert not spec.geometry.entities


def test_no_web_holes_does_not_exclude_the_web_itself():
    check_web(compile_lines(BASE, WEB, "无腹板孔"), {})


@pytest.mark.parametrize("header", [
    "| 齿顶圆 | 分度圆 | 齿根圆 |",
    "| Tip diameter | Pitch diameter | Root diameter |",
    "| tip_diameter_mm | pitch_diameter_mm | root_diameter_mm |",
])
def test_measured_circle_diameters_can_be_read_from_a_separate_table(header):
    spec = compile_lines("斜齿轮，轴孔40，齿宽60", header, "|---|---|---|", "|172|164|154|")
    assert spec.validation.readiness == "fit_ready"
    assert spec.geometry.parameters["part_family"] == "gear-section"
    assert spec.geometry.parameters["pitch_diameter_mm"] == 164


def keyed_end_view(*, hub=68, hole_diameter=10, measured=False, disk=False, module=4, teeth=41):
    dims = {} if disk else {**DIMS, "hub_diameter": hub, **DRILL, "web_hole_diameter": hole_diameter}
    standard = f"直齿圆柱齿轮，模数{module}，齿数{teeth}，齿宽60，轴孔Φ40H7"
    spec = compile_lines(
        "斜齿轮，齿顶圆172，分度圆164，齿根圆154，齿宽60，轴孔40" if measured else standard,
        "键槽宽12，键槽深3.3", confirmed_parameters=dims,
    )
    assert spec.validation.readiness == "fit_ready"
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    msp = doc.modelspace()
    view = "left" if spec.geometry.parameters["section_axis"] == "horizontal" else "top"
    for index in spec.geometry.view_entity_indices[view]:
        _emit_entity(msp, spec.geometry.entities[index])
    for item in msp:
        item.scale_uniform(0.5)
        item.translate(175, 110, 0)
    return spec.model_dump(mode="json"), doc


def key_audit(spec, doc):
    return audit_mechanical_dfm(
        dxf_path=doc, spec_dict=spec, view_scale="1:2", ignore_concentric_steps=True,
        view_by_handle={e.dxf.handle: ("end", 0.5) for e in doc.modelspace()},
    )


@pytest.mark.parametrize(("measured", "disk"), [(False, False), (True, False), (False, True)])
def test_dfm_keyway_in_a_gear_is_inside_its_hub_or_root(measured, disk):
    spec, doc = keyed_end_view(measured=measured, disk=disk)
    report = key_audit(spec, doc)
    assert report["issues"] == []
    assert report["remediation_patches"] == []
    assert audit_mechanical_dfm(spec_dict=spec, ignore_concentric_steps=True)["issues"] == []


@pytest.mark.parametrize("from_spec", [False, True])
@pytest.mark.parametrize("disk", [False, True])
def test_dfm_thin_keyway_uses_actual_outer_corner_not_the_bore_arc(from_spec, disk):
    spec, doc = keyed_end_view(disk=True, module=2, teeth=28) if disk else keyed_end_view(hub=50)
    radius = 25.5 if disk else 25.0
    report = audit_mechanical_dfm(spec_dict=spec, ignore_concentric_steps=True) if from_spec else key_audit(spec, doc)
    thin = [i for i in report["issues"] if i["code"] == "DFM_THIN_WALL_RISK"]
    assert len(thin) == 1
    assert thin[0]["wall_mm"] == pytest.approx(radius - hypot(23.3, 6), abs=0.001)
    if not from_spec:
        outer = next(c for c in doc.modelspace().query("CIRCLE") if c.dxf.radius == radius / 2)
        assert thin[0]["handles"] == [outer.dxf.handle]
    assert "键槽" in thin[0]["message_zh"]
    assert not any(p.get("suggested_radius_delta_mm", 0) < 0 for p in report["remediation_patches"])


def test_dfm_real_web_hole_to_hub_clearance_is_still_checked():
    spec, doc = keyed_end_view(hole_diameter=28)
    report = key_audit(spec, doc)
    hub = next(c for c in doc.modelspace().query("CIRCLE") if c.dxf.radius == 17)
    thin = [i for i in report["issues"] if i["code"] == "DFM_THIN_WALL_RISK"]
    assert len([i for i in thin if hub.dxf.handle in i["handles"]]) == 6
    assert all(i["wall_mm"] == pytest.approx(1) for i in thin)


@pytest.mark.parametrize("mismatch", ["family", "keyway", "bore", "root", "other_edge"])
def test_dfm_does_not_ignore_unmatched_or_unrelated_contours(mismatch):
    spec, doc = keyed_end_view()
    p = spec["geometry"]["parameters"]
    if mismatch == "family":
        p["part_family"] = "flange"
    elif mismatch == "keyway":
        p["keyway_depth_mm"] = 4
    elif mismatch == "bore":
        p["bore_diameter_mm"] = 42
    elif mismatch == "root":
        p["root_diameter_mm"] = 150
    else:
        doc.modelspace().add_line((182, 110), (204, 110), dxfattribs={"layer": "OUTLINE"})
    assert any(i["code"] == "DFM_THIN_WALL_RISK" for i in key_audit(spec, doc)["issues"])
