"""Wave 9D (WP-9D) Flagship Innovation Integration Test Suite (Pillar 4b/4d Full + Pillar 5b Full).

Covers:
1. Pillar 4b (Part 1): Electrical 2-Pass Constraint SLD Layout Solver (`solve_sld_layout_plan` + `draw_diagram`)
   across A4/A3/A2 sheets, dense feeder/transformer counts, all 6 busbar topologies (`single`, `sectionalized`,
   `double`, `inner_bridge`, `outer_bridge`, `one_and_half`), and all orientations (`down`, `up`, `left`, `right`)
   with zero border overflow, zero titleblock intrusion, zero wire piercing busbar, and zero visual-gate overlaps.
2. Pillar 4b (Part 2): Dual-Mode (`max`/`min`) IEC 60909 Fault-Coupled Equipment Auto-Sizing
   (`auto_size_switchgear_from_fault`) + Live `K1/K2` DXF/SVG/PDF Badges on `EL-FAULT-BADGE` + Read-Only Cached
   `audit_electrical_sld` speed verification.
3. Pillar 4b (Part 3): Vector IEC 60255 Log-Log Time-Current Coordination (TCC) Plotter
   (`export_tcc_coordination_plot`) in DXF & SVG with `CTI >= 0.30 s` margin callouts & fault current markers.
4. Pillar 4d (Part 1): WWTP Global Minimum-Excavation Linear Program (LP) Pipe Invert Solver
   (`solve_wwtp_gravity_inverts_lp`, pure-Python Dual-Simplex + NumPy-free fallback, wired into
   `auto_resolve_wwtp_yard_clashes(..., elevation_solver="lp")` and `wwtp_drawings.py` schedule rendering).
5. Pillar 4d (Part 2): Multi-Objective Keifer-Chu Chicago/IDF Storm Detention & Tidal Flap-Gate Optimizer
   (`optimize_storm_detention_and_outfall`) with exact mass-balance closure, zero flooding, backflow prevention,
   and Pareto-optimal CAPEX vs pumping energy frontier.
6. Pillar 5b: Cross-Discipline Visual Containment & Redline Diagnostic Overlay Gate (`run_visual_containment_gate`,
   schema `cad-visual-gate-report/v1`) catching `BORDER_OVERFLOW`, `TITLEBLOCK_INTRUSION`, `TEXT_OVERLAP`, and
   `SYMBOL_COLLISION`, auto-emitting `QA-REDLINE-DIAG` scalloped revision-cloud DXF + PNG, and `audit_sld.py` CLI
   + SHA-256 bundle parity.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import ezdxf
from PIL import Image
import pytest

from cad_skill_core.dxf_safety import read_dxf_readonly_cached
from cad_skill_core.electrical.diagram_engine import (
    draw_diagram,
    export_dxf,
    solve_sld_layout_plan,
)
from cad_skill_core.electrical.short_circuit_and_secondary import (
    auto_size_switchgear_from_fault,
    evaluate_iec60255_relay_coordination,
    export_tcc_coordination_plot,
)
from cad_skill_core.electrical.sld import (
    audit_electrical_sld,
    generate_electrical_sld_bundle,
)
from cad_skill_core.environmental import wwtp_yard_and_storm as wwtp_ys_mod
from cad_skill_core.environmental.wwtp_drawings import generate_wwtp_hydraulic_bundle
from cad_skill_core.environmental.wwtp_yard_and_storm import (
    DEFAULT_YARD_PIPES,
    auto_resolve_wwtp_yard_clashes,
    generate_wwtp_yard_piping_bundle,
    optimize_storm_detention_and_outfall,
    solve_wwtp_gravity_inverts_lp,
)
from cad_skill_core.inspection.visual_gate import run_visual_containment_gate


REPO_ROOT = Path(__file__).resolve().parents[4]


def test_wave9d_two_pass_sld_layout_solver_across_a4_a3_a2_topologies_and_orientations(
    tmp_path: Path,
) -> None:
    """Verify Pass-1 `solve_sld_layout_plan` + Pass-2 `draw_diagram` guarantee zero overflow,
    zero titleblock intrusion, zero wire-bus piercing, and zero visual collisions across A4/A3/A2."""
    scenarios = [
        (
            "a4_dense_18f_2tx",
            {
                "title": "110/10kV 紧凑型变电站一次主接线图(A4高密18回馈线)",
                "sheet": {"width_mm": 297.0, "height_mm": 210.0},
                "voltage_levels": [
                    {
                        "name": "110kV",
                        "bus": "outer_bridge",
                        "feeders": 2,
                        "transformers": 2,
                    },
                    {
                        "name": "10kV",
                        "bus": "sectionalized",
                        "feeders": 18,
                    },
                ],
            },
            ["outer_bridge", "sectionalized"],
        ),
        (
            "a3_three_level_3tx_16f",
            {
                "title": "220/110/10kV 枢纽变电站三电压等级主接线图",
                "sheet": {"width_mm": 420.0, "height_mm": 297.0},
                "voltage_levels": [
                    {
                        "name": "220kV",
                        "bus": "double",
                        "feeders": 4,
                        "transformers": 3,
                    },
                    {
                        "name": "110kV",
                        "bus": "inner_bridge",
                        "feeders": 2,
                        "transformers": 2,
                    },
                    {
                        "name": "10kV",
                        "bus": "sectionalized",
                        "feeders": 16,
                    },
                ],
            },
            ["double", "inner_bridge", "sectionalized"],
        ),
        (
            "a2_500kv_3_2_4tx_24f",
            {
                "title": "500/220kV 超高压3/2接线及24回出线主接线图",
                "sheet": {"width_mm": 594.0, "height_mm": 420.0},
                "voltage_levels": [
                    {
                        "name": "500kV",
                        "bus": "one_and_half",
                        "pt": 2,
                        "feeders": 4,
                        "transformers": 4,
                    },
                    {
                        "name": "220kV",
                        "bus": "double",
                        "feeders": 24,
                    },
                ],
            },
            ["one_and_half", "double"],
        ),
        (
            "a3_horiz_right_orientation",
            {
                "title": "35/10kV 水平向右展开主接线图",
                "orientation": "right",
                "sheet": {"width_mm": 420.0, "height_mm": 297.0},
                "voltage_levels": [
                    {
                        "name": "35kV",
                        "bus": "single",
                        "feeders": 2,
                        "transformers": 1,
                    },
                    {
                        "name": "10kV",
                        "bus": "sectionalized",
                        "feeders": 8,
                    },
                ],
            },
            None,
        ),
    ]

    for stem, spec, exp_topos in scenarios:
        plan = solve_sld_layout_plan(spec)
        assert plan.schema_version == "cad-sld-layout-plan/v1"
        assert plan.constraints_verified is True
        assert len(plan.level_slots) == len(spec["voltage_levels"])

        canvas = draw_diagram(spec, layout_plan=plan)
        dxf_path = tmp_path / f"{stem}.dxf"
        export_dxf(canvas, dxf_path)

        rep = audit_electrical_sld(
            dxf_path,
            expected_topology=exp_topos,
            visual_gate=True,
        )
        assert rep["status"] == "passed", f"{stem} failed SLD audit: {rep}"
        assert rep["containment_checks"]["passed"] is True
        assert rep["containment_checks"]["out_of_frame_entity_count"] == 0
        assert rep["containment_checks"]["title_block_intrusion_count"] == 0
        assert rep["connectivity_checks"]["wire_bus_crossing_count"] == 0
        assert rep["visual_gate"]["status"] == "passed", f"{stem} visual gate failed: {rep['visual_gate']}"
        assert rep["visual_gate"]["violation_count"] == 0


def test_wave9d_fault_coupled_auto_sizing_live_k1_k2_badges_and_cached_sld_audit(
    tmp_path: Path,
) -> None:
    """Verify dual-mode (`max`/`min`) IEC 60909 auto-sizing, live `EL-FAULT-BADGE` K1/K2 stamps in
    DXF/SVG/PDF, and read-only cached `audit_electrical_sld` runtime performance."""
    fault_spec = {
        "hv_voltage_kv": 110.0,
        "lv_voltage_kv": 10.5,
        "hv_sc_mva": 4200.0,
        "hv_min_sc_mva": 1800.0,
        "transformer_mva": 50.0,
        "uk_percent": 10.5,
        "parallel_transformers": 2,
        "clearing_time_s": 0.5,
    }
    sized = auto_size_switchgear_from_fault(fault_spec)
    assert sized["schema_version"] == "cad-fault-autosizing/v1"
    assert sized["status"] == "passed"
    assert sized["max_fault"]["status"] == "passed"
    assert sized["k1_hv"]["ik_max_ka"] > sized["k1_hv"]["ik_min_ka"] > 0.0
    assert sized["k2_lv"]["ik_max_ka"] > sized["k2_lv"]["ik_min_ka"] > 0.0
    assert sized["k2_lv"]["breaker"]["icu_ka"] >= sized["k2_lv"]["ik_max_ka"]
    assert sized["k2_lv"]["ct"]["primary_a"] >= sized["k2_lv"]["load_current_a"]
    assert "5P" in sized["k2_lv"]["ct"]["accuracy_class"]
    assert (
        sized["k2_lv"]["busbar"]["cross_section_mm2"]
        >= sized["k2_lv"]["busbar"]["min_thermal_section_mm2"]
    )

    sld_spec = {
        "title": "110/10kV 短路耦合自动选型变电站主接线图",
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "sectionalized",
                "feeders": 2,
                "transformers": 2,
            },
            {
                "name": "10kV",
                "bus": "sectionalized",
                "feeders": 10,
            },
        ],
    }
    bundle = generate_electrical_sld_bundle(
        sld_spec,
        tmp_path / "fault_bundle",
        stem="sld_fault_coupled",
        fault_spec=fault_spec,
        auto_size_from_fault=True,
        visual_gate=True,
    )
    assert bundle["status"] == "passed"
    assert bundle["layout_plan"]["constraints_verified"] is True
    assert bundle["fault_sizing"]["status"] == "passed"
    assert bundle["sld_audit"]["fault_badge_checks"]["present"] is True
    assert bundle["sld_audit"]["fault_badge_checks"]["passed"] is True
    assert bundle["visual_gate"]["status"] == "passed"
    assert bundle["visual_gate"]["violation_count"] == 0

    art_by_ext = {Path(a["path"]).suffix.lower(): Path(a["path"]) for a in bundle["artifacts"]}
    dxf_doc = ezdxf.readfile(art_by_ext[".dxf"])
    badge_texts = [
        str(e.dxf.text)
        for e in dxf_doc.modelspace().query("TEXT")
        if str(e.dxf.layer).upper() == "EL-FAULT-BADGE"
    ]
    joined_badges = " | ".join(badge_texts)
    assert "K1" in joined_badges and "K2" in joined_badges
    assert "Ik''=" in joined_badges and "ip=" in joined_badges
    assert "CT:" in joined_badges

    svg_content = art_by_ext[".svg"].read_text(encoding="utf-8")
    assert "K1" in svg_content and "K2" in svg_content
    assert art_by_ext[".pdf"].stat().st_size > 800

    # Verify in-memory Drawing acceptance + read_dxf_readonly_cached fast path on 30-feeder SLD
    dense_30 = {
        "title": "110/10kV 30回馈线缓存审计基准图",
        "sheet": {"width_mm": 420.0, "height_mm": 297.0},
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "sectionalized",
                "feeders": 2,
                "transformers": 2,
            },
            {
                "name": "10kV",
                "bus": "sectionalized",
                "feeders": 30,
            },
        ],
    }
    dxf_30 = tmp_path / "sld_30_feeders.dxf"
    export_dxf(draw_diagram(dense_30), dxf_30)

    # In-memory Drawing call
    mem_doc = ezdxf.readfile(dxf_30)
    mem_rep = audit_electrical_sld(mem_doc)
    assert mem_rep["status"] == "passed"

    # Warm cache once and confirm object identity from read_dxf_readonly_cached
    assert read_dxf_readonly_cached(dxf_30) is read_dxf_readonly_cached(dxf_30)
    audit_electrical_sld(dxf_30)
    samples_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        r30 = audit_electrical_sld(dxf_30)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert r30["status"] == "passed"
    budget_ms = 600.0 if os.environ.get("GITHUB_ACTIONS") else 140.0
    assert statistics.median(samples_ms) < budget_ms


def test_wave9d_iec60255_tcc_loglog_vector_plot_dxf_and_svg(tmp_path: Path) -> None:
    """Verify exact log-log IEC 60255 TCC curve export (`export_tcc_coordination_plot`) in DXF & SVG."""
    tcc_spec = {
        "max_fault_current_a": 9200.0,
        "min_fault_current_a": 3100.0,
        "required_cti_s": 0.30,
        "auto_tune": True,
        "downstream_relay": {
            "name": "10kV馈线过流保护(F1)",
            "curve": "VI",
            "pickup_a": 480.0,
            "tms": 0.14,
            "instantaneous_pickup_a": 5200.0,
            "instantaneous_time_s": 0.04,
        },
        "upstream_relay": {
            "name": "10kV进线后备保护(M1)",
            "curve": "SI",
            "pickup_a": 1100.0,
            "tms": 0.12,
        },
    }
    tcc_res = evaluate_iec60255_relay_coordination(tcc_spec)
    assert tcc_res["coordinated"] is True
    assert tcc_res["min_margin_s"] >= 0.30 - 1e-6

    out_dxf = tmp_path / "tcc_coordination.dxf"
    out_svg = tmp_path / "tcc_coordination.svg"
    plot_res = export_tcc_coordination_plot(
        tcc_res,
        output_dxf_path=out_dxf,
        output_svg_path=out_svg,
    )
    assert plot_res["schema_version"] == "cad-tcc-plot/v1"
    assert plot_res["status"] == "passed"
    assert plot_res["coordinated"] is True
    assert plot_res["cti_s"] >= 0.30 - 1e-6
    assert out_dxf.is_file() and out_svg.is_file()

    # Verify DXF integrity, layers, and zero visual containment violations
    doc = ezdxf.readfile(out_dxf)
    assert len(doc.audit().errors) == 0
    layers_present = {layer.dxf.name for layer in doc.layers}
    for req_layer in ("TCC_AXIS", "TCC_GRID", "TCC_CURVE", "TCC_FAULT", "TCC_CTI"):
        assert req_layer in layers_present

    vg = run_visual_containment_gate(out_dxf)
    assert vg["status"] == "passed", f"TCC DXF visual gate violations: {vg['violations']}"
    assert vg["violation_count"] == 0

    # Verify SVG is well-formed XML with log-log curves, CTI annotation, and fault markers
    svg_txt = out_svg.read_text(encoding="utf-8")
    root = ET.fromstring(svg_txt)
    assert root.tag.endswith("svg")
    assert "CTI" in svg_txt
    assert "Ik,max" in svg_txt and "Ik,min" in svg_txt


def test_wave9d_wwtp_global_lp_invert_solver_dual_simplex_and_hydraulic_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `solve_wwtp_gravity_inverts_lp` enforces GB 50014 slopes/manhole drops/cover & GB 50289
    potable/reclaimed/sewer clearances, beats heuristic excavation, works without NumPy/SciPy, and
    renders cleanly onto `wwtp_drawings.py` & `wwtp_yard_and_storm.py`."""
    network_spec = {
        "ground_elevation_m": 5.0,
        "min_cover_depth_m": 0.70,
        "max_cover_depth_m": 8.50,
        "min_manhole_drop_m": 0.03,
        "tanks": [],
        "pipes": [
            {
                "id": "G-A1",
                "system": "污水支管",
                "dn_mm": 300,
                "x1_m": 10.0,
                "y1_m": 50.0,
                "z1_invert_m": 2.10,
                "x2_m": 40.0,
                "y2_m": 50.0,
                "z2_invert_m": 1.65,
            },
            {
                "id": "G-A2",
                "system": "污水支管",
                "dn_mm": 500,
                "x1_m": 40.0,
                "y1_m": 50.0,
                "z1_invert_m": 1.40,
                "x2_m": 80.0,
                "y2_m": 50.0,
                "z2_invert_m": 0.90,
            },
            {
                "id": "G-B1",
                "system": "污水汇入管",
                "dn_mm": 400,
                "x1_m": 80.0,
                "y1_m": 90.0,
                "z1_invert_m": 1.90,
                "x2_m": 80.0,
                "y2_m": 50.0,
                "z2_invert_m": 1.10,
            },
            {
                "id": "G-MAIN",
                "system": "污水总干管",
                "dn_mm": 800,
                "x1_m": 80.0,
                "y1_m": 50.0,
                "z1_invert_m": 0.40,
                "x2_m": 140.0,
                "y2_m": 50.0,
                "z2_invert_m": -0.10,
            },
            {
                "id": "W-POT",
                "system": "生活给水管",
                "dn_mm": 300,
                "pressure_pipe": True,
                "x1_m": 60.0,
                "y1_m": 20.0,
                "z1_invert_m": 1.25,
                "x2_m": 60.0,
                "y2_m": 80.0,
                "z2_invert_m": 1.25,
            },
            {
                "id": "W-REC",
                "system": "中水回用管",
                "dn_mm": 250,
                "pressure_pipe": True,
                "x1_m": 110.0,
                "y1_m": 20.0,
                "z1_invert_m": 0.25,
                "x2_m": 110.0,
                "y2_m": 80.0,
                "z2_invert_m": 0.25,
            },
        ],
    }

    lp_res = solve_wwtp_gravity_inverts_lp(network_spec, prefer_scipy=False)
    assert lp_res["schema_version"] == "cad-wwtp-lp-inverts/v1"
    assert lp_res["status"] == "passed"
    assert lp_res["passed"] is True
    assert lp_res["clash_audit"]["clash_count"] == 0
    assert lp_res["objective_excavation_proxy_m2"] < lp_res["initial_excavation_proxy_m2"]

    rows_by_id = {r["pipe_id"]: r for r in lp_res["invert_profile_table"]}
    # Verify GB 50014 per-DN minimum slopes
    assert rows_by_id["G-A1"]["slope_permille"] >= 3.0 - 1e-3
    assert rows_by_id["G-B1"]["slope_permille"] >= 2.0 - 1e-3
    assert rows_by_id["G-A2"]["slope_permille"] >= 1.5 - 1e-3
    assert rows_by_id["G-MAIN"]["slope_permille"] >= 1.0 - 1e-3

    # Verify crown-matching drop at DN300 -> DN500 (`>= 0.20 m`) and DN500/DN400 -> DN800 (`>= 0.30 m`)
    assert rows_by_id["G-A1"]["z2_invert_m"] - rows_by_id["G-A2"]["z1_invert_m"] >= 0.20 - 1e-3
    assert rows_by_id["G-A2"]["z2_invert_m"] - rows_by_id["G-MAIN"]["z1_invert_m"] >= 0.30 - 1e-3
    assert rows_by_id["G-B1"]["z2_invert_m"] - rows_by_id["G-MAIN"]["z1_invert_m"] >= 0.40 - 1e-3

    # Verify cover depth bounds `[0.70, 8.50]` on all segments
    for r in lp_res["invert_profile_table"]:
        assert 0.70 - 1e-2 <= r["cover_start_m"] <= 8.50 + 1e-2
        assert 0.70 - 1e-2 <= r["cover_end_m"] <= 8.50 + 1e-2

    # Verify pure-Python list Dual-Simplex fallback (with numpy hidden) produces identical objective
    real_import = __import__

    def _no_numpy_import(name: str, *args: object, **kwargs: object):
        if name == "numpy" or name.startswith("numpy."):
            raise ImportError("mocked no numpy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _no_numpy_import)
    y_no_np, obj_no_np, _ = wwtp_ys_mod._dual_simplex_pure_python(
        [1.0, 1.5],
        [[-1.0, 0.0], [1.0, -1.0]],
        [-0.4, -0.3],
    )
    monkeypatch.undo()
    assert y_no_np is not None
    assert math.isclose(y_no_np[0], 0.4, abs_tol=1e-9)
    assert math.isclose(y_no_np[1], 0.7, abs_tol=1e-9)
    assert math.isclose(obj_no_np, 1.45, abs_tol=1e-9)

    # Verify `auto_resolve_wwtp_yard_clashes(..., elevation_solver="lp")` beats heuristic excavation
    with_tanks_spec = {k: v for k, v in network_spec.items() if k != "tanks"}
    heur_auto = auto_resolve_wwtp_yard_clashes(with_tanks_spec, elevation_solver="heuristic")
    lp_auto = auto_resolve_wwtp_yard_clashes(with_tanks_spec, elevation_solver="lp")
    assert lp_auto["status"] == "passed"
    assert lp_auto["after_clash_count"] == 0
    assert lp_auto["excavation_proxy_m2"] < heur_auto["excavation_proxy_m2"]

    # Verify infeasibility detection when max_cover_depth_m is impossibly shallow
    infeas = solve_wwtp_gravity_inverts_lp({**network_spec, "max_cover_depth_m": 0.95})
    assert infeas["status"] == "infeasible"
    assert infeas["passed"] is False

    # Render LP invert profile schedule onto `wwtp_drawings.py` & `wwtp_yard_piping_bundle` with visual_gate=True
    hyd_bundle = generate_wwtp_hydraulic_bundle(
        {"ground_elevation_m": 5.0},
        tmp_path / "hyd_lp",
        lp_invert_solution=lp_res,
        visual_gate=True,
    )
    assert hyd_bundle["status"] == "passed"
    assert hyd_bundle["invert_schedule"]["rendered"] is True
    assert hyd_bundle["invert_schedule"]["row_count"] == 6
    assert hyd_bundle["visual_gate"]["status"] == "passed"
    assert hyd_bundle["visual_gate"]["violation_count"] == 0

    yard_bundle = generate_wwtp_yard_piping_bundle(
        {"pipes": lp_auto["resolved_pipes"], "ground_elevation_m": 5.0},
        tmp_path / "yard_lp",
        visual_gate=True,
    )
    assert yard_bundle["status"] == "passed"
    assert yard_bundle["visual_gate"]["status"] == "passed"
    assert yard_bundle["visual_gate"]["violation_count"] == 0


def test_wave9d_multi_objective_chicago_storm_detention_and_tidal_flap_optimizer() -> None:
    """Verify `optimize_storm_detention_and_outfall` enforces zero flooding, exact mass-balance
    closure (`|err| < 1e-4`), zero backflow, and returns a non-dominated Pareto frontier."""
    res = optimize_storm_detention_and_outfall(
        {
            "return_period_yr": 20.0,
            "catchment_area_ha": 22.0,
            "runoff_coeff": 0.70,
            "storm_duration_min": 120.0,
            "chicago_peak_ratio": 0.40,
            "ground_elevation_m": 4.80,
            "tide_high_m": 4.55,
            "tide_low_m": 1.60,
        }
    )
    assert res["schema_version"] == "cad-storm-detention-optimization/v1"
    assert res["status"] == "passed"
    assert res["passed"] is True
    assert res["total_overflow_volume_m3"] == 0.0
    assert res["backflow_volume_m3"] == 0.0
    assert res["mass_balance_error_m3"] < 1.0e-4
    assert res["optimal_design"]["min_freeboard_m"] >= 0.30 - 1e-6
    assert res["pump_start_m"] > res["pump_stop_m"]
    assert res["flap_gate_dn_mm"] in {600, 800, 1000, 1200, 1500}

    # Without flap gate, high tide (`4.55 m`) drives significant reverse river/tidal inflow
    assert res["baseline_without_flap_gate"]["prevented_backflow_volume_m3"] > 100.0

    # Verify non-dominated Pareto frontier: strictly increasing CAPEX <-> strictly decreasing pump energy
    pf = res["pareto_front"]
    assert len(pf) >= 2
    for a, b in zip(pf, pf[1:]):
        assert b["capex_cny"] >= a["capex_cny"]
        assert b["pumping_energy_kwh"] < a["pumping_energy_kwh"]


def test_wave9d_visual_containment_gate_and_redline_diagnostic_dxf_png_and_cli(
    tmp_path: Path,
) -> None:
    """Inject deliberate `BORDER_OVERFLOW`, `TITLEBLOCK_INTRUSION`, `TEXT_OVERLAP`, and `SYMBOL_COLLISION`
    into an A3 DXF; verify `run_visual_containment_gate` catches all 4 codes and emits valid
    `QA-REDLINE-DIAG` scalloped revision-cloud DXF + red-pixel PNG + CLI SHA-256 parity."""
    bad_dxf = tmp_path / "adversarial_four_defects.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    for lname, col in (("BORDER", 7), ("TITLE", 7), ("PIPE", 4), ("EQUIP", 3), ("TEXT", 7)):
        doc.layers.add(lname, color=col)

    # Define equipment symbol block (`6mm × 6mm`)
    blk = doc.blocks.new(name="VALVE_SYM")
    blk.add_lwpolyline([(-3, -3), (3, -3), (3, 3), (-3, 3)], close=True)
    blk.add_line((-3, -3), (3, 3))

    msp = doc.modelspace()
    # A3 outer + inner border `[25, 10] -> [410, 287]` + titleblock `[270, 10] -> [410, 46]`
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46)], close=True, dxfattribs={"layer": "TITLE"})
    msp.add_text("标准A3测试图签", dxfattribs={"layer": "TITLE", "height": 3.0}).set_placement((276, 36))

    # Defect 1: BORDER_OVERFLOW (pipe extending outside inner border x=410 to x=418)
    msp.add_line((385.0, 210.0), (418.0, 210.0), dxfattribs={"layer": "PIPE"})
    # Defect 2: TITLEBLOCK_INTRUSION (process pipe invading [270, 10, 410, 46])
    msp.add_line((250.0, 28.0), (320.0, 28.0), dxfattribs={"layer": "PIPE"})
    # Defect 3: TEXT_OVERLAP (two colliding engineering labels)
    msp.add_text("DN600 进水主管 i=2.5‰", dxfattribs={"layer": "TEXT", "height": 3.2}).set_placement((110.0, 180.0))
    msp.add_text("J-08 跌水检查井 Z=-1.85m", dxfattribs={"layer": "TEXT", "height": 3.2}).set_placement((114.0, 180.4))
    # Defect 4: SYMBOL_COLLISION (two overlapping equipment block inserts)
    msp.add_blockref("VALVE_SYM", (190.0, 150.0), dxfattribs={"layer": "EQUIP"})
    msp.add_blockref("VALVE_SYM", (192.5, 151.0), dxfattribs={"layer": "EQUIP"})
    doc.saveas(bad_dxf)

    red_dxf = tmp_path / "diag_redline.dxf"
    red_png = tmp_path / "diag_redline.png"
    vg = run_visual_containment_gate(
        bad_dxf,
        emit_redline_dxf_path=red_dxf,
        emit_redline_png_path=red_png,
    )
    assert vg["schema_version"] == "cad-visual-gate-report/v1"
    assert vg["status"] == "failed"
    assert vg["passed"] is False
    for expected_code in ("BORDER_OVERFLOW", "TITLEBLOCK_INTRUSION", "TEXT_OVERLAP", "SYMBOL_COLLISION"):
        assert vg["counts_by_code"][expected_code] >= 1, f"missing {expected_code} in {vg}"

    assert red_dxf.is_file() and red_png.is_file()
    red_doc = ezdxf.readfile(red_dxf)
    assert len(red_doc.audit().errors) == 0
    assert "QA-REDLINE-DIAG" in red_doc.layers
    assert red_doc.layers.get("QA-REDLINE-DIAG").color == 1

    diag_polys = [
        e for e in red_doc.modelspace().query("LWPOLYLINE") if e.dxf.layer == "QA-REDLINE-DIAG"
    ]
    assert any(
        e.closed and any(abs(float(pt[2])) > 0.2 for pt in e.get_points("xyb"))
        for e in diag_polys
    ), "expected scalloped arc-bulge revision clouds on QA-REDLINE-DIAG"

    diag_texts = [
        str(e.dxf.text) for e in red_doc.modelspace().query("TEXT") if e.dxf.layer == "QA-REDLINE-DIAG"
    ]
    assert any("[V01]" in t for t in diag_texts)
    assert any("REDLINE LEGEND" in t.upper() or "cad-visual-gate-report/v1" in t for t in diag_texts)

    with Image.open(red_png) as im:
        rgb = im.convert("RGB")
        w_px, h_px = rgb.size
        assert w_px >= 600 and h_px >= 400
        raw_bytes = rgb.tobytes()
        red_px_cnt = sum(
            1
            for i in range(0, len(raw_bytes), 3)
            if raw_bytes[i] > 180 and raw_bytes[i + 1] < 70 and raw_bytes[i + 2] < 70
        )
        assert red_px_cnt > 80

    # Verify `scripts/audit_sld.py` CLI `--visual-gate --emit-redline-dxf --emit-redline-png` & SHA-256 parity
    script_main = REPO_ROOT / "scripts" / "audit_sld.py"
    script_bundle = (
        REPO_ROOT
        / "runtime"
        / "cad-2d-skill"
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "scripts_bundle"
        / "audit_sld.py"
    )
    assert hashlib.sha256(script_main.read_bytes()).hexdigest() == hashlib.sha256(
        script_bundle.read_bytes()
    ).hexdigest()

    # Inject a deliberate text overlap into a valid SLD and verify CLI exits 1 & emits redline artifacts
    sld_dxf = tmp_path / "sld_with_overlap.dxf"
    export_dxf(
        draw_diagram(
            {
                "title": "10kV配电室单母线主接线图",
                "voltage_levels": [{"name": "10kV", "bus": "single", "feeders": 2}],
            }
        ),
        sld_dxf,
    )
    sld_doc = ezdxf.readfile(sld_dxf)
    sld_doc.modelspace().add_text("重叠标注A", dxfattribs={"layer": "TEXT", "height": 3.5}).set_placement((80.0, 120.0))
    sld_doc.modelspace().add_text("重叠标注B", dxfattribs={"layer": "TEXT", "height": 3.5}).set_placement((81.0, 120.2))
    sld_doc.saveas(sld_dxf)

    cli_red_dxf = tmp_path / "cli_redline.dxf"
    cli_red_png = tmp_path / "cli_redline.png"
    proc = subprocess.run(
        [
            sys.executable,
            str(script_main),
            str(sld_dxf),
            "--visual-gate",
            "--emit-redline-dxf",
            str(cli_red_dxf),
            "--emit-redline-png",
            str(cli_red_png),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["status"] == "failed"
    assert cli_payload["visual_gate"]["counts_by_code"]["TEXT_OVERLAP"] >= 1
    assert cli_red_dxf.is_file() and cli_red_png.is_file()


def test_wave9d_scipy_linprog_dispatch_and_clean_visual_gate_always_emit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_solve_bound_shifted_lp` uses `scipy.optimize.linprog` when present, falls back cleanly
    when absent, and `run_visual_containment_gate(..., always_emit=True)` emits PASSED QA legend."""
    import types

    fake_scipy = types.ModuleType("scipy")
    fake_opt = types.ModuleType("scipy.optimize")

    def _fake_linprog(c, A_ub=None, b_ub=None, bounds=None, method="highs"):
        y_sol, obj, _ = wwtp_ys_mod._dual_simplex_pure_python(c, A_ub or [], b_ub or [])
        ns = types.SimpleNamespace(
            success=(y_sol is not None),
            x=y_sol,
            fun=obj,
            nit=5,
        )
        return ns

    fake_opt.linprog = _fake_linprog  # type: ignore[attr-defined]
    fake_scipy.optimize = fake_opt  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "scipy", fake_scipy)
    monkeypatch.setitem(sys.modules, "scipy.optimize", fake_opt)

    lp_scipy = solve_wwtp_gravity_inverts_lp({"ground_elevation_m": 2.0}, prefer_scipy=True)
    assert lp_scipy["status"] == "passed"
    assert lp_scipy["solver_backend"] == "scipy_highs"
    monkeypatch.undo()

    # Also test SLD "left" and "up" orientations + clean visual_gate always_emit=True
    for orient_tag in ("left", "up"):
        d_or = draw_diagram(
            {
                "title": f"10kV {orient_tag}向出线配电主接线",
                "orientation": orient_tag,
                "sheet": {"width_mm": 420.0, "height_mm": 297.0},
                "voltage_levels": [{"name": "10kV", "bus": "sectionalized", "feeders": 6}],
            }
        )
        p_or = tmp_path / f"sld_{orient_tag}.dxf"
        export_dxf(d_or, p_or)
        red_ok_dxf = tmp_path / f"sld_{orient_tag}_ok_diag.dxf"
        vg_ok = run_visual_containment_gate(
            p_or,
            emit_redline_dxf_path=red_ok_dxf,
            always_emit=True,
        )
        assert vg_ok["status"] == "passed"
        assert vg_ok["violation_count"] == 0
        assert red_ok_dxf.is_file()

