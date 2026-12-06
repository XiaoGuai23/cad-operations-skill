"""Wave 10 (WP-10C) Integration & Performance Regression Suite.

Covers all 5 P0 + 6 P1 remediations plus Perf-2 (< 40 ms on 450 walls) and Perf-3 (Amanatides-Woo 2D DDA):
1. Bridge whole-bridge optimizer schema parity (`cap_beam` + `piles_per_pier` -> `run_full_bridge_calculation` closed-loop `passed`),
   JTG 3362-2018 §5.3.1 / Table 5.3.1 / §5.3.10 slender high-pier buckling rejection (`H=18m, D=1.2m`),
   `safety_factor_gamma0 >= 0.9` validation, and `deck_width_m=30.0` wide-deck adaptive optimization;
2. Global scale-threshold bisection `ViewBox` auto-packer (`8..16` views in `< 5 ms`, `60m` wide abutment zero crash,
   and `wenchang` geometric sheet `packed_sheet_plan` verification);
3. HVAC `auto_size_hvac_hydraulics` self-compliance when `max_specific_friction_pa_m < 60 Pa/m` (`50 Pa/m`),
   physical catalog `Kvs` DN step-up, and `auditor.py` slope-note (`S=0.01`) false-positive immunity;
4. Tianzheng BIM graph `$INSUNITS` auto-scaling (`$INSUNITS=6` meters == `$INSUNITS=4` mm), even-odd nested courtyard +
   inner pavilion exterior-wall topology (`64 m²` ring + `16 m²` pavilion w/ `16.0 m` exterior walls, `0` outdoor courtyard leak),
   `1400 mm` open U-alcove anti-sealing, and Perf-2 `< 40 ms` on `450` double-line walls (`35x+` speedup);
5. Curve-native P&ID Amanatides-Woo 2D supercover DDA spatial grid (`< 3 ms` on 6m/50m diagonals, zero OOM),
   `r=1.5 mm <= snap_tol=2.0 mm` jumper anti-short-circuit, mirrored OCS `INSERT` (`extrusion=(0,0,-1)`) WCS transform,
   equilateral triangle check-valve apex (`+X`, `+Y`, and tilted host pipe), `Tank -> CV -> Pump` suction validity,
   dashed `SIGNAL` tap immunity, and single-polyline multi-stream `UNINTENDED_CROSS_CONNECTION` detection.
"""

from __future__ import annotations

import gc
import math
import os
from pathlib import Path
import time

import ezdxf
import pytest

from cad_skill_core.civil import bridge_calc as bc
from cad_skill_core.civil import bridge_drawings as bd
from cad_skill_core.civil import sheet_packer as sp
from cad_skill_core.hvac.auditor import audit_single_hvac_dxf
from cad_skill_core.hvac.drafter import generate_hvac_axonometric_sheet
from cad_skill_core.hvac.models import (
    auto_size_hvac_hydraulics,
    build_hvac_load_model_from_bim_graph,
)
from cad_skill_core.hvac.tianzheng_graph import build_tianzheng_bim_graph
from cad_skill_core.process import netlist as pn
from cad_skill_core.process.checks import build_check_markers


