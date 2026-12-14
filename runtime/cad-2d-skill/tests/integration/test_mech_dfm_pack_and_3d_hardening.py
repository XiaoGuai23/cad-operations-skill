"""Adversarial regression tests for Mechanical Tolerance/DFM, Enterprise `.cad-pack`, and 3D HLR/Fixture Hardening.

Covers all P1 audit remediations:
1. `tolerance_and_dfm.py`:
   - Dedicated ISO 286-2 / GB/T 1800.2 hole `J6, J7, J8` upper-deviation table (`Ø40 J7 == +14 / -11 um`),
     `Delta = 0` for `D <= 3 mm`, shaft `j5..j8` parity, and full `A..ZC / a..zc` fundamental deviation tables
     (`H7/a11`, `H7/t6`, `H7/u6`, `H7/v6`, `H7/x6`, `J7/h6`, fine sub-steps `30..40` vs `40..50`);
   - `audit_fit_and_gdt_on_dxf`: `INSERT` `ATTRIB` + nested block text scanning, parenthesized deviation checks
     (`Φ40H7(+0.025/0)`, `%%c50H7/k6`, MTEXT stacked tolerances), and datum-box vs GD&T frame consistency;
   - `audit_mechanical_dfm`: `req_lig` (`min_edge_margin_ratio`) enforcement, `$INSUNITS` scaling (`in`, `cm`, `m`),
     `OCS -> WCS` mirrored circle/polyline coordinates (`extrusion=(0,0,-1)`), and controlled `INSERT` flange/cap
     block expansion (while ignoring frame/titleblock layers).
2. `enterprise_pack.py`:
   - Zip-Slip & path traversal blocking (`..`, absolute paths, backslashes, symlinks) in `load_enterprise_pack`
     and `apply_enterprise_pack_to_dxf`;
   - Strict N-run idempotency (zero duplicate `ENT_TITLE_BLOCK` / `*_TITLEBLOCK` inserts, countersignature bars,
     or repeated symbol placements; constant entity count);
   - Atomic sibling temp-file + `os.replace` persistence supporting safe `source_dxf == output_dxf` in-place updates
     and uncorrupted rollback on error.
3. `modeling3d/` (`hlr_projector.py`, `brep_kernel.py`, `fixture_change_engine.py`, `assembly_mates.py`):
   - Zero-area degenerate triangle & NaN defense in HLR and sectioning;
   - Out-of-bounds cutting plane (`y_plane` outside bbox) honest Chinese warnings & `empty_section` metadata;
   - 3D DXF nested/mirrored `INSERT` mesh transformation preserving outward normals and HLR occlusion;
   - `fixture_change_engine` fastener spec upgrade override reset, GB/T 70.1 partial-thread (`b = 2d + 12`)
     effective thread engagement vs smooth-shank jamming guard, clearance fits, and envelope interference bounds.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import zipfile

import ezdxf
import numpy as np
import pytest

from cad_skill_core.geometry.entities import HatchEntity, LineEntity
from cad_skill_core.inspection.tolerance_and_dfm import (
    audit_fit_and_gdt_on_dxf,
    audit_mechanical_dfm,
    lookup_iso286_limit_deviations,
    solve_iso_fit,
    solve_single_zone_um,
)
from cad_skill_core.modeling3d.assembly_mates import verify_fastener_stack_independently
from cad_skill_core.modeling3d.brep_kernel import build_boolean_csg_3d_mesh, build_sweep_3d_mesh
from cad_skill_core.modeling3d.exporters import export_binary_stl
from cad_skill_core.modeling3d.fixture_change_engine import (
    DrillingJigConfig,
    parse_fixture_change_request,
    propagate_fixture_engineering_change,
    solve_fixture_mates_and_derived_state,
)
from cad_skill_core.modeling3d.hlr_projector import (
    extract_3d_mesh_from_dxf,
    load_3d_mesh_from_file,
    project_external_3d_file_to_2d,
    project_mesh_view_hlr,
    slice_mesh_section_front,
)
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import BooleanCSG3D, Box3D, CSGPrimitive3D, Sweep3D
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.standards.enterprise_pack import (
    apply_enterprise_pack_to_dxf,
    create_enterprise_pack,
    load_enterprise_pack,
)


# ===========================================================================
# 1. GB/T 1800.2 (ISO 286-2) Hole `J` Table, Full Zones & Fit/GD&T DXF Audit
# ===========================================================================


def test_iso286_hole_j_dedicated_table_and_full_engineering_fits() -> None:
    # P1 regression: Ø40 J7 MUST be +14 / -11 um (+0.014 / -0.011 mm), NOT +9 / -16 um!
    j7_40 = lookup_iso286_limit_deviations(40.0, "J7")
    assert j7_40["upper_um"] == pytest.approx(14.0)
    assert j7_40["lower_um"] == pytest.approx(-11.0)
    assert j7_40["upper_mm"] == pytest.approx(0.014)
    assert j7_40["lower_mm"] == pytest.approx(-0.011)

    # Check J6, J7, J8 across multiple ISO 286-2 diameter steps (0..500 mm)
    expected_hole_j = [
        (2.0, "J6", 2.0, -4.0),
        (2.0, "J7", 4.0, -6.0),
        (2.0, "J8", 6.0, -8.0),
        (6.0, "J7", 6.0, -6.0),
        (10.0, "J7", 8.0, -7.0),
        (25.0, "J6", 8.0, -5.0),
        (25.0, "J7", 12.0, -9.0),
        (25.0, "J8", 20.0, -13.0),
        (40.0, "J6", 10.0, -6.0),
        (40.0, "J8", 24.0, -15.0),
        (150.0, "J7", 26.0, -14.0),
        (450.0, "J7", 43.0, -20.0),
    ]
    for nom, zone, exp_es, exp_ei in expected_hole_j:
        z = solve_single_zone_um(nom, zone)
        assert (z["upper_um"], z["lower_um"]) == (exp_es, exp_ei), (nom, zone, z)

    # Delta = 0 rule for nominal_mm <= 3 mm on K7, M7, N7, P7
    assert (solve_single_zone_um(2.5, "K7")["upper_um"], solve_single_zone_um(2.5, "K7")["lower_um"]) == (0.0, -10.0)
    assert (solve_single_zone_um(2.5, "P7")["upper_um"], solve_single_zone_um(2.5, "P7")["lower_um"]) == (-6.0, -16.0)

    # Shaft j5..j8 verification & invalid J5 / j9 rejection
    assert (solve_single_zone_um(40.0, "j5")["upper_um"], solve_single_zone_um(40.0, "j5")["lower_um"]) == (6.0, -5.0)
    assert (solve_single_zone_um(40.0, "j6")["upper_um"], solve_single_zone_um(40.0, "j6")["lower_um"]) == (11.0, -5.0)
    assert (solve_single_zone_um(40.0, "j7")["upper_um"], solve_single_zone_um(40.0, "j7")["lower_um"]) == (15.0, -10.0)
    with pytest.raises(ValueError, match="J6, J7, J8"):
        solve_single_zone_um(40.0, "J5")
    with pytest.raises(ValueError, match="j5..j8"):
        solve_single_zone_um(40.0, "j9")

    # Full zone coverage: large clearance (a, b / A, B) and heavy interference (t, u, v, x, y, z / T..Z)
    fit_a11 = solve_iso_fit(callout="Ø40 H7/a11")
    assert fit_a11["fit_type"] == "clearance"
    assert (fit_a11["shaft"]["upper_um"], fit_a11["shaft"]["lower_um"]) == (-310.0, -470.0)

    fit_b11 = solve_iso_fit(callout="Ø45 B11/h11")
    assert fit_b11["fit_type"] == "clearance"
    assert (fit_b11["hole"]["upper_um"], fit_b11["hole"]["lower_um"]) == (340.0, 180.0)

    fit_j7h6 = solve_iso_fit(callout="Ø40 J7/h6")
    assert fit_j7h6["fit_type"] == "transition"
    assert fit_j7h6["max_clearance_mm"] == pytest.approx(0.030)
    assert fit_j7h6["min_clearance_mm"] == pytest.approx(-0.011)

    # Fine diameter sub-step distinction: (30, 40] vs (40, 50] for t, u, v, x, y, z!
    assert solve_iso_fit(callout="Ø40 H7/t6")["shaft"]["lower_um"] == pytest.approx(48.0)
    assert solve_iso_fit(callout="Ø45 H7/t6")["shaft"]["lower_um"] == pytest.approx(54.0)
    assert solve_iso_fit(callout="Ø40 H7/u6")["shaft"]["lower_um"] == pytest.approx(60.0)
    assert solve_iso_fit(callout="Ø45 H7/u6")["shaft"]["lower_um"] == pytest.approx(70.0)
    assert solve_iso_fit(callout="Ø40 H7/v6")["shaft"]["lower_um"] == pytest.approx(68.0)
    assert solve_iso_fit(callout="Ø40 H7/x6")["shaft"]["lower_um"] == pytest.approx(80.0)
    assert solve_iso_fit(callout="Ø50 H7/y6")["shaft"]["lower_um"] == pytest.approx(114.0)
    assert solve_iso_fit(callout="Ø50 H7/z6")["shaft"]["lower_um"] == pytest.approx(136.0)
    assert solve_iso_fit(callout="Ø60 T7/h6")["hole"] == {
        "zone": "T7",
        "kind": "hole",
        "it_grade": 7,
        "it_um": 30.0,
        "upper_um": -55.0,
        "lower_um": -85.0,
        "upper_mm": -0.055,
        "lower_mm": -0.085,
    }
    assert solve_iso_fit(callout="%%c50H7/k6")["fit_type"] == "transition"


def test_audit_fit_and_gdt_on_dxf_scans_attribs_blocks_brackets_and_datum_frames(tmp_path: Path) -> None:
    good_dxf = tmp_path / "good_gdt_fit.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lay in ("OUTLINE", "DIM", "TEXT"):
        doc.layers.add(lay)
    msp = doc.modelspace()

    # 1. Modelspace text & AutoCAD stacked MTEXT + %%c fit callouts
    msp.add_text("Φ40H7(+0.025/0)", dxfattribs={"layer": "DIM", "insert": (20, 120), "height": 3.5})
    msp.add_mtext(r"%%c50H7/k6 \P Φ40J7({\H0.7x;\S+0.014^-0.011;})", dxfattribs={"layer": "DIM", "insert": (20, 100)})

    # 2. Sub-assembly BLOCK with internal fit text + INSERT with ATTRIB fit callout & DATUM ATTRIB
    part_blk = doc.blocks.new("BEARING_HOUSING_SUB")
    part_blk.add_text("⌀30g6(-0.007/-0.020)", dxfattribs={"layer": "TEXT", "insert": (0, 0), "height": 3.0})
    part_blk.add_attdef("BORE_TOL", insert=(0, -8), text="Φ40u6(+0.076/+0.06)")
    part_blk.add_attdef("DATUM", insert=(0, -16), text="B")
    ins = msp.add_blockref("BEARING_HOUSING_SUB", (80, 80))
    ins.add_auto_attribs({"BORE_TOL": "Φ40u6(+0.076/+0.06)", "DATUM": "B"})

    # 3. Vector boxed Datum [A] + native TOLERANCE entity referencing A and B
    msp.add_lwpolyline([(10, 40), (16, 40), (16, 46), (10, 46)], close=True, dxfattribs={"layer": "DIM"})
    msp.add_text("A", dxfattribs={"layer": "TEXT", "insert": (13, 43), "height": 3.0})
    msp.new_entity(
        "TOLERANCE",
        dxfattribs={"layer": "DIM", "insert": (50, 43, 0), "content": r"{\Fgdt;r}%%v%%c0.015%%vA%%vB"},
    )

    doc.saveas(good_dxf)
    res_ok = audit_fit_and_gdt_on_dxf(good_dxf)
    assert res_ok["status"] == "passed", res_ok
    assert res_ok["defined_datums"] == ["A", "B"]
    assert res_ok["referenced_datums"] == ["A", "B"]
    assert len(res_ok["fit_callouts"]) == 5
    assert any(c["in_block"] is True and c["source_kind"] == "ATTRIB" for c in res_ok["fit_callouts"])
    assert any(c["in_block"] is True and c["source_kind"] == "TEXT" for c in res_ok["fit_callouts"])

    # Now create an adversarial DXF with wrong J7 bracket (+0.009/-0.016), undefined datum C,
    # form flatness referencing datum A, orientation perpendicularity missing datum, and orphan datum D
    bad_dxf = tmp_path / "bad_gdt_fit.dxf"
    doc_bad = ezdxf.readfile(good_dxf)
    msp_b = doc_bad.modelspace()
    msp_b.add_text("Φ40J7(+0.009/-0.016)", dxfattribs={"layer": "DIM", "insert": (20, 150), "height": 3.5})
    msp_b.add_text("Φ25H7(0/+0.021)", dxfattribs={"layer": "DIM", "insert": (20, 160), "height": 3.5})
    msp_b.add_text("[⊥|0.02|C]", dxfattribs={"layer": "DIM", "insert": (20, 170), "height": 3.5})
    msp_b.add_text("[⊥|0.02]", dxfattribs={"layer": "DIM", "insert": (20, 180), "height": 3.5})
    msp_b.add_text("[▱|0.01|A]", dxfattribs={"layer": "DIM", "insert": (20, 190), "height": 3.5})
    msp_b.add_text("[D]", dxfattribs={"layer": "DIM", "insert": (20, 200), "height": 3.5})
    doc_bad.saveas(bad_dxf)

    res_bad = audit_fit_and_gdt_on_dxf(bad_dxf)
    assert res_bad["status"] == "failed"
    codes = {i["code"] for i in res_bad["issues"]}
    assert "FIT_DEVIATION_MISMATCH" in codes
    assert "FIT_BRACKET_ORDER_INVERTED" in codes
    assert "GDT_UNDEFINED_DATUM_REF" in codes
    assert "GDT_DATUM_REQUIRED_MISSING" in codes
    assert "GDT_FORM_TOLERANCE_WITH_DATUM" in codes
    assert "GDT_ORPHAN_DATUM_SYMBOL" in codes


# ===========================================================================
# 2. Mechanical DFM Auditor (`req_lig`, `$INSUNITS`, OCS->WCS & Block Expand)
# ===========================================================================


def test_dfm_audit_req_lig_insunits_ocs_mirror_and_insert_flange_expansion(tmp_path: Path) -> None:
    # Bug A: edge_ligament = 5.0 mm > min_wall_thickness_mm (2.0 mm), BUT < req_lig = (1.5 - 0.5)*12 = 12.0 mm!
    lig_dxf = tmp_path / "edge_ratio.dxf"
    doc_a = ezdxf.new("R2018")
    doc_a.header["$INSUNITS"] = 4
    msp_a = doc_a.modelspace()
    msp_a.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp_a.add_circle((60, 11.0), 6.0, dxfattribs={"layer": "OUTLINE"})  # d=12, r=6, center_y=11 -> lig=5.0 mm
    doc_a.saveas(lig_dxf)

    dfm_a = audit_mechanical_dfm(dxf_path=lig_dxf, min_wall_thickness_mm=2.0, min_edge_margin_ratio=1.5)
    edge_issues = [i for i in dfm_a["issues"] if i["code"] == "DFM_HOLE_EDGE_MARGIN_LOW"]
    assert len(edge_issues) == 1
    assert edge_issues[0]["edge_ligament_mm"] == pytest.approx(5.0, abs=1e-3)
    assert edge_issues[0]["required_mm"] == pytest.approx(12.0, abs=1e-3)

    # Bug B: $INSUNITS scaling — Inch ($INSUNITS=1 -> 25.4) & Meter ($INSUNITS=6 -> 1000.0)
    inch_ok_dxf = tmp_path / "inch_ok.dxf"
    doc_in = ezdxf.new("R2018")
    doc_in.header["$INSUNITS"] = 1  # Inches!
    msp_in = doc_in.modelspace()
    msp_in.add_lwpolyline([(0, 0), (6.0, 0), (6.0, 4.0), (0, 4.0)], close=True)
    # Two Ø0.5" (12.7 mm) holes with 0.5" (12.7 mm) net ligament and 1.25" (31.75 mm) edge ligament -> SAFE!
    msp_in.add_circle((2.0, 2.0), 0.25)
    msp_in.add_circle((3.0, 2.0), 0.25)
    doc_in.saveas(inch_ok_dxf)

    res_in_ok = audit_mechanical_dfm(dxf_path=inch_ok_dxf, min_wall_thickness_mm=2.0)
    assert res_in_ok["status"] == "passed", res_in_ok
    assert res_in_ok["unit_scale_to_mm"] == pytest.approx(25.4)

    # Add a third Ø0.5" hole only 0.54" away (net ligament = 0.04" = 1.016 mm < 2.0 mm) -> MUST FAIL!
    msp_in.add_circle((3.54, 2.0), 0.25)
    inch_bad_dxf = tmp_path / "inch_thin.dxf"
    doc_in.saveas(inch_bad_dxf)
    res_in_bad = audit_mechanical_dfm(dxf_path=inch_bad_dxf, min_wall_thickness_mm=2.0)
    assert res_in_bad["status"] == "failed"
    thin_in = [i for i in res_in_bad["issues"] if i["code"] == "DFM_THIN_WALL_RISK"]
    assert any(abs(i["wall_mm"] - 1.016) < 0.02 for i in thin_in)

    # Bug C-1: Mirrored OCS circle (`extrusion=(0, 0, -1)`) whose WCS X is +85.0 (raw OCS X is -85.0!)
    ocs_dxf = tmp_path / "mirrored_ocs.dxf"
    doc_ocs = ezdxf.new("R2018")
    doc_ocs.header["$INSUNITS"] = 4
    msp_ocs = doc_ocs.modelspace()
    msp_ocs.add_lwpolyline([(0, 0), (150, 0), (150, 100), (0, 100)], close=True)
    msp_ocs.add_circle((-85.0, 50.0, 0.0), 5.0, dxfattribs={"extrusion": (0.0, 0.0, -1.0)})  # WCS = (+85, 50)
    msp_ocs.add_circle((96.2, 50.0, 0.0), 5.0)  # WCS distance = 11.2 mm -> ligament = 1.2 mm < 2.0 mm!
    doc_ocs.saveas(ocs_dxf)

    res_ocs = audit_mechanical_dfm(dxf_path=ocs_dxf, min_wall_thickness_mm=2.0)
    assert res_ocs["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 1.2) < 0.02 for i in res_ocs["issues"])

    # Bug C-2: Standard flange `INSERT` block with bolt holes too close to outer rim & central hub boss,
    # plus a titleblock `INSERT` on FRAME whose decorative logo circles MUST be ignored!
    blk_dxf = tmp_path / "flange_block_dfm.dxf"
    doc_blk = ezdxf.new("R2018")
    doc_blk.header["$INSUNITS"] = 4
    for lay in ("FRAME", "OUTLINE"):
        doc_blk.layers.add(lay)

    tb_blk = doc_blk.blocks.new("INST_TITLEBLOCK")
    tb_blk.add_circle((0, 0), 4.0)
    tb_blk.add_circle((8.5, 0), 4.0)  # 0.5 mm apart inside titleblock -> must NOT trigger DFM!

    fl_blk = doc_blk.blocks.new("STD_ENDCAP_DN80")
    fl_blk.add_circle((0, 0), 50.0, dxfattribs={"layer": "OUTLINE"})  # Outer rim R=50
    fl_blk.add_circle((0, 0), 32.0, dxfattribs={"layer": "OUTLINE"})  # Central hub boss R=32
    # Bolt hole r=6 (d=12) at x=42.8 -> rim ligament = 50 - 42.8 - 6 = 1.2 mm (<2.0 thin wall & <8.4 edge margin)
    # and hub clearance = 42.8 - 32 - 6 = 4.8 mm < 0.85*6 = 5.1 mm (wrench interference!)
    fl_blk.add_circle((42.8, 0), 6.0, dxfattribs={"layer": "OUTLINE"})

    msp_blk = doc_blk.modelspace()
    msp_blk.add_blockref("INST_TITLEBLOCK", (380, 20), dxfattribs={"layer": "FRAME"})
    fl_ins = msp_blk.add_blockref("STD_ENDCAP_DN80", (160, 150), dxfattribs={"layer": "OUTLINE", "xscale": -1.0, "yscale": 1.0})
    doc_blk.saveas(blk_dxf)

    res_blk = audit_mechanical_dfm(dxf_path=blk_dxf, min_wall_thickness_mm=2.0, min_edge_margin_ratio=1.2)
    blk_codes = {i["code"] for i in res_blk["issues"]}
    assert "DFM_THIN_WALL_RISK" in blk_codes
    assert "DFM_HOLE_EDGE_MARGIN_LOW" in blk_codes
    assert "DFM_WRENCH_CLEARANCE_INTERFERENCE" in blk_codes
    for iss in res_blk["issues"]:
        assert str(fl_ins.dxf.handle).upper() in iss["handles"]


# ===========================================================================
# 3. Enterprise `.cad-pack`: Zip-Slip Security, Idempotency & Atomic Replace
# ===========================================================================


def test_enterprise_pack_rejects_link_outside_unpacked_directory(tmp_path: Path, external_file_link) -> None:
    pack = create_enterprise_pack(
        tmp_path / "clean_inst", pack_id="cn-mech-2026",
        organization_name="华东重工设计研究院", org_code="ECMI",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "outside_secret.yaml"
    with zipfile.ZipFile(pack["pack_path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        secret.write_bytes(archive.read("standard.yaml"))
    root = tmp_path / "dir_pack"
    root.mkdir()
    manifest["standard_yaml"] = external_file_link(root, secret)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="escaped"):
        load_enterprise_pack(root)


def test_enterprise_pack_zip_slip_traversal_idempotency_and_atomic_inplace(tmp_path: Path) -> None:
    valid_pack_info = create_enterprise_pack(
        tmp_path / "clean_inst",
        pack_id="cn-mech-2026",
        organization_name="华东重工设计研究院",
        org_code="ECMI",
        include_countersign_bar=True,
    )
    valid_pack_zip = Path(valid_pack_info["pack_path"])
    with zipfile.ZipFile(valid_pack_zip, "r") as zf:
        clean_std_bytes = zf.read("standard.yaml")
        clean_man = json.loads(zf.read("manifest.json").decode("utf-8"))

    # 1. Zip-Slip / Path-Traversal attacks in `.cad-pack.zip` and unpacked directory
    outside_secret = tmp_path / "outside_secret.yaml"
    outside_secret.write_bytes(clean_std_bytes)

    for idx, bad_manifest_patch in enumerate(
        [
            {"standard_yaml": "../outside_secret.yaml"},
            {"standard_yaml": str(outside_secret)},
            {"custom_blocks_dxf": "../../evil_blocks.dxf"},
            {"custom_blocks_dxf": r"..\evil_blocks.dxf"},
        ]
    ):
        evil_zip = tmp_path / f"evil_{idx}.cad-pack.zip"
        bad_man = {**clean_man, **bad_manifest_patch}
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("manifest.json", json.dumps(bad_man))
            zf.writestr("standard.yaml", clean_std_bytes)
        with pytest.raises(ValueError):
            load_enterprise_pack(evil_zip)

    # Archive containing an extra Zip-Slip member `../pwned.txt` even if manifest looks clean
    slip_entry_zip = tmp_path / "slip_member.cad-pack.zip"
    with zipfile.ZipFile(slip_entry_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(clean_man))
        zf.writestr("standard.yaml", clean_std_bytes)
        zf.writestr("../pwned.txt", b"malicious")
    with pytest.raises(ValueError, match="traversal|unsafe|forbidden"):
        load_enterprise_pack(slip_entry_zip)
    assert not (tmp_path / "pwned.txt").exists()

    # 2. N-run Idempotency + In-Place `source_dxf == output_dxf` Atomic Save
    target_dxf = tmp_path / "part_inplace.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lay in ("FRAME", "OUTLINE", "THIN", "TEXT"):
        doc.layers.add(lay)
    msp = doc.modelspace()
    msp.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(100, 90), (260, 90), (260, 200), (100, 200)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((180, 145), 20.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(target_dxf)

    counts_per_run: list[int] = []
    symbols = [{"symbol": "hex_bolt_m12", "x": 70.0, "y": 145.0}]
    for seq in (1, 2, 3):
        res = apply_enterprise_pack_to_dxf(
            target_dxf,
            valid_pack_zip,
            target_dxf,  # In-place `source_dxf == output_dxf`!
            discipline="MECH",
            sequence_no=seq,
            insert_symbols=symbols,
        )
        assert res["status"] == "passed"
        assert res["audit_error_count"] == 0
        reopened = ezdxf.readfile(target_dxf)
        alive = [e for e in reopened.modelspace() if e.is_alive]
        counts_per_run.append(len(alive))
        tb_inserts = [e for e in alive if e.dxftype() == "INSERT" and "TITLE" in str(e.dxf.name).upper()]
        bolt_inserts = [e for e in alive if e.dxftype() == "INSERT" and str(e.dxf.name) == "STD_HEX_BOLT_M12"]
        dept_texts = [e for e in alive if e.dxftype() == "TEXT" and str(e.dxf.text) in {"工艺", "结构", "电气", "标准化"}]
        assert len(tb_inserts) == 1
        assert len(bolt_inserts) == 1
        assert len(dept_texts) == 4
        assert tb_inserts[0].attribs[3].dxf.text == f"ECMI-MECH-{seq:04d}" or any(
            a.dxf.tag == "DRAWING_NO" and a.dxf.text == f"ECMI-MECH-{seq:04d}" for a in tb_inserts[0].attribs
        )

    assert counts_per_run[0] == counts_per_run[1] == counts_per_run[2]

    # Switching to a second enterprise pack with a different block_name also replaces cleanly without ghosting
    second_pack = create_enterprise_pack(
        tmp_path / "north_inst",
        pack_id="bj-inst-2026",
        organization_name="北方机械设计院",
        org_code="BJMI",
        include_countersign_bar=True,
    )
    apply_enterprise_pack_to_dxf(target_dxf, second_pack["pack_path"], target_dxf, insert_symbols=symbols)
    reopened_2 = ezdxf.readfile(target_dxf)
    alive_2 = [e for e in reopened_2.modelspace() if e.is_alive]
    assert len(alive_2) == counts_per_run[0]
    tb_names = [str(e.dxf.name) for e in alive_2 if e.dxftype() == "INSERT" and "TITLE" in str(e.dxf.name).upper()]
    assert tb_names == ["BJMI_TITLEBLOCK"]

    # 3. Atomic rollback on exception: target_dxf must remain byte-for-byte intact and leave 0 temp files
    digest_before = sha256_file(target_dxf)
    with pytest.raises(KeyError, match="unknown_ghost_symbol"):
        apply_enterprise_pack_to_dxf(
            target_dxf,
            valid_pack_zip,
            target_dxf,
            insert_symbols=[{"symbol": "unknown_ghost_symbol", "x": 10.0, "y": 10.0}],
        )
    assert sha256_file(target_dxf) == digest_before
    assert list(tmp_path.glob(".*.tmp-*")) == []


# ===========================================================================
# 4. 3D HLR, B-Rep & Fixture Change Engine Robustness
# ===========================================================================


def test_hlr_degenerate_triangles_out_of_bounds_section_and_nested_insert_3d_dxf(tmp_path: Path) -> None:
    # 1. Degenerate zero-area triangles (repeated vertex & collinear sliver) -> zero NaN, zero ghost creases
    box_mesh = build_solid_mesh(Box3D(kind="box", source_id="b1", width=40.0, depth=30.0, height=20.0))
    clean_front = project_mesh_view_hlr(box_mesh, "front", source_id="b1")

    extra_verts = np.vstack([box_mesh.vertices, [[0.0, -15.0, 10.0], [10.0, -15.0, 10.0], [20.0, -15.0, 10.0]]])
    n0 = box_mesh.vertices.shape[0]
    deg_faces = np.vstack(
        [
            box_mesh.faces,
            [[0, 0, 1], [n0, n0 + 1, n0 + 2]],  # repeated-index face + collinear 0-area sliver!
        ]
    ).astype(np.int32)
    dirty_mesh = SolidMesh3D(
        vertices=extra_verts,
        faces=deg_faces,
        expected_volume_mm3=box_mesh.expected_volume_mm3,
        expected_bbox_mm=box_mesh.expected_bbox_mm,
    )
    dirty_front = project_mesh_view_hlr(dirty_mesh, "front", source_id="b1")
    assert len(dirty_front) == len(clean_front)
    for ent in dirty_front:
        if isinstance(ent, LineEntity):
            assert all(math.isfinite(v) for v in (*ent.start, *ent.end))

    # Non-finite NaN vertex coordinates rejected cleanly
    nan_verts = box_mesh.vertices.copy()
    nan_verts[0, 0] = float("nan")
    nan_mesh = SolidMesh3D(vertices=nan_verts, faces=box_mesh.faces, expected_volume_mm3=1.0, expected_bbox_mm=box_mesh.expected_bbox_mm)
    with pytest.raises(ValueError, match="NaN|non-finite"):
        project_mesh_view_hlr(nan_mesh, "front", source_id="nan")

    # 2. Cutting plane outside model bounding box (`y in [-15, +15]`, cut at `y = +200` and `y = -200`)
    sec_rep_front: dict[str, object] = {}
    ents_above = slice_mesh_section_front(box_mesh, source_id="b1", y_plane=200.0, section_report=sec_rep_front)
    assert ents_above == []
    assert sec_rep_front["plane_within_bbox"] is False
    assert sec_rep_front["empty_section"] is True
    assert sec_rep_front["hatch_region_count"] == 0
    assert any("超出模型包围盒" in str(w) for w in sec_rep_front["warnings"])  # type: ignore[attr-defined]

    stl_box = export_binary_stl(box_mesh, tmp_path / "box.stl")
    proj_oob = project_external_3d_file_to_2d(
        stl_box,
        tmp_path / "oob_section_out",
        section_mode="full",
        y_plane=200.0,
    )
    assert proj_oob["status"] == "passed"
    assert proj_oob["empty_section"] is True
    assert proj_oob["hatch_count"] == 0
    assert proj_oob["section_metadata"]["plane_within_bbox"] is False
    assert proj_oob["section_metadata"]["fallback_unsectioned_projection"] is True
    assert any("超出模型包围盒" in w for w in proj_oob["warnings"])

    # 3. 3D DXF with 2-level nested + mirrored `INSERT` (`xscale=-1` flips determinant -> must preserve outward normals & occlusion!)
    dxf_3d = tmp_path / "nested_mirrored_3d.dxf"
    doc3d = ezdxf.new("R2010")
    doc3d.header["$INSUNITS"] = 5  # Centimetres (10x -> mm)!
    leaf_blk = doc3d.blocks.new("SHIELD_WALL_CM")
    m_wall = leaf_blk.add_mesh()
    # 4 cm x 1 cm x 4 cm front wall in cm -> 40 x 10 x 40 mm
    with m_wall.edit_data() as md:
        md.vertices = [
            (0, 0, 0), (4, 0, 0), (4, 1, 0), (0, 1, 0),
            (0, 0, 4), (4, 0, 4), (4, 1, 4), (0, 1, 4),
        ]
        md.faces = [
            (0, 3, 2, 1),  # bottom -Z
            (4, 5, 6, 7),  # top +Z
            (0, 1, 5, 4),  # front -Y
            (2, 3, 7, 6),  # back +Y
            (1, 2, 6, 5),  # right +X
            (3, 0, 4, 7),  # left -X
        ]

    mid_blk = doc3d.blocks.new("SUB_UNIT")
    mid_blk.add_blockref("SHIELD_WALL_CM", (0, 0, 0), dxfattribs={"xscale": 1.0, "yscale": 1.0, "zscale": 1.0})

    msp3d = doc3d.modelspace()
    # Mirrored top-level INSERT (`xscale=-1`): spans X in [-4, 0] cm = [-40, 0] mm, Y in [0, 1] cm = [0, 10] mm, Z in [0, 4] cm = [0, 40] mm
    msp3d.add_blockref("SUB_UNIT", (0, 0, 0), dxfattribs={"xscale": -1.0, "yscale": 1.0, "zscale": 1.0})
    # Small 2x2x2 cm (20x20x20 mm) cube placed BEHIND the mirrored wall at X in [-3, -1] cm, Y in [2, 4] cm, Z in [1, 3] cm
    rear_blk = doc3d.blocks.new("REAR_BOSS_CM")
    m_rear = rear_blk.add_mesh()
    with m_rear.edit_data() as md_r:
        md_r.vertices = [
            (-3, 2, 1), (-1, 2, 1), (-1, 4, 1), (-3, 4, 1),
            (-3, 2, 3), (-1, 2, 3), (-1, 4, 3), (-3, 4, 3),
        ]
        md_r.faces = [
            (0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
            (2, 3, 7, 6), (1, 2, 6, 5), (3, 0, 4, 7),
        ]
    msp3d.add_blockref("REAR_BOSS_CM", (0, 0, 0))
    doc3d.saveas(dxf_3d)

    loaded_dxf_mesh = load_3d_mesh_from_file(dxf_3d)
    assert extract_3d_mesh_from_dxf(doc3d).vertices.shape == loaded_dxf_mesh.vertices.shape
    # Unit scaled from cm -> mm (40 mm X/Z span, positive signed volume despite mirrored INSERT!)
    bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, bmax_z = loaded_dxf_mesh.actual_bbox_mm()
    assert (bmax_x - bmin_x) == pytest.approx(40.0)
    assert (bmax_y - bmin_y) == pytest.approx(40.0)
    assert (bmax_z - bmin_z) == pytest.approx(40.0)
    assert loaded_dxf_mesh.signed_volume_mm3() == pytest.approx(40 * 10 * 40 + 20 * 20 * 20, rel=1e-3)

    # Rear boss at [10..30, 10..30] in front view MUST be occluded onto HIDDEN layer by the mirrored front wall!
    ents_3ddxf = project_mesh_view_hlr(loaded_dxf_mesh, "front", source_id="dxf3d")
    hid_dxf = [e for e in ents_3ddxf if isinstance(e, LineEntity) and e.layer == "HIDDEN"]
    assert len(hid_dxf) >= 4

    # 4. B-Rep kernel boundary guards
    with pytest.raises(ValueError, match="bore_diameter"):
        build_sweep_3d_mesh(
            Sweep3D(
                kind="sweep_3d",
                source_id="sw_bad",
                outer_diameter=20.0,
                bore_diameter=20.0,
                path_points=[(0.0, 0.0, 0.0), (0.0, 0.0, 40.0)],
            )
        )
    with pytest.raises(ValueError, match="mode='add'|subtract"):
        build_boolean_csg_3d_mesh(
            BooleanCSG3D(
                kind="boolean_csg_3d",
                source_id="csg_bad",
                primitives=[
                    CSGPrimitive3D(shape="box", mode="subtract", width=20.0, depth=20.0, height=20.0),
                    CSGPrimitive3D(shape="sphere", mode="add", diameter=15.0),
                ],
            )
        )


def test_fixture_change_fastener_engagement_shank_jam_and_interference_boundaries(tmp_path: Path) -> None:
    # 1. Upgrading fastener_size (M8 -> M12) resets stale M8 cbore_depth_override_mm so M12 gets proper 12.5 mm seat
    cfg_m8_custom = DrillingJigConfig(base_thickness=24.0, fastener_size="M8", cbore_depth_override_mm=8.5)
    cfg_m12, deltas = parse_fixture_change_request(cfg_m8_custom, change_prompt="把紧固件规格升级为 M12")
    assert cfg_m12.fastener_size == "M12"
    assert cfg_m12.cbore_depth_override_mm is None
    assert "fastener_size" in deltas

    solved_m12 = solve_fixture_mates_and_derived_state(cfg_m12)
    assert solved_m12["fastener_available"] is True
    assert solved_m12["cbore_depth_mm"] == pytest.approx(12.5)
    assert solved_m12["through_hole_clearance_mm"] == pytest.approx(1.5)  # 13.5 - 12.0
    assert solved_m12["cbore_head_clearance_mm"] == pytest.approx(2.0)    # 20.0 - 18.0
    assert solved_m12["cbore_washer_clearance_mm"] == pytest.approx(2.0)  # 20.0 - 18.0
    assert solved_m12["fastener_spec_str"] == "GB/T 70.1 M12×40"
    assert solved_m12["actual_subplate_engagement_mm"] == pytest.approx(25.5)

    # Full end-to-end 3D STEP/GLB + 2D DXF propagation with M12 upgrade passes zero-residual verification
    rep_m12 = propagate_fixture_engineering_change(
        tmp_path / "jig_m12_upgrade",
        baseline_config=cfg_m8_custom,
        change_prompt="把紧固件规格升级为 M12",
    )
    assert rep_m12["status"] == "passed", rep_m12["verification"]
    assert rep_m12["verification"]["passed"] is True

    # 2. GB/T 70.1 partial-thread effective engagement (`b = 2d + 12 = 24 mm` for M6) & smooth-shank jamming guard:
    # With base_thickness=16.0, M6 cbore=6.5 -> clamped_web=9.5, washer=1.6 -> grip_stack=11.1 mm.
    # Asking for 4.3*d = 25.8 mm engagement (> b=24 mm!) would pick M6x40 (unthreaded shank = 16 mm > 11.1 mm) if unchecked!
    cfg_jam = DrillingJigConfig(base_thickness=16.0, fastener_size="M6", subplate_engagement_factor_d=4.3)
    solved_jam = solve_fixture_mates_and_derived_state(cfg_jam)
    assert solved_jam["fastener_available"] is False
    assert solved_jam["shank_jam_interference"] is True
    assert solved_jam["fastener_spec_str"] == "无可用规格"
    assert "光杆段" in str(solved_jam["selection_error_zh"])

    ind_jam = verify_fastener_stack_independently(
        standard_kind="blind_socket_cap_gbt70",
        fastener_spec_str="GB/T 70.1 M6×40",
        selected_length_mm=40,
        grip_thickness_mm=9.5,
        washer_stack_mm=1.6,
        min_required_engagement_or_protrusion_mm=25.8,
    )
    assert ind_jam["passed"] is False
    assert ind_jam["shank_jam_interference"] is True

    # 3. Envelope interference boundaries on DrillingJigConfig:
    # (a) Overhanging bushing_flange_diameter colliding with counterbores
    with pytest.raises(ValueError, match="bushing flange|boss"):
        DrillingJigConfig(bushing_flange_diameter=112.0)

    # (b) Pairwise adjacent counterbore collision when pitch is narrower than cbore_d + 3.0 mm
    with pytest.raises(ValueError, match="adjacent|counterbores"):
        DrillingJigConfig(fastener_size="M12", hole_pitch_y=22.0, boss_diameter=28.0, bushing_bore_diameter=12.0, bushing_flange_diameter=20.0)

    # (c) Large rounded corner_radius breaking through corner counterbores
    with pytest.raises(ValueError, match="corner"):
        DrillingJigConfig(hole_pitch_x=130.0, hole_pitch_y=80.0, corner_radius=30.0)

    # (d) Shallow cbore_depth_override_mm unable to seat spring washer or protruding above locating boss plane
    with pytest.raises(ValueError, match="shallow"):
        DrillingJigConfig(fastener_size="M12", cbore_depth_override_mm=2.5)
    with pytest.raises(ValueError, match="screw head top"):
        DrillingJigConfig(base_thickness=18.0, boss_height=5.0, fastener_size="M12", cbore_depth_override_mm=4.5)
