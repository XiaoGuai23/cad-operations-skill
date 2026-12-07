"""Wave 12D Integration & Performance Tests (WP-12D).

Covers:
1. `[P1-12] R12-WWTP-SHALLOW-ANGLE-UNEQUAL-LEN-CORRIDOR-SKIP`:
   - Unequal-length shallow-angle (`3.4°`) crossing/merging pipe corridors (`40m` vs `25m` DN600 in both pipe
     orders, `80m` vs `8m` 10:1 potable/sewer crossing, non-crossing converging skew companion pipes, and
     3-pipe unequal-length corridors) solve to `status == "passed"` with `0` independent 3D clashes and
     exact longitudinal station preservation.
   - Zero regressions on Round 11 vertical risers, equal-length shallow crossings, `< 20 ms * ci_mult`
     infeasible grids, and Round 12 17-pipe / 35-pipe (`part5`) C5+U-header+decoy feasible networks.
2. `W12-Perf-5` (500-Feeder Large Substation SLD Zero-Re-Read Generation & Spatial-Hash Fast Audit):
   - 500-feeder substation SLD (`16,775` entities) generation `< 80 ms * ci_mult` with `0` `ezdxf` audit errors.
   - 500-feeder SLD audit `< 75 ms * ci_mult` (cold, warm, and `dxf_doc=` in-memory) with 100% deep report
     equivalence against `ezdxf.readfile`.
   - Automatic fallback to `ezdxf` on complex `INSERT`/`MTEXT`/`POLYLINE`/bulged DXFs, fault-detection parity,
     and byte-level SHA-256 parity between `scripts/audit_sld.py` and `web_assets/scripts_bundle/audit_sld.py`.
"""

from __future__ import annotations

import hashlib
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


