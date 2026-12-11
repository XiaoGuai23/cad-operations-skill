"""Regression suite for all 8 reproduced counterexamples in `CAD 技能复核 · 2026-12-05`.

Covers:
1. P1 `revision/redline_pdf.py`: 80% centered rasterized A3 two-hole PDF with native `/Annot` on left hole
   never promotes via paper size to `exact_1to1_sheet_overlay` (`pending_confirmation`, 0 edits, right hole untouched);
   explicit `calibration_points` edits left hole to Ø18 while keeping right hole Ø8; mismatched source Ø spec blocks edit.
2. P1 `standards/enterprise_pack.py`: Frameless drawing with `TB_01` terminal-block `INSERT` far from title-block
   corner preserves `TB_01`; post-pack deletion of `TB_01` fails `audit_against_enterprise_pack` (`OUTSIDE_ZONE_ENTITY_DELETED`).
3. P1 `environmental/wwtp_yard_and_storm.py`: `DN1000` vertical riser + `DN100` inclined pipe detects `-0.162 m`
   (`0.162 m` 3D penetration) on full-length pipe identically to sub-segment; `+4 m` raised control passes.
4. P1 `hvac/models.py` & CLI: 100 kW model with `G1.dn="TBD"` or `G1.flow_kg_h=-3440` or unbalanced `G1.flow_kg_h=1200`
   fails both `audit-hvac` and `generate-hvac` while retaining `unverified_segments`.
5. P1 `hvac/models.py`, `cli.py`, `hvac/auditor.py`: 2-story (`1F + 2F`) model generates `首层供暖平面图` + `二层供暖平面图`
   (4 sheets total, zero `二至四层`/`五层` titles), and DXF title readback rejects tampered `二至四层`/`五层` sheets.
6. P1 `mcp/security.py` & `mcp/http_app.py`: Starlette 0.37.2 `cls(app=app, **options)` keyword middleware instantiation
   and live HTTP `/api/v1/health`, `/studio`, and `/api/v1/hvac/generate` requests succeed.
7. P1 `scripts/sync_agent_skills.py`: `KeyboardInterrupt` injected immediately after `os.replace(live_fs, bak_fs)`
   restores `cad-operations` and all pre-existing skills without losing the main entry or deleting un-restored backups.
8. P2 `cad_drivers/vector_pdf_delivery.py`: Swapping red `0.18 mm` and blue `0.80 mm` strokes between two lines at
   different coordinates fails `verify_pdf_ctb_plot_styles` with `CTB_ENTITY_PLOT_STYLE_MISMATCH`.
"""

from __future__ import annotations

import hashlib
import json
from math import isclose
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
import zlib

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)
import pytest
from reportlab.pdfgen import canvas as rl_canvas

from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    MM_TO_PT,
    export_dxf_vector_pdf_with_ctb,
    verify_pdf_ctb_plot_styles,
)
from cad_skill_core.environmental.wwtp_yard_and_storm import (
    audit_yard_piping_clashes,
    generate_wwtp_yard_piping_bundle,
)
from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    SpecialtyDeviceNode,
    audit_hvac_drawing_set,
    validate_heating_network_model,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.revision.redline_pdf import run_redline_pdf_to_closeout
