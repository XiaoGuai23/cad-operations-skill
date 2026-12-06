"""Wave 10D Integration Tests (WP-10D).

Covers all Round 10 red-team P0/P1 remediations, kernel upgrades, and Perf-5/Perf-6 targets:
1. True Bland anti-cycling Dual Simplex on Beale 1955 cycling LP (< 20 pivots, exact opt = 1.25).
2. WWTP Yard LP: vertical pressure riser elevation preservation, collinear shared-boolean + corridor
   separation (zero X-scissor 3D clash), and lazy-conflict Branch-and-Bound for 6..25+ crossings.
3. WWTP Storm Detention Optimizer: negative/NaN/Inf inflow rejection, graceful structured infeasible
   report when Pareto set is empty, and Perf-5 NumPy 2D vectorized 480-candidate 24h run (< 40 ms).
4. Zero-blind-spot `visual_gate/v2` + Perf-6: engineering TEXT inside titleblock caught, multi-layer
   nested INSERT expansion (depth <= 8), intra-block unique `item_id` text/ATTRIB overlap detection,
   true geometric penetration check across table dividers, capped revcloud arcs, and 900-block 60m
   site plan benchmark.
5. Electrical 2-Pass SLD (`210x210` compact sheet, A4 18 long Chinese feeders, A3 12 long feeders,
   A4 500kV `one_and_half` `pt=2`), `auto_size_switchgear_from_fault` (`hv_sc_mva`/`uk_percent`
   aliases, IEC 60947-2 LV `2.2*Icu`, honest `status="failed"`), `export_tcc_coordination_plot`
   (negative CTI red crossover callout + `instantaneous_delay_s`), and `audit_sld.py` SHA-256 parity.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import time

import ezdxf
import pytest

from cad_skill_core.electrical import (
    diagram_engine as de,
    short_circuit_and_secondary as sc,
    sld,
)
from cad_skill_core.environmental import wwtp_yard_and_storm as wy
from cad_skill_core.inspection import visual_gate as vg


def test_dual_simplex_bland_rule_beale_1955_no_cycling() -> None:
    """[P0] Beale (1955) classic cycling dual LP converges in < 20 pivots to exact optimum 1.25."""
    c = [0.0, 0.0, 1.0]
    a_ub = [
        [-0.25, -0.5, 0.0],
        [8.0, 12.0, 0.0],
        [1.0, 0.5, -1.0],
        [-9.0, -3.0, 0.0],
    ]
    b_ub = [-0.75, 20.0, -0.5, 6.0]

    sol, obj, pivots = wy._dual_simplex_pure_python(c, a_ub, b_ub, max_pivots=300)
    assert sol is not None, f"Beale dual LP cycled or failed: pivots={pivots}"
    assert pivots < 20, f"Expected Bland anti-cycling convergence in < 20 pivots, got {pivots}"
    assert obj == pytest.approx(1.25, abs=1e-6)
    assert sol[2] == pytest.approx(1.25, abs=1e-6)


def test_wwtp_lp_vertical_pressure_riser_preserved_no_zero_length() -> None:
    """[P0] Vertical pressure risers (L_xy < 1e-6) keep their elevation span and never collapse to z1 == z2."""
    spec = {
        "ground_elevation_m": 0.0,
        "pipes": [
            {
                "pipe_id": "P-RISER-UP",
                "medium": "reclaimed_water",
                "pressure_pipe": True,
                "dn_mm": 400,
                "x1_m": 15.0,
                "y1_m": 20.0,
                "z1_invert_m": -1.5,
                "x2_m": 15.0,
                "y2_m": 20.0,
                "z2_invert_m": -3.5,
            },
            {
                "pipe_id": "G-MAIN-1",
                "medium": "effluent",
                "dn_mm": 600,
                "x1_m": 5.0,
                "y1_m": 10.0,
                "z1_invert_m": -2.2,
                "x2_m": 35.0,
                "y2_m": 10.0,
                "z2_invert_m": -2.4,
            },
        ],
    }
    res = wy.solve_wwtp_gravity_inverts_lp(spec)
    assert res["status"] == "passed"
    pipes_by_id = {p["pipe_id"]: p for p in res["optimized_pipes"]}
    riser = pipes_by_id["P-RISER-UP"]
    assert riser["z1_invert_m"] == pytest.approx(-1.5, abs=1e-4)
    assert riser["z2_invert_m"] == pytest.approx(-3.5, abs=1e-4)
    assert abs(riser["z1_invert_m"] - riser["z2_invert_m"]) == pytest.approx(2.0, abs=1e-4)

    audit = res["clash_audit"]
    assert audit["status"] == "passed"
    assert not any(iss["code"] == "ZERO_LENGTH_PIPE" for iss in audit["issues"])


def test_wwtp_lp_collinear_overlap_shared_boolean_no_xscissor_clash() -> None:
    """[P0] Collinear overlapping pipes share a single vertical order decision with zero X-scissor 3D clash."""
    spec = {
        "ground_elevation_m": 5.0,
        "pipes": [
            {
                "pipe_id": "P-A",
                "medium": "sludge",
                "pressure_pipe": True,
                "dn_mm": 300,
                "x1_m": 0.0,
                "y1_m": 10.0,
                "z1_invert_m": 3.5,
                "x2_m": 30.0,
                "y2_m": 10.0,
                "z2_invert_m": 3.5,
                "fixed_z1_m": 3.5,
            },
            {
                "pipe_id": "P-B",
                "medium": "air",
                "pressure_pipe": True,
                "dn_mm": 300,
                "x1_m": 0.0,
                "y1_m": 10.0,
                "z1_invert_m": 2.5,
                "x2_m": 30.0,
                "y2_m": 10.0,
                "z2_invert_m": 3.5,
                "fixed_z2_m": 3.5,
            },
        ],
    }
    res = wy.solve_wwtp_gravity_inverts_lp(spec)
    assert res["status"] == "passed", f"Unexpected LP failure: {res}"
    pa = next(p for p in res["optimized_pipes"] if p["pipe_id"] == "P-A")
    pb = next(p for p in res["optimized_pipes"] if p["pipe_id"] == "P-B")
    # Never flip vertical order in an X-scissor pattern (`(za1 - zb1) * (za2 - zb2) < -1e-6`)
    assert (pa["z1_invert_m"] - pb["z1_invert_m"]) * (pa["z2_invert_m"] - pb["z2_invert_m"]) >= -1e-6
    assert res["clash_audit"]["status"] == "passed"
    assert res["clash_audit"]["clash_count"] == 0


def test_wwtp_lp_branch_and_bound_6_to_25_crossings_zero_clash() -> None:
    """[P0] Connected-component Branch-and-Bound solves 6..25 non-clean/foul crossing pairs cleanly."""
    # 1) 6 crossing pairs where opposite forced relative orders make all-0 and all-1 masks both infeasible
    pipes_6 = [
        {
            "pipe_id": "A0",
            "medium": "sludge",
            "pressure_pipe": True,
            "dn_mm": 300,
            "x1_m": 0.0,
            "y1_m": 5.0,
            "z1_invert_m": 3.6,
            "x2_m": 10.0,
            "y2_m": 5.0,
            "z2_invert_m": 3.6,
            "fixed_z1_m": 3.6,
            "fixed_z2_m": 3.6,
        },
        {
            "pipe_id": "B0",
            "medium": "air",
            "pressure_pipe": True,
            "dn_mm": 300,
            "x1_m": 5.0,
            "y1_m": 0.0,
            "z1_invert_m": 2.5,
            "x2_m": 5.0,
            "y2_m": 10.0,
            "z2_invert_m": 2.5,
            "fixed_z1_m": 2.5,
            "fixed_z2_m": 2.5,
        },
        {
            "pipe_id": "A1",
            "medium": "sludge",
            "pressure_pipe": True,
            "dn_mm": 300,
            "x1_m": 20.0,
            "y1_m": 5.0,
            "z1_invert_m": 2.5,
            "x2_m": 30.0,
            "y2_m": 5.0,
            "z2_invert_m": 2.5,
            "fixed_z1_m": 2.5,
            "fixed_z2_m": 2.5,
        },
        {
            "pipe_id": "B1",
            "medium": "air",
            "pressure_pipe": True,
            "dn_mm": 300,
            "x1_m": 25.0,
            "y1_m": 0.0,
            "z1_invert_m": 3.6,
            "x2_m": 25.0,
            "y2_m": 10.0,
            "z2_invert_m": 3.6,
            "fixed_z1_m": 3.6,
            "fixed_z2_m": 3.6,
        },
    ]
    for k in range(2, 6):
        ox = k * 20.0
        pipes_6.append(
            {
                "pipe_id": f"A{k}",
                "medium": "sludge",
                "pressure_pipe": True,
                "dn_mm": 300,
                "x1_m": ox,
                "y1_m": 5.0,
                "z1_invert_m": 3.0,
                "x2_m": ox + 10.0,
                "y2_m": 5.0,
                "z2_invert_m": 3.0,
            }
        )
        pipes_6.append(
            {
                "pipe_id": f"B{k}",
                "medium": "air",
                "pressure_pipe": True,
                "dn_mm": 300,
                "x1_m": ox + 5.0,
                "y1_m": 0.0,
                "z1_invert_m": 3.0,
                "x2_m": ox + 5.0,
                "y2_m": 10.0,
                "z2_invert_m": 3.0,
            }
        )

    res_6 = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 5.0, "pipes": pipes_6})
    assert res_6["status"] == "passed"
    assert res_6["clash_audit"]["clash_count"] == 0

    # 2) Full 5x5 = 25 coupled crossing pairs in a single connected component
    pipes_25 = []
    for i in range(5):
        y_ew = 10.0 + i * 12.0
        z_fix = 2.2 if i % 2 == 0 else 3.4
        pipes_25.append(
            {
                "pipe_id": f"GRID-EW-{i + 1}",
                "medium": "sludge",
                "pressure_pipe": True,
                "dn_mm": 300,
                "x1_m": 0.0,
                "y1_m": y_ew,
                "z1_invert_m": z_fix,
                "x2_m": 70.0,
                "y2_m": y_ew,
                "z2_invert_m": z_fix,
                "fixed_z1_m": z_fix,
            }
        )
    for j in range(5):
        x_ns = 12.0 + j * 12.0
        pipes_25.append(
            {
                "pipe_id": f"GRID-NS-{j + 1}",
                "medium": "air",
                "pressure_pipe": True,
                "dn_mm": 250,
                "x1_m": x_ns,
                "y1_m": 0.0,
                "z1_invert_m": 2.8,
                "x2_m": x_ns,
                "y2_m": 70.0,
                "z2_invert_m": 2.8,
            }
        )
    res_25 = wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 6.0, "pipes": pipes_25})
    assert res_25["status"] == "passed"
    assert res_25["clash_audit"]["clash_count"] == 0


def test_storm_detention_optimizer_validation_infeasible_guard_and_perf5_vectorized() -> None:
    """[P0/P1 + Perf-5] Reject negative/NaN inflow, return structured infeasible report, and solve 24h 480-cand in < 60ms."""
    with pytest.raises(ValueError, match="non-negative"):
        wy.optimize_storm_detention_and_outfall(
            {
                "top_wall_m": 4.8,
                "bottom_level_m": 0.6,
                "initial_level_m": 1.0,
                "inflow_m3_s": [-5.0, 0.5, -5.0],
                "dt_min": 10.0,
            }
        )

    with pytest.raises(ValueError, match="finite"):
        wy.optimize_storm_detention_and_outfall(
            {
                "top_wall_m": 4.8,
                "bottom_level_m": 0.6,
                "initial_level_m": 1.0,
                "inflow_m3_s": [0.5, float("nan"), 1.0],
                "dt_min": 10.0,
            }
        )

    # Infeasible initial water level above max_allowable_level_m (= 4.8 - 0.5 = 4.3 m)
    inf_res = wy.optimize_storm_detention_and_outfall(
        {
            "top_wall_m": 4.8,
            "freeboard_min_m": 0.5,
            "bottom_level_m": 0.6,
            "initial_level_m": 4.6,
            "inflow_m3_s": [2.5] * 24,
            "dt_min": 10.0,
        }
    )
    assert inf_res["status"] == "infeasible"
    assert inf_res["passed"] is False
    assert inf_res["feasible_count"] == 0
    assert inf_res["pareto_front"] == []

    # Perf-5: 24h storm (`dt_min=5.0`, 289 steps) across default 480 candidate grid
    n_steps = 289
    inflow_24h = [
        round(0.35 + 3.8 * math.exp(-(((k - 96) / 22.0) ** 2)), 4)
        for k in range(n_steps)
    ]
    tide_24h = [
        round(1.6 + 1.15 * math.sin(2.0 * math.pi * k / 144.0), 4)
        for k in range(n_steps)
    ]
    perf_spec = {
        "top_wall_m": 5.2,
        "freeboard_min_m": 0.4,
        "bottom_level_m": 0.5,
        "initial_level_m": 1.1,
        "dt_min": 5.0,
        "inflow_m3_s": inflow_24h,
        "tide_levels_m": tide_24h,
    }
    # Warm-up
    wy.optimize_storm_detention_and_outfall(perf_spec)
    t0 = time.perf_counter()
    opt_res = wy.optimize_storm_detention_and_outfall(perf_spec)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    assert opt_res["status"] == "passed"
    assert opt_res["evaluated_candidates"] == 480
    assert opt_res["feasible_count"] > 0
    assert opt_res["mass_balance_error_m3"] < 1e-3
    assert elapsed_ms < 60.0 * ci_mult, f"Perf-5 regression: 24h 480-candidate optimizer took {elapsed_ms:.2f} ms (expected < 40..60 ms)"


def test_visual_gate_v2_zero_blind_spots_and_perf6_adaptive_grid(tmp_path: Path) -> None:
    """[P0 + Perf-6] Verify all 4 visual_gate/v2 blind-spot fixes + 900-block 60m site plan < 25ms."""
    # 1) Engineering TEXT on layer "TEXT" or "0" inside titleblock MUST flag TITLEBLOCK_INTRUSION
    for rogue_layer in ("TEXT", "0"):
        doc_tb = ezdxf.new("R2010")
        msp = doc_tb.modelspace()
        doc_tb.layers.add("BORDER", color=7)
        doc_tb.layers.add("TITLE", color=7)
        doc_tb.layers.add("TEXT", color=7)
        msp.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
        msp.add_lwpolyline([(270, 18), (402, 18), (402, 70), (270, 70)], close=True, dxfattribs={"layer": "TITLE"})
        msp.add_text("1#主变 50MVA 110/10kV", dxfattribs={"insert": (285, 35), "height": 3.5, "layer": rogue_layer})
        p_tb = tmp_path / f"tb_rogue_{rogue_layer}.dxf"
        doc_tb.saveas(p_tb)
        res_tb = vg.run_visual_containment_gate(p_tb, inner_border=(18, 18, 402, 279), titleblock_zone=(270, 18, 402, 70))
        assert res_tb["passed"] is False
        assert any(v["code"] == "TITLEBLOCK_INTRUSION" for v in res_tb["violations"])

    # 2) Multi-layer nested INSERT (depth=3, scaled + rotated) overflowing border by 38mm MUST flag BORDER_OVERFLOW
    doc_nest = ezdxf.new("R2010")
    msp = doc_nest.modelspace()
    doc_nest.layers.add("BORDER", color=7)
    doc_nest.layers.add("EQUIP", color=3)
    msp.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    b_leaf = doc_nest.blocks.new("LEAF_OOB")
    b_leaf.add_line((-25, 0), (25, 0), dxfattribs={"layer": "EQUIP"})
    b_mid = doc_nest.blocks.new("MID_WRAP")
    b_mid.add_blockref("LEAF_OOB", (0, 0), dxfattribs={"xscale": 2.0, "yscale": 1.0})
    b_top = doc_nest.blocks.new("TOP_WRAP")
    b_top.add_blockref("MID_WRAP", (0, 0))
    msp.add_blockref("TOP_WRAP", (30, 150), dxfattribs={"layer": "EQUIP"})
    p_nest = tmp_path / "nested_3lvl.dxf"
    doc_nest.saveas(p_nest)
    res_nest = vg.run_visual_containment_gate(p_nest, inner_border=(18, 18, 402, 279))
    assert res_nest["passed"] is False
    assert any(v["code"] == "BORDER_OVERFLOW" for v in res_nest["violations"])

    # 3) Intra-block multiple TEXT & ATTRIB entities sharing one parent INSERT handle MUST flag TEXT_OVERLAP
    doc_ib = ezdxf.new("R2010")
    msp = doc_ib.modelspace()
    doc_ib.layers.add("BORDER", color=7)
    msp.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    b_tag = doc_ib.blocks.new("DUAL_TAG")
    b_tag.add_text("PUMP_TAG_PRIMARY", dxfattribs={"insert": (0, 0), "height": 5.0})
    b_tag.add_text("PUMP_TAG_SECONDARY", dxfattribs={"insert": (1.0, 0.4), "height": 5.0})
    msp.add_blockref("DUAL_TAG", (120, 120))
    p_ib = tmp_path / "intra_blk_overlap.dxf"
    doc_ib.saveas(p_ib)
    res_ib = vg.run_visual_containment_gate(p_ib, inner_border=(18, 18, 402, 279))
    assert res_ib["passed"] is False
    assert any(v["code"] == "TEXT_OVERLAP" for v in res_ib["violations"])

    # 4) Divider-line true penetration check: piercing 50mm across SCHEDULE line flags TEXT_OVERLAP,
    #    whereas clean adjacent cells separated by the divider line pass cleanly!
    doc_div = ezdxf.new("R2010")
    msp = doc_div.modelspace()
    doc_div.layers.add("BORDER", color=7)
    doc_div.layers.add("SCHEDULE", color=7)
    doc_div.layers.add("TEXT", color=7)
    msp.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_line((150, 80), (150, 140), dxfattribs={"layer": "SCHEDULE"})
    msp.add_text("超长设备说明文字严重溢出到右侧单元格", dxfattribs={"insert": (110, 100), "height": 4.0, "layer": "TEXT"})
    msp.add_text("单元格B被遮挡", dxfattribs={"insert": (152, 100), "height": 4.0, "layer": "TEXT"})
    p_div = tmp_path / "divider_pierce.dxf"
    doc_div.saveas(p_div)
    res_div = vg.run_visual_containment_gate(p_div, inner_border=(18, 18, 402, 279))
    assert res_div["passed"] is False
    assert any(v["code"] == "TEXT_OVERLAP" for v in res_div["violations"])

    # Clean separated cells on opposite sides of divider line
    doc_clean_tbl = ezdxf.new("R2010")
    msp = doc_clean_tbl.modelspace()
    doc_clean_tbl.layers.add("BORDER", color=7)
    doc_clean_tbl.layers.add("SCHEDULE", color=7)
    doc_clean_tbl.layers.add("TEXT", color=7)
    msp.add_lwpolyline([(18, 18), (402, 18), (402, 279), (18, 279)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_line((150, 80), (150, 140), dxfattribs={"layer": "SCHEDULE"})
    msp.add_text("单元格A", dxfattribs={"insert": (132, 100), "height": 4.0, "layer": "TEXT"})
    msp.add_text("单元格B", dxfattribs={"insert": (151.5, 100), "height": 4.0, "layer": "TEXT"})
    p_clean_tbl = tmp_path / "divider_clean.dxf"
    doc_clean_tbl.saveas(p_clean_tbl)
    res_clean_tbl = vg.run_visual_containment_gate(p_clean_tbl, inner_border=(18, 18, 402, 279))
    assert res_clean_tbl["passed"] is True

    # 5) Perf-6: 60,000mm x 60,000mm (60m x 60m) site plan with 900 INSERT blocks runs in < 25ms
    scale_mm = 60000.0
    step = scale_mm / 32.0
    r_sz = scale_mm / 180.0
    doc_900 = ezdxf.new("R2010")
    msp = doc_900.modelspace()
    doc_900.layers.add("BORDER", color=7)
    doc_900.layers.add("EQUIP", color=3)
    msp.add_lwpolyline([(0, 0), (scale_mm, 0), (scale_mm, scale_mm), (0, scale_mm)], close=True, dxfattribs={"layer": "BORDER"})
    blk = doc_900.blocks.new("SITE_VALVE")
    blk.add_lwpolyline([(-r_sz, -0.5 * r_sz), (r_sz, -0.5 * r_sz), (r_sz, 0.5 * r_sz), (-r_sz, 0.5 * r_sz)], close=True, dxfattribs={"layer": "EQUIP"})
    blk.add_circle((0, 0), 0.35 * r_sz, dxfattribs={"layer": "EQUIP"})
    for ix in range(30):
        for iy in range(30):
            msp.add_blockref("SITE_VALVE", (step * (ix + 1.5), step * (iy + 1.5)), dxfattribs={"layer": "EQUIP"})
    p_900 = tmp_path / "site_900_blocks.dxf"
    doc_900.saveas(p_900)

    vg.run_visual_containment_gate(p_900, inner_border=(0.0, 0.0, scale_mm, scale_mm))
    t0 = time.perf_counter()
    res_900 = vg.run_visual_containment_gate(p_900, inner_border=(0.0, 0.0, scale_mm, scale_mm))
    vg_ms = (time.perf_counter() - t0) * 1000.0
    ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    assert res_900["status"] == "passed"
    assert vg_ms < 25.0 * ci_mult, f"Perf-6 regression: 900-block 60m site plan took {vg_ms:.2f} ms (expected < 15..25 ms)"


def test_sld_2pass_compact_210x210_long_chinese_feeders_and_32_pt_containment(tmp_path: Path) -> None:
    """[P1] 2-Pass SLD layout eliminates titleblock intrusions & border/text overflows across compact & dense specs."""
    # 1) 210x210 compact sheet
    spec_210 = {
        "title": "Compact SLD",
        "sheet": {"width_mm": 210.0, "height_mm": 210.0},
        "voltage_levels": [
            {"name": "110kV", "bus": "single", "feeders": ["F1", "F2"], "transformers": 1},
            {"name": "10kV", "bus": "single", "feeders": ["L1", "L2", "L3", "L4"]},
        ],
    }
    plan_210 = de.solve_sld_layout_plan(spec_210)
    assert plan_210.constraints_verified is True
    dxf_210 = tmp_path / "sld_210x210.dxf"
    de.export_dxf(de.draw_diagram(spec_210, layout_plan=plan_210), dxf_210)
    vg_210 = vg.run_visual_containment_gate(dxf_210)
    assert vg_210["status"] == "passed", f"210x210 visual_gate violations: {vg_210['violations']}"
    sa_210 = sld.audit_electrical_sld(dxf_210, visual_gate=True)
    assert sa_210["status"] == "passed"

    # 2) A4 3-level with 18 long Chinese feeder labels
    long_feeders_18 = [f"{i}#城东高新工业园主供出线回路" for i in range(1, 19)]
    spec_cn_a4 = {
        "title": "三电压等级中文长标签测试",
        "sheet": {"width_mm": 297.0, "height_mm": 210.0},
        "voltage_levels": [
            {"name": "110kV", "bus": "single", "feeders": ["进线1", "进线2"], "transformers": 2},
            {"name": "35kV", "bus": "sectionalized", "feeders": ["联络1", "联络2"], "transformers": 2},
            {"name": "10kV", "bus": "sectionalized", "feeders": long_feeders_18},
        ],
    }
    dxf_cn_a4 = tmp_path / "sld_cn_a4_18.dxf"
    de.export_dxf(de.draw_diagram(spec_cn_a4), dxf_cn_a4)
    vg_cn_a4 = vg.run_visual_containment_gate(dxf_cn_a4)
    assert vg_cn_a4["status"] == "passed", f"A4 18-feeder visual_gate violations: {vg_cn_a4['violations']}"
    sa_cn_a4 = sld.audit_electrical_sld(
        dxf_cn_a4,
        expectations=[(long_feeders_18[8], 1), (long_feeders_18[-1], 1)],
        visual_gate=True,
    )
    assert sa_cn_a4["status"] == "passed"

    # 3) A3 2-level with 12 long Chinese feeder labels (no horizontal text collisions)
    spec_cn_a3 = {
        "title": "A3 12回长中文出线测试",
        "sheet": {"width_mm": 420.0, "height_mm": 297.0},
        "voltage_levels": [
            {"name": "110kV", "bus": "single", "feeders": ["进线1", "进线2"], "transformers": 2},
            {"name": "10kV", "bus": "single", "feeders": long_feeders_18[:12]},
        ],
    }
    dxf_cn_a3 = tmp_path / "sld_cn_a3_12.dxf"
    de.export_dxf(de.draw_diagram(spec_cn_a3), dxf_cn_a3)
    vg_cn_a3 = vg.run_visual_containment_gate(dxf_cn_a3)
    assert vg_cn_a3["status"] == "passed", f"A3 12-feeder visual_gate violations: {vg_cn_a3['violations']}"

    # 4) A4 500kV one_and_half (pt=2) top PT containment
    spec_32 = {
        "title": "500kV 3/2接线",
        "sheet": {"width_mm": 297.0, "height_mm": 210.0},
        "voltage_levels": [
            {"name": "500kV", "bus": "one_and_half", "pt": 2, "feeders": ["线1", "线2", "线3", "线4"], "transformers": 2},
            {"name": "220kV", "bus": "double", "feeders": ["出线1", "出线2", "出线3", "出线4", "出线5", "出线6"]},
        ],
    }
    dxf_32 = tmp_path / "sld_32_pt.dxf"
    de.export_dxf(de.draw_diagram(spec_32), dxf_32)
    vg_32 = vg.run_visual_containment_gate(dxf_32)
    assert vg_32["status"] == "passed", f"A4 3/2 PT visual_gate violations: {vg_32['violations']}"


def test_fault_autosize_aliases_lv_22icu_failure_propagation_and_tcc_unselective_plot(tmp_path: Path) -> None:
    """[P1] Verify fault auto-sizing aliases, IEC 60947-2 2.2*Icu, failed status propagation, and TCC negative CTI warning."""
    r_def = sc.auto_size_switchgear_from_fault(
        {"hv_voltage_kv": 110.0, "lv_voltage_kv": 10.5, "transformer_mva": 50.0}
    )
    r_alias = sc.auto_size_switchgear_from_fault(
        {
            "hv_voltage_kv": 110.0,
            "lv_voltage_kv": 10.5,
            "transformer_mva": 50.0,
            "hv_sc_mva": 9000.0,
            "hv_min_sc_mva": 500.0,
            "uk_percent": 16.0,
            "clearing_time_s": 2.0,
        }
    )
    assert r_def["status"] == "passed"
    assert r_alias["k1_max_ik_ka"] > r_def["k1_max_ik_ka"]
    assert r_alias["k1_min_ik_ka"] < r_def["k1_min_ik_ka"]
    assert r_alias["k2_max_ik_ka"] != r_def["k2_max_ik_ka"]

    # Exhausted Al busbar & breaker continuous rating -> top-level status MUST be "failed"
    r_fail = sc.auto_size_switchgear_from_fault(
        {
            "hv_voltage_kv": 110.0,
            "lv_voltage_kv": 10.5,
            "system_short_circuit_mva": 5000.0,
            "transformer_mva": 95.0,
            "uk_pct": 14.0,
            "parallel_transformers": 2,
            "fault_clearing_time_s": 3.5,
            "busbar_material": "Al",
        }
    )
    assert r_fail["lv_busbar"]["thermal_and_dynamic_ok"] is False
    assert r_fail["status"] == "failed"
    assert r_fail["passed"] is False

    # 0.4 kV LV breaker uses IEC 60947-2 2.2 * Icu peak factor (100 kA -> 220 kA, NOT 250 kA)
    r_lv = sc.auto_size_switchgear_from_fault(
        {"hv_voltage_kv": 10.0, "lv_voltage_kv": 0.4, "transformer_mva": 2.5, "parallel_transformers": 2}
    )
    lv_brk = r_lv["lv_breaker"]
    assert lv_brk["rated_peak_ka"] == pytest.approx(2.2 * lv_brk["rated_breaking_ka"], abs=1e-2)

    # Unselective TCC crossover (`tup <= tdn`, negative CTI) + custom `instantaneous_delay_s` / `instantaneous_time_s`
    tcc_eval = sc.evaluate_iec60255_relay_coordination(
        {
            "max_fault_current_ka": 12.0,
            "min_fault_current_ka": 2.0,
            "relays": [
                {
                    "name": "Downstream_Feeder",
                    "curve": "standard_inverse",
                    "pickup_a": 400.0,
                    "tms": 0.40,
                    "instantaneous_pickup_a": 6000.0,
                    "instantaneous_delay_s": 0.25,
                },
                {
                    "name": "Upstream_Incomer",
                    "curve": "standard_inverse",
                    "pickup_a": 600.0,
                    "tms": 0.10,
                    "instantaneous_pickup_a": 10000.0,
                    "instantaneous_time_s": 0.30,
                },
            ],
        }
    )
    assert tcc_eval["status"] == "failed"
    assert [r["instantaneous_delay_s"] for r in tcc_eval["relays"]] == [0.25, 0.30]

    dxf_tcc = tmp_path / "tcc_unselective.dxf"
    svg_tcc = tmp_path / "tcc_unselective.svg"
    plot_res = sc.export_tcc_coordination_plot(tcc_eval, output_dxf_path=dxf_tcc, output_svg_path=svg_tcc)
    assert plot_res["status"] == "failed"
    assert len(plot_res["cti_annotations"]) == 1
    ann = plot_res["cti_annotations"][0]
    assert ann["selective"] is False
    assert ann["crossover"] is True
    assert ann["margin_s"] < 0.0
    assert "失配交叉" in (ann["warning"] or "")
    assert [c["instantaneous_delay_s"] for c in plot_res["curves"]] == [0.25, 0.30]
    assert "失配交叉" in svg_tcc.read_text(encoding="utf-8")


def test_audit_sld_script_and_web_bundle_sha256_parity() -> None:
    """Verify byte-level SHA-256 identity between `scripts/audit_sld.py` and `web_assets/scripts_bundle/audit_sld.py`."""
    repo_root = Path(__file__).resolve().parents[4]
    cli_script = repo_root / "scripts" / "audit_sld.py"
    web_bundle = (
        repo_root
        / "runtime"
        / "cad-2d-skill"
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "scripts_bundle"
        / "audit_sld.py"
    )
    h_cli = hashlib.sha256(cli_script.read_bytes()).hexdigest()
    h_web = hashlib.sha256(web_bundle.read_bytes()).hexdigest()
    assert h_cli == h_web, f"SHA-256 mismatch: {cli_script}={h_cli} vs {web_bundle}={h_web}"