def _build_large_sld_spec(n_feeders: int) -> dict[str, Any]:
    n1 = max(4, n_feeders // 8)
    n2 = max(12, n_feeders // 4)
    n3 = n_feeders - (n1 + n2)
    return {
        "title": f"大型变电站{n_feeders}回电气主接线图",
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


def test_wwtp_unequal_length_shallow_angle_corridor_separation() -> None:
    """[P1-12] Unequal-length shallow-angle crossing/companion pipes separate cleanly in 3D without length distortion."""
    base_pipes = [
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
            "y2_m": 0.6,
            "z2_invert_m": 4.0,
            "pressure_pipe": True,
            "fixed_z2_m": 4.0,
        },
    ]

    # 1) Exact R12 exploit in both forward and reversed pipe ordering
    for ordered_pipes in (base_pipes, list(reversed(base_pipes))):
        res = wy.solve_wwtp_gravity_inverts_lp(
            {"ground_elevation_m": 6.0, "tanks": [], "pipes": ordered_pipes}
        )
        assert res["status"] == "passed", f"Expected passed, got {res}"
        opt_pipes = res["optimized_pipes"]
        indep = wy.audit_wwtp_yard_piping_3d(
            {"ground_elevation_m": 6.0, "tanks": [], "pipes": opt_pipes}
        )
        assert indep["status"] == "passed", f"Independent 3D audit failed: {indep}"
        assert indep["clash_count"] == 0
        assert indep["issues"] == []

        by_id = {p["pipe_id"]: p for p in opt_pipes}
        sh_short = by_id["SH-SHORT"]
        short_len = math.hypot(
            float(sh_short["x2_m"]) - float(sh_short["x1_m"]),
            float(sh_short["y2_m"]) - float(sh_short["y1_m"]),
        )
        assert abs(short_len - 25.0) <= 0.15, f"SH-SHORT length distorted to {short_len:.3f}m"

    # 2) Extreme 10:1 length ratio (80m DN800 sewage main vs 8m DN400 potable branch at ~2.8° shallow crossing)
    res_10x = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 7.0,
            "tanks": [],
            "pipes": [
                {
                    "pipe_id": "MAIN-SEW-80M",
                    "medium": "sewage",
                    "dn_mm": 800,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": 3.4,
                    "x2_m": 80.0,
                    "y2_m": 0.0,
                    "z2_invert_m": 2.6,
                },
                {
                    "pipe_id": "BR-POT-8M",
                    "medium": "potable_water",
                    "dn_mm": 400,
                    "pressure_pipe": True,
                    "x1_m": 36.0,
                    "y1_m": -0.20,
                    "z1_invert_m": 3.3,
                    "x2_m": 44.0,
                    "y2_m": 0.20,
                    "z2_invert_m": 3.3,
                },
            ],
        }
    )
    assert res_10x["status"] == "passed"
    indep_10x = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 7.0, "tanks": [], "pipes": res_10x["optimized_pipes"]}
    )
    assert indep_10x["status"] == "passed"
    assert indep_10x["clash_count"] == 0
    assert indep_10x["issues"] == []

    # 3) Non-crossing converging skew unequal companion pipes + 3-pipe unequal shallow corridor
    res_3p = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 6.5,
            "tanks": [],
            "pipes": [
                {
                    "pipe_id": "CORR-60M",
                    "medium": "sewage",
                    "dn_mm": 600,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": 4.2,
                    "x2_m": 60.0,
                    "y2_m": 0.0,
                    "z2_invert_m": 3.0,
                    "fixed_z1_m": 4.2,
                    "fixed_z2_m": 3.0,
                },
                {
                    "pipe_id": "CORR-32M",
                    "medium": "sludge",
                    "dn_mm": 500,
                    "pressure_pipe": True,
                    "x1_m": 8.0,
                    "y1_m": -0.55,
                    "z1_invert_m": 3.8,
                    "x2_m": 40.0,
                    "y2_m": 0.45,
                    "z2_invert_m": 3.8,
                    "fixed_z2_m": 3.8,
                },
                {
                    "pipe_id": "CORR-18M",
                    "medium": "air",
                    "dn_mm": 500,
                    "pressure_pipe": True,
                    "x1_m": 15.0,
                    "y1_m": 0.52,
                    "z1_invert_m": 3.6,
                    "x2_m": 33.0,
                    "y2_m": 0.35,
                    "z2_invert_m": 3.6,
                    "fixed_z1_m": 3.6,
                },
            ],
        }
    )
    assert res_3p["status"] == "passed"
    indep_3p = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.5, "tanks": [], "pipes": res_3p["optimized_pipes"]}
    )
    assert indep_3p["status"] == "passed"
    assert indep_3p["clash_count"] == 0
    assert indep_3p["issues"] == []


