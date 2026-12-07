"""Wave 13D Integration & Ultra-Scale Performance Tests (WP-13D).

Covers:
1. `[R13-P0-6]` WWTP Yard Corridor Topology Connectivity Conservation:
   - Connected pipe chains (`A5-2a` & `D4-a` in both forward and reversed pipe order) preserve exact
     `<= 5 mm` planar & 3D joint continuity via synchronous unpinned branch endpoint adjustment or
     clash-free dogleg transition bridge synthesis (`-CONN1`/`-CONN2`).
   - Hard gate in `audit_wwtp_yard_piping_3d` (and solver exit) catches torn planar or 3D shared joints
     (`> 5 mm` without a transition bridge) with `DISCONNECTED_PIPE_JOINT` (`passed=False, status="failed"`).
2. `[R13-P1-13]` WWTP Vertical Riser Obstacle Avoidance & `12.5°–20°` Unequal Shallow-Angle Envelope:
   - Corridor lane candidate screening includes vertical risers (`is_vertical`), automatically shifting
     around risers on `+1` (or `±1`) lanes to clear `-1` / `±2` lanes (`status="passed"`, `0` clashes).
   - Unequal-length shallow-angle crossings up to `20°` (`12.5°`, `16.0°`, `20.0°`, both pinned and
     unpinned) solve cleanly to `status="passed"`.
3. `[W13-Perf-6b]` Vectorized NumPy BLAS Dual-Simplex + Warm-Start Dual Basis:
   - 60-pipe (`30×30` grid, `900` crossings) dense WWTP LP/B&B solves in `< 250.0 ms * _ci_mult()`
     (median over 5 samples) with 100% parity on feasible grids and Beale anti-cycling cases.
4. `[R13-P1-12]` & `[W13-Perf-4a/4b]` SLD PaperSpace/Invisible/OCS Isolation & 1,500-Feeder Fast Audit:
   - `_try_fast_parse_ascii_sld` strictly isolates PaperSpace (`code 67 != 0`), invisible (`code 60 != 0`),
     and non-`(0, 0, 1)` OCS (`210/220/230`) entities in 100% parity with `ezdxf` `doc.modelspace()`.
   - Single-pass `draw_diagram` (`W13-Perf-4a`) + vectorized graph/bulk-bytes audit (`W13-Perf-4b`)
     audits a **1,500-feeder (`46,913` entities, `7.65 MB`) SLD DXF from cold disk in `< 65.0 ms * _ci_mult()`**
     and a **500-feeder SLD DXF from cold disk in `< 30.0 ms * _ci_mult()`** (median over 5 samples)
     with 100% deep report equality (`rep_fast == rep_ez`).
   - Byte-level SHA-256 identity and signature parity between `scripts/audit_sld.py` and
     `web_assets/scripts_bundle/audit_sld.py`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import math
import os
from pathlib import Path
import statistics
import time
from typing import Any

import ezdxf

from cad_skill_core.electrical import diagram_engine as de, sld as sld_mod
from cad_skill_core.environmental import wwtp_yard_and_storm as wy


def _ci_mult() -> float:
    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true":
        return 6.0 if os.name == "nt" else 4.0
    return 1.0


def _build_1500_feeder_sld_spec(n_feeders: int = 1500) -> dict[str, Any]:
    if n_feeders == 1500:
        n1, n2 = 150, 350
    else:
        n1 = max(4, n_feeders // 8)
        n2 = max(12, n_feeders // 4)
    n3 = n_feeders - n1 - n2
    return {
        "title": f"特大型变电站{n_feeders}回电气主接线图",
        "sheet": {"width_mm": max(1189, n3 * 12), "height_mm": 841},
        "title_block": {
            "专业": "电气",
            "比例": "示意",
            "日期": "2026-12-06",
            "图号": f"SLD-{n_feeders}",
        },
        "voltage_levels": [
            {
                "name": "220kV",
                "bus": "双母线",
                "feeders": [f"220kV进线{i + 1}" for i in range(n1)],
                "transformers": ["1#主变", "2#主变", "3#主变", "4#主变"],
                "pt": 2,
            },
            {
                "name": "110kV",
                "bus": "双母线",
                "feeders": [f"110kV出线{i + 1}" for i in range(n2)],
                "transformers": ["1#联变", "2#联变", "3#联变", "4#联变"],
                "pt": 2,
            },
            {
                "name": "10kV",
                "bus": "单母分段",
                "feeders": [f"10kV馈线{i + 1}" for i in range(n3)],
                "pt": 2,
                "reactors": 4,
                "capacitors": 4,
            },
        ],
    }


def test_r13_p0_6_wwtp_connected_chain_topology_conservation_and_dogleg_bridge() -> None:
    """[R13-P0-6] Corridor lane shifts never rip open connected pipe chains; torn joints fail with DISCONNECTED_PIPE_JOINT."""
    # 1) Exact A5-2a connected feeder + shallow corridor pipe over 100m gravity trunk (forward & reversed order)
    pipes_a5_2a = [
        {
            "pipe_id": "G_TRUNK",
            "medium": "sewage",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 10.0,
            "x2_m": 100.0,
            "y2_m": 10.0,
            "z1_invert_m": 4.2,
            "z2_invert_m": 2.8,
            "fixed_z1_m": 4.2,
            "fixed_z2_m": 2.8,
        },
        {
            "pipe_id": "P_CORR",
            "medium": "air",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 5.0,
            "y1_m": 9.1,
            "x2_m": 30.0,
            "y2_m": 10.6,
            "z1_invert_m": 3.0,
            "z2_invert_m": 4.0,
            "fixed_z2_m": 4.0,
        },
        {
            "pipe_id": "P_FEED",
            "medium": "air",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 5.0,
            "y1_m": 0.0,
            "x2_m": 5.0,
            "y2_m": 9.1,
            "z1_invert_m": 3.0,
            "z2_invert_m": 3.0,
        },
    ]
    for ordered in (pipes_a5_2a, list(reversed(pipes_a5_2a))):
        res = wy.solve_wwtp_gravity_inverts_lp(
            {
                "ground_elevation_m": 6.0,
                "tanks": [],
                "pipes": ordered,
                "min_cover_depth_m": 0.7,
                "max_cover_depth_m": 6.0,
                "min_vertical_clearance_m": 0.30,
                "min_horizontal_clearance_m": 0.50,
            }
        )
        assert res["status"] == "passed", f"Expected passed, got {res}"
        assert res["passed"] is True
        opt_by_id = {p["pipe_id"]: p for p in res["optimized_pipes"]}
        pc, pf = opt_by_id["P_CORR"], opt_by_id["P_FEED"]
        xy_gap = math.hypot(float(pc["x1_m"]) - float(pf["x2_m"]), float(pc["y1_m"]) - float(pf["y2_m"]))
        z_gap = abs(float(pc["z1_invert_m"]) - float(pf["z2_invert_m"]))
        assert xy_gap <= 0.005, f"Planar joint gap {xy_gap:.4f} m > 5 mm"
        assert z_gap <= 0.005, f"Vertical joint gap {z_gap:.4f} m > 5 mm"

        indep = wy.audit_wwtp_yard_piping_3d(
            {
                "ground_elevation_m": 6.0,
                "tanks": [],
                "pipes": res["optimized_pipes"],
                "pre_solve_pipes": ordered,
            }
        )
        assert indep["status"] == "passed", f"Independent 3D audit failed: {indep}"
        assert indep["passed"] is True
        assert indep["clash_count"] == 0
        assert indep["issues"] == []

    # 2) Exact D4-a connected downstream branch (`SH-LONG` + `SH-SHORT` + `SH-BRANCH` at (30.0, 1.5))
    pipes_d4_a = [
        {
            "pipe_id": "SH-LONG",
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
            "pipe_id": "SH-SHORT",
            "medium": "air",
            "dn_mm": 600,
            "x1_m": 5.0,
            "y1_m": -0.9,
            "z1_invert_m": 3.0,
            "x2_m": 30.0,
            "y2_m": 1.5,
            "z2_invert_m": 4.0,
            "pressure_pipe": True,
            "fixed_z2_m": 4.0,
        },
        {
            "pipe_id": "SH-BRANCH",
            "medium": "air",
            "dn_mm": 600,
            "x1_m": 30.0,
            "y1_m": 1.5,
            "z1_invert_m": 4.0,
            "x2_m": 30.0,
            "y2_m": 14.0,
            "z2_invert_m": 4.0,
            "pressure_pipe": True,
        },
    ]
    res_d4 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "tanks": [],
            "pipes": pipes_d4_a,
            "min_cover_depth_m": 0.7,
            "max_cover_depth_m": 6.0,
            "min_vertical_clearance_m": 0.30,
            "min_horizontal_clearance_m": 0.50,
        }
    )
    assert res_d4["status"] == "passed"
    assert res_d4["passed"] is True
    opt_d4 = {p["pipe_id"]: p for p in res_d4["optimized_pipes"]}
    gap_d4 = math.hypot(
        float(opt_d4["SH-SHORT"]["x2_m"]) - float(opt_d4["SH-BRANCH"]["x1_m"]),
        float(opt_d4["SH-SHORT"]["y2_m"]) - float(opt_d4["SH-BRANCH"]["y1_m"]),
    )
    assert gap_d4 <= 0.005, f"D4-a joint gap {gap_d4:.4f} m > 5 mm"
    indep_d4 = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": res_d4["optimized_pipes"], "pre_solve_pipes": pipes_d4_a}
    )
    assert indep_d4["status"] == "passed"
    assert indep_d4["issues"] == []

    # 3) Pinned-XY branch flange: Strategy B dogleg transition bridge (`P_CORR-CONN1`) preserves fixed branch XY & 3D continuity
    pipes_pinned_dogleg = [
        {
            "pipe_id": "G_TRUNK",
            "medium": "sewage",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 10.0,
            "x2_m": 100.0,
            "y2_m": 10.0,
            "z1_invert_m": 4.2,
            "z2_invert_m": 2.8,
            "fixed_z1_m": 4.2,
            "fixed_z2_m": 2.8,
        },
        {
            "pipe_id": "P_CORR",
            "medium": "air",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 5.0,
            "y1_m": 8.5,
            "x2_m": 30.0,
            "y2_m": 10.8,
            "z1_invert_m": 3.0,
            "z2_invert_m": 4.0,
            "fixed_z1_m": 3.0,
            "fixed_z2_m": 4.0,
        },
        {
            "pipe_id": "P_PINNED_FEED",
            "medium": "air",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 5.0,
            "y1_m": 0.0,
            "x2_m": 5.0,
            "y2_m": 8.5,
            "z1_invert_m": 3.0,
            "z2_invert_m": 3.0,
            "fixed_z2_m": 3.0,
            "fixed_xy1": True,
            "fixed_xy2": True,
        },
    ]
    res_dog = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "tanks": [],
            "pipes": pipes_pinned_dogleg,
            "min_cover_depth_m": 0.7,
            "max_cover_depth_m": 6.0,
            "min_vertical_clearance_m": 0.30,
            "min_horizontal_clearance_m": 0.50,
        }
    )
    assert res_dog["status"] == "passed", f"Dogleg bridge case failed: {res_dog}"
    dog_by_id = {p["pipe_id"]: p for p in res_dog["optimized_pipes"]}
    assert "P_CORR-CONN1" in dog_by_id, f"Expected dogleg bridge P_CORR-CONN1, got {sorted(dog_by_id)}"
    pf_dog = dog_by_id["P_PINNED_FEED"]
    conn1 = dog_by_id["P_CORR-CONN1"]
    pc_dog = dog_by_id["P_CORR"]
    assert abs(float(pf_dog["x2_m"]) - 5.0) <= 1e-6 and abs(float(pf_dog["y2_m"]) - 8.5) <= 1e-6
    assert math.hypot(float(conn1["x1_m"]) - 5.0, float(conn1["y1_m"]) - 8.5) <= 0.005
    assert abs(float(conn1["z1_invert_m"]) - float(pf_dog["z2_invert_m"])) <= 0.005
    assert math.hypot(float(conn1["x2_m"]) - float(pc_dog["x1_m"]), float(conn1["y2_m"]) - float(pc_dog["y1_m"])) <= 0.005
    assert abs(float(conn1["z2_invert_m"]) - float(pc_dog["z1_invert_m"])) <= 0.005
    indep_dog = wy.audit_wwtp_yard_piping_3d(
        {
            "ground_elevation_m": 6.0,
            "tanks": [],
            "pipes": res_dog["optimized_pipes"],
            "pre_solve_pipes": pipes_pinned_dogleg,
        }
    )
    assert indep_dog["status"] == "passed", f"Dogleg independent audit failed: {indep_dog}"
    assert indep_dog["clash_count"] == 0
    assert indep_dog["issues"] == []

    # 4) Hard gate: torn planar (2.992 m) and torn 3D vertical (> 5 mm) shared joints MUST emit DISCONNECTED_PIPE_JOINT
    torn_planar_pipes = [dict(p) for p in pipes_d4_a]
    torn_planar_pipes[1] = {
        **torn_planar_pipes[1],
        "x1_m": 5.0,
        "y1_m": -2.142,
        "x2_m": 30.0,
        "y2_m": -1.492,  # 2.992 m gap from SH-BRANCH start (30.0, 1.5)!
    }
    aud_torn_xy = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": torn_planar_pipes, "pre_solve_pipes": pipes_d4_a}
    )
    assert aud_torn_xy["passed"] is False
    assert aud_torn_xy["status"] == "failed"
    assert any(i["code"] == "DISCONNECTED_PIPE_JOINT" for i in aud_torn_xy["issues"]), aud_torn_xy

    torn_3d_pipes = [dict(p) for p in pipes_d4_a]
    # Separate SH-LONG vertically so no clash, but tear SH-SHORT z2 from SH-BRANCH z1 by 0.25 m (> 5 mm)
    torn_3d_pipes[0] = {**torn_3d_pipes[0], "z1_invert_m": 1.8, "z2_invert_m": 1.5}
    torn_3d_pipes[1] = {**torn_3d_pipes[1], "z1_invert_m": 3.75, "z2_invert_m": 3.75}
    torn_3d_pipes[2] = {**torn_3d_pipes[2], "z1_invert_m": 4.00, "z2_invert_m": 4.00}
    aud_torn_z = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": torn_3d_pipes, "pre_solve_pipes": pipes_d4_a}
    )
    assert aud_torn_z["passed"] is False
    assert aud_torn_z["status"] == "failed"
    assert any(i["code"] == "DISCONNECTED_PIPE_JOINT" for i in aud_torn_z["issues"]), aud_torn_z


def test_r13_p1_13_wwtp_vertical_riser_avoidance_and_12_5_to_20_deg_unequal_corridors() -> None:
    """[R13-P1-13] Corridor lane selection avoids vertical risers and solves 12.5°–20° unequal shallow crossings."""
    # 1) Exact A5-2b: Vertical riser on +1 lane (y=11.35) forces corridor pipe to clear -1 lane (y < 10.0)
    pipes_riser_lane1 = [
        {
            "pipe_id": "G_TRUNK",
            "medium": "sewage",
            "dn_mm": 800,
            "x1_m": 0.0,
            "y1_m": 10.0,
            "x2_m": 100.0,
            "y2_m": 10.0,
            "z1_invert_m": 4.2,
            "z2_invert_m": 2.8,
            "fixed_z1_m": 4.2,
            "fixed_z2_m": 2.8,
        },
        {
            "pipe_id": "P_CORR",
            "medium": "air",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 5.0,
            "y1_m": 9.1,
            "x2_m": 30.0,
            "y2_m": 10.6,
            "z1_invert_m": 3.0,
            "z2_invert_m": 4.0,
            "fixed_z1_m": 3.0,
            "fixed_z2_m": 4.0,
        },
        {
            "pipe_id": "V_RISER_PLUS1",
            "medium": "water",
            "dn_mm": 400,
            "pressure_pipe": True,
            "x1_m": 18.0,
            "y1_m": 11.35,
            "x2_m": 18.0,
            "y2_m": 11.35,
            "z1_invert_m": 2.0,
            "z2_invert_m": 5.0,
            "fixed_z1_m": 2.0,
            "fixed_z2_m": 5.0,
        },
    ]
    res_r1 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "tanks": [],
            "pipes": pipes_riser_lane1,
            "min_cover_depth_m": 0.7,
            "max_cover_depth_m": 6.0,
            "min_vertical_clearance_m": 0.30,
            "min_horizontal_clearance_m": 0.50,
        }
    )
    assert res_r1["status"] == "passed", f"Riser avoidance on +1 lane failed: {res_r1}"
    assert res_r1["passed"] is True
    opt_r1 = {p["pipe_id"]: p for p in res_r1["optimized_pipes"]}
    assert float(opt_r1["P_CORR"]["y1_m"]) < 10.0 and float(opt_r1["P_CORR"]["y2_m"]) < 10.0
    aud_r1 = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": res_r1["optimized_pipes"], "pre_solve_pipes": pipes_riser_lane1}
    )
    assert aud_r1["status"] == "passed"
    assert aud_r1["clash_count"] == 0
    assert aud_r1["issues"] == []

    # Dual vertical risers blocking BOTH +1 (y=11.35) and -1 (y=8.65) lanes -> shifts cleanly to ±2 lane!
    pipes_riser_both = [
        *pipes_riser_lane1,
        {
            "pipe_id": "V_RISER_MINUS1",
            "medium": "water",
            "dn_mm": 400,
            "pressure_pipe": True,
            "x1_m": 18.0,
            "y1_m": 8.65,
            "x2_m": 18.0,
            "y2_m": 8.65,
            "z1_invert_m": 2.0,
            "z2_invert_m": 5.0,
            "fixed_z1_m": 2.0,
            "fixed_z2_m": 5.0,
        },
    ]
    res_r2 = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.0,
            "tanks": [],
            "pipes": pipes_riser_both,
            "min_cover_depth_m": 0.7,
            "max_cover_depth_m": 6.0,
            "min_vertical_clearance_m": 0.30,
            "min_horizontal_clearance_m": 0.50,
        }
    )
    assert res_r2["status"] == "passed", f"Dual-riser ±2 lane shift failed: {res_r2}"
    aud_r2 = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": res_r2["optimized_pipes"], "pre_solve_pipes": pipes_riser_both}
    )
    assert aud_r2["status"] == "passed"
    assert aud_r2["clash_count"] == 0

    # 2) Unequal shallow-angle crossings at 12.5° (exact A5-2c), 16.0°, and 20.0° (both pinned-Z and unpinned-Z)
    for deg in (12.5, 16.0, 20.0):
        rad = math.radians(deg)
        for pin_z in (True, False):
            short_p: dict[str, Any] = {
                "pipe_id": f"P_{deg}DEG",
                "medium": "air",
                "dn_mm": 600,
                "pressure_pipe": True,
                "x1_m": 30.0,
                "y1_m": 10.0 - 5.0 * math.sin(rad),
                "x2_m": 30.0 + 10.0 * math.cos(rad),
                "y2_m": 10.0 + 5.0 * math.sin(rad),
                "z1_invert_m": 3.0,
                "z2_invert_m": 4.0,
            }
            if pin_z:
                short_p["fixed_z1_m"] = 3.0
                short_p["fixed_z2_m"] = 4.0
            pipes_ang = [
                {
                    "pipe_id": "G_LONG",
                    "medium": "sewage",
                    "dn_mm": 800,
                    "x1_m": 0.0,
                    "y1_m": 10.0,
                    "x2_m": 100.0,
                    "y2_m": 10.0,
                    "z1_invert_m": 4.2,
                    "z2_invert_m": 2.8,
                    "fixed_z1_m": 4.2,
                    "fixed_z2_m": 2.8,
                },
                short_p,
            ]
            res_ang = wy.solve_wwtp_gravity_inverts_lp(
                {
                    "ground_elevation_m": 6.5,
                    "tanks": [],
                    "pipes": pipes_ang,
                    "min_cover_depth_m": 0.7,
                    "max_cover_depth_m": 6.0,
                    "min_vertical_clearance_m": 0.30,
                    "min_horizontal_clearance_m": 0.50,
                }
            )
            assert res_ang["status"] == "passed", f"{deg}° (pin_z={pin_z}) failed: {res_ang}"
            aud_ang = wy.audit_wwtp_yard_piping_3d(
                {"ground_elevation_m": 6.5, "tanks": [], "pipes": res_ang["optimized_pipes"]}
            )
            assert aud_ang["status"] == "passed", f"{deg}° (pin_z={pin_z}) 3D audit failed: {aud_ang}"
            assert aud_ang["clash_count"] == 0
            assert aud_ang["issues"] == []


def test_w13_perf_6b_wwtp_60pipe_900crossing_blas_dual_simplex_and_warm_start_parity() -> None:
    """[W13-Perf-6b] 60-pipe (30x30 grid, 900 crossings) WWTP LP/B&B runs in < 250 ms * _ci_mult() (median of 5)."""
    ci_mult = _ci_mult()

    # 1) Exact W13-Perf-6b 60-pipe dense 30x30 grid benchmark (900 crossings)
    pipes_60: list[dict[str, Any]] = []
    for i in range(30):
        y = 5.0 + i * 3.0
        pipes_60.append(
            {
                "pipe_id": f"EW-{i:02d}",
                "medium": "sewage" if i % 2 == 0 else "sludge",
                "dn_mm": 500 if i % 3 == 0 else 300,
                "x1_m": 0.0,
                "y1_m": y,
                "z1_invert_m": 4.0,
                "x2_m": 95.0,
                "y2_m": y,
                "z2_invert_m": 3.2,
                "pressure_pipe": (i % 2 == 1),
            }
        )
    for j in range(30):
        x = 5.0 + j * 3.0
        pipes_60.append(
            {
                "pipe_id": f"NS-{j:02d}",
                "medium": "water" if j % 3 == 0 else "air",
                "dn_mm": 400 if j % 2 == 0 else 250,
                "x1_m": x,
                "y1_m": 0.0,
                "z1_invert_m": 3.5,
                "x2_m": x,
                "y2_m": 95.0,
                "z2_invert_m": 3.5,
                "pressure_pipe": True,
            }
        )

    spec_60_bench = {
        "ground_elevation_m": 8.0,
        "max_cover_depth_m": 7.5,
        "tanks": [],
        "pipes": pipes_60,
    }
    # Warmup once
    wy.solve_wwtp_gravity_inverts_lp(spec_60_bench)

    bench_times_ms: list[float] = []
    res_bench: dict[str, Any] = {}
    for _ in range(5):
        t0 = time.perf_counter()
        res_bench = wy.solve_wwtp_gravity_inverts_lp(spec_60_bench)
        bench_times_ms.append((time.perf_counter() - t0) * 1000.0)

    med_60_ms = statistics.median(bench_times_ms)
    assert res_bench["status"] == "passed", f"Expected W13-Perf-6b 60-pipe grid to pass: {res_bench}"
    assert med_60_ms < 250.0 * ci_mult, (
        f"W13-Perf-6b 60-pipe 900-crossing LP/B&B median took {med_60_ms:.2f} ms "
        f"(limit {250.0 * ci_mult:.1f} ms, samples={bench_times_ms})"
    )
    aud_bench = wy.audit_wwtp_yard_piping_3d(
        {
            "ground_elevation_m": 8.0,
            "max_cover_depth_m": 7.5,
            "tanks": [],
            "pipes": res_bench["optimized_pipes"],
        }
    )
    assert aud_bench["status"] == "passed"
    assert aud_bench["clash_count"] == 0
    assert aud_bench["issues"] == []

    # 2) Genuinely infeasible 60-pipe 30x30 grid (tight cover window -> full 64-node B&B warm-start stress) < 250 ms!
    spec_60_infeas = {
        "ground_elevation_m": 8.0,
        "max_cover_depth_m": 1.45,
        "tanks": [],
        "pipes": pipes_60,
    }
    infeas_60_ms: list[float] = []
    res_inf60: dict[str, Any] = {}
    for _ in range(5):
        t0_i = time.perf_counter()
        res_inf60 = wy.solve_wwtp_gravity_inverts_lp(spec_60_infeas)
        infeas_60_ms.append((time.perf_counter() - t0_i) * 1000.0)
    med_inf60_ms = statistics.median(infeas_60_ms)
    assert res_inf60["status"] == "infeasible"
    assert med_inf60_ms < 250.0 * ci_mult, (
        f"60-pipe infeasible B&B stress median took {med_inf60_ms:.2f} ms "
        f"(limit {250.0 * ci_mult:.1f} ms, samples={infeas_60_ms})"
    )

    # 3) Direct Dual-Beale degenerate LP + Warm-Start vs Cold-Start exact objective parity on NumPy BLAS Dual-Simplex
    import numpy as np

    c_dual_beale = [0.0, 0.0, 1.0]
    a_dual_beale = [
        [-0.25, -0.50, 0.0],
        [60.0, 90.0, 0.0],
        [0.04, 0.02, -1.0],
        [-9.0, -3.0, 0.0],
    ]
    b_dual_beale = [-0.75, 150.0, -0.02, 6.0]
    y_b, obj_b, piv_b = wy._dual_simplex_pure_python(c_dual_beale, a_dual_beale, b_dual_beale)
    assert y_b is not None and piv_b <= 20
    assert abs(obj_b - 0.05) <= 1e-7

    # Verify Warm-Start child cut matches Cold-Start full LP solve to 1e-9 precision
    y_par, obj_par, _, st_par = wy._solve_short_tableau_with_state_numpy(
        np, c_dual_beale, a_dual_beale, b_dual_beale
    )
    assert y_par is not None and st_par is not None and abs(obj_par - 0.05) <= 1e-7
    extra_cut = [([(1, -1.0)], -2.0)]  # require y[1] >= 2.0 -> 60*y0 + 90*2 <= 150 infeasible unless y1 <= 5/3; test y[0] >= 1.0!
    extra_feas_cut = [([(0, -1.0)], -1.0)]  # require y[0] >= 1.0 -> y=[1.0, 1.0, 0.08], obj=0.08
    y_ws, obj_ws, _, _, stalled_ws = wy._warm_start_short_tableau_numpy(
        np, st_par, extra_feas_cut, np.asarray(c_dual_beale, dtype=np.float64)
    )
    y_cold, obj_cold, _ = wy._dual_simplex_pure_python(
        c_dual_beale, [*a_dual_beale, [-1.0, 0.0, 0.0]], [*b_dual_beale, -1.0]
    )
    assert not stalled_ws and y_ws is not None and y_cold is not None
    assert abs(obj_ws - obj_cold) <= 1e-9 and abs(obj_ws - 0.08) <= 1e-7

    y_ws_inf, _, _, _, stalled_inf = wy._warm_start_short_tableau_numpy(
        np, st_par, extra_cut, np.asarray(c_dual_beale, dtype=np.float64)
    )
    assert not stalled_inf and y_ws_inf is None


def test_r13_p1_12_sld_paperspace_invisible_and_ocs_isolation_parity(tmp_path: Path) -> None:
    """[R13-P1-12] Fast ASCII SLD parser matches ezdxf 100% on PaperSpace (67=1), invisible (60=1), and OCS (230=-1)."""
    spec = {
        "title": "R13测试变电站主接线图",
        "sheet": {"width_mm": 841, "height_mm": 594},
        "title_block": {"专业": "电气", "比例": "示意", "日期": "2026-12-06", "图号": "E-101"},
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "双母线",
                "feeders": ["110kV进线1", "110kV进线2"],
                "transformers": ["1#主变", "2#主变"],
                "pt": 2,
            },
            {
                "name": "10kV",
                "bus": "单母分段",
                "feeders": [f"10kV馈线{i}" for i in range(1, 5)],
                "pt": 2,
            },
        ],
    }
    res_gen = sld_mod.generate_electrical_sld_bundle(spec, tmp_path / "clean_bundle")
    assert res_gen["status"] == "passed"
    assert isinstance(res_gen["dxf_path"], str)
    # Ensure bundle minus preview_png_path is 100% JSON serializable (MCP HTTP contract)
    json.dumps({k: v for k, v in res_gen.items() if k != "preview_png_path"}, ensure_ascii=False)
    p_clean = Path(res_gen["dxf_path"])

    # 1) PaperSpace (code 67 = 1) phantom OOB wire/circle + spoofed required text!
    p_ps = tmp_path / "sld_paperspace.dxf"
    doc_ps = ezdxf.readfile(str(p_clean))
    psp = doc_ps.paperspace("Layout1")
    psp.add_line((-500.0, -500.0), (5000.0, 5000.0), dxfattribs={"layer": "WIRE"})
    psp.add_circle((-300.0, -300.0), 15.0, dxfattribs={"layer": "EQUIP"})
    psp.add_text("PHANTOM_PS_LABEL", dxfattribs={"insert": (50.0, 50.0), "height": 5.0})
    doc_ps.saveas(p_ps)

    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    aud_ps_fast = sld_mod.audit_electrical_sld(p_ps, expect_text=["PHANTOM_PS_LABEL=1"])
    aud_ps_ez = sld_mod.audit_electrical_sld(
        p_ps, expect_text=["PHANTOM_PS_LABEL=1"], dxf_doc=ezdxf.readfile(str(p_ps))
    )
    assert aud_ps_fast["passed"] is False
    assert aud_ps_fast["out_of_bounds_count"] == 0
    assert aud_ps_fast["missing_expected_text"] == ["PHANTOM_PS_LABEL"]
    assert aud_ps_fast == aud_ps_ez

    # Without the spoofed expectation, PaperSpace OOB entities must NOT pollute ModelSpace containment!
    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    aud_ps_noexp_fast = sld_mod.audit_electrical_sld(p_ps)
    aud_ps_noexp_ez = sld_mod.audit_electrical_sld(p_ps, dxf_doc=ezdxf.readfile(str(p_ps)))
    assert aud_ps_noexp_fast["status"] == "passed"
    assert aud_ps_noexp_fast["passed"] is True
    assert aud_ps_noexp_fast["out_of_bounds_count"] == 0
    assert aud_ps_noexp_fast == aud_ps_noexp_ez

    # 2) Invisible entity (code 60 = 1) spoofed required text & invisible OOB line in ModelSpace
    p_inv = tmp_path / "sld_invisible.dxf"
    doc_inv = ezdxf.readfile(str(p_clean))
    msp_inv = doc_inv.modelspace()
    msp_inv.add_text(
        "INVISIBLE_SPOOF_LABEL",
        dxfattribs={"insert": (200.0, 200.0), "height": 5.0, "invisible": 1},
    )
    msp_inv.add_line(
        (-400.0, -400.0),
        (-200.0, -200.0),
        dxfattribs={"layer": "WIRE", "invisible": 1},
    )
    doc_inv.saveas(p_inv)

    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    aud_inv_fast = sld_mod.audit_electrical_sld(p_inv, expectations=[("INVISIBLE_SPOOF_LABEL", 1)])
    aud_inv_ez = sld_mod.audit_electrical_sld(
        p_inv, expectations=[("INVISIBLE_SPOOF_LABEL", 1)], dxf_doc=ezdxf.readfile(str(p_inv))
    )
    assert aud_inv_fast["passed"] is False
    assert aud_inv_fast["out_of_bounds_count"] == 0
    assert aud_inv_fast["missing_expected_text"] == ["INVISIBLE_SPOOF_LABEL"]
    assert aud_inv_fast == aud_inv_ez

    # 3) OCS mirrored LINE (`extrusion=(0, 0, -1)`): OCS (-150, 100)->(-100, 100) maps to WCS (+100, 100)->(+150, 100) inside sheet!
    p_ocs = tmp_path / "sld_ocs.dxf"
    doc_ocs = ezdxf.readfile(str(p_clean))
    doc_ocs.modelspace().add_line(
        (-150.0, 100.0), (-100.0, 100.0), dxfattribs={"extrusion": (0.0, 0.0, -1.0)}
    )
    doc_ocs.saveas(p_ocs)

    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    aud_ocs_fast = sld_mod.audit_electrical_sld(p_ocs)
    aud_ocs_ez = sld_mod.audit_electrical_sld(p_ocs, dxf_doc=ezdxf.readfile(str(p_ocs)))
    assert aud_ocs_fast["status"] == "passed"
    assert aud_ocs_fast["passed"] is True
    assert aud_ocs_fast["out_of_bounds_count"] == 0
    assert aud_ocs_fast == aud_ocs_ez


def test_w13_perf_4a_4b_1500_feeder_sld_single_pass_gen_and_vectorized_audit_perf(
    tmp_path: Path,
) -> None:
    """[W13-Perf-4a/4b] 1,500-feeder (46,913 entities) cold SLD audit < 65 ms * _ci_mult() & 500-feeder < 30 ms * _ci_mult()."""
    ci_mult = _ci_mult()

    # 1) 1,500-feeder (46,913 entities) Mega Substation SLD single-pass generation + cold disk audit
    spec_1500 = _build_1500_feeder_sld_spec(1500)
    dxf_1500 = tmp_path / "w13_sld_1500.dxf"

    stage_events: list[str] = []
    d_warm = de.draw_diagram(spec_1500, stage_listener=lambda _d, rec: stage_events.append(rec["key"]))
    handles_1500 = de.export_dxf(d_warm, dxf_1500)
    assert len(d_warm.entities) == 46913
    assert len(handles_1500) == 46913
    assert d_warm.layout_plan is not None and d_warm.layout_plan.constraints_verified is True
    assert stage_events == [st["key"] for st in d_warm.stages]

    doc_1500 = ezdxf.readfile(str(dxf_1500))
    ez_aud_1500 = doc_1500.audit()
    assert len(ez_aud_1500.errors) == 0
    assert len(ez_aud_1500.fixes) == 0

    gen_1500_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        d_cur = de.draw_diagram(spec_1500)
        de.export_dxf(d_cur, dxf_1500)
        gen_1500_ms.append((time.perf_counter() - t0) * 1000.0)
    med_gen_1500 = statistics.median(gen_1500_ms)
    assert med_gen_1500 < 95.0 * ci_mult, (
        f"W13-Perf-4a 1,500-feeder SLD gen+export median took {med_gen_1500:.2f} ms "
        f"(limit {95.0 * ci_mult:.1f} ms, samples={gen_1500_ms})"
    )

    # Warmup audit once to ensure NumPy ufuncs/regex caches are initialized, then 5 cold disk audits!
    sld_mod.audit_electrical_sld(dxf_1500)
    cold_1500_ms: list[float] = []
    rep_1500_fast: dict[str, Any] = {}
    for _ in range(5):
        sld_mod._FAST_SLD_CACHE.clear()
        sld_mod._READONLY_DXF_CACHE.clear()
        t0 = time.perf_counter()
        rep_1500_fast = sld_mod.audit_electrical_sld(dxf_1500)
        cold_1500_ms.append((time.perf_counter() - t0) * 1000.0)

    med_cold_1500 = statistics.median(cold_1500_ms)
    assert rep_1500_fast["status"] == "passed"
    assert rep_1500_fast["entity_count"] == 46913
    assert med_cold_1500 < 65.0 * ci_mult, (
        f"W13-Perf-4b 1,500-feeder SLD cold disk audit median took {med_cold_1500:.2f} ms "
        f"(limit {65.0 * ci_mult:.1f} ms, samples={cold_1500_ms})"
    )

    rep_1500_ez = sld_mod.audit_electrical_sld(dxf_1500, dxf_doc=doc_1500)
    assert rep_1500_fast == rep_1500_ez

    # 2) 500-feeder SLD cold disk audit < 30 ms * _ci_mult() (median of 5)
    spec_500 = _build_1500_feeder_sld_spec(500)
    dxf_500 = tmp_path / "w13_sld_500.dxf"
    de.export_dxf(de.draw_diagram(spec_500), dxf_500)
    sld_mod.audit_electrical_sld(dxf_500)

    cold_500_ms: list[float] = []
    rep_500_fast: dict[str, Any] = {}
    for _ in range(5):
        sld_mod._FAST_SLD_CACHE.clear()
        sld_mod._READONLY_DXF_CACHE.clear()
        t0 = time.perf_counter()
        rep_500_fast = sld_mod.audit_electrical_sld(dxf_500)
        cold_500_ms.append((time.perf_counter() - t0) * 1000.0)

    med_cold_500 = statistics.median(cold_500_ms)
    assert rep_500_fast["status"] == "passed"
    assert med_cold_500 < 30.0 * ci_mult, (
        f"500-feeder SLD cold disk audit median took {med_cold_500:.2f} ms "
        f"(limit {30.0 * ci_mult:.1f} ms, samples={cold_500_ms})"
    )

    # 3) Byte-level SHA-256 identity & signature parity of scripts/audit_sld.py and scripts_bundle/audit_sld.py
    repo_root = Path(__file__).resolve().parents[4]
    script_main = repo_root / "scripts" / "audit_sld.py"
    script_bundle = (
        repo_root
        / "runtime"
        / "cad-2d-skill"
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "scripts_bundle"
        / "audit_sld.py"
    )
    sha_main = hashlib.sha256(script_main.read_bytes()).hexdigest()
    sha_bundle = hashlib.sha256(script_bundle.read_bytes()).hexdigest()
    assert sha_main == sha_bundle, f"audit_sld.py SHA-256 mismatch: {sha_main} != {sha_bundle}"

    spec_cli = importlib.util.spec_from_file_location("w13_cli_audit_sld", script_main)
    assert spec_cli is not None and spec_cli.loader is not None
    mod_cli = importlib.util.module_from_spec(spec_cli)
    spec_cli.loader.exec_module(mod_cli)
    assert list(inspect.signature(mod_cli.audit).parameters.keys()) == list(
        inspect.signature(sld_mod.audit_electrical_sld).parameters.keys()
    )
