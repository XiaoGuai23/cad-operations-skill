"""Wave 4A-Part1 End-to-End Regression Suite for Round-3 Red-Team Remediations.

Covers:
1. `.cad-pack` inner work frame detection (`LWPOLYLINE` + `LINE` dual frames across A3/A0), loose bottom-right
   title-block anti-ghosting cleanup, left binding-margin countersignature bar (`[fx_min - 12, fx_min]`),
   regex-only `drawing_no_template` security, `insert_symbols` manifest & `*Model_Space` guards, audit-failure
   anti-overwrite, pack-upgrade style/block refresh, Zip supply-chain caps/`utf-8-sig`, and `load_standard` guard;
2. `FlangeBoltedJointConfig` M20 dynamic gasket OD (`<= BCD - d_hole - 2`), full 3D hex-head bolts + washers,
   `BearingCapAssemblyConfig(fastener_size="M12")` blind-hole housing anti-piercing, BOM washer schedules,
   anti-parallel face normal (`n_p · n_c <= -0.99`) & 3D solid non-interpenetration verification, `BaseModel`
   `baseline_config` preservation, and drilling-jig `A-A` section hatch/outline fixes;
3. HLR exact `CircularEntity` radius preservation + dense narrow-rib occlusion, Wheel-safe `importlib.resources`
   `gb-mechanical.yaml` lookup in `projection.py`, `CompoundSolid3D` circular base & rounded-corner hole breakout
   validation, `Sweep3D` bend self-intersection guard, and STEP `FACE_BOUND` inner-hole + `INCH` unit parsing.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import zipfile

import ezdxf
import numpy as np
from pydantic import ValidationError
import pytest

from cad_skill_core.geometry.entities import CircularEntity, HatchEntity, LineEntity
from cad_skill_core.modeling3d import projection as projection_mod
from cad_skill_core.modeling3d.assembly_mates import (
    BEARING_CAP_MATE_SPEC,
    FLANGE_JOINT_MATE_SPEC,
    BearingCapAssemblyConfig,
    FlangeBoltedJointConfig,
    MateConstraintSpec,
    _audit_part_mesh_topology,
    _build_bearing_cap_3d_parts,
    _build_flange_joint_3d_parts,
    propagate_generalized_assembly_change,
    solve_fastener_stack,
    verify_mates_from_exported_3d,
)
from cad_skill_core.modeling3d.exporters import (
    export_assembly_glb,
    export_assembly_step,
    read_assembly_step_parts,
    transform_solid_mesh,
)
from cad_skill_core.modeling3d.fixture_change_engine import (
    DrillingJigConfig,
    _build_fixture_2d_assembly_spec,
    propagate_fixture_engineering_change,
    solve_fixture_mates_and_derived_state,
)
from cad_skill_core.modeling3d.hlr_projector import project_mesh_view_hlr
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import (
    CompoundSolid3D,
    CylinderBoss3D,
    Model3DSpec,
    Sweep3D,
)
from cad_skill_core.modeling3d.projection import project_model3d_to_drawing_spec
from cad_skill_core.standards.enterprise_pack import (
    EnterprisePackManifest,
    EnterpriseTitleBlockSpec,
    apply_enterprise_pack_to_dxf,
    create_enterprise_pack,
    encode_enterprise_drawing_number,
    load_enterprise_pack,
)
from cad_skill_core.standards.profile import load_standard
from cad_skill_core.standards.sample_learner import save_standard_yaml


# ==============================================================================
# 1. `.cad-pack` Inner Work Frame, Anti-Ghosting, Security & Supply-Chain Guards
# ==============================================================================


def test_enterprise_pack_dual_frame_inner_detection_anti_ghosting_and_left_countersign(tmp_path: Path) -> None:
    """Dual outer+inner frames (`LWPOLYLINE` A3 & `LINE` A0) dock at inner frame, clean loose title block, and place countersign bar outside left border."""
    pack_info = create_enterprise_pack(
        tmp_path / "inst.cad-pack.zip",
        pack_id="inst-v1",
        organization_name="华东机电设计研究院",
        org_code="ECMI",
        drawing_no_template="{org_code}-{project_code}-{discipline}-{year}-{seq:04d}",
    )
    pack_zip = Path(pack_info["pack_path"])

    # Case A: A3 dual-frame DXF (outer paper border 0..420 x 0..297 + inner work frame 25..410 x 10..287)
    src_a3 = tmp_path / "dual_a3.dxf"
    doc = ezdxf.new("R2018")
    for lname in ("FRAME", "THIN", "TEXT", "OUTLINE"):
        doc.layers.add(lname)
    msp = doc.modelspace()
    # Outer trim border + inner work frame
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "FRAME"})
    # Old loose title block inside [230..410, 10..66] that previously caused ghosting
    msp.add_lwpolyline([(230, 10), (410, 10), (410, 66), (230, 66)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_line((230, 34), (410, 34), dxfattribs={"layer": "THIN"})
    old_tb_txt = msp.add_text("LEGACY_LOOSE_TITLE", dxfattribs={"layer": "TEXT", "height": 3.5})
    old_tb_txt.set_placement((300.0, 22.0))
    # BOM row directly above title block (y = 70 > 66) + part geometry on OUTLINE must survive untouched
    bom_txt = msp.add_text("BOM_ROW_1_PART", dxfattribs={"layer": "TEXT", "height": 3.0})
    bom_txt.set_placement((260.0, 70.0))
    msp.add_circle((140.0, 150.0), 35.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(src_a3)

    out_a3 = tmp_path / "dual_a3_packed.dxf"
    res_a3 = apply_enterprise_pack_to_dxf(
        src_a3,
        pack_zip,
        out_a3,
        title_attributes={"PROJECT_CODE": "P26"},
        discipline="MECH",
        sequence_no=7,
    )
    assert res_a3["status"] == "passed"
    assert res_a3["inner_frame_bounds"] == [25.0, 10.0, 410.0, 287.0]
    assert res_a3["countersign_x_span"] == [13.0, 25.0]
    assert res_a3["cleaned_loose_title_entities"] >= 3
    assert res_a3["encoded_drawing_no"].startswith("ECMI-P26-MECH-")
    assert res_a3["encoded_drawing_no"].endswith("-0007")

    re_a3 = ezdxf.readfile(out_a3)
    msp_a3 = re_a3.modelspace()
    tb_ins = list(msp_a3.query('INSERT[name=="ECMI_TITLEBLOCK"]'))
    assert len(tb_ins) == 1
    assert (float(tb_ins[0].dxf.insert.x), float(tb_ins[0].dxf.insert.y)) == pytest.approx((410.0, 10.0))
    all_texts_a3 = [str(e.dxf.text) for e in msp_a3.query("TEXT")]
    assert "LEGACY_LOOSE_TITLE" not in all_texts_a3
    assert "BOM_ROW_1_PART" in all_texts_a3
    assert len(list(msp_a3.query("CIRCLE[layer=='OUTLINE']"))) == 1
    # Both outer and inner sheet frames remain intact while loose title frame is gone
    frame_polys = [
        e for e in msp_a3.query("LWPOLYLINE[layer=='FRAME']")
        if len(list(e.get_points("xy"))) >= 4
    ]
    assert len(frame_polys) == 2

    # Case B: A0 sheet drawn purely with 8 `LINE` segments (outer 0..1189 x 0..841 + inner 25..1179 x 10..831)
    src_a0 = tmp_path / "line_a0.dxf"
    doc_a0 = ezdxf.new("R2018")
    for lname in ("FRAME", "THIN", "TEXT", "OUTLINE"):
        doc_a0.layers.add(lname)
    msp0 = doc_a0.modelspace()
    for x0, y0, x1, y1 in ((0, 0, 1189, 841), (25, 10, 1179, 831)):
        msp0.add_line((x0, y0), (x1, y0), dxfattribs={"layer": "FRAME"})
        msp0.add_line((x1, y0), (x1, y1), dxfattribs={"layer": "FRAME"})
        msp0.add_line((x1, y1), (x0, y1), dxfattribs={"layer": "FRAME"})
        msp0.add_line((x0, y1), (x0, y0), dxfattribs={"layer": "FRAME"})
    doc_a0.saveas(src_a0)

    out_a0 = tmp_path / "line_a0_packed.dxf"
    res_a0 = apply_enterprise_pack_to_dxf(src_a0, pack_zip, out_a0)
    assert res_a0["inner_frame_bounds"] == [25.0, 10.0, 1179.0, 831.0]
    assert res_a0["countersign_x_span"] == [13.0, 25.0]
    re_a0 = ezdxf.readfile(out_a0)
    tb_a0 = list(re_a0.modelspace().query('INSERT[name=="ECMI_TITLEBLOCK"]'))[0]
    assert (float(tb_a0.dxf.insert.x), float(tb_a0.dxf.insert.y)) == pytest.approx((1179.0, 10.0))


def test_enterprise_pack_template_bombs_symbol_guards_audit_abort_upgrade_and_zip_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify format-bomb/attribute-leak blocking, `*Model_Space` rejection, audit-failure no-overwrite, block/font refresh, zip limits, and `load_standard` builtin-only guard."""
    # 1. `base_standard_profile` in `create_enterprise_pack` & `load_standard(..., trusted_builtin_only=True)` block arbitrary external files
    ext_yaml = tmp_path / "external_std.yaml"
    save_standard_yaml(load_standard("gb-mechanical"), ext_yaml)
    with pytest.raises(ValueError, match="untrusted"):
        load_standard(ext_yaml, trusted_builtin_only=True)
    with pytest.raises(ValueError, match="untrusted"):
        create_enterprise_pack(
            tmp_path / "bad_ext.cad-pack.zip",
            pack_id="bad-ext",
            organization_name="Bad",
            base_standard_profile=str(ext_yaml),
        )
    with pytest.raises(ValueError):
        load_standard("knowledge/standards/../../pyproject.toml")

    # 2. `drawing_no_template` format-string memory bomb & attribute-access leak blocked both at schema & encoder level
    for malicious_tpl in (
        "{seq:999999999d}",
        "{seq:09d}",
        "{org_code.__class__.__init__.__globals__}",
        "{org_code[0]}-{seq:04d}",
        "{evil_var}-{seq:04d}",
        "{org_code}-{seq",
    ):
        with pytest.raises(ValueError):
            EnterpriseTitleBlockSpec(drawing_no_template=malicious_tpl)

    manifest = EnterprisePackManifest(pack_id="sec-1", organization_name="SecOrg", org_code="SEC")
    object.__setattr__(manifest.title_block, "drawing_no_template", "{seq:999999999d}")
    with pytest.raises(ValueError):
        encode_enterprise_drawing_number(manifest, seq=1)

    # 3. Pack upgrade refreshes existing `ENT_STD_TEXT` font AND existing custom block definitions
    sample_v1 = tmp_path / "sample_v1.dxf"
    sdoc1 = ezdxf.new("R2018")
    sdoc1.styles.add("normal", font="gbenor.shx")
    blk1 = sdoc1.blocks.new("CUSTOM_PUMP_SYM")
    blk1.add_circle((0, 0), 5.0)
    sdoc1.modelspace().add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True)
    sdoc1.saveas(sample_v1)

    pack_v1 = Path(
        create_enterprise_pack(
            tmp_path / "p_v1.cad-pack.zip",
            pack_id="p-v1",
            organization_name="院标V1",
            org_code="UPG",
            sample_dxf_path=sample_v1,
        )["pack_path"]
    )

    sample_v2 = tmp_path / "sample_v2.dxf"
    sdoc2 = ezdxf.new("R2018")
    sdoc2.styles.add("normal", font="isocp.shx")
    blk2 = sdoc2.blocks.new("CUSTOM_PUMP_SYM")
    blk2.add_circle((0, 0), 9.0)
    blk2.add_line((-9, 0), (9, 0))
    sdoc2.modelspace().add_text("A", dxfattribs={"style": "normal", "height": 3.5})
    sdoc2.saveas(sample_v2)

    pack_v2 = Path(
        create_enterprise_pack(
            tmp_path / "p_v2.cad-pack.zip",
            pack_id="p-v2",
            organization_name="院标V2",
            org_code="UPG",
            sample_dxf_path=sample_v2,
        )["pack_path"]
    )

    target_dxf = tmp_path / "work_sheet.dxf"
    tdoc = ezdxf.new("R2018")
    tdoc.layers.add("FRAME")
    tdoc.layers.add("OUTLINE")
    # Local block NOT in pack manifest must not be placeable via `insert_symbols`
    unlisted_blk = tdoc.blocks.new("UNLISTED_LOCAL_BLK")
    unlisted_blk.add_line((0, 0), (5, 5))
    tdoc.modelspace().add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "FRAME"})
    tdoc.saveas(target_dxf)

    apply_enterprise_pack_to_dxf(
        target_dxf,
        pack_v1,
        target_dxf,
        insert_symbols=[{"symbol": "CUSTOM_PUMP_SYM", "x": 100.0, "y": 120.0}],
    )
    assert len(list(ezdxf.readfile(target_dxf).blocks.get("CUSTOM_PUMP_SYM"))) == 1

    # Customize `pack_v2`'s `standard.yaml` font to `isocp.shx` while `pack_v1` used `project-default`
    unpacked_v2 = tmp_path / "pack_v2_dir"
    with zipfile.ZipFile(pack_v2, "r") as zf_r:
        zf_r.extractall(unpacked_v2)
    std2_obj = load_standard(unpacked_v2 / "standard.yaml")
    std2_obj.text_styles["normal"].font = "isocp.shx"
    save_standard_yaml(std2_obj, unpacked_v2 / "standard.yaml")
    with zipfile.ZipFile(pack_v2, "w", compression=zipfile.ZIP_DEFLATED) as zf_w:
        for item_f in sorted(unpacked_v2.iterdir()):
            zf_w.write(item_f, arcname=item_f.name)

    # Upgrade in-place to v2 -> custom block must now have 2 entities (CIRCLE + LINE) and updated ENT_STD_TEXT font
    apply_enterprise_pack_to_dxf(
        target_dxf,
        pack_v2,
        target_dxf,
        insert_symbols=[{"symbol": "CUSTOM_PUMP_SYM", "x": 100.0, "y": 120.0}],
    )
    upgraded_doc = ezdxf.readfile(target_dxf)
    assert [e.dxftype() for e in upgraded_doc.blocks.get("CUSTOM_PUMP_SYM")] == ["CIRCLE", "LINE"]
    assert upgraded_doc.styles.get("ENT_STD_TEXT").dxf.font == "isocp.shx"

    # 4. Reject `*Model_Space`, self-referential title block, and unlisted local blocks in `insert_symbols`
    for bad_sym in ("*Model_Space", "*Paper_Space", "UPG_TITLEBLOCK", "UNLISTED_LOCAL_BLK"):
        with pytest.raises((KeyError, ValueError)):
            apply_enterprise_pack_to_dxf(
                target_dxf,
                pack_v2,
                target_dxf,
                insert_symbols=[{"symbol": bad_sym, "x": 80.0, "y": 80.0}],
            )

    # 5. Audit failure MUST abort before `os.replace` so `source_dxf` is NEVER overwritten
    before_bytes = target_dxf.read_bytes()

    class _FakeBrokenAuditor:
        errors = ["synthetic_dxf_audit_error"]

    orig_readfile = ezdxf.readfile

    def _patched_readfile(path_arg):  # type: ignore[no-untyped-def]
        d = orig_readfile(path_arg)
        if ".tmp-" in Path(path_arg).name:
            monkeypatch.setattr(d, "audit", lambda: _FakeBrokenAuditor())
        return d

    monkeypatch.setattr(ezdxf, "readfile", _patched_readfile)
    with pytest.raises(ValueError, match="audit"):
        apply_enterprise_pack_to_dxf(target_dxf, pack_v2, target_dxf, sequence_no=99)
    monkeypatch.setattr(ezdxf, "readfile", orig_readfile)
    assert target_dxf.read_bytes() == before_bytes

    # 6. Zip UTF-8 BOM (`utf-8-sig`) support + case-collision & member-count rejection
    bom_zip = tmp_path / "utf8_bom.cad-pack.zip"
    man_v2, std_v2 = load_enterprise_pack(pack_v2)
    std_tmp = tmp_path / "std_bom.yaml"
    save_standard_yaml(std_v2, std_tmp)
    with zipfile.ZipFile(bom_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(man_v2.model_dump()).encode("utf-8-sig"))
        zf.write(std_tmp, arcname="standard.yaml")
    loaded_bom_man, _ = load_enterprise_pack(bom_zip)
    assert loaded_bom_man.pack_id == "p-v2"

    dup_case_zip = tmp_path / "dup_case.cad-pack.zip"
    with zipfile.ZipFile(dup_case_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(man_v2.model_dump()))
        zf.writestr("MANIFEST.JSON", json.dumps(man_v2.model_dump()))
        zf.write(std_tmp, arcname="standard.yaml")
    with pytest.raises(ValueError, match="case-insensitive duplicate"):
        load_enterprise_pack(dup_case_zip)

    many_entries_zip = tmp_path / "too_many.cad-pack.zip"
    with zipfile.ZipFile(many_entries_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(man_v2.model_dump()))
        zf.write(std_tmp, arcname="standard.yaml")
        for idx_f in range(135):
            zf.writestr(f"extra_{idx_f}.txt", b"x")
    with pytest.raises(ValueError, match="too many entries"):
        load_enterprise_pack(many_entries_zip)