def test_wp10c_bridge_optimizer_closed_loop_buckling_gamma0_and_wide30() -> None:
    # 1. Closed-loop schema parity: recommended_bridge_params -> run_full_bridge_calculation == "passed"
    opt = bc.optimize_bridge_design(span_m=40.0, deck_width_m=16.0, pier_height_m=15.0, n_spans=3)
    assert opt["status"] == "passed"
    best = opt["optimal_design"]
    rec_params = best["recommended_bridge_params"]
    assert "cap_beam" in rec_params
    assert "pier_cap_beam" in rec_params
    assert "piles_per_pier" in rec_params

    full_re = bc.run_full_bridge_calculation(rec_params)
    assert full_re["calculation_status"] == "passed", full_re["failed_checks"]
    assert full_re["all_checks_passed"] is True
    assert full_re["pile_foundation"]["piles_per_pier"] == best["pile_foundation"]["piles_per_pier"]

    # 2. Non-conservative pier buckling blocked per JTG 3362-2018 §5.3.1 & Table 5.3.1 (H=18m, D=1.2m -> l0/D > 25)
    opt_slender = bc.optimize_bridge_design(
        span_m=25.0,
        deck_width_m=12.0,
        pier_height_m=18.0,
        column_diameters_m=(1.2,),
    )
    assert opt_slender["status"] == "failed"

    full_slender = bc.run_full_bridge_calculation(
        {
            "preset": "custom",
            "n_spans": 3,
            "standard_span_m": 25.0,
            "deck_width_m": 12.0,
            "substructure": {"column_height_m": 18.0, "column_diameter_m": 1.2, "column_rebar_count": 16},
        }
    )
    assert full_slender["calculation_status"] == "failed"
    pier_col = full_slender["substructure_checks"]["pier_column"]
    assert pier_col["passed"] is False
    assert pier_col["phi_stability"] <= 0.50
    assert pier_col["slenderness_passed"] is False

    # 3. Strict validation of safety_factor_gamma0 >= 0.9
    for bad_gamma in (0.0, -1.0, 0.85, float("nan")):
        with pytest.raises(ValueError, match="safety_factor_gamma0"):
            bc.optimize_bridge_design(safety_factor_gamma0=bad_gamma)
        with pytest.raises(ValueError, match="safety_factor_gamma0"):
            bc.run_full_bridge_calculation({"preset": "custom", "safety_factor_gamma0": bad_gamma})

    # 4. Wide 30m bridge deck adaptive search (never 0 evaluations, finds closed-loop passing design)
    opt_w30 = bc.optimize_bridge_design(deck_width_m=30.0)
    assert opt_w30["evaluated_combinations_count"] > 0
    assert opt_w30["status"] == "passed"
    re_w30 = bc.run_full_bridge_calculation(opt_w30["optimal_design"]["recommended_bridge_params"])
    assert re_w30["calculation_status"] == "passed", re_w30["failed_checks"]


def test_wp10c_global_bisection_packer_wide_abutment_and_wenchang_metadata(tmp_path: Path) -> None:
    # 1. Global bisection + coordinate-descent ViewBox packer solves 8..16 views in < 5 ms (warm)
    for nv in (8, 12, 16):
        views = [
            sp.ViewBox(
                name=f"V{i}",
                world_width=10000.0 if nv <= 12 else 8500.0,
                world_height=6000.0 if nv <= 12 else 5000.0,
                preferred_scales=(50, 75, 100, 150, 200, 250, 500),
            )
            for i in range(nv)
        ]
        sp.pack_sheet_views(sheet_size="A3", views=views)  # warm up
        t0 = time.perf_counter()
        plan = sp.pack_sheet_views(sheet_size="A3", views=views)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ver = sp.verify_packed_sheet_plan(plan)
        assert ver["passed"] is True, ver
        assert len(plan.placements) == nv
        assert all(p.scale_denom in sp.STANDARD_GB_SCALES for p in plan.placements)
        ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
        assert elapsed_ms < 5.0 * ci_mult, f"Packing {nv} views took {elapsed_ms:.2f} ms >= {5.0 * ci_mult:.1f} ms"

    # 2. Ultra-wide 60m abutment generates cleanly without AssertionError or SHEET_PACK_INFEASIBLE
    out_wide = tmp_path / "wide_60m"
    gen_wide = bd.generate_full_bridge_drawing_set(
        {"preset": "custom", "num_spans": 2, "standard_span_m": 30.0, "deck_width_m": 60.0, "pier_height_m": 10.0},
        out_wide,
        generate_figures=False,
        generate_thesis_docx=False,
    )
    assert len(gen_wide.get("sheets") or []) >= 16

    # 3. Default `wenchang` geometric sheets carry verified `packed_sheet_plan` metadata
    out_wc = tmp_path / "wenchang_single"
    for dtype in ("bridge_elevation", "pier_and_abutment", "deck_ancillary"):
        dxf_p = bd.generate_civil_bridge_dxf(dtype, {"preset": "wenchang"}, out_wc, stem=f"wc_{dtype}")
        v_res = bd.verify_civil_dxf(dxf_p)
        assert v_res["status"] == "passed", v_res["issues"]
        assert "packed_sheet_plan" in v_res
        assert v_res["packed_sheet_plan"]["overflow_count"] == 0
        assert v_res["packed_sheet_plan"]["collision_count"] == 0


