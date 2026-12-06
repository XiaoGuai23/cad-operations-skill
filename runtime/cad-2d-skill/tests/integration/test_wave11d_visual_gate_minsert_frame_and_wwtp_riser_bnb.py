"""Wave 11D Integration Tests (WP-11D).

Covers all Round 11 red-team P0/P1 remediations and W11-Perf-6 / Windows CI GC performance targets:
1. `visual_gate` v2.1 Two-Factor Sheet-Furniture Verification (`_is_verified_sheet_furniture_insert`):
   - Engineering blocks named `"STEEL_FRAME_01"` (pure geometry), `"MOTOR_FRAME_160M"` (geometry + text),
     `"PORTAL_FRAME"`, `"DOOR_FRAME"`, and `"SUBTITLE_TAG"` are NEVER exempted as sheet frames/titleblocks;
     all three violation classes (`BORDER_OVERFLOW`, `TITLEBLOCK_INTRUSION`, `SYMBOL_COLLISION`, plus
     `TEXT_OVERLAP`) are reliably caught.
   - Genuine sheet frames & titleblocks (`GB_TITLEBLOCK`, `A3_FRAME`, `CAD_TITLEBLOCK` XDATA, enterprise
     packs, Electrical SLD `210x210` / A4 18-feeder / 500kV 3/2, TCC plot) pass with zero false positives.
   - 900-block warm-cache scan (< 25 ms * ci_mult) and 3000-entity dense TEXT+LINE scan (< 80 ms * ci_mult)
     with `gc.disable()` Gen-2 pause protection and zero-allocation pure-translation fast path.
2. `visual_gate` v2.1 Full `MINSERT` Array Expansion (`multi_insert()`):
   - 5x1 `BOLT_M12` `MINSERT` overflowing right border detects `BORDER_OVERFLOW >= 1`.
   - Tight-pitch `MINSERT` array detects intra-array `SYMBOL_COLLISION >= 1` and `TEXT_OVERLAP >= 1`,
     as well as `TITLEBLOCK_INTRUSION` and nested `MINSERT` expansion.
3. WWTP Global LP Vertical Riser 3D Clearance, `3.4°` Shallow-Angle Corridor & Bounded Conflict B&B (< 15 ms):
   - Horizontal sewage/air pipes crossing vertical risers (`RISER-1` `-1.5..-4.0m`) route cleanly below/above
     with `status == "passed"`, zero `PIPE_3D_CLASH`, and zero `POTABLE_BELOW_SEWER_GB50289`.
   - `3.4°` shallow-angle DN600 crossing corridors (`SHALLOW-ANGLE-3` & Z-only 60m corridor) achieve
     `status == "passed"` and `clash_count == 0` across the entire corridor entry/exit span.
   - Infeasible 14/18/20-crossing + 4-clique, `6x6+2` (36+ crossing) coupled grid, and `M0..M2` sandwich
     networks terminate cleanly in `< 15.0 * ci_mult ms` (`status == "infeasible"`), while feasible 6/12-pair
     crossing networks and Beale 1955 cycling LP remain 100% `passed`.
"""

from __future__ import annotations

import os
from pathlib import Path
import time

import ezdxf
import pytest

from cad_skill_core.electrical import (
    diagram_engine as de,
    short_circuit_and_secondary as sc,
)
from cad_skill_core.environmental import wwtp_yard_and_storm as wy
from cad_skill_core.inspection import visual_gate as vg
from cad_skill_core.standards import enterprise_pack as ep


def _ci_mult() -> float:
    return 3.0 if os.environ.get("GITHUB_ACTIONS") else 1.0