# ==============================================================================
# 2. 3D Assembly Mates, Fasteners, Anti-Interpenetration & BaseModel Propagation
# ==============================================================================


def test_flange_m20_gasket_bolt_solids_and_bearing_cap_m12_blind_housing_no_interpenetration(tmp_path: Path) -> None:
    """Verify M20 flange gasket clearance + 3D hex-head bolts, M12 bearing-cap blind-hole safety, and BOM washers."""
    # 1. Flange bolted joint upgraded to M20 (`through_d = 22 mm`, `BCD = 160 mm`)
    fl_rep = propagate_generalized_assembly_change(
        tmp_path / "flange_m20",
        assembly_family="flange_bolted_joint",
        baseline_config=FlangeBoltedJointConfig(fastener_size="M20"),
    )
    assert fl_rep["status"] == "passed", fl_rep["failure_reasons"]
    assert fl_rep["verification"]["passed"] is True
    mv_fl = fl_rep["solved_state"]["mate_verification"]
    assert mv_fl["format_verifications"]["glb"]["interpenetration_free"] is True
    assert mv_fl["format_verifications"]["step"]["interpenetration_free"] is True

    # Verify gasket OD <= BCD - d_hole - 2 = 136 mm (never 142 mm intruding into Ø22 holes)
    cfg_m20 = FlangeBoltedJointConfig(fastener_size="M20")
    fstack_m20 = solve_fastener_stack(FLANGE_JOINT_MATE_SPEC.fastener_rule, "M20", grip_thickness_mm=39.0)
    parts_fl = dict((n, m) for n, m, _ in _build_flange_joint_3d_parts(cfg_m20, fstack_m20))
    g_bbox = parts_fl["gasket"].actual_bbox_mm()
    g_od_actual = g_bbox[3] - g_bbox[0]
    assert g_od_actual <= 160.0 - 22.0 - 2.0 + 1e-3

    # Verify full 3D hex-head bolts exist below `lower_flange.lower_back_face` (z = 20 mm) & protrude above nuts
    wn_mesh = parts_fl["washer_and_nut"]
    assert _audit_part_mesh_topology(wn_mesh)["watertight"] is True
    wn_bbox = wn_mesh.actual_bbox_mm()
    assert wn_bbox[2] < cfg_m20.hub_height - 10.0  # 3D M20 hex bolt heads + lower washers below z=20
    assert wn_bbox[5] > (20.0 + 39.0 + 18.0)  # Bolt shanks pass through flanges & protrude past M20 hex nuts

    fl_bom_items = [r["item"] for r in fl_rep["solved_state"]["bom_rows"]]
    assert any("平垫圈" in it for it in fl_bom_items)
    assert any("弹簧垫圈" in it for it in fl_bom_items)

    # 2. Bearing cap assembly with `fastener_size="M12"` must NOT pierce `bearing_housing` bottom!
    bca_rep = propagate_generalized_assembly_change(
        tmp_path / "bca_m12",
        assembly_family="bearing_cap_assembly",
        baseline_config=BearingCapAssemblyConfig(fastener_size="M12"),
    )
    assert bca_rep["status"] == "passed", bca_rep["failure_reasons"]
    cfg_bca = BearingCapAssemblyConfig(fastener_size="M12")
    fstack_bca = solve_fastener_stack(BEARING_CAP_MATE_SPEC.fastener_rule, "M12", grip_thickness_mm=10.5)
    parts_bca = dict((n, m) for n, m, _ in _build_bearing_cap_3d_parts(cfg_bca, fstack_bca))
    housing_zmin = parts_bca["bearing_housing"].actual_bbox_mm()[2]
    screw_zmin = parts_bca["washer_and_screw"].actual_bbox_mm()[2]
    assert screw_zmin >= housing_zmin + 9.0, f"screw tip {screw_zmin} too close to housing bottom {housing_zmin}"
    assert _audit_part_mesh_topology(parts_bca["bearing_housing"])["watertight"] is True
    bca_bom_items = [r["item"] for r in bca_rep["solved_state"]["bom_rows"]]
    assert any("弹簧垫圈" in it for it in bca_bom_items)