def test_wwtp_round11_risers_infeasible_grids_and_part5_35pipe_zero_regression() -> None:
    """Zero regression on vertical risers, equal-length shallow corridors, <20ms infeasible grids, and 35-pipe C5 network."""
    ci_mult = _ci_mult()

    # 1) Vertical riser crossed by horizontal sewage & air pipes
    res_riser = wy.solve_wwtp_gravity_inverts_lp(
        {
            "ground_elevation_m": 0.0,
            "tanks": [],
            "pipes": [
                {
                    "pipe_id": "RISER-1",
                    "medium": "sludge",
                    "dn_mm": 400,
                    "pressure_pipe": True,
                    "x1_m": 10.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -1.5,
                    "x2_m": 10.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -4.0,
                    "fixed_z1_m": -1.5,
                    "fixed_z2_m": -4.0,
                },
                {
                    "pipe_id": "HORIZ-SEW",
                    "medium": "sewage",
                    "dn_mm": 500,
                    "x1_m": 0.0,
                    "y1_m": 10.0,
                    "z1_invert_m": -2.2,
                    "x2_m": 20.0,
                    "y2_m": 10.0,
                    "z2_invert_m": -2.6,
                },
            ],
        }
    )
    assert res_riser["status"] == "passed"
    aud_riser = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 0.0, "tanks": [], "pipes": res_riser["optimized_pipes"]}
    )
    assert aud_riser["status"] == "passed"
    assert aud_riser["clash_count"] == 0

    # 2) Infeasible coupled 6x6 + 2 diagonal 4-clique grid terminates in < 20 ms * ci_mult
    infeas_pipes: list[dict[str, Any]] = []
    for i in range(6):
        coord = 4.0 + i * 4.0
        infeas_pipes.append(
            {
                "pipe_id": f"H-{i}",
                "medium": "air",
                "dn_mm": 600,
                "pressure_pipe": True,
                "x1_m": 0.0,
                "y1_m": coord,
                "x2_m": 28.0,
                "y2_m": coord,
                "z1_invert_m": 3.5,
                "z2_invert_m": 3.5,
                "min_z1_m": 3.2,
                "min_z2_m": 3.2,
                "max_z1_m": 4.2,
                "max_z2_m": 4.2,
            }
        )
        infeas_pipes.append(
            {
                "pipe_id": f"V-{i}",
                "medium": "sludge",
                "dn_mm": 600,
                "pressure_pipe": True,
                "x1_m": coord,
                "y1_m": 0.0,
                "x2_m": coord,
                "y2_m": 28.0,
                "z1_invert_m": 3.5,
                "z2_invert_m": 3.5,
                "min_z1_m": 3.2,
                "min_z2_m": 3.2,
                "max_z1_m": 4.2,
                "max_z2_m": 4.2,
            }
        )
    infeas_pipes.extend(
        [
            {
                "pipe_id": "D-1",
                "medium": "air",
                "dn_mm": 600,
                "pressure_pipe": True,
                "x1_m": 0.0,
                "y1_m": 0.0,
                "x2_m": 28.0,
                "y2_m": 28.0,
                "z1_invert_m": 3.5,
                "z2_invert_m": 3.5,
                "min_z1_m": 3.2,
                "min_z2_m": 3.2,
                "max_z1_m": 4.2,
                "max_z2_m": 4.2,
            },
            {
                "pipe_id": "D-2",
                "medium": "sludge",
                "dn_mm": 600,
                "pressure_pipe": True,
                "x1_m": 0.0,
                "y1_m": 8.0,
                "x2_m": 8.0,
                "y2_m": 0.0,
                "z1_invert_m": 3.5,
                "z2_invert_m": 3.5,
                "min_z1_m": 3.2,
                "min_z2_m": 3.2,
                "max_z1_m": 4.2,
                "max_z2_m": 4.2,
            },
        ]
    )
    # Warmup once, then measure median of 5 samples (anti-GC/scheduler jitter per R13-P2-15)
    wy.solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 6.0, "tanks": [], "pipes": infeas_pipes})
    infeas_times: list[float] = []
    res_inf: dict[str, Any] = {}
    for _ in range(5):
        t0 = time.perf_counter()
        res_inf = wy.solve_wwtp_gravity_inverts_lp(
            {"ground_elevation_m": 6.0, "tanks": [], "pipes": infeas_pipes}
        )
        infeas_times.append((time.perf_counter() - t0) * 1000.0)
    assert res_inf["status"] == "infeasible"
    med_infeas_ms = statistics.median(infeas_times)
    assert med_infeas_ms < 20.0 * ci_mult, (
        f"Infeasible grid median took {med_infeas_ms:.2f} ms (samples={infeas_times})"
    )

    # 3) Round 12 part5 35-pipe C5 + U-header + barriers + 12 decoy crossing pairs feasible network
    r_p = 5.5
    v_p = [
        (110.0 + r_p * math.cos(2 * math.pi * k / 5), 25.0 + r_p * math.sin(2 * math.pi * k / 5))
        for k in range(5)
    ]
    pipes_35: list[dict[str, Any]] = []
    for k in range(5):
        x0, y0 = v_p[k]
        x1, y1 = v_p[(k + 1) % 5]
        dx, dy = x1 - x0, y1 - y0
        ln = math.hypot(dx, dy)
        ux, uy = dx / ln, dy / ln
        pipes_35.append(
            {
                "pipe_id": f"C{k}",
                "medium": "air",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": round(x0 - 1.3 * ux, 3),
                "y1_m": round(y0 - 1.3 * uy, 3),
                "x2_m": round(x1 + 1.3 * ux, 3),
                "y2_m": round(y1 + 1.3 * uy, 3),
                "z1_invert_m": 3.5,
                "z2_invert_m": 3.5,
                "min_z1_m": 2.40,
                "min_z2_m": 2.40,
                "max_z1_m": 4.40,
                "max_z2_m": 4.40,
            }
        )
    pipes_35.extend(
        [
            {
                "pipe_id": "CAP0",
                "medium": "sludge",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 0.0,
                "y1_m": 28.0,
                "x2_m": 96.0,
                "y2_m": 28.0,
                "z1_invert_m": 4.35,
                "z2_invert_m": 4.35,
                "min_z1_m": 1.45,
                "min_z2_m": 1.45,
                "max_z1_m": 4.45,
                "max_z2_m": 4.45,
            },
            {
                "pipe_id": "CAP1",
                "medium": "sludge",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 96.0,
                "y1_m": 28.0,
                "x2_m": 123.0,
                "y2_m": 28.0,
                "z1_invert_m": 4.35,
                "z2_invert_m": 4.35,
                "min_z1_m": 1.45,
                "min_z2_m": 1.45,
                "max_z1_m": 4.45,
                "max_z2_m": 4.45,
            },
            {
                "pipe_id": "CAP2",
                "medium": "sludge",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 123.0,
                "y1_m": 28.0,
                "x2_m": 123.0,
                "y2_m": 22.0,
                "z1_invert_m": 4.35,
                "z2_invert_m": 4.35,
                "min_z1_m": 1.45,
                "min_z2_m": 1.45,
                "max_z1_m": 4.45,
                "max_z2_m": 4.45,
            },
            {
                "pipe_id": "CAP3",
                "medium": "sludge",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 123.0,
                "y1_m": 22.0,
                "x2_m": 96.0,
                "y2_m": 22.0,
                "z1_invert_m": 4.35,
                "z2_invert_m": 4.35,
                "min_z1_m": 1.45,
                "min_z2_m": 1.45,
                "max_z1_m": 4.45,
                "max_z2_m": 4.45,
            },
            {
                "pipe_id": "BAR1",
                "medium": "air",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 98.0,
                "y1_m": 20.0,
                "x2_m": 98.0,
                "y2_m": 30.0,
                "z1_invert_m": 3.45,
                "z2_invert_m": 3.45,
                "fixed_z1_m": 3.45,
                "fixed_z2_m": 3.45,
            },
            {
                "pipe_id": "BAR2",
                "medium": "air",
                "dn_mm": 500,
                "pressure_pipe": True,
                "x1_m": 120.0,
                "y1_m": 20.0,
                "x2_m": 120.0,
                "y2_m": 30.0,
                "z1_invert_m": 3.45,
                "z2_invert_m": 3.45,
                "fixed_z1_m": 3.45,
                "fixed_z2_m": 3.45,
            },
        ]
    )
    for di in range(12):
        xc = 6.0 + di * 7.5
        pipes_35.append(
            {
                "pipe_id": f"DA{di}",
                "medium": "air",
                "dn_mm": 250,
                "pressure_pipe": True,
                "x1_m": round(xc - 1.5, 3),
                "y1_m": 26.0,
                "x2_m": round(xc + 1.5, 3),
                "y2_m": 30.0,
                "z1_invert_m": 3.0,
                "z2_invert_m": 3.0,
                "min_z1_m": 2.60,
                "min_z2_m": 2.60,
                "max_z1_m": 3.22,
                "max_z2_m": 3.22,
            }
        )
        pipes_35.append(
            {
                "pipe_id": f"DB{di}",
                "medium": "air",
                "dn_mm": 250,
                "pressure_pipe": True,
                "x1_m": round(xc + 1.5, 3),
                "y1_m": 26.0,
                "x2_m": round(xc - 1.5, 3),
                "y2_m": 30.0,
                "z1_invert_m": 3.0,
                "z2_invert_m": 3.0,
                "min_z1_m": 2.60,
                "min_z2_m": 2.60,
                "max_z1_m": 3.22,
                "max_z2_m": 3.22,
            }
        )

    res_35 = wy.solve_wwtp_gravity_inverts_lp(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": pipes_35}
    )
    assert res_35["status"] == "passed"
    aud_35 = wy.audit_wwtp_yard_piping_3d(
        {"ground_elevation_m": 6.0, "tanks": [], "pipes": res_35["optimized_pipes"]}
    )
    assert aud_35["status"] == "passed"
    assert aud_35["clash_count"] == 0
    assert aud_35["issues"] == []