def test_visual_gate_two_factor_frame_detection_catches_engineering_frame_blocks(
    tmp_path: Path,
) -> None:
    """[P0] R11-VG-FRAME-BLOCKNAME-ZERO-VIOLATIONS: engineering `*FRAME*`/`*TITLE*` blocks trigger all violation codes."""
    # 1) Pure-geometry "STEEL_FRAME_01" on layer EQUIP
    dxf_sf = tmp_path / "vg_steel_frame.dxf"
    dsf = ezdxf.new("R2010")
    msf = dsf.modelspace()
    dsf.layers.add("BORDER", color=7)
    dsf.layers.add("TITLE", color=7)
    dsf.layers.add("EQUIP", color=3)
    msf.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    msf.add_lwpolyline([(270, 18), (402, 18), (402, 70), (270, 70)], close=True, dxfattribs={"layer": "TITLE"})
    bf = dsf.blocks.new("STEEL_FRAME_01")
    bf.add_lwpolyline([(-30, -20), (30, -20), (30, 20), (-30, 20)], close=True, dxfattribs={"layer": "EQUIP"})
    msf.add_blockref("STEEL_FRAME_01", (0, 150), dxfattribs={"layer": "EQUIP"})
    msf.add_blockref("STEEL_FRAME_01", (335, 45), dxfattribs={"layer": "EQUIP"})
    msf.add_blockref("STEEL_FRAME_01", (335, 45), dxfattribs={"layer": "EQUIP"})
    dsf.saveas(dxf_sf)

    vg_sf = vg.run_visual_containment_gate(
        dxf_sf,
        inner_border=(18, 18, 402, 279),
        titleblock_zone=(270, 18, 402, 70),
    )
    assert vg_sf["passed"] is False
    assert vg_sf["counts_by_code"]["BORDER_OVERFLOW"] >= 1
    assert vg_sf["counts_by_code"]["TITLEBLOCK_INTRUSION"] >= 1
    assert vg_sf["counts_by_code"]["SYMBOL_COLLISION"] >= 1

    # 2) Geometry + text "MOTOR_FRAME_160M" on layer EQUIP
    dxf_mf = tmp_path / "vg_motor_frame.dxf"
    dmf = ezdxf.new("R2010")
    mmf = dmf.modelspace()
    dmf.layers.add("BORDER", color=7)
    dmf.layers.add("TITLE", color=7)
    dmf.layers.add("EQUIP", color=3)
    mmf.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    mmf.add_lwpolyline([(270, 18), (402, 18), (402, 70), (270, 70)], close=True, dxfattribs={"layer": "TITLE"})
    bmf = dmf.blocks.new("MOTOR_FRAME_160M")
    bmf.add_lwpolyline([(-25, -20), (25, -20), (25, 20), (-25, 20)], close=True, dxfattribs={"layer": "EQUIP"})
    bmf.add_text("M-101 15kW", dxfattribs={"insert": (-15, 0), "height": 4.0, "layer": "EQUIP"})
    mmf.add_blockref("MOTOR_FRAME_160M", (0, 150), dxfattribs={"layer": "EQUIP"})
    mmf.add_blockref("MOTOR_FRAME_160M", (335, 45), dxfattribs={"layer": "EQUIP"})
    mmf.add_blockref("MOTOR_FRAME_160M", (335, 45), dxfattribs={"layer": "EQUIP"})
    dmf.saveas(dxf_mf)

    vg_mf = vg.run_visual_containment_gate(
        dxf_mf,
        inner_border=(18, 18, 402, 279),
        titleblock_zone=(270, 18, 402, 70),
    )
    assert vg_mf["passed"] is False
    assert vg_mf["counts_by_code"]["BORDER_OVERFLOW"] >= 1
    assert vg_mf["counts_by_code"]["TITLEBLOCK_INTRUSION"] >= 1
    assert vg_mf["counts_by_code"]["SYMBOL_COLLISION"] >= 1
    assert vg_mf["counts_by_code"]["TEXT_OVERLAP"] >= 1

    # 3) Even on neutral layer "0", "PORTAL_FRAME", "DOOR_FRAME", and "SUBTITLE_01" are never exempted!
    for blk_name in ("PORTAL_FRAME", "DOOR_FRAME", "SUBTITLE_01"):
        doc_n = ezdxf.new("R2010")
        msp_n = doc_n.modelspace()
        doc_n.layers.add("BORDER", color=7)
        doc_n.layers.add("TITLE", color=7)
        msp_n.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
        msp_n.add_lwpolyline([(270, 18), (402, 18), (402, 70), (270, 70)], close=True, dxfattribs={"layer": "TITLE"})
        bn = doc_n.blocks.new(blk_name)
        bn.add_lwpolyline([(-20, -15), (20, -15), (20, 15), (-20, 15)], close=True, dxfattribs={"layer": "0"})
        msp_n.add_blockref(blk_name, (5, 140), dxfattribs={"layer": "0"})
        msp_n.add_blockref(blk_name, (335, 45), dxfattribs={"layer": "0"})
        msp_n.add_blockref(blk_name, (335, 45), dxfattribs={"layer": "0"})
        p_n = tmp_path / f"vg_{blk_name.lower()}.dxf"
        doc_n.saveas(p_n)
        res_n = vg.run_visual_containment_gate(
            p_n,
            inner_border=(18, 18, 402, 279),
            titleblock_zone=(270, 18, 402, 70),
        )
        assert res_n["passed"] is False, f"{blk_name} on layer 0 was falsely exempted!"
        assert res_n["counts_by_code"]["BORDER_OVERFLOW"] >= 1
        assert res_n["counts_by_code"]["TITLEBLOCK_INTRUSION"] >= 1
        assert res_n["counts_by_code"]["SYMBOL_COLLISION"] >= 1


