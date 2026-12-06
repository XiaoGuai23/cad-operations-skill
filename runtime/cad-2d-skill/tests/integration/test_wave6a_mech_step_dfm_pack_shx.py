"""Wave 6A integration regression suite:
- R7-P1-1: CJK SHX BigFont full-chain pairing (`dxf_writer`, `annotations`, `style_map`, `checks`)
  and enterprise pack `"project-default"` font placeholder resolution;
- R7-P1-2: ISO 10303-42 `FACE_SURFACE(..., .F.)` outward normal preservation and scoped
  `CONVERSION_BASED_UNIT` INCH conversion without false `LENGTH_MEASURE(25.4)` scaling;
- R7-P1-3: Compound NL assembly change prompts (`"mm"` + fastener count) and empty `change_prompt`
  `decision_options` parameter-update round-trips;
- R7-P1-4 + R6-P1-2 + R6-P1-3: Exact point-to-ellipse DFM wall clearance, tightened `is_bolt_cbore_step`
  exemption, title-block scale anti-hijack (taper/slope/detail), and repeated-count counterbore compilation;
- Track-A & R6 P2 items: ISO 286 `280M6` special value & `K9..K18`/`A8` bounds, `e=10mm` countersignature bar
  non-negative X coordinates, HLR half-section `CENTER` axis line, `BoxBoss3D` narrow-rib exact clearance,
  eccentric gasket bore 3D mate detection, `dimclrd`+`dimdec` conflict checks, GD&T font probe accuracy,
  and flipped stepped-shaft extension line attachment.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re

import ezdxf
import numpy as np
import pytest

from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.fonts import FontFace, FontInventory, FontPolicy, ResolvedFont, ResolvedFontRun
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.geometry.entities import LineEntity
from cad_skill_core.inspection.checks import inspect_drawing
from cad_skill_core.inspection.repair import _apply_dimension_adjustment
from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm, solve_single_zone_um
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.modeling3d.assembly_mates import (
    FLANGE_JOINT_MATE_SPEC,
    _audit_part_mesh_topology,
    _check_parts_no_3d_interpenetration,
    _evaluate_mates_on_format_parts,
    propagate_generalized_assembly_change,
)
from cad_skill_core.modeling3d.exporters import (
    export_assembly_glb,
    export_assembly_step,
    read_assembly_glb_parts,
    read_assembly_step_parts,
)
from cad_skill_core.modeling3d.hlr_projector import slice_mesh_section_front
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, BoxBoss3D, CompoundSolid3D, Flange3D
from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts, run_task
from cad_skill_core.schema.io import save_spec
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.enterprise_pack import apply_enterprise_pack_to_dxf, create_enterprise_pack
from cad_skill_core.standards.profile import load_standard, resolve_standard_profile_path


def _compile_text(text: str) -> DrawingSpec:
    frag = SourceFragment(
        id="brief-1",
        file="brief.md",
        locator="line 1",
        media_type="text/markdown",
        text=text,
        confidence=1.0,
    )
    return compile_spec_from_fragments([frag])


def test_r7_p1_1_shx_bigfont_full_chain_and_enterprise_pack_project_default(tmp_path: Path) -> None:
    std = load_standard(resolve_standard_profile_path("gb-mechanical"))
    spec = _compile_text("法兰盘：外径120，内孔50，盘厚20，分布圆90，安装孔 4×Φ12，材料 45钢")
    shx_font = ResolvedFont(
        primary="gbcbig.shx",
        fallbacks=("gbenor.shx",),
        missing_characters=(),
        requires_render_verification=False,
        resolved_runs=(ResolvedFontRun(start=0, end=3, text="法兰盘", font="gbcbig.shx", script="cjk"),),
    )
    fonts = {"TEXT": shx_font, "DIM": shx_font}
    plan = plan_layout(spec, std)

    raw_dxf = tmp_path / "raw_shx.dxf"
    out_dxf = tmp_path / "out_shx.dxf"
    write_dxf(spec, std, fonts, raw_dxf)
    doc_raw = ezdxf.readfile(raw_dxf)
    for sname in ("normal", "title", "DIM"):
        st_r = doc_raw.styles.get(sname)
        assert st_r.dxf.font == "gbenor.shx"
        assert st_r.dxf.bigfont == "gbcbig.shx"

    doc_ann = ezdxf.readfile(raw_dxf)
    plan = apply_annotations(doc_ann, plan, spec, standard=std, fonts=fonts)
    doc_ann.saveas(out_dxf)
    rep = inspect_drawing(spec, out_dxf, plan, std, fonts)
    style_errs = [i for i in rep.issues if i.code == "STANDARD_TEXT_STYLE"]
    assert rep.passed is True, rep.issues
    assert style_errs == []

    # Unpaired CJK BigFont placed directly into `STYLE.dxf.font` must be caught by `inspect_drawing`
    bad_dxf = tmp_path / "unpaired_bigfont.dxf"
    doc_bad = ezdxf.readfile(out_dxf)
    doc_bad.styles.get("normal").dxf.font = "gbcbig.shx"
    doc_bad.styles.get("normal").dxf.bigfont = ""
    doc_bad.saveas(bad_dxf)
    rep_bad = inspect_drawing(spec, bad_dxf, plan, std, fonts)
    assert not rep_bad.passed
    assert any(i.code == "STANDARD_TEXT_STYLE" for i in rep_bad.issues)

    # Default enterprise pack must resolve `"project-default"` to a real engineering font
    pack_zip = tmp_path / "demo.cad-pack.zip"
    create_enterprise_pack(pack_zip, pack_id="demo-pack", organization_name="一院")
    stamped = tmp_path / "stamped.dxf"
    apply_enterprise_pack_to_dxf(out_dxf, pack_zip, output_dxf=stamped)
    doc_st = ezdxf.readfile(stamped)
    ent_st = doc_st.styles.get("ENT_STD_TEXT")
    assert ent_st.dxf.font != "project-default"
    assert ent_st.dxf.font == "gbenor.shx"
    assert ent_st.dxf.bigfont == "gbcbig.shx"


def test_r7_p1_2_step_same_sense_false_interpenetration_and_254_unit_scope(tmp_path: Path) -> None:
    p = tmp_path / "pair.step"
    box = build_solid_mesh(Box3D(kind="box", width=20, depth=20, height=10, source_id="b"))
    box_up = replace(box, vertices=box.vertices + np.array([[0.0, 0.0, 5.0]]))
    export_assembly_step([("lower", box), ("upper", box_up)], p)
    step_txt = p.read_text(encoding="ascii")

    # 2a: Millimeter STEP containing standalone LENGTH_MEASURE(25.4) entity must NOT be scaled 25.4x
    p_mm = tmp_path / "mm_with_254.step"
    p_mm.write_text(
        step_txt.replace("ENDSEC;\nEND-ISO", "#999999=LENGTH_MEASURE(25.4);\nENDSEC;\nEND-ISO"),
        encoding="ascii",
    )
    parts_mm = read_assembly_step_parts(p_mm)
    max_x = float(parts_mm["lower"][0][:, :, 0].max())
    assert max_x == pytest.approx(10.0, abs=1e-4)

    # 2b: ISO 10303-42 bottom faces with PLANE +Z and FACE_SURFACE(..., .F.) preserve outward -Z normal
    dir_ids = re.findall(r"#(\d+)\s*=\s*DIRECTION\('',\(-?0\.000000,-?0\.000000,-1\.000000\)\);", step_txt)
    assert len(dir_ids) >= 2
    s2 = step_txt
    for d_id in dir_ids:
        ax_m = re.search(rf"#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\('',#\d+,#{d_id},#\d+\);", s2)
        assert ax_m is not None
        pl_m = re.search(rf"#(\d+)\s*=\s*PLANE\('',#{ax_m.group(1)}\);", s2)
        assert pl_m is not None
        s2 = re.sub(
            rf"#({d_id})\s*=\s*DIRECTION\('',\(-?0\.000000,-?0\.000000,-1\.000000\)\);",
            r"#\1 = DIRECTION('',(0.000000,0.000000,1.000000));",
            s2,
        )
        s2 = re.sub(rf"(FACE_SURFACE\('',\([^)]+\),#{pl_m.group(1)},)\.T\.(\))", r"\1.F.\2", s2)
    p.write_text(s2, encoding="ascii")
    parts = read_assembly_step_parts(p)
    ip_res = _check_parts_no_3d_interpenetration(parts)
    assert ip_res["passed"] is False
    assert len(ip_res["collisions"]) == 1
    assert ip_res["max_penetration_mm"] == pytest.approx(5.0, abs=0.05)


def test_r7_p1_3_assembly_compound_prompt_and_empty_prompt_decision_option(tmp_path: Path) -> None:
    r1 = propagate_generalized_assembly_change(
        tmp_path / "chg1",
        assembly_family="flange_bolted_joint",
        change_prompt="法兰厚度改为 22 mm 并将螺栓数改为 12 个",
    )
    bom_chk = r1["verification"]["bom_and_quantity_intent_check"]
    assert r1["status"] == "passed", r1["failure_reasons"]
    assert bom_chk["passed"] is True
    assert bom_chk["expected_quantity"] == 12
    assert r1["config"]["flange_thickness"] == pytest.approx(22.0)
    assert r1["config"]["bolt_count"] == 12

    opt0 = r1["engineer_confirmation_required"][0]["decision_options"][0]
    r_confirm = propagate_generalized_assembly_change(
        tmp_path / "chg1_confirm",
        assembly_family="flange_bolted_joint",
        baseline_config=r1["config"],
        change_prompt="",
        parameter_updates=opt0["parameter_updates"],
    )
    assert r_confirm["status"] == "passed", r_confirm["failure_reasons"]


def test_r7_p1_4_and_r6_dfm_oval_flange_cbore_step_and_scale_anti_hijack(tmp_path: Path) -> None:
    # 4a: Oval flange (ak=50, bk=30) with ⌀8 hole at (35, 0) -> exact 11.0 mm wall -> passed
    p_oval = tmp_path / "oval_flange.dxf"
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_ellipse(center=(0, 0, 0), major_axis=(50, 0, 0), ratio=0.6, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((35, 0), radius=4.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(p_oval)
    rep_oval = audit_mechanical_dfm(dxf_path=p_oval, min_wall_thickness_mm=2.0)
    assert rep_oval["status"] == "passed", rep_oval["issues"]
    assert rep_oval["issues"] == []

    # True oval flange breach at (47, 0) r=4 -> -1.0 mm breach -> failed
    p_oval_bad = tmp_path / "oval_flange_breach.dxf"
    doc_ob = ezdxf.new("R2010")
    doc_ob.units = 4
    msp_ob = doc_ob.modelspace()
    msp_ob.add_ellipse(center=(0, 0, 0), major_axis=(50, 0, 0), ratio=0.6, dxfattribs={"layer": "OUTLINE"})
    msp_ob.add_circle((47, 0), radius=4.0, dxfattribs={"layer": "OUTLINE"})
    doc_ob.saveas(p_oval_bad)
    rep_oval_bad = audit_mechanical_dfm(dxf_path=p_oval_bad, min_wall_thickness_mm=2.0)
    assert rep_oval_bad["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] <= 0.0 for i in rep_oval_bad["issues"])

    # 4b: Base plate with 0.6 mm ultra-thin hollow boss (OD 30, ID 28.8) -> must fail DFM
    p_boss = tmp_path / "thin_boss.dxf"
    doc2 = ezdxf.new("R2010")
    doc2.units = 4
    msp2 = doc2.modelspace()
    msp2.add_lwpolyline([(-60, -60), (60, -60), (60, 60), (-60, 60)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp2.add_circle((0, 0), radius=15.0, dxfattribs={"layer": "OUTLINE"})
    msp2.add_circle((0, 0), radius=14.4, dxfattribs={"layer": "OUTLINE"})
    doc2.saveas(p_boss)
    rep_boss = audit_mechanical_dfm(dxf_path=p_boss, min_wall_thickness_mm=2.0)
    assert rep_boss["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 0.6) < 1e-2 for i in rep_boss["issues"])

    # Outer contour only 0.5 mm from counterbore OD (r_out=9.0 inside [-9.5, 9.5] lug) -> must fail DFM
    p_edge_cb = tmp_path / "edge_cbore_05mm.dxf"
    doc_ecb = ezdxf.new("R2010")
    doc_ecb.units = 4
    msp_ecb = doc_ecb.modelspace()
    msp_ecb.add_lwpolyline([(-9.5, -20.0), (9.5, -20.0), (9.5, 20.0), (-9.5, 20.0)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp_ecb.add_circle((0, 0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    msp_ecb.add_circle((0, 0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    doc_ecb.saveas(p_edge_cb)
    rep_ecb = audit_mechanical_dfm(dxf_path=p_edge_cb, min_wall_thickness_mm=2.0)
    assert rep_ecb["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 0.5) < 1e-2 for i in rep_ecb["issues"])

    # Wave 3A-1a & 1b: Hollow stepped shaft (min real wall 6 mm) passes, while compound-plate 0.5 mm cbore lip is flagged
    spec_shaft = _compile_text("阶梯轴零件图：轴段1 Φ24×40，轴段2 Φ26×50，轴段3 Φ40×60，中心通孔 Φ12，材料 45钢")
    task_shaft = tmp_path / "task_hollow_shaft"
    (task_shaft / "input").mkdir(parents=True)
    save_spec(spec_shaft, task_shaft / "input" / "drawing-spec.json")
    rep_shaft = run_task(task_shaft, PipelineOptions())
    aud_shaft = json.loads(rep_shaft.audit_path.read_text(encoding="utf-8"))
    assert aud_shaft["dfm_audit"]["issues"] == []

    spec_thin_shaft = _compile_text("阶梯轴零件图：轴段1 Φ15×40，轴段2 Φ30×50，中心通孔 Φ12，材料 45钢")
    task_thin_shaft = tmp_path / "task_thin_hollow_shaft"
    (task_thin_shaft / "input").mkdir(parents=True)
    save_spec(spec_thin_shaft, task_thin_shaft / "input" / "drawing-spec.json")
    rep_thin_shaft = run_task(task_thin_shaft, PipelineOptions())
    aud_thin_shaft = json.loads(rep_thin_shaft.audit_path.read_text(encoding="utf-8"))
    assert aud_thin_shaft["dfm_audit"]["status"] == "failed"
    assert any(
        i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 1.5) < 1e-2
        for i in aud_thin_shaft["dfm_audit"]["issues"]
    )

    spec_cp = _compile_text("轴承座底板：底板长160，底板宽100，底板厚20，安装孔 4×Φ12，沉孔Φ13深6，材料 HT200")
    task_cp = tmp_path / "task_thin_cbore"
    (task_cp / "input").mkdir(parents=True)
    save_spec(spec_cp, task_cp / "input" / "drawing-spec.json")
    rep_cp = run_task(task_cp, PipelineOptions())
    aud_cp = json.loads(rep_cp.audit_path.read_text(encoding="utf-8"))
    assert aud_cp["dfm_audit"]["status"] == "failed"
    assert any(
        i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 0.5) < 1e-2
        for i in aud_cp["dfm_audit"]["issues"]
    )

    # Wave 3A-2a & 2b: Titleblock 1:1 scale must not be hijacked by taper "1:10", slope "1:5", or detail "2:1"
    p_taper = tmp_path / "thin_wall_with_taper_1_10.dxf"
    doc_t = ezdxf.new("R2018", setup=True)
    doc_t.units = 4
    msp_t = doc_t.modelspace()
    msp_t.add_circle((50.0, 50.0), 20.0, dxfattribs={"layer": "OUTLINE"})
    msp_t.add_circle((50.0, 50.0), 19.2, dxfattribs={"layer": "OUTLINE"})  # 0.8 mm thin wall
    msp_t.add_text("比例", dxfattribs={"layer": "TITLE"}).set_placement((150.0, 15.0))
    msp_t.add_text("1:1", dxfattribs={"layer": "TITLE"}).set_placement((165.0, 15.0))
    msp_t.add_text("1:10", dxfattribs={"layer": "DIM"}).set_placement((80.0, 60.0))
    msp_t.add_text("锥度 1:10", dxfattribs={"layer": "TEXT"}).set_placement((80.0, 70.0))
    msp_t.add_text("斜度 1:5", dxfattribs={"layer": "TEXT"}).set_placement((80.0, 80.0))
    doc_t.saveas(p_taper)
    res_taper = audit_mechanical_dfm(dxf_path=p_taper)
    assert res_taper["view_scale"] == pytest.approx(1.0)
    assert res_taper["status"] == "failed"

    p_det = tmp_path / "healthy_wall_with_detail_2_1.dxf"
    doc_d = ezdxf.new("R2018", setup=True)
    doc_d.units = 4
    msp_d = doc_d.modelspace()
    msp_d.add_circle((50.0, 50.0), 20.0, dxfattribs={"layer": "OUTLINE"})
    msp_d.add_circle((50.0, 50.0), 17.0, dxfattribs={"layer": "OUTLINE"})  # 3.0 mm healthy wall
    msp_d.add_text("I局部放大 比例 2:1", dxfattribs={"layer": "TEXT"}).set_placement((90.0, 90.0))
    msp_d.add_text("局部放大 A (2:1)", dxfattribs={"layer": "TEXT"}).set_placement((90.0, 100.0))
    msp_d.add_text("比例 1:1", dxfattribs={"layer": "TITLE"}).set_placement((165.0, 15.0))
    doc_d.saveas(p_det)
    res_det = audit_mechanical_dfm(dxf_path=p_det)
    assert res_det["view_scale"] == pytest.approx(1.0)
    assert res_det["status"] == "passed"


def test_r6_p1_3_and_track_a_p2_iso286_pack_coords_hlr_gasket_dimdec_gdt_and_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Repeated hole count on counterbore ("安装孔 4×Φ12，沉孔 4×Φ18深6") compiles cleanly without conflict
    comp = _compile_text("轴承座：底板长160，底板宽100，总高90，轴承孔Φ40H7，安装孔 4×Φ12，沉孔 4×Φ18深6，材料 HT250")
    assert comp.validation.conflicts == []
    assert comp.geometry.parameters["hole_count"] == 4
    assert comp.geometry.parameters["hole_diameter_mm"] == pytest.approx(12.0)
    assert comp.geometry.parameters["counterbore_diameter_mm"] == pytest.approx(18.0)
    assert comp.geometry.parameters["counterbore_depth_mm"] == pytest.approx(6.0)

    # 2. ISO 286-2 Table 14 special case 280 M6 (-9 / -41 um) & undefined K9..K18 / A8 / B7 rejection
    m6_280 = solve_single_zone_um(280.0, "M6")
    assert (m6_280["upper_um"], m6_280["lower_um"]) == (-9.0, -41.0)
    assert (m6_280["upper_mm"], m6_280["lower_mm"]) == (-0.009, -0.041)
    for bad_nom, bad_zone in (
        (50.0, "K9"),
        (50.0, "K12"),
        (600.0, "K9"),
        (50.0, "A8"),
        (50.0, "a8"),
        (50.0, "A14"),
        (0.8, "A9"),
        (50.0, "B7"),
    ):
        with pytest.raises(ValueError):
            solve_single_zone_um(bad_nom, bad_zone)

    # 3. Enterprise pack countersignature bar on e=10 mm A3 sheet stays >= 0.0 mm and is idempotent
    pack = tmp_path / "p.cad-pack.zip"
    create_enterprise_pack(pack, pack_id="p1", organization_name="一院")
    src1 = tmp_path / "a3_e10.dxf"
    d1 = ezdxf.new("R2010")
    d1.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    d1.modelspace().add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True)
    d1.saveas(src1)
    out1 = tmp_path / "out1.dxf"
    res_p1 = apply_enterprise_pack_to_dxf(src1, pack, output_dxf=out1)
    assert res_p1["countersign_x_span"] == [0.0, 10.0]
    d1_out = ezdxf.readfile(out1)
    min_poly_x = min(pt[0] for e in d1_out.modelspace().query("LWPOLYLINE") for pt in e.get_points("xy"))
    assert min_poly_x >= 0.0
    cnt_first = len([e for e in d1_out.modelspace() if e.is_alive])
    apply_enterprise_pack_to_dxf(out1, pack, output_dxf=out1)
    assert len([e for e in ezdxf.readfile(out1).modelspace() if e.is_alive]) == cnt_first

    # 4. HLR half-section symmetry dividing line is emitted on CENTER layer, never on OUTLINE
    flange = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=200,
            bore_diameter=80,
            bolt_circle_diameter=160,
            hole_diameter=18,
            hole_count=4,
            thickness=20,
            hub_diameter=None,
            hub_height=0,
            source_id="fl",
        )
    )
    half_ents = slice_mesh_section_front(flange, source_id="fl", half_section=True)
    xc_local = 100.0
    center_axis_lines = [
        e
        for e in half_ents
        if isinstance(e, LineEntity)
        and e.layer == "CENTER"
        and abs(e.start[0] - xc_local) < 0.05
        and abs(e.end[0] - xc_local) < 0.05
    ]
    outline_axis_lines = [
        e
        for e in half_ents
        if isinstance(e, LineEntity)
        and e.layer == "OUTLINE"
        and abs(e.start[0] - xc_local) < 0.05
        and abs(e.end[0] - xc_local) < 0.05
    ]
    assert len(center_axis_lines) == 1
    assert outline_axis_lines == []

    # 5. Narrow stiffening rib BoxBoss3D does not falsely reject valid mounting through-holes via circumcircle
    rib_mesh = build_solid_mesh(
        CompoundSolid3D(
            kind="compound_3d",
            base_shape="box",
            width=160.0,
            depth=100.0,
            base_height=16.0,
            bosses=[BoxBoss3D(x=0.0, y=0.0, width=120.0, depth=10.0, height=24.0)],
            through_holes=[(0.0, 30.0, 12.0), (0.0, -30.0, 12.0)],
            source_id="rib-plate",
        )
    )
    rib_topo = _audit_part_mesh_topology(rib_mesh)
    assert rib_topo["watertight"] is True
    assert rib_mesh.signed_volume_mm3() == pytest.approx(rib_mesh.expected_volume_mm3, rel=1e-3)

    # 6. 5 mm eccentric gasket bore fails 3D mate verification in both STEP and GLB
    bad_gasket = build_solid_mesh(
        CompoundSolid3D(
            kind="compound_3d",
            base_shape="cylinder",
            outer_diameter=142,
            base_height=3.0,
            through_holes=[(5.0, 0.0, 89.0)],
            source_id="gsk",
        )
    )
    bad_gasket_up = replace(bad_gasket, vertices=bad_gasket.vertices + np.array([[0.0, 0.0, 20.0]]))
    gsk_step = tmp_path / "eccentric_gasket.step"
    gsk_glb = tmp_path / "eccentric_gasket.glb"
    export_assembly_step([("lower_flange", flange), ("gasket", bad_gasket_up)], gsk_step)
    export_assembly_glb(
        [("lower_flange", flange, (0.6, 0.6, 0.6, 1.0)), ("gasket", bad_gasket_up, (0.2, 0.7, 0.3, 1.0))],
        gsk_glb,
    )
    m_step = _evaluate_mates_on_format_parts(
        "step", gsk_step, read_assembly_step_parts, [FLANGE_JOINT_MATE_SPEC.mates[0]], {"lower_flange", "gasket"}, 0.02
    )
    m_glb = _evaluate_mates_on_format_parts(
        "glb", gsk_glb, read_assembly_glb_parts, [FLANGE_JOINT_MATE_SPEC.mates[0]], {"lower_flange", "gasket"}, 0.02
    )
    assert m_step["mates"][0]["status"] == "failed"
    assert m_step["mates"][0]["axis_offset_mm"] == pytest.approx(5.0, abs=0.05)
    assert m_glb["mates"][0]["status"] == "failed"
    assert m_glb["mates"][0]["axis_offset_mm"] == pytest.approx(5.0, abs=0.05)

    # 7. Real DXF containing `dimclrd` override must still enforce `dimdec` conflict check
    std = load_standard(resolve_standard_profile_path("gb-mechanical"))
    arial_map = {
        role: ResolvedFont(
            primary="Arial",
            fallbacks=(),
            missing_characters=(),
            requires_render_verification=False,
            resolved_runs=(ResolvedFontRun(0, 1, "A", "latin", "Arial"),),
        )
        for role in ("TEXT", "DIM")
    }
    spec_dec3 = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Plate", "drawing_number": "D-01", "drawing_type": "part"},
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
            "requirements": {"material": None, "views": ["front"], "technical_notes": []},
            "geometry": {
                "parameters": {"view_sizes_mm": {"front": [50.0, 30.0]}, "linear_dimension_decimals": 3},
                "entities": [
                    {
                        "kind": "polyline",
                        "layer": "OUTLINE",
                        "vertices": [[0.0, 0.0], [50.0, 0.0], [50.0, 30.0], [0.0, 30.0]],
                        "closed": True,
                        "source_id": "s1",
                    }
                ],
                "view_entity_indices": {"front": [0]},
            },
            "dimensions": [
                {"kind": "linear", "value": 50.0, "source_id": "s1", "owner_view": "front", "target_entity_index": 0, "orientation": "horizontal"}
            ],
            "gdt_frames": [
                {"symbol": "flatness", "tolerance": "0.02", "datum_refs": ["A"], "source_id": "s1", "owner_view": "front"}
            ],
            "provenance": [{"id": "s1", "file": "b.md", "locator": "1", "confidence": 1.0}],
        }
    )
    doc_dimclrd = ezdxf.new("R2018")
    doc_dimclrd.styles.add("DIM", font="Arial")
    doc_dimclrd.dimstyles.add(
        "DIM",
        dxfattribs={
            "dimtxsty": "DIM",
            "dimtxt": 3.5,
            "dimgap": 5.0,
            "dimasz": 3.5,
            "dimtad": 0,
            "dimclrd": 256,
            "dimdec": 0,
        },
    )
    with pytest.raises(ValueError, match="dimdec"):
        apply_annotations(doc_dimclrd, plan_layout(spec_dec3, std), spec_dec3, std, arial_map)

    # 8. `pipeline._resolve_fonts` does not inject unused `'⌀'` for vector `flatness` GD&T frames
    latin_only_face = FontFace(
        name="Arial",
        path=Path("/mock/Arial.ttf"),
        format="ttf",
        cmap=frozenset(chr(c) for c in range(0x20, 0x00FF)),  # Pure ASCII/Latin-1, no U+2300 '⌀' or U+22A5 '⊥'
    )
    monkeypatch.setattr("cad_skill_core.pipeline.discover_fonts", lambda *_a, **_kw: FontInventory(fonts=(latin_only_face,)))
    monkeypatch.setattr(
        "cad_skill_core.pipeline.load_font_policy",
        lambda *_a, **_kw: FontPolicy(cjk=("Arial",), latin=("Arial",), engineering=("Arial",)),
    )
    resolved_fonts = _resolve_fonts(spec_dec3, PipelineOptions())
    assert resolved_fonts["TEXT"].primary == "Arial"
    assert resolved_fonts["DIM"].primary == "Arial"

    # 9. `repair._apply_dimension_adjustment` with `flip=True` on smaller shaft step attaches to step's own top edge
    spec_s = _compile_text("阶梯轴：轴段1 Φ24×40(±0.05)，轴段2 Φ60×60，材料 45钢")
    plan_s = plan_layout(spec_s, std)
    step1_ann = next(a for a in plan_s.annotations if a.kind == "dimension" and "40" in a.text)
    vb_front = next(v.bounds for v in plan_s.views if v.name == "front")
    v_scale = next(v.scale for v in plan_s.views if v.name == "front")
    flipped = _apply_dimension_adjustment(step1_ann, plan_s, {"track_offset": 8.5, "flip_side": 1.0})
    y_step1_true_top = vb_front.center[1] + 12.0 * v_scale
    air_gap_mm = abs(float(flipped.points[0][1]) - y_step1_true_top)
    assert air_gap_mm == pytest.approx(0.0, abs=1e-4)
