"""Integration tests for Electrical Primary/Secondary & Municipal WWTP physics and layout hardening.

Covers all 4 P1/P2 engineering remediations:
1. `audit_yard_piping_clashes`: exact 3D / 2D+Z segment-to-segment closest outer-wall clearance for
   micro-angle (`1°~5°`) companion pipes, skew 3D crossings, and manhole collar junctions;
2. `generate_wwtp_yard_piping_bundle` & `generate_valve_vault_detail_dxf`: uniform isotropic viewport
   scaling with north arrow, multi-column (>16) manhole schedule without truncation, and `DN300..DN1600`
   collision-free valve vault plan/section viewports;
3. `simulate_wwtp_dynamic_storm_routing`: L-stable TR-BDF2 + CFL-adaptive sub-stepping on small channels
   (zero sawtooth oscillation), bidirectional Villemonte tidal backflow overflow, `flap_gate` check valve,
   and GB 50014 `min_required_freeboard_m` warnings;
4. `compute_short_circuit_and_breaker_check`, `generate_secondary_control_dxf`, `sld.py` & `diagram_engine.py`:
   `ur_pct < uk_pct` physical validation, IEC 60909-0 §4.6 `(m + n)` thermal Joule integral analytical match,
   adaptive custom `terminal_rows` without title-block overlap, and SLD boundary input tolerance.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import ezdxf
import pytest

from cad_skill_core.electrical import (
    audit_electrical_sld,
    compute_iec60909_thermal_factors,
    compute_short_circuit_and_breaker_check,
    draw_diagram,
    generate_electrical_sld_bundle,
    generate_secondary_control_dxf,
    parse_sld_expectation,
    validate_electrical_sld_spec,
)
from cad_skill_core.environmental import (
    audit_yard_piping_clashes,
    generate_valve_vault_detail_dxf,
    generate_wwtp_yard_piping_bundle,
    simulate_wwtp_dynamic_storm_routing,
)


def _entity_xy_bounds(entity: Any) -> tuple[float, float, float, float] | None:
    dtype = entity.dxftype()
    if dtype == "LINE":
        x1, y1 = float(entity.dxf.start.x), float(entity.dxf.start.y)
        x2, y2 = float(entity.dxf.end.x), float(entity.dxf.end.y)
        return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
    if dtype == "LWPOLYLINE":
        pts = [(float(p[0]), float(p[1])) for p in entity.get_points("xy")]
        if not pts:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)
    if dtype == "CIRCLE":
        cx, cy, r = float(entity.dxf.center.x), float(entity.dxf.center.y), float(entity.dxf.radius)
        return cx - r, cy - r, cx + r, cy + r
    return None


# ---------------------------------------------------------------------------
# 1. Yard Piping 3D / Micro-Angle Companion Outer-Wall Clash Detection
# ---------------------------------------------------------------------------


def test_micro_angle_companion_pipes_3d_outer_wall_clash_and_clearance_checks() -> None:
    # Exact reviewer P1 scenario: two DN800 pipes (`outer_d = 0.928 m`) converging at ~0.95°
    # Start spacing = 0.60 m (grouped into same manhole tolerance <= 1.2 m!), end spacing = 1.10 m.
    # Centerlines never intersect in [0, 30], sin_theta = 0.0167 > 1e-3, yet 3D outer walls penetrate by 0.328 m!
    pipes_clash = [
        {
            "id": "P-DN800-A",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 0.0,
            "z1_invert_m": -2.00,
            "x2_m": 30.0,
            "y2_m": 0.0,
            "z2_invert_m": -2.15,
        },
        {
            "id": "P-DN800-B",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 0.60,
            "z1_invert_m": -2.00,
            "x2_m": 30.0,
            "y2_m": 1.10,
            "z2_invert_m": -2.15,
        },
    ]
    rep = audit_yard_piping_clashes(pipes_clash)
    assert rep["status"] == "failed"
    assert rep["crossing_count"] == 1
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in rep["issues"])
    prox = rep["crossings"][0]
    assert prox["ok"] is False
    assert prox["outer_wall_clear_m"] == pytest.approx(0.60 - 0.928, abs=5e-3)

    # Micro-angle (~2.3°) side-by-side trench horizontal clearance violation (0 < wall_clear < 0.50 m)
    pipes_horiz_low = [
        {
            "id": "P-H1",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 0.0,
            "z1_invert_m": -2.00,
            "x2_m": 25.0,
            "y2_m": 0.0,
            "z2_invert_m": -2.10,
        },
        {
            "id": "P-H2",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 1.15,
            "z1_invert_m": -2.00,
            "x2_m": 25.0,
            "y2_m": 2.15,
            "z2_invert_m": -2.10,
        },
    ]
    rep_h = audit_yard_piping_clashes(pipes_horiz_low)
    assert rep_h["status"] == "failed"
    assert any(iss["code"] == "PIPE_HORIZONTAL_CLEARANCE_LOW" for iss in rep_h["issues"])

    # Skew 3D mid-span collision: diverging slightly in XY while crossing elevations in Z at mid-run
    pipes_skew_mid = [
        {
            "id": "P-SK1",
            "dn_mm": 800,
            "pressure_pipe": True,
            "x1_m": 0.0,
            "y1_m": 0.0,
            "z1_invert_m": -2.00,
            "x2_m": 30.0,
            "y2_m": 0.0,
            "z2_invert_m": -2.60,
        },
        {
            "id": "P-SK2",
            "dn_mm": 800,
            "pressure_pipe": True,
            "x1_m": 0.0,
            "y1_m": 0.72,
            "z1_invert_m": -2.60,
            "x2_m": 30.0,
            "y2_m": 0.84,
            "z2_invert_m": -2.00,
        },
    ]
    rep_sk = audit_yard_piping_clashes(pipes_skew_mid)
    assert rep_sk["status"] == "failed"
    assert rep_sk["crossings"][0]["outer_wall_clear_m"] < 0.0
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in rep_sk["issues"])

    # Single-vertex acute wye bifurcation (2.5°) from exact same coordinate clashes outside manhole collar
    pipes_acute_wye = [
        {"id": "P-W1", "dn_mm": 800, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.0, "x2_m": 30.0, "y2_m": 0.0, "z2_invert_m": -2.1},
        {"id": "P-W2", "dn_mm": 800, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.0, "x2_m": 30.0, "y2_m": 1.30, "z2_invert_m": -2.1},
    ]
    rep_wye = audit_yard_piping_clashes(pipes_acute_wye)
    assert rep_wye["status"] == "failed"

    # True negatives: legitimate 180° series continuation and 90° tee at shared manhole pass cleanly
    pipes_legit_manhole = [
        {"id": "P-S1", "dn_mm": 800, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -1.50, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -1.60},
        {"id": "P-S2", "dn_mm": 800, "x1_m": 20.0, "y1_m": 0.0, "z1_invert_m": -1.60, "x2_m": 40.0, "y2_m": 0.0, "z2_invert_m": -1.70},
        {"id": "P-T3", "dn_mm": 600, "x1_m": 20.0, "y1_m": 22.0, "z1_invert_m": -1.45, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -1.58},
    ]
    rep_ok = audit_yard_piping_clashes(pipes_legit_manhole)
    assert rep_ok["status"] == "passed", rep_ok["issues"]


# ---------------------------------------------------------------------------
# 2. Yard Piping Uniform Viewport + >16 Manholes & Valve Vault DN300..DN1600
# ---------------------------------------------------------------------------


def test_yard_piping_uniform_scale_large_coordinates_and_multicolumn_manhole_schedule(tmp_path: Path) -> None:
    # Large 460m x 220m plant footprint + 45-degree pipe + 22 distinct manholes (> 16!)
    tanks = [
        {"id": "T1", "name": "进水泵房", "x_m": 10.0, "y_m": 20.0, "w_m": 30.0, "h_m": 15.0},
        {"id": "T2", "name": "生反池", "x_m": 160.0, "y_m": 95.0, "w_m": 120.0, "h_m": 60.0},
        {"id": "T3", "name": "深度处理车间", "x_m": 410.0, "y_m": 195.0, "w_m": 50.0, "h_m": 35.0},
    ]
    pipes = [
        # Exact 45-degree pressure pipe to verify isotropic angle preservation on DXF
        {
            "id": "P-DIAG",
            "system": "压力连通管",
            "dn_mm": 500,
            "pressure_pipe": True,
            "x1_m": 50.0,
            "y1_m": 40.0,
            "z1_invert_m": -1.80,
            "x2_m": 90.0,
            "y2_m": 80.0,
            "z2_invert_m": -1.80,
        }
    ]
    # Add 11 disjoint pipe segments => 22 extra manholes (total 24 manholes > 16!)
    for k in range(11):
        xk = 20.0 + k * 38.0
        pipes.append(
            {
                "id": f"P-MH-{k + 1:02d}",
                "system": "污水支管",
                "dn_mm": 400,
                "x1_m": xk,
                "y1_m": 165.0,
                "z1_invert_m": -1.40,
                "x2_m": xk + 16.0,
                "y2_m": 165.0,
                "z2_invert_m": -1.45,
            }
        )

    res = generate_wwtp_yard_piping_bundle({"tanks": tanks, "pipes": pipes}, tmp_path / "large_yard")
    assert res["status"] == "passed"
    assert res["audit_error_count"] == 0
    assert res["schedule_manhole_count"] == 24
    assert res["schedule_columns"] == 2

    doc = ezdxf.readfile(res["dxf_path"])
    msp = doc.modelspace()

    # 1. Verify isotropic X/Y scaling on every tank polyline & 45-degree pipe line
    tank_polys = [e for e in msp if e.dxftype() == "LWPOLYLINE" and e.dxf.layer == "TANK"]
    assert len(tank_polys) == 3
    for poly, spec_t in zip(tank_polys, tanks):
        b = _entity_xy_bounds(poly)
        assert b is not None
        sx_ratio = (b[2] - b[0]) / spec_t["w_m"]
        sy_ratio = (b[3] - b[1]) / spec_t["h_m"]
        assert sx_ratio == pytest.approx(sy_ratio, rel=1e-6)
        assert sx_ratio == pytest.approx(res["scale_mm_per_m"], rel=1e-5)

    diag_line = next(e for e in msp if e.dxftype() == "LINE" and e.dxf.layer == "PIPE_WW")
    dx_mm = float(diag_line.dxf.end.x) - float(diag_line.dxf.start.x)
    dy_mm = float(diag_line.dxf.end.y) - float(diag_line.dxf.start.y)
    assert dx_mm == pytest.approx(dy_mm, rel=1e-6)

    # 2. Verify all plan entities stay strictly inside [32..282, 54..275]
    for ent in msp:
        if ent.dxf.layer in {"TANK", "PIPE_WW", "PIPE_SLUDGE", "MANHOLE"}:
            eb = _entity_xy_bounds(ent)
            assert eb is not None
            assert 32.0 - 1e-3 <= eb[0] and eb[2] <= 282.0 + 1e-3
            assert 54.0 - 1e-3 <= eb[1] and eb[3] <= 275.0 + 1e-3

    # 3. Verify north arrow ("N"), adopted scale text, and all 24 manholes J-01..J-24 in schedule
    all_texts = [str(e.dxf.text) for e in msp if e.dxftype() == "TEXT"]
    assert "N" in all_texts
    assert any(res["scale"] in t for t in all_texts)
    sched_texts = [str(e.dxf.text) for e in msp if e.dxftype() == "TEXT" and float(e.dxf.insert.x) >= 286.0]
    for mh_idx in range(1, 25):
        mh_id = f"J-{mh_idx:02d}"
        assert any(mh_id in st for st in sched_texts), f"manhole {mh_id} missing from schedule!"

    # 4. Schedule geometry strictly right of plan viewport and above title block (y > 46)
    for ent in msp:
        if ent.dxf.layer == "SCHEDULE":
            eb = _entity_xy_bounds(ent)
            assert eb is not None
            assert 286.0 <= eb[0] and eb[2] <= 410.0
            assert 48.0 <= eb[1] and eb[3] <= 287.0


@pytest.mark.parametrize("dn_mm", [300, 600, 800, 1000, 1200, 1400, 1600])
def test_valve_vault_detail_dxf_zero_overlap_and_zero_frame_overflow_across_dn300_to_dn1600(
    tmp_path: Path,
    dn_mm: int,
) -> None:
    out_dxf = tmp_path / f"vv_dn{dn_mm}.dxf"
    res = generate_valve_vault_detail_dxf(out_dxf, dn_mm=dn_mm)
    assert res["status"] == "passed"
    assert res["audit_error_count"] == 0
    assert res["view_gap_mm"] >= 24.0

    plan_box = res["plan_bbox_mm"]
    sec_box = res["section_bbox_mm"]
    assert plan_box[0] >= 25.0 and sec_box[2] <= 410.0
    assert plan_box[2] + 24.0 <= sec_box[0]
    assert min(plan_box[1], sec_box[1]) > 50.0
    assert max(plan_box[3], sec_box[3]) < 287.0

    doc = ezdxf.readfile(out_dxf)
    msp = doc.modelspace()
    mid_split_x = 0.5 * (plan_box[2] + sec_box[0])
    left_max_x = -float("inf")
    right_min_x = float("inf")
    for ent in msp:
        if ent.dxf.layer in {"WALL", "PIPE", "VALVE"}:
            eb = _entity_xy_bounds(ent)
            assert eb is not None
            assert 25.0 <= eb[0] and eb[2] <= 410.0
            assert 48.0 <= eb[1] and eb[3] <= 287.0
            cx = 0.5 * (eb[0] + eb[2])
            if cx < mid_split_x:
                left_max_x = max(left_max_x, eb[2])
            else:
                right_min_x = min(right_min_x, eb[0])
    assert right_min_x - left_max_x >= 24.0

    texts = [str(e.dxf.text) for e in msp if e.dxftype() == "TEXT"]
    assert any(f"比例: {res['scale']}" in t for t in texts)


# ---------------------------------------------------------------------------
# 3. Dynamic Storm & Tidal Backflow Routing (CFL Stability, Backflow, Freeboard)
# ---------------------------------------------------------------------------


def test_storm_routing_small_channel_cfl_monotonicity_without_oscillation() -> None:
    # Reviewer P1 stiffness stress test: tiny 12 m2 distribution channel with 6 m wide weir!
    # Under explicit Euler dt=15s, dt*(dQ/dh)/A > 8 => violent sawtooth oscillation & false overflow.
    spec = {
        "time_step_min": 5.0,
        "inflow_m3_s": [0.80] * 6,
        "receiving_flood_level_m": 1.20,
        "basins": [
            {
                "id": "CH-01",
                "name": "小面积配水渠",
                "area_m2": 12.0,
                "weir_crest_m": 2.00,
                "top_wall_m": 2.65,
                "weir_width_m": 6.0,
                "initial_level_m": 2.04,
            }
        ],
    }
    res = simulate_wwtp_dynamic_storm_routing(spec)
    assert res["status"] == "passed"
    assert res["first_overflow"] is None

    b_res = res["basins"][0]
    assert b_res["overflowed"] is False
    series = b_res["level_series_m"]
    # Strictly monotone non-decreasing evolution to analytical steady state h = 2.00 + (0.8 / (1.7*6))^(2/3)
    for prev_h, next_h in zip(series, series[1:]):
        assert next_h >= prev_h - 1e-5
    h_exact = 2.00 + (0.80 / (1.70 * 6.0)) ** (2.0 / 3.0)
    assert series[-1] == pytest.approx(h_exact, abs=1.5e-3)
    assert b_res["peak_water_level_m"] == pytest.approx(h_exact, abs=2e-3)


def test_storm_routing_tidal_backflow_overflow_flap_gate_and_gb50014_freeboard() -> None:
    # Dry-weather low flow + astronomical spring tide overtopping outfall weir (2.58m > top_wall 2.45m)
    tidal_spec = {
        "time_step_min": 5.0,
        "inflow_m3_s": [0.06, 0.06, 0.06, 0.06],
        "receiving_stage_m": [1.80, 2.25, 2.58, 2.62],
        "basins": [
            {
                "id": "U06",
                "name": "尾水紫外消毒池",
                "area_m2": 160.0,
                "weir_crest_m": 1.75,
                "top_wall_m": 2.45,
                "weir_width_m": 3.0,
                "initial_level_m": 1.82,
            }
        ],
    }
    # 1. Without flap gate (`flap_gate=False`): river tide surges backward over weir and overflows U06!
    no_flap = simulate_wwtp_dynamic_storm_routing(tidal_spec, flap_gate=False)
    assert no_flap["status"] == "overflow_detected"
    assert no_flap["backflow_detected"] is True
    assert no_flap["total_backflow_volume_m3"] > 50.0
    assert no_flap["peak_backflow_m3_s"] > 1.0
    assert no_flap["first_overflow"] is not None
    assert no_flap["first_overflow"]["basin_id"] == "U06"
    assert no_flap["first_overflow"]["backflow_induced"] is True

    # 2. With outfall check gate (`flap_gate=True`): zero tidal backflow; ponded dry-weather flow stays < 2.45m,
    #    while encroaching into GB 50014 0.30m freeboard triggers `freeboard_warning`!
    with_flap = simulate_wwtp_dynamic_storm_routing(tidal_spec, flap_gate=True, min_required_freeboard_m=0.30)
    assert with_flap["status"] == "passed"
    assert with_flap["first_overflow"] is None
    assert with_flap["backflow_detected"] is False
    assert with_flap["total_backflow_volume_m3"] == 0.0
    assert with_flap["min_required_freeboard_m"] == 0.30
    assert with_flap["freeboard_warning"] is True
    assert with_flap["freeboard_ok"] is False
    assert any(w["code"] == "FREEBOARD_BELOW_GB50014_MIN" for w in with_flap["freeboard_warnings"])


# ---------------------------------------------------------------------------
# 4. Electrical IEC 60909 Thermal (m + n), ur_pct < uk_pct, Secondary & SLD
# ---------------------------------------------------------------------------


def test_short_circuit_ur_lt_uk_validation_and_iec60909_thermal_m_n_accuracy() -> None:
    # 1. Excessive load loss causing ur_pct >= uk_pct MUST raise ValueError (not silent clamp to 0.1!)
    # s_tr = 10 MVA, pk_kw = 650 kW => ur_pct = 650 / 100 = 6.5% >= uk_pct = 6.0%
    with pytest.raises(ValueError, match=r"ur_pct.*uk_pct"):
        compute_short_circuit_and_breaker_check(
            {
                "transformer_mva": 10.0,
                "transformer_uk_pct": 6.0,
                "transformer_load_loss_kw": 650.0,
            }
        )
    # Boundary equality ur_pct == uk_pct (600 kW => 6.0% == 6.0%) also rejected
    with pytest.raises(ValueError, match=r"ur_pct.*uk_pct"):
        compute_short_circuit_and_breaker_check(
            {
                "transformer_mva": 10.0,
                "transformer_uk_pct": 6.0,
                "transformer_load_loss_kw": 600.0,
            }
        )

    # 2. Short clearing time (t_k = 0.05 s) + high X/R = 45 bus: analytical IEC 60909 Eq. (103) check
    tk_short = 0.05
    xr_hi = 45.0
    res_short = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 220.0,
            "lv_voltage_kv": 10.5,
            "system_short_circuit_mva": 15000.0,
            "system_x_over_r": xr_hi,
            "transformer_mva": 180.0,
            "transformer_uk_pct": 14.0,
            "transformer_load_loss_kw": 520.0,
            "fault_clearing_time_s": tk_short,
            "nominal_frequency_hz": 50.0,
        }
    )
    kappa_expected = 1.02 + 0.98 * math.exp(-3.0 / xr_hi)
    ln_k = math.log(kappa_expected - 1.0)
    m_expected = (math.exp(4.0 * 50.0 * tk_short * ln_k) - 1.0) / (2.0 * 50.0 * tk_short * ln_k)
    assert m_expected > 1.40  # large aperiodic thermal contribution at high X/R & 50ms clearing!

    hv_k1 = res_short["hv_fault_k1"]
    assert hv_k1["thermal_m"] == pytest.approx(m_expected, abs=1e-4)
    assert hv_k1["thermal_n"] == pytest.approx(1.0, abs=1e-4)
    ik_exact = 15000.0 / (math.sqrt(3.0) * 220.0)
    i2t_exact = (ik_exact**2) * (m_expected + 1.0) * tk_short
    assert hv_k1["thermal_i2t_ka2s"] == pytest.approx(i2t_exact, abs=0.05)
    assert res_short["breaker_checks"]["hv"]["demand_i2t_ka2s"] == pytest.approx(i2t_exact, abs=0.05)

    # 3. Long clearing time (t_k = 2.0 s) + low X/R = 3.0 bus + near-generator AC decay
    m_long, n_decay = compute_iec60909_thermal_factors(
        1.02 + 0.98 * math.exp(-3.0 / 3.0),
        2.0,
        frequency_hz=50.0,
        ik_initial_to_steady_ratio=2.5,
    )
    assert 0.0 < m_long < 0.02
    assert 0.16 < n_decay < 0.45


def test_secondary_control_dxf_custom_terminal_rows_no_title_block_overlap(tmp_path: Path) -> None:
    # 1. 20 custom dict rows (single-column dynamic row-height compression)
    rows_20 = [
        {
            "terminal_no": f"1XD:{i}",
            "circuit": f"C{i:02d}",
            "description": f"遥信/闭锁扩展回路{i}",
            "wire_no": f"{500 + i}",
        }
        for i in range(1, 21)
    ]
    out_20 = tmp_path / "sec_20.dxf"
    res_20 = generate_secondary_control_dxf(out_20, terminal_rows=rows_20)
    assert res_20["status"] == "passed"
    assert res_20["terminal_count"] == 20
    assert res_20["schedule_columns"] == 1
    assert res_20["row_height_mm"] < 14.0
    assert res_20["terminal_bbox_mm"][1] >= res_20["title_block_bbox_mm"][3] + 5.0

    # 2. 34 custom tuple rows (automatic 2-column split, zero overlap with title block [230..410, 10..46])
    rows_34 = [(f"2XD:{i}", f"K{i:02d}", f"断路器本体信号回路{i}", f"{700 + i}") for i in range(1, 35)]
    out_34 = tmp_path / "sec_34.dxf"
    res_34 = generate_secondary_control_dxf(out_34, terminal_rows=rows_34)
    assert res_34["status"] == "passed"
    assert res_34["terminal_count"] == 34
    assert res_34["schedule_columns"] == 2

    doc = ezdxf.readfile(out_34)
    msp = doc.modelspace()
    texts = [str(e.dxf.text) for e in msp if e.dxftype() == "TEXT"]
    assert "2XD:1" in texts and "2XD:34" in texts
    for ent in msp:
        if ent.dxf.layer == "TERMINAL":
            eb = _entity_xy_bounds(ent)
            assert eb is not None
            assert eb[0] >= 265.0 and eb[2] <= 410.0
            assert eb[1] >= 50.0 and eb[3] <= 287.0  # strictly above title block y=46!


def test_sld_and_diagram_engine_boundary_input_tolerance(tmp_path: Path) -> None:
    # Tuples for voltage_levels/feeders, uppercase orientation, and list device labels all work cleanly
    spec_tuple = {
        "title": "Tuple & Case-Insensitive SLD",
        "voltage_levels": (
            {
                "name": "110kV",
                "bus": "单母线",
                "orientation": "UP",
                "feeders": ("110kV进1", "110kV进2"),
                "transformers": ("1#主变",),
                "pt": ["1#PT"],
            },
            {
                "name": "10kV",
                "bus": "单母分段",
                "orientation": "DOWN",
                "feeders": ("10kV出1", "10kV出2"),
                "capacitors": ("1#电容", "2#电容"),
            },
        ),
    }
    bundle = generate_electrical_sld_bundle(spec_tuple, tmp_path / "tuple_sld")
    assert bundle["status"] == "passed", bundle["sld_audit"]

    # Boundary invalid inputs raise clean ValueError instead of corrupt geometry or TypeError
    with pytest.raises(ValueError, match="orientation"):
        validate_electrical_sld_spec({"voltage_levels": [{"name": "10kV", "orientation": "diagonal"}]})
    with pytest.raises(ValueError, match="non-negative integer"):
        validate_electrical_sld_spec({"voltage_levels": [{"name": "10kV", "pt": -1}]})
    with pytest.raises(ValueError, match="sheet.width_mm"):
        draw_diagram({"sheet": {"width_mm": -300, "height_mm": 210}, "voltage_levels": ["10kV"]})
    with pytest.raises(ValueError, match="non-finite"):
        draw_diagram({"sheet": {"width_mm": float("nan")}, "voltage_levels": ["10kV"]})
    with pytest.raises(ValueError, match="non-negative"):
        parse_sld_expectation("主变=-2")
    dxf_ok = next((tmp_path / "tuple_sld").glob("*.dxf"))
    with pytest.raises(ValueError, match="non-negative"):
        audit_electrical_sld(dxf_ok, expected_transformers=-1)


# ---------------------------------------------------------------------------
# 5. Supplementary QA Findings: Studio 2.0 Hydrographs, Near-Manhole/Tank
#    Clashes, Split HV/LV Voltage Factor c, and STSong-Light PDF `⌀` -> `Φ`
# ---------------------------------------------------------------------------


def test_studio_frontend_storm_routing_parameter_synthesis() -> None:
    # Studio 2.0 sends `{design_flow_m3_d, storm_peak_factor, receiving_high_tide_m, normal_tailwater_m}`
    # without explicit `inflow_m3_s` / `receiving_stage_m`.
    studio_spec = {
        "design_flow_m3_d": 25000,
        "storm_peak_factor": 2.6,
        "receiving_high_tide_m": 2.10,
        "normal_tailwater_m": 1.85,
    }
    res = simulate_wwtp_dynamic_storm_routing(studio_spec)
    q_avg = 25000.0 / 86400.0
    q_peak = q_avg * 2.6
    assert res["inflow_m3_s"][0] == pytest.approx(q_avg, abs=1e-4)
    assert res["peak_inflow_m3_s"] == pytest.approx(round(q_peak, 3), abs=1e-3)
    assert res["receiving_stage_m"][0] == pytest.approx(1.85, abs=1e-3)
    assert res["peak_receiving_stage_m"] == pytest.approx(2.10, abs=1e-3)

    # High plant flow + high tide via Studio 2.0 parameters dynamically drives overflow!
    severe_studio_spec = {
        "design_flow_m3_d": 180000,
        "storm_peak_factor": 2.8,
        "receiving_high_tide_m": 2.65,
        "normal_tailwater_m": 1.85,
    }
    res_severe = simulate_wwtp_dynamic_storm_routing(severe_studio_spec)
    assert res_severe["status"] == "overflow_detected"
    assert res_severe["first_overflow"] is not None


def test_near_manhole_crossing_and_pipe_tank_footprint_clash(tmp_path: Path) -> None:
    # 1. Two independent pipes starting 1.0m apart (> 0.25m tightened merge tolerance) and crossing mid-span
    near_mh_cross = [
        {"id": "P-A", "dn_mm": 600, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 2.0, "z2_invert_m": -2.10},
        {"id": "P-B", "dn_mm": 600, "x1_m": 0.0, "y1_m": 1.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": -2.0, "z2_invert_m": -2.10},
    ]
    rep_1m = audit_yard_piping_clashes(near_mh_cross)
    assert rep_1m["manhole_count"] == 4  # NOT merged into a single manhole!
    assert rep_1m["status"] == "failed"
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in rep_1m["issues"])

    # 2. Even when two pipes share a start manhole within <= 0.25m, mid-span crossing at x=10m MUST be caught!
    shared_mh_mid_cross = [
        {"id": "P-S1", "dn_mm": 600, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 0.20, "z2_invert_m": -2.10},
        {"id": "P-S2", "dn_mm": 600, "x1_m": 0.0, "y1_m": 0.20, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -2.10},
    ]
    rep_sh = audit_yard_piping_clashes(shared_mh_mid_cross)
    assert rep_sh["status"] == "failed"
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in rep_sh["issues"])

    # 3. Pipe cutting across tank interior triggers PIPE_TANK_FOOTPRINT_CLASH (both in audit and bundle)
    tanks = [{"id": "T02", "name": "旋流沉砂池", "x_m": 52.0, "y_m": 62.0, "w_m": 20.0, "h_m": 12.0}]
    through_tank_pipes = [
        {"id": "P-THROUGH", "dn_mm": 600, "x1_m": 40.0, "y1_m": 68.0, "z1_invert_m": -1.50, "x2_m": 82.0, "y2_m": 68.0, "z2_invert_m": -1.65}
    ]
    bundle_clash = generate_wwtp_yard_piping_bundle(
        {"tanks": tanks, "pipes": through_tank_pipes},
        tmp_path / "tank_clash",
    )
    assert bundle_clash["status"] == "failed"
    ca = bundle_clash["clash_audit"]
    assert ca["tank_clash_count"] == 1
    assert any(iss["code"] == "PIPE_TANK_FOOTPRINT_CLASH" and iss["tank_id"] == "T02" for iss in ca["issues"])


def test_iec60909_split_hv_lv_voltage_factors_and_pdf_diameter_glyph_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from cad_skill_core.electrical import diagram_engine as engine
    from cad_skill_core.electrical.diagram_engine import _normalize_pdf_text_for_font, export_pdf

    # 1. 10kV / 0.4kV transformer defaults to c_hv = 1.10 (>1kV) and c_lv = 1.05 (<=1kV) per IEC 60909-0 Table 1
    sc_10_04 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.4,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 1.6,
            "transformer_uk_pct": 6.0,
            "transformer_load_loss_kw": 14.5,
            "lv_breaker": {"rated_breaking_ka": 50.0, "rated_peak_ka": 110.0, "rated_thermal_ka": 50.0},
        }
    )
    assert sc_10_04["voltage_factor_c_hv"] == pytest.approx(1.10)
    assert sc_10_04["voltage_factor_c_lv"] == pytest.approx(1.05)
    assert sc_10_04["hv_fault_k1"]["voltage_factor_c"] == pytest.approx(1.10)
    assert sc_10_04["lv_fault_k2"]["voltage_factor_c"] == pytest.approx(1.05)

    # Compare against explicit global c=1.10 override to verify LV short-circuit current uses 1.05 when unforced
    sc_forced_110 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.4,
            "voltage_factor_c": 1.10,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 1.6,
            "transformer_uk_pct": 6.0,
            "transformer_load_loss_kw": 14.5,
        }
    )
    assert sc_10_04["lv_fault_k2"]["ik_initial_ka"] < sc_forced_110["lv_fault_k2"]["ik_initial_ka"]

    # 2. PDF STSong-Light fallback normalizes U+2300 (`⌀`) -> `Φ` (`U+03A6`)
    assert _normalize_pdf_text_for_font("铜母线 \u230025mm", "STSong-Light") == "铜母线 Φ25mm"
    # Registered fonts vary by machine and earlier tests. Exercise both actual cmap branches.
    with monkeypatch.context() as mp:
        mp.setattr(engine.pdfmetrics, "getRegisteredFontNames", lambda: ["Covered", "Missing"])
        mp.setattr(engine.pdfmetrics, "getFont", lambda name: SimpleNamespace(
            face=SimpleNamespace(charWidths={0x2300: 600} if name == "Covered" else {}),
        ))
        assert _normalize_pdf_text_for_font("铜母线 ⌀25mm", "Covered") == "铜母线 ⌀25mm"
        assert _normalize_pdf_text_for_font("铜母线 ⌀25mm", "Missing") == "铜母线 Φ25mm"

    diag = draw_diagram(
        {
            "title": "母线 \u230025 管母接线图",
            "voltage_levels": [{"name": "110kV", "bus": "单母线", "conductor": "\u230080管母", "feeders": ["进线1"]}],
        }
    )
    pdf_path = tmp_path / "sld_dia.pdf"
    export_pdf(diag, pdf_path)
    assert pdf_path.is_file() and pdf_path.stat().st_size > 500
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    extracted_pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    used_font = engine.choose_pdf_font(require_diameter=True)
    expected_symbol = "Φ" if engine._font_lacks_u2300_glyph(used_font) else "⌀"
    assert expected_symbol + "25" in extracted_pdf_text or expected_symbol + "80" in extracted_pdf_text
    assert ("⌀" if expected_symbol == "Φ" else "Φ") not in extracted_pdf_text


def test_sld_bundle_keeps_exact_diameter_across_dxf_svg_pdf_and_audit(tmp_path):
    from cad_skill_core.electrical import diagram_engine as engine
    from cad_skill_core.electrical.sld import generate_electrical_sld_bundle, audit_electrical_sld
    from pypdf import PdfReader
    import ezdxf

    spec = {"title": "母线 ⌀25 ±0.1", "voltage_levels": [
        {"name": "110kV", "bus": "单母线", "conductor": "⌀80管母", "feeders": ["进线1"]},
    ]}
    root = tmp_path / "sld"
    if engine._font_lacks_u2300_glyph(engine.choose_pdf_font(require_diameter=True)):
        with pytest.raises(ValueError, match="U\\+2300"):
            generate_electrical_sld_bundle(spec, root, stem="line")
        return
    result = generate_electrical_sld_bundle(spec, root, stem="line", expect_text=[("⌀80管母", 1)])
    doc = ezdxf.readfile(root / "line.dxf")
    for text in (
        "\n".join(e.dxf.text for e in doc.modelspace().query("TEXT")),
        (root / "line.svg").read_text(encoding="utf-8"),
        "\n".join(page.extract_text() for page in PdfReader(root / "line.pdf").pages),
    ):
        assert "⌀80管母" in text and "Φ80管母" not in text
    assert doc.styles.get("CN").dxf.font == result["symbol_font"]["filename"]
    assert result["symbol_font"]["substitutions"] == []
    assert result["sld_audit"]["label_checks"]["⌀80管母"]["ok"]
    for entity in doc.modelspace().query("TEXT"):
        entity.dxf.text = entity.dxf.text.replace("⌀", "Φ")
    doc.saveas(tmp_path / "phi.dxf")
    altered = audit_electrical_sld(tmp_path / "phi.dxf", [("⌀80管母", 1)], 40)
    assert not altered["label_checks"]["⌀80管母"]["ok"]