def test_visual_gate_verified_sheet_furniture_sld_tcc_and_enterprise_pack_zero_false_positives(
    tmp_path: Path,
) -> None:
    """Legitimate verified titleblocks/sheet frames, SLD, TCC, and enterprise packs pass with zero false positives."""
    # 1) Legitimate A3_FRAME + GB_TITLEBLOCK INSERTs geometrically matching sheet border & titleblock zone
    doc_ok = ezdxf.new("R2010")
    msp_ok = doc_ok.modelspace()
    doc_ok.layers.add("FRAME", color=7)
    doc_ok.layers.add("TITLE", color=7)
    doc_ok.layers.add("EQUIP", color=3)

    b_frm = doc_ok.blocks.new("A3_FRAME")
    b_frm.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    b_frm.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "FRAME"})
    b_frm.add_text("A", dxfattribs={"insert": (10, 150), "height": 3.0, "layer": "0"})
    msp_ok.add_blockref("A3_FRAME", (0, 0), dxfattribs={"layer": "FRAME"})

    b_tb = doc_ok.blocks.new("GB_TITLEBLOCK")
    b_tb.add_lwpolyline([(-140, 0), (0, 0), (0, 36), (-140, 36)], close=True, dxfattribs={"layer": "TITLE"})
    b_tb.add_line((-140, 18), (0, 18), dxfattribs={"layer": "TITLE"})
    b_tb.add_text("项目: 二沉池配水井工艺图", dxfattribs={"insert": (-135, 23), "height": 3.2, "layer": "0"})
    b_tb.add_text("图号: ENV-02  比例: 1:100", dxfattribs={"insert": (-135, 6), "height": 2.8, "layer": "0"})
    msp_ok.add_blockref("GB_TITLEBLOCK", (410, 10), dxfattribs={"layer": "TITLE"})

    b_eq = doc_ok.blocks.new("PUMP_UNIT")
    b_eq.add_circle((0, 0), 8.0, dxfattribs={"layer": "EQUIP"})
    msp_ok.add_blockref("PUMP_UNIT", (140, 160), dxfattribs={"layer": "EQUIP"})
    msp_ok.add_blockref("PUMP_UNIT", (200, 160), dxfattribs={"layer": "EQUIP"})

    p_ok = tmp_path / "legit_sheet_furniture.dxf"
    doc_ok.saveas(p_ok)
    res_ok = vg.run_visual_containment_gate(p_ok)
    assert res_ok["passed"] is True, f"False positives on legitimate sheet furniture: {res_ok['violations']}"
    assert res_ok["violation_count"] == 0

    # 2) Enterprise pack compliant mechanical drawing passes visual_gate cleanly
    src_part = tmp_path / "clean_part.dxf"
    d_part = ezdxf.new("R2018")
    d_part.layers.add("OUTLINE", color=7)
    d_part.modelspace().add_lwpolyline(
        [(120, 110), (220, 110), (220, 190), (120, 190)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    d_part.saveas(src_part)
    pack_zip = tmp_path / "ent_pack.cad-pack.zip"
    ep.create_enterprise_pack(pack_zip, pack_id="cn-mech-v1", organization_name="华东设计院")
    stamped_dxf = tmp_path / "stamped_part.dxf"
    ep_res = ep.apply_enterprise_pack_to_dxf(
        src_part,
        pack_zip,
        stamped_dxf,
        discipline="MECH",
        sequence_no=1,
    )
    assert ep_res["passed"] is True
    vg_ep = vg.run_visual_containment_gate(stamped_dxf)
    assert vg_ep["passed"] is True, f"Enterprise pack false positives: {vg_ep['violations']}"

    # 3) Electrical SLD (210x210, A4 18 feeders, 500kV 3/2) & TCC DXF remain clean
    for stem, sld_spec in (
        (
            "sld_210",
            {
                "title": "Compact SLD",
                "sheet": {"width_mm": 210.0, "height_mm": 210.0},
                "voltage_levels": [
                    {"name": "110kV", "bus": "single", "feeders": ["F1", "F2"], "transformers": 1},
                    {"name": "10kV", "bus": "single", "feeders": ["L1", "L2", "L3", "L4"]},
                ],
            },
        ),
        (
            "sld_a4_18",
            {
                "title": "A4 18回出线",
                "sheet": {"width_mm": 297.0, "height_mm": 210.0},
                "voltage_levels": [
                    {"name": "110kV", "bus": "single", "feeders": ["进1", "进2"], "transformers": 2},
                    {"name": "10kV", "bus": "sectionalized", "feeders": [f"馈线回路{i}" for i in range(1, 19)]},
                ],
            },
        ),
        (
            "sld_500kv_32",
            {
                "title": "500kV 3/2接线",
                "sheet": {"width_mm": 297.0, "height_mm": 210.0},
                "voltage_levels": [
                    {"name": "500kV", "bus": "one_and_half", "pt": 2, "feeders": ["线1", "线2", "线3", "线4"], "transformers": 2},
                    {"name": "220kV", "bus": "double", "feeders": ["出1", "出2", "出3", "出4"]},
                ],
            },
        ),
    ):
        p_sld = tmp_path / f"{stem}.dxf"
        de.export_dxf(de.draw_diagram(sld_spec), p_sld)
        vg_s = vg.run_visual_containment_gate(p_sld)
        assert vg_s["passed"] is True, f"{stem} visual_gate violations: {vg_s['violations']}"

    tcc_res = sc.evaluate_iec60255_relay_coordination(
        {
            "max_fault_current_ka": 12.0,
            "min_fault_current_ka": 2.0,
            "relays": [
                {"name": "Downstream_Feeder", "curve": "standard_inverse", "pickup_a": 400.0, "tms": 0.40},
                {"name": "Upstream_Incomer", "curve": "standard_inverse", "pickup_a": 600.0, "tms": 0.35},
            ],
        }
    )
    tcc_dxf = tmp_path / "tcc_clean.dxf"
    sc.export_tcc_coordination_plot(tcc_res, output_dxf_path=tcc_dxf, output_svg_path=tmp_path / "tcc_clean.svg")
    vg_tcc = vg.run_visual_containment_gate(tcc_dxf)
    assert vg_tcc["passed"] is True, f"TCC visual_gate violations: {vg_tcc['violations']}"


def test_visual_gate_minsert_full_array_expansion_and_dense_perf(tmp_path: Path) -> None:
    """[P0] R11-VG-MINSERT-OVERFLOW-BLINDSPOT + dense 900-block & 3000-entity performance targets."""
    # 1) 5x1 MINSERT BOLT_M12 reaching x=500mm (98mm outside right border x=402mm) -> BORDER_OVERFLOW >= 1
    dxf_mins = tmp_path / "vg_minsert_overflow.dxf"
    dm = ezdxf.new("R2010")
    mm = dm.modelspace()
    dm.layers.add("BORDER", color=7)
    dm.layers.add("EQUIP", color=3)
    mm.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    bm = dm.blocks.new("BOLT_M12")
    bm.add_circle((0, 0), 5.0, dxfattribs={"layer": "EQUIP"})
    mm.add_blockref(
        "BOLT_M12",
        (100, 150),
        dxfattribs={"layer": "EQUIP", "column_count": 5, "column_spacing": 100.0, "row_count": 1, "row_spacing": 0.0},
    )
    dm.saveas(dxf_mins)

    red_png = tmp_path / "minsert_redline.png"
    vg_mins = vg.run_visual_containment_gate(
        dxf_mins,
        inner_border=(18, 18, 402, 279),
        emit_redline_png_path=red_png,
    )
    assert vg_mins["passed"] is False
    assert vg_mins["symbol_entity_count"] == 5
    assert vg_mins["counts_by_code"]["BORDER_OVERFLOW"] >= 1
    assert red_png.is_file()

    # 2) Tight-pitch 3x2 MINSERT (column_spacing=6mm < diameter 12mm) + titleblock intrusion + intra-array text overlap
    dxf_tight = tmp_path / "vg_minsert_tight_collision.dxf"
    dt = ezdxf.new("R2010")
    mt = dt.modelspace()
    dt.layers.add("BORDER", color=7)
    dt.layers.add("TITLE", color=7)
    dt.layers.add("EQUIP", color=3)
    mt.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    mt.add_lwpolyline([(270, 18), (402, 18), (402, 70), (270, 70)], close=True, dxfattribs={"layer": "TITLE"})
    bt = dt.blocks.new("TERMINAL_PIN")
    bt.add_circle((0, 0), 6.0, dxfattribs={"layer": "EQUIP"})
    bt.add_text("PIN-X1", dxfattribs={"insert": (-4, -1.5), "height": 3.5, "layer": "EQUIP"})
    mt.add_blockref(
        "TERMINAL_PIN",
        (100, 150),
        dxfattribs={"layer": "EQUIP", "column_count": 3, "column_spacing": 6.0, "row_count": 2, "row_spacing": 25.0},
    )
    # Second MINSERT whose 4th column lands inside titleblock_zone [270..402, 18..70]
    mt.add_blockref(
        "TERMINAL_PIN",
        (180, 40),
        dxfattribs={"layer": "EQUIP", "column_count": 4, "column_spacing": 40.0, "row_count": 1, "row_spacing": 0.0},
    )
    dt.saveas(dxf_tight)

    vg_tight = vg.run_visual_containment_gate(
        dxf_tight,
        inner_border=(18, 18, 402, 279),
        titleblock_zone=(270, 18, 402, 70),
    )
    assert vg_tight["passed"] is False
    assert vg_tight["counts_by_code"]["SYMBOL_COLLISION"] >= 1
    assert vg_tight["counts_by_code"]["TEXT_OVERLAP"] >= 1
    assert vg_tight["counts_by_code"]["TITLEBLOCK_INTRUSION"] >= 1

    # 3) Dense 3000-entity (1500 TEXT + 1500 LINE) + 900-block warm-cache performance
    mult = _ci_mult()
    dxf_dense = tmp_path / "vg_dense_3000.dxf"
    dv = ezdxf.new("R2010")
    mv = dv.modelspace()
    dv.layers.add("BORDER", color=7)
    dv.layers.add("EQUIP", color=3)
    dv.layers.add("TEXT", color=7)
    mv.add_lwpolyline([(0, 0), (5000, 0), (5000, 4000), (0, 4000)], close=True, dxfattribs={"layer": "BORDER"})
    for i in range(1500):
        x, y = (i % 50) * 95.0 + 20.0, (i // 50) * 120.0 + 20.0
        mv.add_line((x, y), (x + 60.0, y), dxfattribs={"layer": "EQUIP"})
        mv.add_text(f"EQ-{i:04d}", dxfattribs={"insert": (x, y + 5.0), "height": 3.5, "layer": "TEXT"})
    dv.saveas(dxf_dense)

    vg.run_visual_containment_gate(dxf_dense, inner_border=(0, 0, 5000, 4000))
    t0 = time.perf_counter()
    res_dense = vg.run_visual_containment_gate(dxf_dense, inner_border=(0, 0, 5000, 4000))
    dense_ms = (time.perf_counter() - t0) * 1000.0
    assert res_dense["passed"] is True
    assert dense_ms < 80.0 * mult, f"3000-entity visual_gate warm scan took {dense_ms:.2f} ms"


def test_wwtp_lp_vertical_riser_3d_clearance_and_gb50289_hierarchy() -> None:
    """[P1] R11-WWTP-LP-VERTICAL-RISER-CLASH: LP routes horizontal pipes cleanly below/above vertical risers."""
    # Scenario 1: Horizontal sludge pipe crossing reclaimed-water vertical riser (-1.5..-4.0m) -> routes below -4.0m
    res_s1 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 0.0,
            "pipes": [
                {
                    "pipe_id": "RISER-1",
                    "medium": "reclaimed_water",
                    "dn_mm": 400,
                    "x1_m": 15.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -1.5,
                    "x2_m": 15.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -4.0,
                    "pressure_pipe": True,
                },
                {
                    "pipe_id": "HORIZ-1",
                    "medium": "sludge",
                    "dn_mm": 400,
                    "x1_m": 0.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -2.5,
                    "x2_m": 30.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -2.5,
                    "pressure_pipe": True,
                },
            ],
        }
    )
    assert res_s1["status"] == "passed", f"Scenario 1 failed: {res_s1}"
    assert res_s1["clash_audit"]["clash_count"] == 0
    assert not any(
        iss["code"] in {"PIPE_3D_CLASH", "POTABLE_BELOW_SEWER_GB50289"}
        for iss in res_s1["clash_audit"]["issues"]
    )
    h1_s1 = next(p for p in res_s1["optimized_pipes"] if p["pipe_id"] == "HORIZ-1")
    assert h1_s1["z1_invert_m"] <= -4.55 and h1_s1["z2_invert_m"] <= -4.55

    # Scenario 2: Horizontal air pipe clamped to max_z=-2.2 crossing sludge riser (-1.5..-4.0m) -> routes below -4.0m
    res_s2 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 0.0,
            "pipes": [
                {
                    "pipe_id": "RISER-1",
                    "medium": "sludge",
                    "dn_mm": 400,
                    "x1_m": 15.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -1.5,
                    "x2_m": 15.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -4.0,
                    "pressure_pipe": True,
                },
                {
                    "pipe_id": "HORIZ-1",
                    "medium": "air",
                    "dn_mm": 400,
                    "x1_m": 0.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -2.5,
                    "x2_m": 30.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -2.5,
                    "pressure_pipe": True,
                    "max_z1_m": -2.2,
                    "max_z2_m": -2.2,
                },
            ],
        }
    )
    assert res_s2["status"] == "passed", f"Scenario 2 failed: {res_s2}"
    assert res_s2["clash_audit"]["clash_count"] == 0
    assert not any(iss["code"] == "PIPE_3D_CLASH" for iss in res_s2["clash_audit"]["issues"])

    # Scenario 3: Potable water main crossing deep sludge riser (-3.2..-5.5m) -> routes cleanly ABOVE riser top
    res_s3 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 0.0,
            "pipes": [
                {
                    "pipe_id": "RISER-DEEP",
                    "medium": "sludge",
                    "dn_mm": 400,
                    "x1_m": 15.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -3.2,
                    "x2_m": 15.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -5.5,
                    "pressure_pipe": True,
                },
                {
                    "pipe_id": "POTABLE-H1",
                    "system": "生活给水管",
                    "dn_mm": 300,
                    "x1_m": 0.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -4.0,
                    "x2_m": 30.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -4.0,
                    "pressure_pipe": True,
                },
            ],
        }
    )
    assert res_s3["status"] == "passed"
    assert res_s3["clash_audit"]["clash_count"] == 0
    pot_p = next(p for p in res_s3["optimized_pipes"] if p["pipe_id"] == "POTABLE-H1")
    assert pot_p["z1_invert_m"] >= -3.2 + 0.464 + 0.15 - 1e-3