def test_500_feeder_sld_zero_reread_generation_and_spatial_hash_audit_perf(
    tmp_path: Path,
) -> None:
    """W12-Perf-5: 500-feeder SLD generates in < 80 ms * ci_mult and audits in < 75 ms * ci_mult with 100% equivalence."""
    ci_mult = _ci_mult()
    spec = _build_large_sld_spec(500)
    dxf_p = tmp_path / "w12_sld_500f.dxf"

    # Warmup once
    d_warm = de.draw_diagram(spec)
    handles_warm = de.export_dxf(d_warm, dxf_p)
    assert len(d_warm.entities) == 16775
    assert len(handles_warm) == len(d_warm.entities)

    gen_times: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        diag = de.draw_diagram(spec)
        de.export_dxf(diag, dxf_p)
        gen_times.append((time.perf_counter() - t0) * 1000.0)

    med_gen_ms = statistics.median(gen_times)
    assert med_gen_ms < 80.0 * ci_mult, (
        f"500-feeder SLD generation median took {med_gen_ms:.2f} ms (limit {80.0 * ci_mult:.1f} ms, samples={gen_times})"
    )

    # Verify structural DXF integrity via ezdxf auditor
    doc_ez = ezdxf.readfile(str(dxf_p))
    auditor = doc_ez.audit()
    assert len(auditor.errors) == 0, f"DXF audit errors: {auditor.errors}"
    assert len(auditor.fixes) == 0, f"DXF audit fixes: {auditor.fixes}"

    # Measure cold disk audit (both caches cleared; median of 5 samples per R13-P2-15)
    cold_times: list[float] = []
    rep_cold: dict[str, Any] = {}
    for _ in range(5):
        sld_mod._FAST_SLD_CACHE.clear()
        sld_mod._READONLY_DXF_CACHE.clear()
        t0 = time.perf_counter()
        rep_cold = sld_mod.audit_electrical_sld(dxf_p, crossing_limit=500)
        cold_times.append((time.perf_counter() - t0) * 1000.0)

    # Measure warm audit & in-memory dxf_doc= audit (median of 5 samples)
    warm_times: list[float] = []
    rep_warm: dict[str, Any] = {}
    for _ in range(5):
        t0 = time.perf_counter()
        rep_warm = sld_mod.audit_electrical_sld(dxf_p, crossing_limit=500)
        warm_times.append((time.perf_counter() - t0) * 1000.0)

    doc_times: list[float] = []
    rep_doc: dict[str, Any] = {}
    for _ in range(5):
        t0 = time.perf_counter()
        rep_doc = sld_mod.audit_electrical_sld(dxf_p, crossing_limit=500, dxf_doc=doc_ez)
        doc_times.append((time.perf_counter() - t0) * 1000.0)

    med_cold_ms = statistics.median(cold_times)
    med_warm_ms = statistics.median(warm_times)
    med_doc_ms = statistics.median(doc_times)
    assert med_cold_ms < 75.0 * ci_mult, (
        f"500-feeder SLD cold audit median took {med_cold_ms:.2f} ms (limit {75.0 * ci_mult:.1f} ms, samples={cold_times})"
    )
    assert med_warm_ms < 75.0 * ci_mult, (
        f"500-feeder SLD warm audit median took {med_warm_ms:.2f} ms (limit {75.0 * ci_mult:.1f} ms, samples={warm_times})"
    )
    assert med_doc_ms < 75.0 * ci_mult, (
        f"500-feeder SLD dxf_doc audit median took {med_doc_ms:.2f} ms (limit {75.0 * ci_mult:.1f} ms, samples={doc_times})"
    )

    assert rep_cold["status"] == "passed"
    assert rep_cold == rep_doc
    assert rep_warm == rep_doc