def test_mate_verifier_rejects_180deg_inverted_child_interpenetration_and_same_sense_normals(tmp_path: Path) -> None:
    """Mate verifier must reject 180-deg inverted parts plunging into parent AND co-directional mating normals (`n_p·n_c > -0.99`)."""
    cfg = BearingCapAssemblyConfig()
    fstack = solve_fastener_stack(BEARING_CAP_MATE_SPEC.fastener_rule, cfg.fastener_size, grip_thickness_mm=10.5)
    valid_parts = _build_bearing_cap_3d_parts(cfg, fstack)

    # 1. Flip `bearing_cap` so its flange seat stays at z=0.5 / z=10.5 or plunges into `bearing_housing`
    cap_raw = dict((n, m) for n, m, _ in valid_parts)["bearing_cap"]
    # Mirror across z = 0.5 (`z' = 1.0 - z`) via 180-deg flip so flange plunges into `shim_pack` & `bearing_housing`
    flipped_cap = transform_solid_mesh(cap_raw, flip_z=True, translate=(0.0, 0.0, 1.0))
    inv_parts = [
        (n, flipped_cap if n == "bearing_cap" else m, col)
        for n, m, col in valid_parts
    ]
    inv_glb = export_assembly_glb(inv_parts, tmp_path / "inverted_cap.glb")
    inv_step = export_assembly_step([(n, m) for n, m, _ in inv_parts], tmp_path / "inverted_cap.step")
    ver_inv = verify_mates_from_exported_3d(inv_glb, BEARING_CAP_MATE_SPEC.mates, step_path=inv_step)
    assert ver_inv["passed"] is False
    assert ver_inv["interpenetration_free"] is False
    assert ver_inv["max_interpenetration_mm"] > 5.0

    # 2. Co-directional face normals (`n_p · n_c = +1.0 > -0.99`) at exact z=0.0 (`contact_gap == 0.0`, `axis_offset == 0.0`)
    # Place thin `shim_pack` at `[-0.5, 0.0]` and mate `bearing_housing.end_face` (+Z) with `shim_pack.top_face` (+Z)!
    same_norm_parts = [
        (n, transform_solid_mesh(m, translate=(0.0, 0.0, -cfg.shim_thickness)) if n == "shim_pack" else m, col)
        for n, m, col in valid_parts
    ]
    same_norm_glb = export_assembly_glb(same_norm_parts, tmp_path / "same_normal.glb")
    bad_mate = [
        MateConstraintSpec(
            mate_id="mate_codirectional_normals",
            kind="face_contact_and_coaxial",
            parent="bearing_housing.end_face",
            child="shim_pack.top_face",
            require_hole_pattern=True,
        )
    ]
    ver_norm = verify_mates_from_exported_3d(same_norm_glb, bad_mate)
    assert ver_norm["passed"] is False
    m_res = ver_norm["mates"][0]
    assert m_res["contact_gap_mm"] == pytest.approx(0.0, abs=1e-4)
    assert m_res["normal_dot"] == pytest.approx(1.0, abs=1e-3)
    assert m_res["normal_anti_parallel_ok"] is False