from cad_skill_core.standards.enterprise_pack import (
    apply_enterprise_pack_to_dxf,
    audit_against_enterprise_pack,
    create_enterprise_pack,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNTIME_SRC = REPO_ROOT / "runtime" / "cad-2d-skill" / "src"


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(RUNTIME_SRC),
    }
    return subprocess.run(
        [sys.executable, "-m", "cad_skill_core.cli", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _make_two_hole_a3_dxf(path: Path, *, with_frame: bool = True) -> tuple[Path, str, str]:
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    if with_frame:
        msp.add_lwpolyline(
            [(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)],
            close=True,
            dxfattribs={"layer": "FRAME"},
        )
    c_left = msp.add_circle((30.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"})
    c_right = msp.add_circle((66.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)
    return path, str(c_left.dxf.handle).upper(), str(c_right.dxf.handle).upper()


def _build_80pct_centered_raster_redline_pdf(pdf_path: Path) -> tuple[tuple[float, float], tuple[float, float]]:
    """Build an A3 PDF with an 80% centered raster `/Image` XObject and a native `/Annot` on the left hole.

    Notice why 80% centered on A3 (`420 x 297 mm`) was such a subtle trap:
    - 80% centered places CAD `(0, 0)` at `(42.0 mm, 29.7 mm)` on the A3 page;
    - Left hole CAD `(30.0, 150.0)` lands at `42.0 + 0.8 * 30.0 = 66.0 mm` in PDF X — right on top of
      the right hole's unscaled CAD X (`66.0 mm`) if paper-size 1:1 registration is falsely assumed!
    """
    page_w = 420.0 * MM_TO_PT
    page_h = 297.0 * MM_TO_PT
    scale_80 = 0.80 * MM_TO_PT
    ox = 0.10 * page_w
    oy = 0.10 * page_h

    left_pdf = (ox + 30.0 * scale_80, oy + 150.0 * scale_80)
    right_pdf = (ox + 66.0 * scale_80, oy + 150.0 * scale_80)

    writer = PdfWriter()
    page = writer.add_blank_page(width=page_w, height=page_h)

    # Create a real raster `/Image` XObject painted across the 80% centered area via `q ... cm /Im0 Do Q`
    img_w_px, img_h_px = 84, 60
    raw_rgb = bytearray([250, 250, 250] * (img_w_px * img_h_px))
    img_stream = StreamObject()
    img_stream._data = zlib.compress(bytes(raw_rgb))
    img_stream[NameObject("/Type")] = NameObject("/XObject")
    img_stream[NameObject("/Subtype")] = NameObject("/Image")
    img_stream[NameObject("/Width")] = NumberObject(img_w_px)
    img_stream[NameObject("/Height")] = NumberObject(img_h_px)
    img_stream[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
    img_stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    img_stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    img_ref = writer._add_object(img_stream)

    res_dict = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): img_ref})}
    )
    page[NameObject("/Resources")] = res_dict

    content_ops = f"q {0.80 * page_w:.4f} 0 0 {0.80 * page_h:.4f} {ox:.4f} {oy:.4f} cm /Im0 Do Q\n".encode("ascii")
    cs = DecodedStreamObject()
    cs.set_data(content_ops)
    page[NameObject("/Contents")] = writer._add_object(cs)

    # Native PDF `/Annot` circling ONLY the rasterized LEFT hole (`left_pdf`)
    pad = 10.0
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject(
                [
                    FloatObject(left_pdf[0] - pad),
                    FloatObject(left_pdf[1] - pad),
                    FloatObject(left_pdf[0] + pad),
                    FloatObject(left_pdf[1] + pad),
                ]
            ),
            NameObject("/C"): ArrayObject([FloatObject(0.92), FloatObject(0.08), FloatObject(0.08)]),
            NameObject("/Contents"): TextStringObject("改为 Ø18"),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    with pdf_path.open("wb") as fh:
        writer.write(fh)
    return left_pdf, right_pdf


# ==============================================================================
# 1. P1 · 扫描版红线会改错孔并销项
# ==============================================================================
def test_p1_raster_80pct_redline_pdf_blocks_wrong_hole_mutation_until_calibrated(tmp_path: Path) -> None:
    dxf_path, h_left, h_right = _make_two_hole_a3_dxf(tmp_path / "two_holes_a3.dxf", with_frame=True)
    raster_pdf = tmp_path / "raster_80pct_redline.pdf"
    left_pdf_pt, right_pdf_pt = _build_80pct_centered_raster_redline_pdf(raster_pdf)

    # 1. Uncalibrated 80% raster PDF MUST NOT claim `exact_1to1_sheet_overlay` or mutate the right hole!
    res_uncal = run_redline_pdf_to_closeout(dxf_path, raster_pdf, tmp_path / "out_raster_uncal")
    assert res_uncal["registration_confidence"] == "uncalibrated_page_fallback"
    assert res_uncal["status"] == "pending_confirmation"
    assert res_uncal["checks_passed"] is False
    assert res_uncal["executed_count"] == 0
    assert res_uncal["page_associations"][0]["has_raster_image"] is True

    after_uncal = ezdxf.readfile(res_uncal["revised_dxf"])
    by_h_uncal = {str(e.dxf.handle).upper(): e for e in after_uncal.modelspace() if e.is_alive}
    assert isclose(2.0 * float(by_h_uncal[h_left].dxf.radius), 8.0, abs_tol=1e-4)
    assert isclose(2.0 * float(by_h_uncal[h_right].dxf.radius), 8.0, abs_tol=1e-4)

    # 2. Supplying explicit `calibration_points` accurately edits the LEFT hole (`Ø18`) and keeps RIGHT hole (`Ø8`)
    res_cal = run_redline_pdf_to_closeout(
        dxf_path,
        raster_pdf,
        tmp_path / "out_raster_calibrated",
        calibration_points=[
            {"pdf": list(left_pdf_pt), "cad": [30.0, 150.0]},
            {"pdf": list(right_pdf_pt), "cad": [66.0, 150.0]},
        ],
    )
    assert res_cal["registration_confidence"] == "explicit_calibration"
    assert res_cal["status"] == "checks_passed", res_cal
    assert res_cal["checks_passed"] is True
    assert res_cal["executed_count"] == 1

    after_cal = ezdxf.readfile(res_cal["revised_dxf"])
    by_h_cal = {str(e.dxf.handle).upper(): e for e in after_cal.modelspace() if e.is_alive}
    assert isclose(2.0 * float(by_h_cal[h_left].dxf.radius), 18.0, abs_tol=1e-3)
    assert isclose(2.0 * float(by_h_cal[h_right].dxf.radius), 8.0, abs_tol=1e-4)

    # 3. Pre-closeout target-entity source spec check: `"Ø12改为Ø18"` on an `Ø8` hole refuses blind mutation
    mismatch_pdf = tmp_path / "mismatch_spec.pdf"
    reader = PdfReader(str(raster_pdf))
    writer = PdfWriter()
    pg = reader.pages[0]
    pg["/Annots"][0].get_object()[NameObject("/Contents")] = TextStringObject("Ø12改为Ø18")
    writer.add_page(pg)
    with mismatch_pdf.open("wb") as fh:
        writer.write(fh)

    res_mm = run_redline_pdf_to_closeout(
        dxf_path,
        mismatch_pdf,
        tmp_path / "out_mismatch",
        calibration_points=[
            {"pdf": list(left_pdf_pt), "cad": [30.0, 150.0]},
            {"pdf": list(right_pdf_pt), "cad": [66.0, 150.0]},
        ],
    )
    assert res_mm["status"] == "pending_confirmation"
    assert res_mm["executed_count"] == 0


# ==============================================================================
# 2. P1 · 院标套图会删掉普通接线端子
# ==============================================================================
def test_p1_enterprise_pack_preserves_tb_01_terminal_block_and_audits_outside_entities(tmp_path: Path) -> None:
    pack_res = create_enterprise_pack(
        tmp_path / "inst.cad-pack.zip",
        pack_id="elec-inst",
        organization_name="华北电力设计院",
        org_code="NCEPD",
    )
    pack_zip = Path(pack_res["pack_path"])

    # Frameless drawing with NO legacy title block and a single `TB_01` terminal block far from bottom-right corner
    src_dxf = tmp_path / "frameless_terminal.dxf"
    doc = ezdxf.new("R2018")
    doc.styles.add("normal", font="ARIALUNI.ttf")
    doc.layers.add("EQUIP")
    blk = doc.blocks.new(name="TB_01")
    blk.add_lwpolyline([(0.0, 0.0), (24.0, 0.0), (24.0, 8.0), (0.0, 8.0)], close=True)
    blk.add_circle((6.0, 4.0), 1.8)
    blk.add_circle((18.0, 4.0), 1.8)
    msp = doc.modelspace()
    tb_ins = msp.add_blockref("TB_01", (80.0, 190.0), dxfattribs={"layer": "EQUIP"})
    h_tb01 = str(tb_ins.dxf.handle).upper()
    doc.saveas(src_dxf)

    out_dxf = tmp_path / "framed_terminal.dxf"
    apply_res = apply_enterprise_pack_to_dxf(src_dxf, pack_zip, out_dxf)
    assert apply_res["passed"] is True, apply_res
    assert apply_res["removed_legacy_entities"] == 0

    reopened = ezdxf.readfile(out_dxf)
    assert reopened.styles.get("ENT_STD_TEXT").dxf.font == "ARIALUNI.ttf"
    tb01_refs = [
        e
        for e in reopened.modelspace()
        if e.is_alive and e.dxftype() == "INSERT" and str(e.dxf.get("name", "")) == "TB_01"
    ]
    assert len(tb01_refs) == 1
    assert str(tb01_refs[0].dxf.handle).upper() == h_tb01

    aud_ok = audit_against_enterprise_pack(out_dxf, pack_zip, source_dxf=src_dxf)
    assert aud_ok["passed"] is True, aud_ok

    # Tamper control: deleting `TB_01` from `out_dxf` MUST fail BOTH standalone & `source_dxf` pack audit!
    tampered_dxf = tmp_path / "tampered_missing_tb01.dxf"
    reopened.modelspace().delete_entity(tb01_refs[0])
    reopened.saveas(tampered_dxf)

    aud_tampered_standalone = audit_against_enterprise_pack(tampered_dxf, pack_zip)
    assert aud_tampered_standalone["passed"] is False
    assert any(i["code"] == "OUTSIDE_ZONE_ENTITY_DELETED" for i in aud_tampered_standalone["issues"])

    aud_tampered_vs_src = audit_against_enterprise_pack(tampered_dxf, pack_zip, source_dxf=src_dxf)
    assert aud_tampered_vs_src["passed"] is False
    assert any(i["code"] == "OUTSIDE_ZONE_ENTITY_DELETED" for i in aud_tampered_vs_src["issues"])


# ==============================================================================
# 3. P1 · 院区管综会漏报立管与斜管相交
# ==============================================================================
def test_p1_yard_piping_detects_vertical_riser_and_inclined_pipe_3d_clash_on_full_length(tmp_path: Path) -> None:
    # DN1000 riser (`outer_d = 1.16 m`, `r = 0.58 m`) at `(10.0, 10.0)` spanning `z in [0.0, 3.0]`.
    # DN100 inclined pipe (`outer_d = 0.124 m`, `r = 0.062 m`, `wall_t = 0.012 m`, `od_sum_half = 0.642 m`):
    # Along `x in [0, 20]`, `y = 10.48` (`dy = 0.480 m`):
    # - At `x = 10.0` (`t_proj = 0.5`, 2D XY closest point): `z_invert = 3.250` -> `z_bot = 3.238` (`vc = +0.238 m` above riser top)!
    # - At `x = 10.0` if evaluated only at `t_proj`, old code saw `+0.238 m` and passed!
    # - Along `x in [0, 20]` with `y = 10.0` and `dz/dx = 0.9125`:
    #   at `x = 10.0` (`t_proj = 0.5`): `z_invert = 3.250` (`z_bot = 3.238` -> `+0.238 m` above `3.0`);
    #   at `x = 9.520` (`dx = -0.480 m`): `hc = 0.480 - 0.642 = -0.162 m` and `z_bot = 2.800 <= 3.0` (`vc = -0.200 m`),
    #   giving exact `outer_wall_clear_m = -0.162 m` (`0.162 m` interference) on BOTH sub-segment and full length!
    riser_dn1000 = {
        "id": "V-DN1000",
        "system": "污水提升立管",
        "dn_mm": 1000,
        "pressure_pipe": True,
        "x1_m": 10.0,
        "y1_m": 10.0,
        "z1_invert_m": 0.0,
        "x2_m": 10.0,
        "y2_m": 10.0,
        "z2_invert_m": 3.0,
    }

    slope_z = 0.9125
    z_at_10 = 3.250  # z_bot(10.0) = 3.250 - 0.012 = 3.238 -> +0.238 m above zv_top=3.0!
    inclined_full = {
        "id": "P-DN100-INCL",
        "system": "加药斜管",
        "dn_mm": 100,
        "pressure_pipe": True,
        "x1_m": 0.0,
        "y1_m": 10.0,
        "z1_invert_m": round(z_at_10 - slope_z * 10.0, 6),
        "x2_m": 20.0,
        "y2_m": 10.0,
        "z2_invert_m": round(z_at_10 + slope_z * 10.0, 6),
    }
    inclined_part = {
        **inclined_full,
        "x1_m": 8.0,
        "z1_invert_m": round(z_at_10 + slope_z * (8.0 - 10.0), 6),
        "x2_m": 9.52,
        "z2_invert_m": round(z_at_10 + slope_z * (9.52 - 10.0), 6),
    }
    inclined_raised_4m = {
        **inclined_full,
        "z1_invert_m": round(inclined_full["z1_invert_m"] + 4.0, 6),
        "z2_invert_m": round(inclined_full["z2_invert_m"] + 4.0, 6),
    }

    rep_part = audit_yard_piping_clashes([riser_dn1000, inclined_part])
    rep_full = audit_yard_piping_clashes([riser_dn1000, inclined_full])
    assert rep_part["passed"] is False
    assert rep_full["passed"] is False
    assert any(i["code"] == "PIPE_3D_CLASH" for i in rep_full["issues"])
    part_clear = min(c["outer_wall_clear_m"] for c in rep_part["crossings"])
    full_clear = min(c["outer_wall_clear_m"] for c in rep_full["crossings"])
    assert isclose(part_clear, -0.162, abs_tol=0.005)
    assert full_clear <= part_clear + 1e-3, (full_clear, part_clear)

    # Bundle / drawing entry point agrees with `audit_yard_piping_clashes`
    bundle_full = generate_wwtp_yard_piping_bundle(
        {"pipes": [riser_dn1000, inclined_full], "tanks": []},
        tmp_path / "yard_full_bundle",
    )
    assert bundle_full["status"] in {"failed", "clash_detected"} or bundle_full["clash_audit"]["passed"] is False
    assert bundle_full["clash_audit"]["passed"] is False

    # Control: raising the full inclined pipe by +4 m passes cleanly
    rep_raised = audit_yard_piping_clashes([riser_dn1000, inclined_raised_4m])
    assert rep_raised["passed"] is True, rep_raised


# ==============================================================================
# 4 & 5. P1 · 暖通干管无效参数拦截 + 两层暖通模型动态楼层出图与 DXF 读回验收
# ==============================================================================
def _make_100kw_two_story_hvac_model() -> HeatingNetworkModel:
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="南侧1轴",
            room_range="101-201",
            side="south",
            bay_index=0,
            x_mm=6000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN40"},
            loop_dp_kpa=28.0,
            balancing_dp_pa=4000,
            balancing_valve_dn="DN40",
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧2轴",
            room_range="102-202",
            side="south",
            bay_index=1,
            x_mm=12000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN40"},
            loop_dp_kpa=31.0,
            balancing_dp_pa=1000,
            balancing_valve_dn="DN40",
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-L1-1F", 1, "101", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 0.0, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L1-2F", 2, "201", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 3.3, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L2-1F", 1, "102", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 0.0, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L2-2F", 2, "202", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 3.3, branch_dn="DN32"),
    ]
    segs = [
        PipeSegmentEdge("G1", "supply_main", "DN50", (-3500.0, 8400.0, 6100.0), (6000.0, 8400.0, 6100.0), 9.5, 3440, from_node="THERMAL_ENTRANCE", to_node="NODE_G1", floor_visibility=(2,)),
        PipeSegmentEdge("G2", "supply_main", "DN40", (6000.0, 8400.0, 6100.0), (12000.0, 8400.0, 6100.0), 6.0, 1720, from_node="NODE_G1", to_node="NODE_G2", floor_visibility=(2,)),
        PipeSegmentEdge("RS-L1", "riser_supply", "DN40", (6000.0, 8400.0, 6100.0), (6000.0, 900.0, 300.0), 5.8, 1720, from_node="NODE_G1", to_node="L1_S", floor_visibility=(1, 2)),
        PipeSegmentEdge("RS-L2", "riser_supply", "DN40", (12000.0, 8400.0, 6100.0), (12000.0, 900.0, 300.0), 5.8, 1720, from_node="NODE_G2", to_node="L2_S", floor_visibility=(1, 2)),
        PipeSegmentEdge("BS-L1-1F", "branch_supply", "DN32", (6000.0, 900.0, 800.0), (6000.0, 500.0, 800.0), 0.8, 860, from_node="L1_S", to_node="RAD-L1-1F", floor_visibility=(1,)),
        PipeSegmentEdge("BS-L1-2F", "branch_supply", "DN32", (6000.0, 900.0, 4100.0), (6000.0, 500.0, 4100.0), 0.8, 860, from_node="L1_S", to_node="RAD-L1-2F", floor_visibility=(2,)),
        PipeSegmentEdge("BS-L2-1F", "branch_supply", "DN32", (12000.0, 900.0, 800.0), (12000.0, 500.0, 800.0), 0.8, 860, from_node="L2_S", to_node="RAD-L2-1F", floor_visibility=(1,)),
        PipeSegmentEdge("BS-L2-2F", "branch_supply", "DN32", (12000.0, 900.0, 4100.0), (12000.0, 500.0, 4100.0), 0.8, 860, from_node="L2_S", to_node="RAD-L2-2F", floor_visibility=(2,)),
        PipeSegmentEdge("BR-L1-1F", "branch_return", "DN32", (6000.0, 500.0, 200.0), (6000.0, 900.0, 200.0), 0.8, 860, from_node="RAD-L1-1F", to_node="L1_R", floor_visibility=(1,)),
        PipeSegmentEdge("BR-L1-2F", "branch_return", "DN32", (6000.0, 500.0, 3500.0), (6000.0, 900.0, 3500.0), 0.8, 860, from_node="RAD-L1-2F", to_node="L1_R", floor_visibility=(2,)),
        PipeSegmentEdge("BR-L2-1F", "branch_return", "DN32", (12000.0, 500.0, 200.0), (12000.0, 900.0, 200.0), 0.8, 860, from_node="RAD-L2-1F", to_node="L2_R", floor_visibility=(1,)),
        PipeSegmentEdge("BR-L2-2F", "branch_return", "DN32", (12000.0, 500.0, 3500.0), (12000.0, 900.0, 3500.0), 0.8, 860, from_node="RAD-L2-2F", to_node="L2_R", floor_visibility=(2,)),
        PipeSegmentEdge("RR-L1", "riser_return", "DN40", (6000.0, 900.0, 3500.0), (6000.0, 8400.0, -1380.0), 5.8, 1720, from_node="L1_R", to_node="NODE_H1", floor_visibility=(1, 2)),
        PipeSegmentEdge("RR-L2", "riser_return", "DN40", (12000.0, 900.0, 3500.0), (12000.0, 8400.0, -1380.0), 5.8, 1720, from_node="L2_R", to_node="NODE_H2", floor_visibility=(1, 2)),
        PipeSegmentEdge("H1", "return_main", "DN40", (6000.0, 8400.0, -1380.0), (12000.0, 8400.0, -1380.0), 6.0, 1720, from_node="NODE_H1", to_node="NODE_H2", floor_visibility=(1,)),
        PipeSegmentEdge("Z1", "total_return_main", "DN50", (12000.0, 8400.0, -1820.0), (-3500.0, 8400.0, -1820.0), 15.5, 3440, from_node="NODE_H2", to_node="THERMAL_ENTRANCE", floor_visibility=(1,)),
    ]
    devices = [
        SpecialtyDeviceNode("ENT-1", "thermal_entrance", "热力入口装置", "DN50", 1, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("PMP-1", "circulating_pump", "循环水泵", "", 2, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("ET-1", "expansion_tank", "膨胀水箱", "V=0.5m³", 1, 2, (-6000.0, 8400.0, 8200.0)),
        SpecialtyDeviceNode("AV-1", "air_vent", "自动排气阀", "DN15", 1, 2, (12000.0, 8400.0, 6100.0)),
    ]
    floor_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -10000.0, 72100.0, 49400.0],
        "building_origin_mm": [0.0, 12000.0],
        "building_length_mm": 18000.0,
        "building_width_mm": 16800.0,
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
        "x_axis_labels": ["1", "2", "3", "4"],
        "y_axes_mm": [12000.0, 18600.0, 22200.0, 28800.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    return HeatingNetworkModel(
        schema="cad-hvac-network/v1",
        project_name="两层供暖验证楼",
        organization="测试设计院",
        advisors="测试审核",
        design_standard="GB 50736-2012",
        parameters={
            "supply_temp_c": 85.0,
            "return_temp_c": 60.0,
            "total_heat_load_kw": 100.0,
            "most_unfavorable_dp_kpa": 32.0,
            "story_height_m": 3.3,
        },
        building_grid={
            "building_length_mm": 18000.0,
            "building_width_mm": 16800.0,
            "floors": {"1F": dict(floor_cfg), "2F": dict(floor_cfg)},
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=devices,
    )


def _make_base_arch_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2010", setup=True)
    for lyr in ("WALL", "WINDOW", "PUB_TEXT"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    # >=25 architectural wall/window segments inside [-12000, -10000, 72100, 49400]
    for i in range(4):
        xv = i * 6000.0
        msp.add_line((xv, 12000.0), (xv, 28800.0), dxfattribs={"layer": "WALL"})
    for yv in (12000.0, 18600.0, 22200.0, 28800.0):
        for j in range(6):
            msp.add_line((j * 3000.0, yv), ((j + 1) * 3000.0, yv), dxfattribs={"layer": "WALL"})
    for w_i in range(6):
        msp.add_line((1000.0 + w_i * 2800.0, 12000.0), (2200.0 + w_i * 2800.0, 12000.0), dxfattribs={"layer": "WINDOW"})
    doc.saveas(path)
    return path


def test_p1_hvac_invalid_trunk_dn_and_negative_or_unbalanced_flow_rejected(tmp_path: Path) -> None:
    base_dxf = _make_base_arch_dxf(tmp_path / "arch_base.dxf")
    valid_model = _make_100kw_two_story_hvac_model()
    assert validate_heating_network_model(valid_model)["valid"] is True

    # Counterexample 4A: G1 `DN50` -> `"TBD"`
    raw_tbd = valid_model.to_dict()
    raw_tbd["pipe_segments"][0]["dn"] = "TBD"
    p_tbd = tmp_path / "model_unset_dn.json"
    p_tbd.write_text(json.dumps(raw_tbd, ensure_ascii=False, indent=2), encoding="utf-8")

    aud_tbd = _run_cli(["audit-hvac", str(p_tbd), "--json"])
    assert aud_tbd.returncode == 1, aud_tbd.stdout
    rep_tbd = json.loads(aud_tbd.stdout)
    assert rep_tbd["passed"] is False
    assert rep_tbd["hydraulic_verification_status"] == "unverified"
    assert any(u["segment_id"] == "G1" and u["status"] == "unverified" for u in rep_tbd["unverified_segments"])
    assert any(i["code"] in {"HVAC_INVALID_PIPE_DN", "INVALID_PIPE_DIAMETER_FORMAT"} for i in rep_tbd["issues"])

    gen_tbd = _run_cli(["generate-hvac", "--model", str(p_tbd), "--base-dxf", str(base_dxf), "--out", str(tmp_path / "out_tbd"), "--json"])
    assert gen_tbd.returncode == 1, gen_tbd.stdout

    # Counterexample 4B: G1 `flow_kg_h = 3440` -> `-3440`
    raw_neg = valid_model.to_dict()
    raw_neg["pipe_segments"][0]["flow_kg_h"] = -3440
    p_neg = tmp_path / "model_neg_flow.json"
    p_neg.write_text(json.dumps(raw_neg, ensure_ascii=False, indent=2), encoding="utf-8")

    aud_neg = _run_cli(["audit-hvac", str(p_neg), "--json"])
    assert aud_neg.returncode == 1, aud_neg.stdout
    rep_neg = json.loads(aud_neg.stdout)
    assert rep_neg["passed"] is False
    assert any(u["segment_id"] == "G1" and u["status"] == "unverified" for u in rep_neg["unverified_segments"])
    neg_codes = {i["code"] for i in rep_neg["issues"]}
    assert bool(neg_codes & {"HVAC_INVALID_PIPE_FLOW", "NEGATIVE_OR_INVALID_PIPE_FLOW"}) and "HVAC_FLOW_BALANCE_MISMATCH" in neg_codes

    gen_neg = _run_cli(["generate-hvac", "--model", str(p_neg), "--base-dxf", str(base_dxf), "--out", str(tmp_path / "out_neg"), "--json"])
    assert gen_neg.returncode == 1, gen_neg.stdout

    # Counterexample 4C: Positive flow `1200 kg/h` on G1 that violates `1720 + 1720 = 3440` branch balance
    raw_unbal = valid_model.to_dict()
    raw_unbal["pipe_segments"][0]["flow_kg_h"] = 1200
    unbal_res = validate_heating_network_model(HeatingNetworkModel.from_dict(raw_unbal))
    assert unbal_res["valid"] is False
    assert any(i["code"] == "HVAC_FLOW_BALANCE_MISMATCH" for i in unbal_res["issues"])

    # Positive control: G1 `DN15` fails with `HVAC_HYDRAULIC_LIMIT_EXCEEDED`
    raw_dn15 = valid_model.to_dict()
    raw_dn15["pipe_segments"][0]["dn"] = "DN15"
    dn15_res = validate_heating_network_model(HeatingNetworkModel.from_dict(raw_dn15))
    assert dn15_res["valid"] is False
    assert any(i["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED" for i in dn15_res["issues"])


def test_p1_two_story_hvac_model_delivers_exact_two_floor_titles_and_audits_dxf_floors(tmp_path: Path) -> None:
    base_dxf = _make_base_arch_dxf(tmp_path / "arch_2f.dxf")
    model = _make_100kw_two_story_hvac_model()
    model_json = model.save_json(tmp_path / "model_2f.json")
    out_dir = tmp_path / "hvac_2f_out"

    gen_res = _run_cli(["generate-hvac", "--model", str(model_json), "--base-dxf", str(base_dxf), "--out", str(out_dir), "--json"])
    assert gen_res.returncode == 0, gen_res.stdout + gen_res.stderr

    dxf_names = sorted(p.name for p in out_dir.glob("*.dxf"))
    assert dxf_names == [
        "暖施-01_首层供暖平面图.dxf",
        "暖施-02_二层供暖平面图.dxf",
        "暖施-03_供暖系统轴测图.dxf",
        "暖施-04_设计说明及设备材料表.dxf",
    ]

    for dxf_file in out_dir.glob("*.dxf"):
        doc = ezdxf.readfile(dxf_file)
        all_txt = "\n".join(
            str(e.dxf.get("text", ""))
            for e in doc.modelspace()
            if e.dxftype() == "TEXT"
        )
        assert "二至四层" not in all_txt, f"Found stale 2-4F title in {dxf_file.name}"
        assert "五层" not in all_txt, f"Found stale 5F title in {dxf_file.name}"

    aud_cli = _run_cli(["audit-hvac", str(model_json), "--dxf-dir", str(out_dir), "--json"])
    assert aud_cli.returncode == 0, aud_cli.stdout

    # Tamper test: writing `"五层供暖平面图"` into `暖施-02_二层供暖平面图.dxf` MUST fail DXF floor readback audit!
    tampered_dir = tmp_path / "hvac_2f_tampered"
    tampered_dir.mkdir()
    for p in out_dir.glob("*.dxf"):
        d = ezdxf.readfile(p)
        if p.name.startswith("暖施-02"):
            for e in d.modelspace().query("TEXT"):
                if "二层供暖平面图" in str(e.dxf.text):
                    e.dxf.text = str(e.dxf.text).replace("二层供暖平面图", "五层供暖平面图")
        d.saveas(tampered_dir / p.name)

    aud_bad = _run_cli(["audit-hvac", str(model_json), "--dxf-dir", str(tampered_dir), "--json"])
    assert aud_bad.returncode == 1, aud_bad.stdout
    rep_bad = json.loads(aud_bad.stdout)
    assert rep_bad["overall_passed"] is False
    assert any(i["code"] == "HVAC_SHEET_FLOOR_MISMATCH" for i in rep_bad["issues"])


# ==============================================================================
# 6. P1 · 声明支持的一组依赖无法提供 HTTP 服务 (`cls(app=app, **options)`)
# ==============================================================================
def test_p1_starlette_037_keyword_app_middleware_and_live_http_endpoints(tmp_path: Path) -> None:
    app = create_mcp_http_app(
        tmp_path / "http_ws",
        api_key="dec05-test-key",
        cors_origins=["http://localhost:5173"],
        allowed_hosts=["testserver", "localhost"],
    )
    try:
        async def _dummy_asgi(scope: Any, receive: Any, send: Any) -> None:
            return None

        # Reproduce Starlette 0.37.2's exact `cls(app=app, **options)` keyword construction
        assert len(app.user_middleware) >= 2
        built_app: Any = _dummy_asgi
        for mw in reversed(app.user_middleware):
            opts = getattr(mw, "kwargs", None)
            if opts is None:
                opts = getattr(mw, "options", {})
            built_app = mw.cls(app=built_app, **dict(opts))
        assert callable(built_app)

        headers = {"Authorization": "Bearer dec05-test-key"}
        with TestClient(app) as client:
            r_health = client.get("/api/v1/health")
            assert r_health.status_code == 200
            r_studio = client.get("/studio")
            assert r_studio.status_code == 200
            r_hvac = client.post(
                "/api/v1/hvac/generate",
                headers=headers,
                json={"mode": "axonometric", "floors": 2, "riser_count": 2},
            )
            assert r_hvac.status_code == 200, r_hvac.text
            body = r_hvac.json()
            assert body["status"] == "generated"
            assert body["overall_passed"] is True
    finally:
        app.state.job_manager.shutdown()


# ==============================================================================
# 7. P1 · 安装回滚仍有丢失原入口的中断窗口 (`KeyboardInterrupt` right after `os.replace`)
# ==============================================================================
def test_p1_sync_agent_skills_interrupt_immediately_after_backup_replace_restores_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import sync_agent_skills

    dest_root = tmp_path / "agent_skills_root"
    # Pre-populate old 9-skill install (everything EXCEPT `cad-hvac-heating`, with sentinel payloads)
    old_hashes: dict[Path, str] = {}
    old_skill_names = [
        "cad-operations",
        *[
            p.name
            for p in sorted((REPO_ROOT / "companion-skills").iterdir())
            if p.is_dir() and p.name != "cad-hvac-heating"
        ],
    ]
    assert len(old_skill_names) == 9
    for sname in old_skill_names:
        sdir = dest_root / sname
        sdir.mkdir(parents=True)
        md_file = sdir / "SKILL.md"
        payload = f"# sentinel old {sname}\n".encode("utf-8")
        md_file.write_bytes(payload)
        old_hashes[md_file] = hashlib.sha256(payload).hexdigest()

    real_replace = os.replace
    triggered = {"fired": False}

    def _interrupt_after_first_backup_move(src: Any, dst: Any) -> None:
        real_replace(src, dst)
        # Fire `KeyboardInterrupt` at the exact window right AFTER `cad-operations` moves to `backup_dir`
        # and BEFORE the next Python statement in `sync_global_skill_roots` executes!
        if not triggered["fired"] and ".bak-" in str(dst) and str(dst).endswith("cad-operations"):
            triggered["fired"] = True
            raise KeyboardInterrupt("simulated Ctrl+C immediately after os.replace(live_fs, bak_fs)")

    monkeypatch.setattr(sync_agent_skills.os, "replace", _interrupt_after_first_backup_move)

    with pytest.raises(KeyboardInterrupt, match="simulated Ctrl\\+C"):
        sync_agent_skills.sync_global_skill_roots([dest_root])

    assert triggered["fired"] is True
    # Every single one of the 9 pre-existing skills (especially `cad-operations`!) MUST still exist intact!
    for md_path, expected_sha in old_hashes.items():
        assert md_path.is_file(), f"Lost pre-existing skill entry: {md_path}"
        assert hashlib.sha256(md_path.read_bytes()).hexdigest() == expected_sha
    # Newly staged 10th skill must not remain partially installed, and temp backup dir is cleaned after verified restore
    assert not (dest_root / "cad-hvac-heating").exists()
    leftover_backups = list(dest_root.glob(".bak-*"))
    assert leftover_backups == []


# ==============================================================================
# 8. P2 · CTB 专项验收看不出两条线互换了笔样
# ==============================================================================
def test_p2_ctb_verification_catches_swapped_stroke_styles_between_two_lines(tmp_path: Path) -> None:
    dxf_path = tmp_path / "two_lines_ctb.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("RED_THIN", color=1)   # ACI 1 -> red
    doc.layers.add("BLUE_BOLD", color=5)  # ACI 5 -> blue
    msp = doc.modelspace()
    msp.add_line((20.0, 40.0), (140.0, 40.0), dxfattribs={"layer": "RED_THIN"})
    msp.add_line((20.0, 110.0), (140.0, 110.0), dxfattribs={"layer": "BLUE_BOLD"})
    doc.saveas(dxf_path)

    ctb_file = tmp_path / "custom_swap_test.ctb"
    ctb_file.write_text(
        json.dumps(
            {
                "styles": {
                    "1": {"rgb": [1.0, 0.0, 0.0], "lineweight_mm": 0.18},
                    "5": {"rgb": [0.0, 0.0, 1.0], "lineweight_mm": 0.80},
                }
            }
        ),
        encoding="utf-8",
    )

    good_pdf = tmp_path / "good_ctb.pdf"
    exp_res = export_dxf_vector_pdf_with_ctb(dxf_path, good_pdf, ctb_source=ctb_file)
    assert exp_res["ctb_stream_verification"]["passed"] is True

    # Build a swapped PDF on the exact same page size where:
    # - bottom line (y=40) gets BLUE 0.80 mm instead of RED 0.18 mm, AND
    # - top line (y=110) gets RED 0.18 mm instead of BLUE 0.80 mm!
    # Global style set on the page is identical, but per-coordinate entity styles are swapped!
    swapped_pdf = tmp_path / "swapped_ctb.pdf"
    pw_pt, ph_pt = exp_res["page_size_pt"]
    margin_mm = 6.0

    def _tx(wx: float) -> float:
        return ((wx - 20.0) + margin_mm) * MM_TO_PT

    def _ty(wy: float) -> float:
        return ((wy - 40.0) + margin_mm) * MM_TO_PT

    c = rl_canvas.Canvas(str(swapped_pdf), pagesize=(pw_pt, ph_pt))
    # Bottom line drawn with BLUE 0.80 mm (wrong!)
    c.setStrokeColorRGB(0.0, 0.0, 1.0)
    c.setLineWidth(0.80 * MM_TO_PT)
    c.line(_tx(20.0), _ty(40.0), _tx(140.0), _ty(40.0))
    # Top line drawn with RED 0.18 mm (wrong!)
    c.setStrokeColorRGB(1.0, 0.0, 0.0)
    c.setLineWidth(0.18 * MM_TO_PT)
    c.line(_tx(20.0), _ty(110.0), _tx(140.0), _ty(110.0))
    c.showPage()
    c.save()

    ver_swapped = verify_pdf_ctb_plot_styles(dxf_path, swapped_pdf, ctb_source=ctb_file)
    assert ver_swapped["passed"] is False, ver_swapped
    assert any(i["code"] == "CTB_ENTITY_PLOT_STYLE_MISMATCH" for i in ver_swapped["issues"])
    assert ver_swapped["pages"][0]["entity_style_mismatch_count"] == 2