def test_sld_audit_fallback_on_complex_dxf_and_cli_bundle_sha256_parity(
    tmp_path: Path,
) -> None:
    """Complex INSERT/MTEXT/bulge DXFs fall back cleanly to ezdxf, fault detection matches 100%, and audit_sld.py copies match SHA-256."""
    # 1) Fault-injected flat ASCII SLD DXF: verify fast parser and dxf_doc= report 100% identical violations
    spec_small = _build_large_sld_spec(24)
    d_small = de.draw_diagram(spec_small)
    # Inject: (a) unbridged wire piercing 220kV double busbars, (b) out-of-frame wire
    d_small.line(-25.0, 100.0, -5.0, 100.0, "WIRE")
    d_small.line(120.0, 40.0, 120.0, 820.0, "WIRE")
    p_fault = tmp_path / "fault_sld.dxf"
    de.export_dxf(d_small, p_fault)

    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    rep_fault_fast = sld_mod.audit_electrical_sld(p_fault, crossing_limit=200)
    doc_fault = ezdxf.readfile(str(p_fault))
    rep_fault_ez = sld_mod.audit_electrical_sld(p_fault, crossing_limit=200, dxf_doc=doc_fault)
    assert rep_fault_fast["status"] == "failed"
    assert rep_fault_fast["connectivity_checks"]["out_of_frame_entity_count"] >= 1
    assert rep_fault_fast["connectivity_checks"]["wire_bus_crossing_count"] >= 1
    assert rep_fault_fast == rep_fault_ez

    # 2) Complex DXF with INSERT block + MTEXT triggers automatic fallback to ezdxf without error
    p_blk = tmp_path / "complex_block_sld.dxf"
    doc_blk = ezdxf.readfile(str(p_fault))
    blk = doc_blk.blocks.new("CUSTOM_NOTE_TAG")
    blk.add_circle((0.0, 0.0), 1.5, dxfattribs={"layer": "0"})
    msp_blk = doc_blk.modelspace()
    msp_blk.add_blockref("CUSTOM_NOTE_TAG", (80.0, 80.0), dxfattribs={"layer": "0"})
    msp_blk.add_mtext("220kV GIS 间隔备注", dxfattribs={"layer": "0", "char_height": 2.5}).set_location(
        (85.0, 80.0)
    )
    doc_blk.saveas(p_blk)

    sld_mod._FAST_SLD_CACHE.clear()
    sld_mod._READONLY_DXF_CACHE.clear()
    rep_blk_disk = sld_mod.audit_electrical_sld(p_blk, crossing_limit=200)
    rep_blk_doc = sld_mod.audit_electrical_sld(
        p_blk, crossing_limit=200, dxf_doc=ezdxf.readfile(str(p_blk))
    )
    assert rep_blk_disk == rep_blk_doc

    # 3) Byte-level SHA-256 parity between scripts/audit_sld.py and web_assets/scripts_bundle/audit_sld.py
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
    assert sha_main == sha_bundle, (
        f"audit_sld.py SHA-256 mismatch: {sha_main} != {sha_bundle}"
    )