def test_fixture_change_engine_preserves_basemodel_baseline_and_fixes_drilling_jig_section(tmp_path: Path) -> None:
    """`propagate_fixture_engineering_change` preserves `BaseModel` baselines, and drilling-jig A-A has clean outlines & full base hatches."""
    # 1. Pass `FlangeBoltedJointConfig` instance (not dict!) and modify ONLY `gasket_thickness`: custom `bolt_count=10` MUST survive!
    custom_base = FlangeBoltedJointConfig(
        outer_diameter=225.0,
        bolt_circle_diameter=175.0,
        bolt_count=10,
        flange_thickness=20.0,
    )
    rep = propagate_fixture_engineering_change(
        tmp_path / "bm_flange",
        assembly_family="flange_bolted_joint",
        baseline_config=custom_base,
        change_prompt="将密封垫片厚度改为 4.5 mm",
    )
    assert rep["status"] == "passed", rep["failure_reasons"]
    assert rep["config"]["bolt_count"] == 10
    assert rep["config"]["outer_diameter"] == pytest.approx(225.0)
    assert rep["config"]["gasket_thickness"] == pytest.approx(4.5)

    # 2. Drilling jig 2D `A-A` section must NOT have a bogus vertical `OUTLINE` line at `x = -r_bflange` from `0..z_total`
    jig_cfg = DrillingJigConfig()
    jig_solved = solve_fixture_mates_and_derived_state(jig_cfg)
    spec_jig = _build_fixture_2d_assembly_spec(jig_cfg, jig_solved)
    r_bflange = jig_cfg.bushing_flange_diameter / 2.0
    z_total = float(jig_solved["total_assembled_height_mm"])
    front_ents = [spec_jig.geometry.entities[i] for i in spec_jig.geometry.view_entity_indices["front"]]

    bogus_lines = [
        e
        for e in front_ents
        if isinstance(e, LineEntity)
        and e.layer == "OUTLINE"
        and abs(e.start[0] - (-r_bflange)) < 1e-4
        and abs(e.end[0] - (-r_bflange)) < 1e-4
        and abs(min(e.start[1], e.end[1]) - 0.0) < 1e-4
        and abs(max(e.start[1], e.end[1]) - z_total) < 1e-4
    ]
    assert bogus_lines == []

    front_hatches = [e for e in front_ents if isinstance(e, HatchEntity) and e.layer == "HATCH"]
    assert len(front_hatches) == 8  # 4 base_plate webs + 2 locating_boss webs + 2 drill_bushing webs