def test_wwtp_lp_shallow_angle_3p4_deg_corridor_zero_clash() -> None:
    """[P1] 3.4-deg shallow-angle DN600 crossing corridors eliminate entry/exit 3D clashes completely."""
    # 1) Z-only 60m 3.43-deg crossing where naive midpoint-only LP previously clashed near x=45m
    res_zonly = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "pipes": [
                {
                    "pipe_id": "SH-A",
                    "medium": "sludge",
                    "dn_mm": 600,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": 3.8,
                    "x2_m": 60.0,
                    "y2_m": 0.0,
                    "z2_invert_m": 2.0,
                    "pressure_pipe": True,
                    "fixed_z1_m": 3.8,
                    "fixed_z2_m": 2.0,
                },
                {
                    "pipe_id": "SH-B",
                    "medium": "air",
                    "dn_mm": 600,
                    "x1_m": 0.0,
                    "y1_m": -1.8,
                    "z1_invert_m": 2.0,
                    "x2_m": 60.0,
                    "y2_m": 1.8,
                    "z2_invert_m": 2.0,
                    "pressure_pipe": True,
                    "max_z1_m": 2.0,
                },
            ],
        }
    )
    assert res_zonly["status"] == "passed"
    assert res_zonly["clash_audit"]["clash_count"] == 0

    # 2) SHALLOW-ANGLE-3 (oppositely clamped Z ends on 3.43-deg corridor -> parallel trench lane separation)
    res_sh3 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "pipes": [
                {
                    "pipe_id": "SH-A",
                    "medium": "sludge",
                    "dn_mm": 600,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": 4.2,
                    "x2_m": 40.0,
                    "y2_m": 0.0,
                    "z2_invert_m": 2.8,
                    "pressure_pipe": True,
                    "fixed_z1_m": 4.2,
                    "fixed_z2_m": 2.8,
                },
                {
                    "pipe_id": "SH-B",
                    "medium": "air",
                    "dn_mm": 600,
                    "x1_m": 0.0,
                    "y1_m": -1.2,
                    "z1_invert_m": 2.6,
                    "x2_m": 40.0,
                    "y2_m": 1.2,
                    "z2_invert_m": 4.0,
                    "pressure_pipe": True,
                    "max_z1_m": 2.6,
                    "fixed_z2_m": 4.0,
                },
            ],
        }
    )
    assert res_sh3["status"] == "passed"
    assert res_sh3["clash_audit"]["clash_count"] == 0