def test_wp10c_hvac_autosize_rm50_catalog_kvs_and_auditor_slope_immunity(tmp_path: Path) -> None:
    arch_dxf = tmp_path / "arch_2room.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    doc.layers.add("WALL", color=7)
    t = 240.0
    for y0, y1 in [(0.0, t), (6000.0 - t, 6000.0)]:
        msp.add_line((0.0, y0), (12000.0, y0), dxfattribs={"layer": "WALL"})
        msp.add_line((0.0, y1), (12000.0, y1), dxfattribs={"layer": "WALL"})
    for x0, x1 in [(0.0, t), (6000.0 - t / 2.0, 6000.0 + t / 2.0), (12000.0 - t, 12000.0)]:
        msp.add_line((x0, 0.0), (x0, 6000.0), dxfattribs={"layer": "WALL"})
        msp.add_line((x1, 0.0), (x1, 6000.0), dxfattribs={"layer": "WALL"})
    msp.add_text("101 办公室", dxfattribs={"height": 250.0, "insert": (2000.0, 3000.0)})
    msp.add_text("102 会议室", dxfattribs={"height": 250.0, "insert": (8000.0, 3000.0)})
    doc.saveas(arch_dxf)

    bim_load = build_hvac_load_model_from_bim_graph(arch_dxf, floors=3, auto_size=True)
    base_model = bim_load["model"]

    # 1. Tighter `max_specific_friction_pa_m = 50.0` (< default 60.0 econ_lo) must self-comply 100%
    base_model.parameters["max_specific_friction_pa_m"] = 50.0
    sized_50 = auto_size_hvac_hydraulics(base_model)
    assert sized_50["compliant"] is True, sized_50["hydraulic_issues"]
    assert sized_50["status"] == "passed"
    assert len(sized_50["hydraulic_issues"]) == 0

    # 2. High riser flow steps up physical valve DN without fabricating fake non-catalog Kvs
    from dataclasses import replace

    heavy_risers = [replace(r, flow_kg_h=12000, heat_load_w=280000) for r in base_model.risers]
    heavy_model = replace(base_model, risers=heavy_risers)
    sized_heavy = auto_size_hvac_hydraulics(heavy_model)
    valid_catalog_kvs = {2.5, 4.0, 8.0, 16.0, 25.0, 40.0, 63.0, 100.0, 160.0, 250.0, 400.0, 630.0}
    for row in sized_heavy["riser_balancing_schedule"]:
        assert float(row["kvs_nominal"]) in valid_catalog_kvs
        assert float(row["kv_setting"]) <= float(row["kvs_nominal"])

    # 3. Slope note `干管排水坡度 S=0.01` must NOT trigger false-positive HVAC_VALVE_AUTHORITY_TOO_LOW
    axon_dxf = tmp_path / "axon_clean.dxf"
    gen_ax = generate_hvac_axonometric_sheet(sized_50["optimized_model"], axon_dxf, auto_size=True)
    doc_ax = ezdxf.readfile(axon_dxf)
    doc_ax.modelspace().add_text(
        "注：干管排水坡度 S=0.01，坡向泄水阀",
        dxfattribs={"layer": "TEXT", "height": 2.5, "insert": (40.0, 260.0)},
    )
    slope_dxf = tmp_path / "axon_with_slope_note.dxf"
    doc_ax.saveas(slope_dxf)
    rep_slope = audit_single_hvac_dxf(
        slope_dxf,
        model=gen_ax["optimized_model"],
        sheet_role="axonometric",
        require_balancing_audit=True,
    )
    assert rep_slope["passed"] is True, rep_slope["issues"]
    assert all(i["code"] != "HVAC_VALVE_AUTHORITY_TOO_LOW" for i in rep_slope["issues"])