# ==============================================================================
# 3. HLR Circle/Occlusion, Wheel `knowledge` Path, `CompoundSolid3D`/`Sweep3D` & STEP
# ==============================================================================


def test_hlr_preserves_exact_cylinder_radius_and_samples_narrow_rib_occlusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`⌀100` half-stepped cylinder keeps `radius == 50.0` (not `49.7592`), narrow rib occludes long back edge, and `projection.py` works without repo `parents[3]/knowledge`."""
    # 1. Construct a 32-gon cylinder of exact analytical radius 50.0 mm rotated by pi/32 so polygon apothem = 49.7592 mm
    n_seg = 32
    r_true = 50.0
    verts: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0), (0.0, 0.0, 40.0)]
    for k in range(n_seg):
        ang = 2.0 * math.pi * (k + 0.5) / n_seg
        verts.append((r_true * math.cos(ang), r_true * math.sin(ang), 0.0))
        verts.append((r_true * math.cos(ang), r_true * math.sin(ang), 40.0))
    faces: list[tuple[int, int, int]] = []
    for k in range(n_seg):
        k1 = (k + 1) % n_seg
        b0, t0 = 2 + 2 * k, 2 + 2 * k + 1
        b1, t1 = 2 + 2 * k1, 2 + 2 * k1 + 1
        faces.append((0, b1, b0))
        faces.append((1, t0, t1))
        faces.append((b0, b1, t1))
        faces.append((b0, t1, t0))
    cyl_mesh = SolidMesh3D(
        vertices=np.asarray(verts, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int32),
        expected_volume_mm3=math.pi * r_true * r_true * 40.0,
        expected_bbox_mm=(-r_true, -r_true, 0.0, r_true, r_true, 40.0),
    )
    top_ents = project_mesh_view_hlr(cyl_mesh, "top", source_id="cyl100")
    circles = [e for e in top_ents if isinstance(e, CircularEntity) and e.layer == "OUTLINE"]
    assert len(circles) == 1
    assert circles[0].radius == pytest.approx(50.0, abs=1e-3)

    # 2. Long 100 mm back horizontal bar (`y in [0, 10], z in [0, 20]`) behind a narrow 6 mm front rib (`x in [47, 53], y in [-25, 0], z in [0, 35]`)
    # Viewed from `front` (-Y -> +Y, so w_ax = (0, -1, 0): smaller Y is in front!):
    # Back bar top front edge at `y = 0, z = 20, x in [0, 100]` is occluded ONLY for `x in [47, 53]` by front rib at `y = -25..0`!
    back_box = build_solid_mesh(
        Model3DSpec.model_validate(
            {
                "schema_version": "1.0",
                "project": {"name": "BackBar"},
                "body": {"kind": "box", "width": 100.0, "depth": 10.0, "height": 20.0, "source_id": "s"},
                "provenance": [{"id": "s", "file": "t", "locator": "1", "confidence": 1.0}],
            }
        )
    )
    front_rib = transform_solid_mesh(
        build_solid_mesh(
            Model3DSpec.model_validate(
                {
                    "schema_version": "1.0",
                    "project": {"name": "NarrowRib"},
                    "body": {"kind": "box", "width": 6.0, "depth": 20.0, "height": 35.0, "source_id": "s"},
                    "provenance": [{"id": "s", "file": "t", "locator": "1", "confidence": 1.0}],
                }
            )
        ),
        translate=(0.0, -16.0, 0.0),
    )
    from cad_skill_core.modeling3d.exporters import combine_solid_meshes

    ribbed_scene = combine_solid_meshes([back_box, front_rib])
    front_ents = project_mesh_view_hlr(ribbed_scene, "front", include_hidden=True, source_id="rib_occ")
    hid_at_z20 = [
        e
        for e in front_ents
        if isinstance(e, LineEntity)
        and e.layer == "HIDDEN"
        and abs(e.start[1] - 20.0) < 0.2
        and abs(e.end[1] - 20.0) < 0.2
    ]
    assert len(hid_at_z20) >= 1
    hid_span = sum(abs(e.end[0] - e.start[0]) for e in hid_at_z20)
    assert 4.0 <= hid_span <= 8.0

    # 3. Wheel-installed simulation: relocate `projection.__file__` into a clean temp dir lacking `parents[3]/knowledge`
    fake_wheel_file = tmp_path / "venv" / "lib" / "site-packages" / "cad_skill_core" / "modeling3d" / "projection.py"
    fake_wheel_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(projection_mod, "__file__", str(fake_wheel_file))
    spec_3d = Model3DSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Wheel Cylinder", "drawing_number": "WHL-01"},
            "body": {"kind": "cylinder", "outer_diameter": 100.0, "bore_diameter": 30.0, "height": 45.0, "source_id": "s"},
            "provenance": [{"id": "s", "file": "spec.md", "locator": "L1", "confidence": 1.0}],
        }
    )
    spec_2d = project_model3d_to_drawing_spec(spec_3d, scale="auto")
    assert ":" in spec_2d.sheet.scale


def test_compound_solid_circular_boss_corner_hole_breakout_and_sweep_bend_guard() -> None:
    """`CompoundSolid3D` allows Ø80 boss on Ø100 circular base, blocks R20 corner hole breakout, and `Sweep3D` blocks self-intersecting bends."""
    # 1. Concentric Ø80 cylinder boss on Ø100 cylinder base (`r_boss = 40 <= 50 - 1 = 49`) MUST succeed!
    comp_ok = CompoundSolid3D(
        kind="compound_3d",
        base_shape="cylinder",
        outer_diameter=100.0,
        base_height=16.0,
        bosses=[CylinderBoss3D(x=0.0, y=0.0, diameter=80.0, height=22.0, bore_diameter=30.0)],
        source_id="src-c1",
    )
    mesh_ok = build_solid_mesh(comp_ok, circle_segments=48)
    assert _audit_part_mesh_topology(mesh_ok)["watertight"] is True

    # Eccentric Ø80 boss shifted by 12 mm (`12 + 40 = 52 >= 49`) MUST fail
    with pytest.raises(ValidationError, match="cylindrical base"):
        CompoundSolid3D(
            kind="compound_3d",
            base_shape="cylinder",
            outer_diameter=100.0,
            base_height=16.0,
            bosses=[CylinderBoss3D(x=12.0, y=0.0, diameter=80.0, height=22.0)],
            source_id="src-c2",
        )

    # 2. Box base `100 x 100` with `corner_radius = 20`: hole `(42, 42, 10)` passes straight edges (`47 < 49`)
    #    but breaks right out of the R20 rounded corner (`hypot(12, 12) + 5 = 21.97 >= 19`) -> MUST fail!
    with pytest.raises(ValidationError, match="corner_radius"):
        CompoundSolid3D(
            kind="compound_3d",
            base_shape="box",
            width=100.0,
            depth=100.0,
            base_height=14.0,
            corner_radius=20.0,
            through_holes=[(42.0, 42.0, 10.0)],
            source_id="src-c3",
        )

    # 3. `Sweep3D` 90-degree bend with `bend_radius < r_outer` (`bend_radius=0` or `10 < 16`) or clamped short leg MUST fail
    for bad_bend, bad_pts in (
        (0.0, [(0.0, 0.0, 0.0), (0.0, 0.0, 80.0), (80.0, 0.0, 80.0)]),
        (10.0, [(0.0, 0.0, 0.0), (0.0, 0.0, 80.0), (80.0, 0.0, 80.0)]),
        (40.0, [(0.0, 0.0, 0.0), (0.0, 0.0, 20.0), (80.0, 0.0, 20.0)]),  # r_eff = 0.42 * 20 = 8.4 < 16.0
    ):
        with pytest.raises(ValidationError, match="bend_radius"):
            Sweep3D(
                kind="sweep_3d",
                profile_shape="circle",
                outer_diameter=32.0,
                bore_diameter=20.0,
                path_points=bad_pts,
                bend_radius=bad_bend,
                source_id="src-sw",
            )


def test_step_reader_preserves_face_bound_inner_hole_and_scales_inch_units(tmp_path: Path) -> None:
    """`read_assembly_step_parts` converts `INCH` STEP files by `25.4` and triangulates `FACE_BOUND` inner hole rings without paving over voids."""
    # Build a valid ISO-10303-21 STEP file in INCH (`1 INCH = 25.4 MM`) containing a `2.0 x 2.0 x 0.5 in`
    # (`50.8 x 50.8 x 12.7 mm`) plate with a central `0.8 x 0.8 in` (`20.32 x 20.32 mm`) square through-hole
    # represented via `FACE_OUTER_BOUND` + `FACE_BOUND` on both top (`z=0.5`) and bottom (`z=0.0`) faces!
    step_lines = [
        "ISO-10303-21;",
        "HEADER;",
        "FILE_DESCRIPTION(('INCH FACE_BOUND TEST'),'2;1');",
        "FILE_NAME('inch_plate.step','2026-12-04T00:00:00',(''),(''),'','','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));",
        "ENDSEC;",
        "DATA;",
        "#1=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.));",
        "#2=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#1);",
        "#3=(CONVERSION_BASED_UNIT('INCH',#2) LENGTH_UNIT() NAMED_UNIT(#4));",
        "#4=DIMENSIONAL_EXPONENTS(1.,0.,0.,0.,0.,0.,0.);",
        # Outer vertices (2.0 x 2.0 x 0.5 inch = 50.8 x 50.8 x 12.7 mm)
        "#10=CARTESIAN_POINT('',(-1.0,-1.0,0.0));",
        "#11=CARTESIAN_POINT('',(1.0,-1.0,0.0));",
        "#12=CARTESIAN_POINT('',(1.0,1.0,0.0));",
        "#13=CARTESIAN_POINT('',(-1.0,1.0,0.0));",
        "#14=CARTESIAN_POINT('',(-1.0,-1.0,0.5));",
        "#15=CARTESIAN_POINT('',(1.0,-1.0,0.5));",
        "#16=CARTESIAN_POINT('',(1.0,1.0,0.5));",
        "#17=CARTESIAN_POINT('',(-1.0,1.0,0.5));",
        # Inner square hole vertices (0.8 x 0.8 inch = 20.32 x 20.32 mm)
        "#20=CARTESIAN_POINT('',(-0.4,-0.4,0.0));",
        "#21=CARTESIAN_POINT('',(0.4,-0.4,0.0));",
        "#22=CARTESIAN_POINT('',(0.4,0.4,0.0));",
        "#23=CARTESIAN_POINT('',(-0.4,0.4,0.0));",
        "#24=CARTESIAN_POINT('',(-0.4,-0.4,0.5));",
        "#25=CARTESIAN_POINT('',(0.4,-0.4,0.5));",
        "#26=CARTESIAN_POINT('',(0.4,0.4,0.5));",
        "#27=CARTESIAN_POINT('',(-0.4,0.4,0.5));",
        "#30=PLANE('',#31);",
        # Top face z=0.5 (+Z): outer CCW (#14,#15,#16,#17), inner hole CW (#24,#27,#26,#25)
        "#40=POLY_LOOP('',(#14,#15,#16,#17));",
        "#41=POLY_LOOP('',(#24,#27,#26,#25));",
        "#42=FACE_OUTER_BOUND('',#40,.T.);",
        "#43=FACE_BOUND('',#41,.T.);",
        "#44=FACE_SURFACE('',(#42,#43),#30,.T.);",
        # Bottom face z=0.0 (-Z): outer CW (#10,#13,#12,#11), inner hole CCW (#20,#21,#22,#23)
        "#45=POLY_LOOP('',(#10,#13,#12,#11));",
        "#46=POLY_LOOP('',(#20,#21,#22,#23));",
        "#47=FACE_OUTER_BOUND('',#45,.T.);",
        "#48=FACE_BOUND('',#46,.T.);",
        "#49=FACE_SURFACE('',(#47,#48),#30,.T.);",
        # 4 outer side faces
        "#50=POLY_LOOP('',(#10,#11,#15,#14));",
        "#51=FACE_OUTER_BOUND('',#50,.T.);",
        "#52=FACE_SURFACE('',(#51),#30,.T.);",
        "#53=POLY_LOOP('',(#11,#12,#16,#15));",
        "#54=FACE_OUTER_BOUND('',#53,.T.);",
        "#55=FACE_SURFACE('',(#54),#30,.T.);",
        "#56=POLY_LOOP('',(#12,#13,#17,#16));",
        "#57=FACE_OUTER_BOUND('',#56,.T.);",
        "#58=FACE_SURFACE('',(#57),#30,.T.);",
        "#59=POLY_LOOP('',(#13,#10,#14,#17));",
        "#60=FACE_OUTER_BOUND('',#59,.T.);",
        "#61=FACE_SURFACE('',(#60),#30,.T.);",
        # 4 inner hole walls (inward normals)
        "#70=POLY_LOOP('',(#20,#24,#25,#21));",
        "#71=FACE_OUTER_BOUND('',#70,.T.);",
        "#72=FACE_SURFACE('',(#71),#30,.T.);",
        "#73=POLY_LOOP('',(#21,#25,#26,#22));",
        "#74=FACE_OUTER_BOUND('',#73,.T.);",
        "#75=FACE_SURFACE('',(#74),#30,.T.);",
        "#76=POLY_LOOP('',(#22,#26,#27,#23));",
        "#77=FACE_OUTER_BOUND('',#76,.T.);",
        "#78=FACE_SURFACE('',(#77),#30,.T.);",
        "#79=POLY_LOOP('',(#23,#27,#24,#20));",
        "#80=FACE_OUTER_BOUND('',#79,.T.);",
        "#81=FACE_SURFACE('',(#80),#30,.T.);",
        "#90=CLOSED_SHELL('',(#44,#49,#52,#55,#58,#61,#72,#75,#78,#81));",
        "#91=FACETED_BREP('inch_holed_plate',#90);",
        "#92=FACETED_BREP_SHAPE_REPRESENTATION('asm',(#91),#93);",
        "ENDSEC;",
        "END-ISO-10303-21;",
    ]
    step_file = tmp_path / "inch_holed_plate.step"
    step_file.write_text("\n".join(step_lines) + "\n", encoding="ascii")

    parts = read_assembly_step_parts(step_file)
    assert "inch_holed_plate" in parts
    tris, norms = parts["inch_holed_plate"]

    # 1. Verify INCH -> 25.4 mm scaling (`[-25.4, 25.4] x [-25.4, 25.4] x [0, 12.7]`)
    assert float(tris[:, :, 0].max() - tris[:, :, 0].min()) == pytest.approx(50.8, abs=1e-3)
    assert float(tris[:, :, 2].max() - tris[:, :, 2].min()) == pytest.approx(12.7, abs=1e-3)

    # 2. Verify top face (`z = 12.7`) has exact perforated area `(50.8^2 - 20.32^2) = 2167.7376 mm^2` (NOT `2580.64 mm^2`)
    top_mask = norms[:, 2] > 0.98
    t_top = tris[top_mask]
    top_area = float(0.5 * np.sum(np.linalg.norm(np.cross(t_top[:, 1] - t_top[:, 0], t_top[:, 2] - t_top[:, 0]), axis=1)))
    expected_net_area = (2.0 * 25.4) ** 2 - (0.8 * 25.4) ** 2
    assert top_area == pytest.approx(expected_net_area, rel=1e-4)

    # 3. Verify signed 3D solid volume equals exact perforated plate volume `expected_net_area * 12.7`
    v0, v1, v2 = tris[:, 0], tris[:, 1], tris[:, 2]
    signed_vol = float(np.sum(np.einsum("ij,ij->i", v0, np.cross(v1, v2))) / 6.0)
    assert signed_vol == pytest.approx(expected_net_area * 12.7, rel=1e-4)