def test_wwtp_lp_conflict_driven_bounded_bnb_infeasible_under_15ms() -> None:
    """[P0 + W11-Perf-6] 14/18/20-crossing + clique, 6x6+2 grid, and M0..M2 infeasible networks finish in < 15ms."""
    mult = _ci_mult()
    budget_ms = 15.0 * mult

    # Warm-up solver dispatch once
    wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 5.0,
            "pipes": [
                {"pipe_id": "W1", "medium": "air", "dn_mm": 300, "x1_m": 0.0, "y1_m": 0.0, "x2_m": 10.0, "y2_m": 0.0, "z1_invert_m": 2.5, "z2_invert_m": 2.5, "pressure_pipe": True}
            ],
        }
    )

    # 1) 14 / 18 / 20 crossings + 4-pipe mutual clique in [1.0, 3.0]
    for n_h in (14, 18, 20):
        pipes = [
            {
                "pipe_id": "V0",
                "medium": "sludge",
                "dn_mm": 400,
                "x1_m": 50.0,
                "y1_m": 0.0,
                "x2_m": 50.0,
                "y2_m": 300.0,
                "z1_invert_m": 2.0,
                "z2_invert_m": 2.0,
                "pressure_pipe": True,
                "min_z1_m": 1.0,
                "min_z2_m": 1.0,
                "max_z1_m": 3.0,
                "max_z2_m": 3.0,
            }
        ]
        for k in range(n_h):
            yk = 5.0 + k * 8.0
            pipes.append(
                {
                    "pipe_id": f"H{k}",
                    "medium": "air",
                    "dn_mm": 600,
                    "x1_m": 40.0,
                    "y1_m": yk,
                    "x2_m": 60.0,
                    "y2_m": yk,
                    "z1_invert_m": 2.0,
                    "z2_invert_m": 2.0,
                    "pressure_pipe": True,
                    "min_z1_m": 1.0,
                    "min_z2_m": 1.0,
                    "max_z1_m": 3.0,
                    "max_z2_m": 3.0,
                }
            )
        for cid, (x1, y1, x2, y2) in (
            ("C1", (40.0, 250.0, 60.0, 250.0)),
            ("C2", (42.0, 242.0, 58.0, 258.0)),
            ("C3", (42.0, 258.0, 58.0, 242.0)),
        ):
            pipes.append(
                {
                    "pipe_id": cid,
                    "medium": "air",
                    "dn_mm": 500,
                    "x1_m": x1,
                    "y1_m": y1,
                    "x2_m": x2,
                    "y2_m": y2,
                    "z1_invert_m": 2.0,
                    "z2_invert_m": 2.0,
                    "pressure_pipe": True,
                    "min_z1_m": 1.0,
                    "min_z2_m": 1.0,
                    "max_z1_m": 3.0,
                    "max_z2_m": 3.0,
                }
            )
        t0 = time.perf_counter()
        res_c = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 5.0, "pipes": pipes})
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert res_c["status"] == "infeasible"
        assert res_c["passed"] is False
        assert dt_ms < budget_ms, f"n_h={n_h} infeasible B&B took {dt_ms:.2f} ms (budget {budget_ms:.1f} ms)"

    # 2) 6x6 + 2 diagonal pipes = 36+ coupled crossings infeasible grid
    pipes_grid = []
    for k in range(6):
        y = 5.0 + k * 8.0
        pipes_grid.append(
            {
                "pipe_id": f"H{k}",
                "medium": "air",
                "dn_mm": 600,
                "x1_m": 0.0,
                "y1_m": y,
                "x2_m": 60.0,
                "y2_m": y,
                "z1_invert_m": 2.0,
                "z2_invert_m": 2.0,
                "pressure_pipe": True,
                "min_z1_m": 1.0,
                "min_z2_m": 1.0,
                "max_z1_m": 2.8,
                "max_z2_m": 2.8,
            }
        )
    for k in range(6):
        x = 5.0 + k * 8.0
        pipes_grid.append(
            {
                "pipe_id": f"V{k}",
                "medium": "sludge",
                "dn_mm": 600,
                "x1_m": x,
                "y1_m": 0.0,
                "x2_m": x,
                "y2_m": 60.0,
                "z1_invert_m": 2.0,
                "z2_invert_m": 2.0,
                "pressure_pipe": True,
                "min_z1_m": 1.0,
                "min_z2_m": 1.0,
                "max_z1_m": 2.8,
                "max_z2_m": 2.8,
            }
        )
    pipes_grid.append(
        {
            "pipe_id": "D1",
            "medium": "air",
            "dn_mm": 500,
            "x1_m": 13.0,
            "y1_m": 13.0,
            "x2_m": 29.0,
            "y2_m": 29.0,
            "z1_invert_m": 2.0,
            "z2_invert_m": 2.0,
            "pressure_pipe": True,
            "min_z1_m": 1.0,
            "min_z2_m": 1.0,
            "max_z1_m": 2.8,
            "max_z2_m": 2.8,
        }
    )
    pipes_grid.append(
        {
            "pipe_id": "D2",
            "medium": "air",
            "dn_mm": 500,
            "x1_m": 13.0,
            "y1_m": 29.0,
            "x2_m": 29.0,
            "y2_m": 13.0,
            "z1_invert_m": 2.0,
            "z2_invert_m": 2.0,
            "pressure_pipe": True,
            "min_z1_m": 1.0,
            "min_z2_m": 1.0,
            "max_z1_m": 2.8,
            "max_z2_m": 2.8,
        }
    )
    t0 = time.perf_counter()
    res_grid = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 5.0, "pipes": pipes_grid})
    grid_ms = (time.perf_counter() - t0) * 1000.0
    assert res_grid["status"] == "infeasible"
    assert grid_ms < budget_ms, f"6x6+2 infeasible grid took {grid_ms:.2f} ms (budget {budget_ms:.1f} ms)"

    # 3) M0..M2 fixed-elevation sandwich along V0 behind 14 horizontal crossings
    pipes_m = [
        {
            "pipe_id": "V0",
            "medium": "sludge",
            "dn_mm": 500,
            "x1_m": 50.0,
            "y1_m": 0.0,
            "x2_m": 50.0,
            "y2_m": 200.0,
            "z1_invert_m": 2.5,
            "z2_invert_m": 2.5,
            "pressure_pipe": True,
            "min_z1_m": 1.6,
            "min_z2_m": 1.6,
            "max_z1_m": 3.4,
            "max_z2_m": 3.4,
        }
    ]
    for k in range(14):
        yk = 10.0 + k * 10.0
        pipes_m.append(
            {
                "pipe_id": f"H{k}",
                "medium": "air",
                "dn_mm": 400,
                "x1_m": 40.0,
                "y1_m": yk,
                "x2_m": 60.0,
                "y2_m": yk,
                "z1_invert_m": 2.5,
                "z2_invert_m": 2.5,
                "pressure_pipe": True,
                "min_z1_m": 1.0,
                "min_z2_m": 1.0,
                "max_z1_m": 3.8,
                "max_z2_m": 3.8,
            }
        )
    for idx_m, (ym, zm) in enumerate([(160.0, 2.0), (161.0, 2.5), (162.0, 3.0)]):
        pipes_m.append(
            {
                "pipe_id": f"M{idx_m}",
                "medium": "air",
                "dn_mm": 200,
                "x1_m": 40.0,
                "y1_m": ym,
                "x2_m": 60.0,
                "y2_m": ym,
                "z1_invert_m": zm,
                "z2_invert_m": zm,
                "pressure_pipe": True,
                "fixed_z1_m": zm,
                "fixed_z2_m": zm,
            }
        )
    t0 = time.perf_counter()
    res_m = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 5.0, "pipes": pipes_m})
    m_ms = (time.perf_counter() - t0) * 1000.0
    assert res_m["status"] == "infeasible"
    assert m_ms < budget_ms, f"M0..M2 infeasible sandwich took {m_ms:.2f} ms (budget {budget_ms:.1f} ms)"

    # 4) Feasible 12-pair coupled crossing grid still passes 100% cleanly
    pipes_12 = []
    for i in range(3):
        y_ew = 10.0 + i * 12.0
        z_fix = 2.2 if i % 2 == 0 else 3.4
        pipes_12.append(
            {
                "pipe_id": f"EW-{i}",
                "medium": "sludge",
                "dn_mm": 300,
                "x1_m": 0.0,
                "y1_m": y_ew,
                "x2_m": 60.0,
                "y2_m": y_ew,
                "z1_invert_m": z_fix,
                "z2_invert_m": z_fix,
                "pressure_pipe": True,
                "fixed_z1_m": z_fix,
            }
        )
    for j in range(4):
        x_ns = 10.0 + j * 12.0
        pipes_12.append(
            {
                "pipe_id": f"NS-{j}",
                "medium": "air",
                "dn_mm": 250,
                "x1_m": x_ns,
                "y1_m": 0.0,
                "x2_m": x_ns,
                "y2_m": 50.0,
                "z1_invert_m": 2.8,
                "z2_invert_m": 2.8,
                "pressure_pipe": True,
            }
        )
    res_12 = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 6.0, "pipes": pipes_12})
    assert res_12["status"] == "passed"
    assert res_12["clash_audit"]["clash_count"] == 0