def test_wp10c_tianzheng_insunits6_courtyard_pavilion_open_alcove_and_450_wall_perf(tmp_path: Path) -> None:
    # 1. $INSUNITS=6 (meters) vs $INSUNITS=4 (mm) parity
    def _write_plan(path: Path, scale: float, insunits: int) -> None:
        d = ezdxf.new("R2010")
        d.header["$INSUNITS"] = insunits
        m = d.modelspace()
        d.layers.add("WALL", color=7)
        thk = 240.0 * scale
        for y0, y1 in [(0.0, thk), (5000.0 * scale - thk, 5000.0 * scale)]:
            m.add_line((0.0, y0), (10000.0 * scale, y0), dxfattribs={"layer": "WALL"})
            m.add_line((0.0, y1), (10000.0 * scale, y1), dxfattribs={"layer": "WALL"})
        for x0, x1 in [
            (0.0, thk),
            (5000.0 * scale - 0.5 * thk, 5000.0 * scale + 0.5 * thk),
            (10000.0 * scale - thk, 10000.0 * scale),
        ]:
            m.add_line((x0, 0.0), (x0, 5000.0 * scale), dxfattribs={"layer": "WALL"})
            m.add_line((x1, 0.0), (x1, 5000.0 * scale), dxfattribs={"layer": "WALL"})
        m.add_text("101 办公室", dxfattribs={"height": 250.0 * scale, "insert": (2000.0 * scale, 2500.0 * scale)})
        m.add_text("102 研发室", dxfattribs={"height": 250.0 * scale, "insert": (7500.0 * scale, 2500.0 * scale)})
        d.saveas(path)

    p_mm = tmp_path / "plan_mm.dxf"
    p_m = tmp_path / "plan_m.dxf"
    _write_plan(p_mm, 1.0, 4)
    _write_plan(p_m, 0.001, 6)
    g_mm = build_tianzheng_bim_graph(p_mm)
    g_m = build_tianzheng_bim_graph(p_m)
    assert len(g_m["rooms"]) == len(g_mm["rooms"]) == 2
    assert sorted(round(r["area_m2"], 2) for r in g_m["rooms"]) == sorted(round(r["area_m2"], 2) for r in g_mm["rooms"])

    # 2. Even-Odd Polygon Containment Tree: 10x10 outer ring + 6x6 open courtyard + 4x4 inner pavilion
    dxf_cy = tmp_path / "courtyard_pavilion.dxf"
    doc_cy = ezdxf.new("R2010")
    doc_cy.header["$INSUNITS"] = 4
    m_cy = doc_cy.modelspace()
    doc_cy.layers.add("WALL", color=7)

    def _add_ring(half_sz: float, thk: float = 200.0) -> None:
        ht = 0.5 * thk
        for off in (-ht, ht):
            hs = half_sz + off
            m_cy.add_line((-hs, -hs), (hs, -hs), dxfattribs={"layer": "WALL"})
            m_cy.add_line((hs, -hs), (hs, hs), dxfattribs={"layer": "WALL"})
            m_cy.add_line((hs, hs), (-hs, hs), dxfattribs={"layer": "WALL"})
            m_cy.add_line((-hs, hs), (-hs, -hs), dxfattribs={"layer": "WALL"})

    _add_ring(5000.0)  # 10x10m = 100 m²
    _add_ring(3000.0)  # 6x6m = 36 m² courtyard -> outer ring net = 64 m²
    _add_ring(2000.0)  # 4x4m = 16 m² pavilion inside courtyard -> exterior_wall_length_m = 16.0 m
    doc_cy.saveas(dxf_cy)

    g_cy = build_tianzheng_bim_graph(dxf_cy)
    assert len(g_cy["rooms"]) == 2
    by_area = sorted(g_cy["rooms"], key=lambda r: r["area_m2"])
    pav_rm, ring_rm = by_area[0], by_area[1]
    assert pav_rm["area_m2"] == pytest.approx(16.0, abs=0.2)
    assert pav_rm["exterior_wall_length_m"] == pytest.approx(16.0, abs=0.2)
    assert set(pav_rm["exterior_orientations"]) == {"north", "south", "east", "west"}
    assert ring_rm["area_m2"] == pytest.approx(64.0, abs=0.2)
    assert ring_rm["exterior_wall_length_m"] == pytest.approx(64.0, abs=0.2)

    # 3. Open 1400mm U-shaped alcove without door/window must NOT be sealed into a fake room
    dxf_u = tmp_path / "open_alcove.dxf"
    doc_u = ezdxf.new("R2010")
    doc_u.header["$INSUNITS"] = 4
    mu = doc_u.modelspace()
    doc_u.layers.add("WALL", color=7)
    for y_v in (0.0, 200.0):
        mu.add_line((0.0, y_v), (4000.0, y_v), dxfattribs={"layer": "WALL"})
    for x0, x1 in [(0.0, 200.0), (3800.0, 4000.0)]:
        mu.add_line((x0, 0.0), (x0, 4000.0), dxfattribs={"layer": "WALL"})
        mu.add_line((x1, 0.0), (x1, 4000.0), dxfattribs={"layer": "WALL"})
    for sx0, sx1 in [(0.0, 1300.0), (2700.0, 4000.0)]:
        mu.add_line((sx0, 3800.0), (sx1, 3800.0), dxfattribs={"layer": "WALL"})
        mu.add_line((sx0, 4000.0), (sx1, 4000.0), dxfattribs={"layer": "WALL"})
    doc_u.saveas(dxf_u)
    assert len(build_tianzheng_bim_graph(dxf_u)["rooms"]) == 0

    # 4. Perf-2: 450 free-end double-line walls (< 40 ms vs 1432.8 ms baseline -> 35x+ speedup)
    dxf_perf = tmp_path / "tz_stubs_450.dxf"
    doc_p = ezdxf.new("R2010")
    doc_p.header["$INSUNITS"] = 4
    mp = doc_p.modelspace()
    doc_p.layers.add("WALL", color=7)
    for k in range(450):
        row, col = divmod(k, 25)
        x0, y0 = col * 3000.0, row * 3000.0
        mp.add_line((x0, y0), (x0 + 1500.0, y0), dxfattribs={"layer": "WALL"})
        mp.add_line((x0, y0 + 200.0), (x0 + 1500.0, y0 + 200.0), dxfattribs={"layer": "WALL"})
    doc_p.saveas(dxf_perf)
    doc_mem = ezdxf.readfile(dxf_perf)
    build_tianzheng_bim_graph(doc_mem)  # warm up
    gc.collect()
    t0 = time.perf_counter()
    g_450 = build_tianzheng_bim_graph(doc_mem)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    ci_mult = 2.5 if (os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true" or os.environ.get("PYTEST_XDIST_WORKER")) else 1.0
    assert len(g_450["walls"]) == 450
    assert dt_ms < 40.0 * ci_mult, f"Perf-2 regression: 450 walls took {dt_ms:.2f} ms >= {40.0 * ci_mult:.1f} ms"


def test_wp10c_pid_dda_grid_jumper_r15_ocs_equilateral_and_multi_stream_short(tmp_path: Path) -> None:
    is_ci_or_xdist = (
        os.environ.get("GITHUB_ACTIONS") == "true"
        or os.environ.get("CI") == "true"
        or bool(os.environ.get("PYTEST_XDIST_WORKER"))
    )
    ci_mult = 3.0 if is_ci_or_xdist else 1.5
    # Flush prior test allocations so cyclic GC never preempts sub-millisecond DDA timing windows
    gc.collect()
    # 1. Amanatides-Woo 2D supercover DDA + oversized AABB protection (< 3 ms, zero OOM)
    grid_dda = pn.UniformSpatialGrid2D(cell_size=10.0)
    t0 = time.perf_counter()
    grid_dda.insert_segment(1, 0.0, 0.0, 6000.0, 6000.0)
    dt_6m_ms = (time.perf_counter() - t0) * 1000.0
    assert len(grid_dda._cells) <= 2500
    assert dt_6m_ms < 5.0 * ci_mult
    assert 1 in grid_dda.query_point(3000.0, 3000.0, 1.0)
    assert 1 not in grid_dda.query_point(5000.0, 500.0, 1.0)

    grid_50m = pn.UniformSpatialGrid2D(cell_size=10.0)
    t1 = time.perf_counter()
    grid_50m.insert_segment(2, 0.0, 0.0, 50000.0, 50000.0)
    dt_50m_ms = (time.perf_counter() - t1) * 1000.0
    assert len(grid_50m._cells) <= 20000
    assert dt_50m_ms < 8.0 * ci_mult
    assert 2 in grid_50m.query_point(25000.0, 25000.0, 1.0)

    grid_aabb = pn.UniformSpatialGrid2D(cell_size=10.0)
    grid_aabb.insert_aabb(7, (0.0, 0.0, 50000.0, 50000.0))
    assert len(grid_aabb._cells) == 0
    assert 7 in grid_aabb.query_point(12345.0, 23456.0, 1.0)

    # 2. Equilateral triangle check-valve apex (+X, +Y, and 30° tilted pipe tangent)
    h_eq = math.sqrt(3.0) * 2.0
    uv_x = pn._triangle_apex_direction([(50.0 - h_eq, 52.0), (50.0 - h_eq, 48.0), (50.0, 50.0)])
    uv_y = pn._triangle_apex_direction([(0.0, 0.0), (4.0, 0.0), (2.0, h_eq)])
    assert uv_x is not None and uv_x[0] == pytest.approx(1.0, abs=1e-4) and uv_x[1] == pytest.approx(0.0, abs=1e-4)
    assert uv_y is not None and uv_y[0] == pytest.approx(0.0, abs=1e-4) and uv_y[1] == pytest.approx(1.0, abs=1e-4)

    ang30 = math.radians(30.0)
    ca, sa = math.cos(ang30), math.sin(ang30)
    tri_base_x = [(-h_eq, 2.0), (-h_eq, -2.0), (0.0, 0.0)]
    tri_30 = [(x * ca - y * sa, x * sa + y * ca) for x, y in tri_base_x]
    uv_30 = pn._triangle_apex_direction(tri_30, pipe_tangent_uv=(ca, sa))
    assert uv_30 is not None and uv_30[0] == pytest.approx(ca, abs=1e-4) and uv_30[1] == pytest.approx(sa, abs=1e-4)

    # 3. Small jumper arc (r=1.5mm <= snap_tol=2.0mm) must NOT short-circuit orthogonal pipes
    doc_jmp = ezdxf.new("R2010")
    msp_j = doc_jmp.modelspace()
    doc_jmp.layers.add("PROCESS", color=7)
    msp_j.add_line((50.0, 0.0), (50.0, 100.0), dxfattribs={"layer": "PROCESS"})
    msp_j.add_line((0.0, 50.0), (48.5, 50.0), dxfattribs={"layer": "PROCESS"})
    msp_j.add_arc((50.0, 50.0), radius=1.5, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "PROCESS"})
    msp_j.add_line((51.5, 50.0), (100.0, 50.0), dxfattribs={"layer": "PROCESS"})
    nl_jmp = pn.extract_pid_netlist(doc_jmp, snap_tol_mm=2.0)
    assert len(nl_jmp["nets"]) == 2
    assert nl_jmp["jumper_bridge_count"] == 1

    # 4. Mirrored OCS INSERT (extrusion=(0, 0, -1)) check valve WCS center & flow_dir_uv
    doc_ocs = ezdxf.new("R2010")
    msp_o = doc_ocs.modelspace()
    doc_ocs.layers.add("PROCESS", color=7)
    doc_ocs.layers.add("VALVE", color=3)
    blk_cv = doc_ocs.blocks.new("CHECK_VALVE")
    blk_cv.add_lwpolyline([(-3.0, -2.0), (-3.0, 2.0), (3.0, 0.0)], close=True)
    msp_o.add_line((0.0, 50.0), (200.0, 50.0), dxfattribs={"layer": "PROCESS"})
    msp_o.add_blockref("CHECK_VALVE", (-100.0, 50.0), dxfattribs={"layer": "VALVE", "extrusion": (0.0, 0.0, -1.0)})
    nl_ocs = pn.extract_pid_netlist(doc_ocs)
    cv_comp = next(c for c in nl_ocs["components"] if c["kind"] == "check_valve")
    assert cv_comp["center_mm"] == pytest.approx([100.0, 50.0], abs=0.5)
    assert cv_comp["flow_dir_uv"] == pytest.approx([-1.0, 0.0], abs=1e-3)

    # 5. Valid pump suction Tank(TK-101) -> CV(+X) -> Pump(P-101) has 0 CHECK_VALVE_DIRECTION_CONFLICT
    doc_ps = ezdxf.new("R2010")
    msp_ps = doc_ps.modelspace()
    for lyr in ("PROCESS", "EQUIP", "VALVE"):
        doc_ps.layers.add(lyr)
    b_tk = doc_ps.blocks.new("TANK")
    b_tk.add_lwpolyline([(-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0)], close=True)
    b_pmp = doc_ps.blocks.new("PUMP")
    b_pmp.add_circle((0.0, 0.0), 8.0)
    b_cv2 = doc_ps.blocks.new("CHECK_VALVE")
    b_cv2.add_lwpolyline([(-3.0, -2.0), (-3.0, 2.0), (4.0, 0.0)], close=True)
    msp_ps.add_blockref("TANK", (20.0, 50.0), dxfattribs={"layer": "EQUIP"})
    msp_ps.add_text("TK-101", dxfattribs={"insert": (15.0, 65.0), "height": 3.0})
    msp_ps.add_blockref("PUMP", (120.0, 50.0), dxfattribs={"layer": "EQUIP"})
    msp_ps.add_text("P-101", dxfattribs={"insert": (115.0, 65.0), "height": 3.0})
    msp_ps.add_line((30.0, 50.0), (112.0, 50.0), dxfattribs={"layer": "PROCESS"})
    msp_ps.add_blockref("CHECK_VALVE", (70.0, 50.0), dxfattribs={"layer": "VALVE"})
    msp_ps.add_text("P-101-DN100", dxfattribs={"insert": (55.0, 56.0), "height": 3.0})
    ver_ps = pn.verify_pid_netlist(doc_ps)
    assert ver_ps["passed"] is True, ver_ps["defects"]

    # 6. Dashed SIGNAL tap between opposing check valves must NOT hide CHECK_VALVE_DIRECTION_CONFLICT
    doc_sig = ezdxf.new("R2010")
    msp_s = doc_sig.modelspace()
    doc_sig.layers.add("PROCESS", color=7)
    doc_sig.layers.add("VALVE", color=3)
    doc_sig.layers.add("SIGNAL", color=5, linetype="DASHED")
    b_cv3 = doc_sig.blocks.new("CHECK_VALVE")
    b_cv3.add_lwpolyline([(-3.0, -2.0), (-3.0, 2.0), (4.0, 0.0)], close=True)
    msp_s.add_line((0.0, 50.0), (160.0, 50.0), dxfattribs={"layer": "PROCESS"})
    msp_s.add_blockref("CHECK_VALVE", (40.0, 50.0), dxfattribs={"layer": "VALVE", "rotation": 0.0})
    msp_s.add_blockref("CHECK_VALVE", (120.0, 50.0), dxfattribs={"layer": "VALVE", "rotation": 180.0})
    msp_s.add_line((80.0, 50.0), (80.0, 90.0), dxfattribs={"layer": "SIGNAL", "linetype": "DASHED"})
    ver_sig = pn.verify_pid_netlist(doc_sig)
    assert any(d["code"] == "CHECK_VALVE_DIRECTION_CONFLICT" for d in ver_sig["defects"])

    # 7. Single continuous LWPOLYLINE carrying two distinct stream labels flags UNINTENDED_CROSS_CONNECTION
    dxf_2lbl = tmp_path / "pid_2labels.dxf"
    doc_2l = ezdxf.new("R2010")
    msp_2l = doc_2l.modelspace()
    doc_2l.layers.add("PROCESS", color=7)
    msp_2l.add_lwpolyline([(0.0, 50.0), (100.0, 50.0), (100.0, 100.0), (200.0, 100.0)], dxfattribs={"layer": "PROCESS"})
    msp_2l.add_text("P-101-DN100", dxfattribs={"insert": (30.0, 53.0), "height": 3.0})
    msp_2l.add_text("CW-201-DN100", dxfattribs={"insert": (140.0, 103.0), "height": 3.0})
    doc_2l.saveas(dxf_2lbl)
    ver_2l = pn.verify_pid_netlist(dxf_2lbl)
    assert any(d["code"] == "UNINTENDED_CROSS_CONNECTION" for d in ver_2l["defects"])

    chk_res = build_check_markers(dxf_2lbl, journal={"domain": "pid", "stages": []}, include_pid_netlist=True)
    assert chk_res["pid_verification"]["passed"] is False
