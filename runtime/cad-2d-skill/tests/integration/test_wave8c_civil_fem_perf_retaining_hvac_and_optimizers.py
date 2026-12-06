"""Wave 8C (WP-8C) integration, red-team regression, performance benchmark, and optimizer tests.

Covers:
- BUG-01..BUG-17 (3 P0 + 11 P1 + 3 P2 across retaining/subgrade/pavement, bridge FEM/calc/checks/drawings/docx,
  Tianzheng binary proxy decoder, HVAC hydraulic/cross-sheet auditor, and process curve/jumper crossings);
- Quantified performance optimizations:
  * Opt-O1b: 0 redundant `ezdxf.readfile` calls during 22-sheet bridge generation + single-read HVAC set audit;
  * Opt-O7: Batched NumPy 5-span moving-load FEM & NumPy pier frame solver;
  * Opt-O9b: Vectorized `np.frombuffer` Tianzheng `<2d`/`<3d` coordinate prefilter;
  * OPT-5: Vectorized 3D tendon section-clearance audit;
- Flagship Engineering Auto-Optimizers (Innovation Pillar 4a & 4c):
  * `optimize_bridge_section` in `cad_skill_core.civil.bridge_calc`;
  * `auto_size_hvac_hydraulics` in `cad_skill_core.hvac.models`.
"""

from __future__ import annotations

from collections import Counter
import copy
import dataclasses
import math
import os
from pathlib import Path
import struct
import time

import docx
import ezdxf
import pytest

from cad_skill_core.civil import bridge_advanced as ba
from cad_skill_core.civil import bridge_calc as bc
from cad_skill_core.civil import bridge_calc_book as bcb
from cad_skill_core.civil import bridge_checks as bchk
from cad_skill_core.civil import bridge_drawings as bd
from cad_skill_core.civil import bridge_fem_solver as bfs
from cad_skill_core.civil import bridge_tendon_and_support as bts
from cad_skill_core.civil import bridge_thesis_docx as btd
from cad_skill_core.civil.bridge_verify import verify_civil_dxf
from cad_skill_core.civil import pavement as pv
from cad_skill_core.civil import subgrade_and_retaining as sr
from cad_skill_core.hvac import auditor as ha
from cad_skill_core.hvac import models as hm
from cad_skill_core.hvac import tianzheng_proxy as tz
from cad_skill_core.process import checks as pc


def _exact_coulomb_wedge_ka(phi_deg: float, alpha_deg: float, delta_deg: float, beta_deg: float) -> tuple[float, float]:
    """First-principles Coulomb trial-wedge equilibrium for wall back `(B, 0) -> (B + H*tan(alpha), H)`."""
    phi, alpha, delta, beta = map(math.radians, (phi_deg, alpha_deg, delta_deg, beta_deg))
    best_ka = 0.0
    for k in range(1, 8999):
        rho = math.radians(k * 0.01)
        if rho <= beta + 1e-6 or rho >= (0.5 * math.pi - alpha) - 1e-6:
            continue
        x_int = (1.0 - math.tan(alpha) * math.tan(beta)) / (math.tan(rho) - math.tan(beta))
        y_int = x_int * math.tan(rho)
        area_norm = 0.5 * abs(math.tan(alpha) * y_int - 1.0 * x_int)
        det = math.cos(delta - alpha) * math.cos(rho - phi) + math.sin(delta - alpha) * math.sin(rho - phi)
        if det <= 1e-9:
            continue
        ka_val = 2.0 * area_norm * math.sin(rho - phi) / det
        if ka_val > best_ka:
            best_ka = ka_val
    return best_ka, delta_deg - alpha_deg


def test_wp8c_retaining_coulomb_mo_buoyancy_earthwork_and_pavement_nan(tmp_path: Path) -> None:
    # BUG-01 [P0]: Coulomb & Mononobe-Okabe wall-back `alpha` unified with polygon `x_tr = x_heel + h * tan(alpha)`
    ex_ka_pos, ex_inc_pos = _exact_coulomb_wedge_ka(34.0, +20.0, 17.0, 15.0)
    ex_ka_neg, ex_inc_neg = _exact_coulomb_wedge_ka(34.0, -20.0, 17.0, 15.0)
    got_pos = sr.compute_coulomb_active_earth_pressure(
        wall_height_m=5.0,
        backfill_phi_deg=34.0,
        wall_back_alpha_deg=+20.0,
        wall_friction_delta_deg=17.0,
        backfill_slope_beta_deg=15.0,
    )
    got_neg = sr.compute_coulomb_active_earth_pressure(
        wall_height_m=5.0,
        backfill_phi_deg=34.0,
        wall_back_alpha_deg=-20.0,
        wall_friction_delta_deg=17.0,
        backfill_slope_beta_deg=15.0,
    )
    assert got_pos["ka"] == pytest.approx(ex_ka_pos, rel=1e-3)
    assert got_pos["thrust_inclination_deg"] == pytest.approx(ex_inc_pos, abs=1e-3)
    assert got_neg["ka"] == pytest.approx(ex_ka_neg, rel=1e-3)
    assert got_neg["thrust_inclination_deg"] == pytest.approx(ex_inc_neg, abs=1e-3)
    assert got_pos["eay_soil_kn_m"] < 0.0
    assert got_neg["eay_soil_kn_m"] > 0.0

    # BUG-02 [P0]: Mononobe-Okabe seismic slope instability raises explicit ValueError (no 1e-6 clamp -> kae>2e6!)
    with pytest.raises(ValueError, match="SEISMIC_SLOPE_INSTABILITY"):
        sr.compute_coulomb_active_earth_pressure(
            wall_height_m=5.0,
            backfill_phi_deg=30.0,
            backfill_slope_beta_deg=15.0,
            wall_back_alpha_deg=20.0,
            seismic_kh=1.5,
        )

    # BUG-11 [P1]: Cantilever retaining wall heel backfill accounts for groundwater buoyancy
    rw_dry = sr.check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.5,
        base_width_m=3.5,
        toe_projection_m=0.8,
        heel_projection_m=1.8,
        base_slab_thick_m=0.5,
        water_table_height_m=0.0,
    )
    rw_sub = sr.check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.5,
        base_width_m=3.5,
        toe_projection_m=0.8,
        heel_projection_m=1.8,
        base_slab_thick_m=0.5,
        water_table_height_m=4.0,
    )
    assert rw_sub["loads_kn_per_m"]["heel_soil_weight_kn_m"] < rw_dry["loads_kn_per_m"]["heel_soil_weight_kn_m"] - 40.0

    # BUG-17a & BUG-17b [P2]: Pavement NaN/Inf thickness guard & earthwork average_end_area cut-to-fill split
    with pytest.raises(ValueError, match="NaN/Inf|有限正数"):
        pv.make_pavement_dxf(
            {"width_m": 12.0, "layers": [{"name": "AC-13", "thickness": float("nan")}]},
            tmp_path / "nan_pav",
        )
    ew_avg = sr.compute_subgrade_earthwork(
        [{"station": 0.0, "cut_area": 100.0, "fill_area": 0.0}, {"station": 20.0, "cut_area": 0.0, "fill_area": 100.0}],
        method="average_end_area",
    )
    assert ew_avg["total_cut_natural_m3"] == pytest.approx(500.0, abs=1e-3)
    assert ew_avg["total_fill_geom_m3"] == pytest.approx(500.0, abs=1e-3)


def test_wp8c_bridge_mechanics_fem_concrete_prestress_box_seismic_and_3d_tendon() -> None:
    # BUG-03 [P0]: Asymmetric [0, cap_l] column coords [2.0, 5.5] on 12m cap match centered [-4.0, -0.5]
    rep_base = bc.run_full_bridge_calculation()
    rep_0l = copy.deepcopy(rep_base)
    rep_0l["pier_cap_beam_1d"]["cap_length_m"] = 12.0
    rep_0l["pier_cap_beam_1d"]["column_positions_m"] = [2.0, 5.5]
    rep_centered = copy.deepcopy(rep_0l)
    rep_centered["pier_cap_beam_1d"]["column_positions_m"] = [-4.0, -0.5]
    fem_0l = bfs.solve_independent_frame_fem(rep_0l)
    fem_centered = bfs.solve_independent_frame_fem(rep_centered)
    assert fem_0l["metrics"]["cap_hogging_moment_uls_knm"] == pytest.approx(
        fem_centered["metrics"]["cap_hogging_moment_uls_knm"], rel=1e-6
    )

    # BUG-09 [P1]: Pier base axial force includes full column self-weight, shear factor, & gamma0 passthrough
    rep_g10 = bc.run_full_bridge_calculation({"superstructure": {"safety_factor_gamma0": 1.0}})
    fem_g10 = bfs.solve_independent_frame_fem(rep_g10)
    fem_g11 = bfs.solve_independent_frame_fem(rep_base)
    assert fem_g10["metrics"]["pier_column_axial_uls_kn"] == pytest.approx(
        fem_g11["metrics"]["pier_column_axial_uls_kn"] / 1.1, rel=1e-3
    )

    # BUG-04 [P1]: JTG 3362-2018 sigma_l6 single restraint denominator (no squared restraint under-prediction)
    ps25 = bc.compute_prestress_estimation_and_loss(
        m_sls_char_knm=3000.0,
        m_uls_knm=4500.0,
        beam_length_m=25.0,
        calc_span_m=24.04,
        n_tendons=4,
        strands_per_tendon=6,
    )
    assert ps25["loss_profile"][5]["sigma_l6_creep_shrink_mpa"] > 95.0

    # BUG-05 [P1]: Full JTG 3362 Table 3.1.3/3.1.4 concrete grades C30..C60 in CONCRETE_PROPS & ETA_THETA_PROPS
    for grade in ("C30", "C35", "C40", "C45", "C50", "C55", "C60"):
        assert grade in bchk.CONCRETE_PROPS
        assert grade in bchk.ETA_THETA_PROPS
    assert bchk.CONCRETE_PROPS["C55"]["fcd"] > bchk.CONCRETE_PROPS["C50"]["fcd"]
    assert bchk.CONCRETE_PROPS["C60"]["ec"] > bchk.CONCRETE_PROPS["C55"]["ec"]
    rep_c55 = bc.run_full_bridge_calculation({"girder_concrete_grade": "C55"})
    md_book = bcb.generate_bridge_calculation_book_markdown(rep_c55)
    assert "C55" in md_book

    # BUG-06 [P1]: Closed-cell uniform square box sectorial warping I_w == 0, Umansky mu, & 0.20*(L1+L2) support shear lag
    sq_box = ba.compute_box_girder_section(
        top_width_mm=1000.0,
        bottom_width_mm=1000.0,
        height_mm=1000.0,
        top_slab_thick_mm=100.0,
        bottom_slab_thick_mm=100.0,
        web_thick_mm=100.0,
        cantilever_width_mm=0.0,
        cantilever_tip_thick_mm=100.0,
        n_cells=1,
        span_m=30.0,
    )
    assert sq_box["warping_iw_mm6"] == pytest.approx(0.0, abs=1.0)
    sl_cont = ba.compute_box_girder_section(span_m=40.0, adjacent_span_m=40.0)
    assert sl_cont["shear_lag"]["equivalent_span_support_m"] == pytest.approx(0.20 * (40.0 + 40.0), abs=1e-3)

    # BUG-07 [P1]: Seismic E1/E2 C0-continuous yield moment at eta=1.0, monotonic ductility near crushing, single 1.20 shear
    area_c = math.pi * 0.7**2
    fc_a = 13.8 * 1000.0 * area_c
    pier_wt = 2.0 * area_c * 9.0 * 25.0
    s_60 = ba.check_bridge_seismic_e1_e2(tributary_superstructure_weight_kn=0.60 * fc_a * 2.0 - pier_wt)
    s_84 = ba.check_bridge_seismic_e1_e2(tributary_superstructure_weight_kn=0.84 * fc_a * 2.0 - pier_wt)
    s_999 = ba.check_bridge_seismic_e1_e2(tributary_superstructure_weight_kn=0.999 * fc_a * 2.0 - pier_wt)
    s_1001 = ba.check_bridge_seismic_e1_e2(tributary_superstructure_weight_kn=1.001 * fc_a * 2.0 - pier_wt)
    assert s_84["e2_check"]["allowable_ductility_mu"] <= s_60["e2_check"]["allowable_ductility_mu"] + 1e-6
    assert (
        abs(s_1001["e1_check"]["moment_yield_capacity_knm"] - s_999["e1_check"]["moment_yield_capacity_knm"])
        / s_999["e1_check"]["moment_yield_capacity_knm"]
        < 0.02
    )

    # BUG-08 [P1]: 3D tendon clearance margin negative (< 0) for open-air point below thickened flange wing
    margin_air, _hw_air = bts._section_signed_boundary_margin_mm(500.0, 1540.0, 400.0)
    assert margin_air < 0.0


def test_wp8c_custom_40m_4col_c55_suite_parity_and_zero_rereads(tmp_path: Path) -> None:
    # BUG-10 [P1]: Custom 3x40m / C55 / 4% / 4-col / 250mm web end-to-end drawing, hydrology, & thesis consistency
    custom_params = {
        "project_name": "清江大桥",
        "n_spans": 3,
        "standard_span_m": 40.0,
        "calc_span_m": 38.8,
        "beam_length_m": 39.96,
        "deck_width_m": 16.5,
        "clear_width_m": 15.5,
        "roadway_width_m": 15.0,
        "cross_slope_pct": 4.0,
        "girder_concrete_grade": "C55",
        "superstructure": {"load_grade": "highway-II", "safety_factor_gamma0": 1.0},
        "t_girder": {"height_mm": 2500.0, "web_thick_mm": 250.0, "end_web_thick_mm": 650.0, "bulb_width_mm": 650.0},
        "pier_cap_beam": {"n_columns": 4, "column_spacing_m": 4.2, "cap_length_m": 15.6, "pier_diameter_m": 1.5},
        "lateral": {"n_girders": 7, "girder_spacing_m": 2.35, "deck_width_m": 16.5},
    }
    rep_40 = bc.run_full_bridge_calculation(custom_params)
    assert rep_40["hydrology"]["total_bridge_length_m"] == pytest.approx(120.0, abs=1e-2)

    # Opt-O1b: Track `ezdxf.readfile` calls during full 22-sheet bridge generation -> must be 0!
    orig_readfile = ezdxf.readfile
    readfile_calls = [0]

    def _counted_readfile(*args, **kwargs):
        readfile_calls[0] += 1
        return orig_readfile(*args, **kwargs)

    ezdxf.readfile = _counted_readfile
    try:
        suite = bd.generate_full_bridge_drawing_set(
            custom_params,
            tmp_path / "custom_40m_suite",
            render_png=False,
            generate_figures=False,
            generate_thesis_docx=True,
        )
    finally:
        ezdxf.readfile = orig_readfile

    assert readfile_calls[0] == 0
    for sh in suite["sheets"]:
        if sh["drawing_no"].startswith("QL-"):
            v_res = verify_civil_dxf(
                sh["dxf_path"],
                expected_spec={"cross_slope_pct": 4.0, "girder_concrete_grade": "C55"},
            )
            assert v_res["status"] == "passed", (sh["drawing_no"], v_res["issues"])

    docx_path = Path(suite["graduation_thesis_docx_path"])
    doc_obj = docx.Document(str(docx_path))
    full_txt = "\n".join(p.text for p in doc_obj.paragraphs)
    assert "总长 120 m" in full_txt
    assert "C55" in full_txt
    assert "公路-II级" in full_txt
    assert "Highway-Class II" in full_txt
    assert "腹板厚 250 mm" in full_txt


def test_wp8c_hvac_tianzheng_and_process_fixes(tmp_path: Path) -> None:
    # BUG-12 [P1]: Envelope/return risers, dict-order independence, & 1-Pa dummy balancing valve rejection
    def _mk_riser(rid: str, diams: dict[str, str], loop_dp: float = 20.0, bal_dp: int = 0) -> hm.RiserGroupNode:
        return hm.RiserGroupNode(
            riser_id=rid,
            position_label="S1",
            room_range="101-501",
            side="south",
            bay_index=1,
            x_mm=1000.0,
            y_mm=1000.0,
            supply_offset_dx_mm=0.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2, 3, 4, 5),
            heat_load_w=25000,
            flow_kg_h=860,
            total_room_sections=50,
            diameters_by_segment=diams,
            sections_by_floor={"1F": 10, "2F": 10, "3F": 10, "4F": 10, "5F": 10},
            loop_dp_kpa=loop_dp,
            balancing_dp_pa=bal_dp,
        )

    def _mk_model(params: dict, risers: list, radiators: list | None = None) -> hm.HeatingNetworkModel:
        return hm.HeatingNetworkModel(
            schema="hvac-heating-network/v1",
            project_name="Test",
            organization="Org",
            advisors="A",
            design_standard="GB 50736-2012",
            building_grid={"x_axes": [], "y_axes": []},
            parameters=params,
            risers=risers,
            radiators=radiators or [],
        )

    m_env = _mk_model(
        {"system_type": "two-pipe"},
        [_mk_riser("L1", {"4F_to_5F": "DN25", "3F_to_4F": "DN25", "2F_to_3F": "DN20", "1F_to_2F": "DN15"})],
    )
    m_ret = _mk_model(
        {"system_type": "双管上供下回"},
        [_mk_riser("H1", {"4F_to_5F": "DN15", "3F_to_4F": "DN20", "2F_to_3F": "DN25", "1F_to_2F": "DN25"})],
    )
    m_comb = _mk_model(
        {"system_type": "双管上供下回"},
        [
            _mk_riser(
                "L1",
                {
                    "main_to_5F": "DN25",
                    "4F_to_5F": "DN25",
                    "3F_to_4F": "DN25",
                    "2F_to_3F": "DN20",
                    "1F_to_2F": "DN15",
                    "1F_to_main": "DN25",
                },
            )
        ],
    )
    m_imb_1pa = _mk_model(
        {"system_type": "双管上供下回"},
        [_mk_riser("L1", {"1F_to_2F": "DN25"}, 20.0, 0), _mk_riser("L2", {"1F_to_2F": "DN25"}, 15.2, 1)],
    )
    assert hm.check_model_hydraulic_limits(m_env) == []
    assert hm.check_model_hydraulic_limits(m_ret) == []
    assert hm.check_model_hydraulic_limits(m_comb) == []
    assert "HVAC_LOOP_HYDRAULIC_IMBALANCE" in {i["code"] for i in hm.check_model_hydraulic_limits(m_imb_1pa)}

    # BUG-13 [P1] + Opt-O1b: Per-riser Q= no FP, fullwidth colon total heat load FN caught, dynamic plan_6f, 1x readfile
    m_aud = _mk_model(
        {"total_heat_load_kw": 150.0, "system_type": "双管上供下回"},
        [],
        [
            hm.RadiatorGroupNode(
                node_id="R1", floor=1, room_id="101", room_name="101", riser_id="L1", model="GZ-4",
                total_sections=10, group_sections=(10,), x_mm=0, y_mm=0, z_floor_m=0,
            ),
            hm.RadiatorGroupNode(
                node_id="R6", floor=6, room_id="601", room_name="601", riser_id="L1", model="GZ-4",
                total_sections=12, group_sections=(12,), x_mm=0, y_mm=0, z_floor_m=15,
            ),
        ],
    )
    d_fp = ezdxf.new("R2010")
    d_fp.modelspace().add_text("设计总热负荷 Q=150.0 kW", dxfattribs={"height": 3.5, "layer": "HVAC-TEXT", "insert": (0, 0)})
    d_fp.modelspace().add_text("其中L1立管热负荷 Q=12.5 kW", dxfattribs={"height": 3.5, "layer": "HVAC-TEXT", "insert": (0, -10)})
    p_fp = tmp_path / "notes_fp.dxf"
    d_fp.saveas(p_fp)
    orig_rf = ezdxf.readfile
    rf_counter: Counter[str] = Counter()

    def _count_rf(p, *a, **kw):
        rf_counter[Path(p).name] += 1
        return orig_rf(p, *a, **kw)

    ezdxf.readfile = _count_rf
    try:
        rep_fp = ha.audit_hvac_drawing_set(m_aud, {"notes_schedule": p_fp}, expected_sheet_keys=["notes_schedule"])
    finally:
        ezdxf.readfile = orig_rf
    assert rf_counter["notes_fp.dxf"] == 1
    assert [i["code"] for i in rep_fp["issues"] if "HEAT_LOAD" in i["code"]] == []

    d_fn = ezdxf.new("R2010")
    d_fn.modelspace().add_text("采暖总热负荷：999.0 kW", dxfattribs={"height": 3.5, "layer": "HVAC-TEXT", "insert": (0, 0)})
    p_fn = tmp_path / "notes_fn.dxf"
    d_fn.saveas(p_fn)
    rep_fn = ha.audit_hvac_drawing_set(m_aud, {"notes_schedule": p_fn}, expected_sheet_keys=["notes_schedule"])
    assert "HVAC_CROSS_SHEET_HEAT_LOAD_MISMATCH" in {i["code"] for i in rep_fn["issues"]}

    d_6f = ezdxf.new("R2010")
    d_6f.modelspace().add_text("[601] 99片", dxfattribs={"height": 3.5, "layer": "HVAC-TEXT", "insert": (0, 0)})
    d_6f.modelspace().add_text("本层共布置散热器1组、合计99片", dxfattribs={"height": 3.5, "layer": "HVAC-TEXT", "insert": (0, -10)})
    p_6f = tmp_path / "plan_6f.dxf"
    d_6f.saveas(p_6f)
    rep_6f = ha.audit_hvac_drawing_set(m_aud, {"plan_6f": p_6f}, expected_sheet_keys=["plan_6f"])
    assert "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH" in {i["code"] for i in rep_6f["issues"]}

    # BUG-14 [P1]: Process jumper-vs-curved-wire collision & SPLINE/ELLIPSE crossing sampling
    d_jmp = ezdxf.new("R2010")
    d_jmp.modelspace().add_lwpolyline([(0, 0, 0, 0, 0), (8, 0, 0, 0, -1.0), (12, 0, 0, 0, 0), (20, 0, 0, 0, 0)], dxfattribs={"layer": "WIRE"})
    d_jmp.modelspace().add_lwpolyline([(6, -1, 0, 0, -0.4), (14, 1, 0, 0, 0)], dxfattribs={"layer": "WIRE"})
    prims = pc._extract_wire_primitives(d_jmp.modelspace(), pc.DEFAULT_CROSSING_IGNORE_LAYERS)
    jmp_arc = [p for p in prims if p.kind == "arc" and p.is_jumper_bridge][0]
    curv_arc = [p for p in prims if p.kind == "arc" and not p.is_jumper_bridge][0]
    assert len(pc._arc_arc_interior_crossings(jmp_arc, curv_arc, 1e-5)) == 2
    assert len(pc._arc_arc_interior_crossings(dataclasses.replace(jmp_arc, is_jumper_bridge=False), curv_arc, 1e-5)) == 2

    d_sp = ezdxf.new("R2010")
    d_sp.modelspace().add_spline([(0, 0), (10, 10), (20, 0)], dxfattribs={"layer": "WIRE"})
    d_sp.modelspace().add_line((10, -5), (10, 15), dxfattribs={"layer": "WIRE"})
    p_sp = tmp_path / "spline_wire.dxf"
    d_sp.saveas(p_sp)
    assert len(pc.build_check_markers(p_sp, journal={"domain": "electrical_sld", "stages": []})["markers"]) == 1

    d_el = ezdxf.new("R2010")
    d_el.modelspace().add_ellipse(
        center=(10, 0), major_axis=(10, 0), ratio=0.5, start_param=0.0, end_param=math.pi, dxfattribs={"layer": "WIRE"}
    )
    d_el.modelspace().add_line((10, -5), (10, 15), dxfattribs={"layer": "WIRE"})
    p_el = tmp_path / "ellipse_wire.dxf"
    d_el.saveas(p_el)
    assert len(pc.build_check_markers(p_el, journal={"domain": "electrical_sld", "stages": []})["markers"]) == 1

    # BUG-15 & BUG-16 [P2]: Tianzheng (0,0)/3D origin & clean decimal degrees; subdivided 2-bay radiator count
    bounds = (-1000.0, -1000.0, 20000.0, 20000.0)
    pt_pos0 = tz._scan_fallback_2d_point([struct.pack("<5d", 0.0, 0.0, 500.0, 500.0, 0.0)], bounds, max_col_dims=2)
    pt_3d = tz._scan_fallback_2d_point(
        [b"\x00" * 24 + struct.pack("<6d", 0.0, 0.0, 3600.0, 500.0, 500.0, 0.0)], bounds, max_col_dims=2
    )
    assert pt_pos0 is not None and pt_pos0[0] == (0.0, 0.0)
    assert pt_3d is not None and pt_3d[0] == (0.0, 0.0)
    assert tz._extract_binary_column_rotation_deg(struct.pack("<d", 0.48), 0) == pytest.approx(0.48, abs=1e-4)
    assert tz._extract_binary_column_rotation_deg(struct.pack("<d", 1.10), 0) == pytest.approx(1.10, abs=1e-4)

    rad_2bay = [
        (0, 0, 500, 0),
        (500, 0, 1000, 0),
        (0, 150, 500, 150),
        (500, 150, 1000, 150),
        (0, 0, 0, 150),
        (500, 0, 500, 150),
        (1000, 0, 1000, 150),
    ]
    assert ha._count_closed_line_radiator_boxes(rad_2bay) == 1


def test_wp8c_quantified_fem_tianzheng_and_tendon_performance_budgets() -> None:
    ci_mult = 5.0 if os.environ.get("GITHUB_ACTIONS") else 1.0
    # Opt-O7a: Batched 5-span (100-element, ~900 moving load cases) continuous beam FEM
    ba.solve_continuous_bridge_superstructure(spans_m=(30, 50, 50, 50, 30), elements_per_span=20)  # warm-up
    t0 = time.perf_counter()
    cont_res = ba.solve_continuous_bridge_superstructure(spans_m=(30, 50, 50, 50, 30), elements_per_span=20)
    dt_cont_ms = (time.perf_counter() - t0) * 1000.0
    assert cont_res["dead_reaction_equilibrium_error_kn"] < 1e-6
    assert dt_cont_ms < 25.0 * ci_mult, f"Expected batched 5-span FEM < 25 ms, got {dt_cont_ms:.2f} ms"

    # Opt-O7b: 90-DOF dense SPD pier solver via NumPy
    k90 = [[(10.0 if i == j else 0.01) for j in range(90)] for i in range(90)]
    f90 = [1.0] * 90
    bfs._solve_dense_spd(k90, f90)
    t0 = time.perf_counter()
    for _ in range(10):
        sol90 = bfs._solve_dense_spd(k90, f90)
    dt_pier_ms = ((time.perf_counter() - t0) / 10.0) * 1000.0
    assert len(sol90) == 90
    assert dt_pier_ms < 2.0 * ci_mult, f"Expected 90-DOF NumPy solve < 2.0 ms, got {dt_pier_ms:.3f} ms"

    # Opt-O9b: Vectorized Tianzheng binary fallback scan across 500 entities x 8 shifted buffers
    payloads = [
        b"\x11\x22\x33\x44" * 6 + struct.pack("<5d", float(i * 100), float(i * 200), 500.0, 500.0, 0.0) + b"\x00" * 192
        for i in range(500)
    ]
    shifted_list = [[p] * 8 for p in payloads]
    bounds = (-1000.0, -1000.0, 200000.0, 200000.0)
    t0 = time.perf_counter()
    decoded_pts = [tz._scan_fallback_2d_point(sh, bounds, max_col_dims=2) for sh in shifted_list]
    dt_tz_ms = (time.perf_counter() - t0) * 1000.0
    assert decoded_pts[0] is not None and decoded_pts[0][0] == (0.0, 0.0)
    assert decoded_pts[10] is not None and decoded_pts[10][0] == (1000.0, 2000.0)
    assert dt_tz_ms < 50.0 * ci_mult, f"Expected vectorized 500-entity Tianzheng scan < 50 ms, got {dt_tz_ms:.1f} ms"

    # OPT-5: Vectorized 3D tendon clearance audit across ~2,000 stations x 6 tendons
    t3d_40 = bts.build_bridge_tendon_3d_geometry(
        n_tendons=6,
        strands_per_tendon=9,
        beam_length_mm=39960.0,
        calc_span_mm=38800.0,
        girder_height_mm=2500.0,
        bulb_width_mm=600.0,
    )
    t0 = time.perf_counter()
    aud = bts.audit_tendon_3d_section_clearance(t3d_40, girder_height_mm=2500.0, bulb_width_mm=600.0, step_mm=20.0)
    dt_t3d_ms = (time.perf_counter() - t0) * 1000.0
    assert aud["station_count_checked"] >= 1990
    assert dt_t3d_ms < 20.0 * ci_mult, f"Expected vectorized 3D tendon audit < 20 ms, got {dt_t3d_ms:.2f} ms"


def test_wp8c_bridge_section_and_hvac_hydraulics_auto_optimizers() -> None:
    # Innovation Pillar 4a: Bridge section & prestress tendon auto-optimizer
    opt30 = bc.optimize_bridge_section(30.0, deck_width_m=12.0, n_girders=5)
    assert opt30["status"] == "passed"
    assert opt30["feasible_candidates_count"] >= 1
    best = opt30["optimal_design"]
    margins = opt30["compliance_margins"]
    assert margins["all_checks_passed"] is True
    assert margins["uls_flexure_ratio"] >= 1.0
    assert margins["uls_shear_ratio"] >= 1.0
    assert margins["sls_crack_reserve_mpa"] >= 0.0
    assert margins["sls_deflection_mm"] <= margins["allowable_deflection_mm"]
    assert opt30["cost_savings_vs_envelope"]["savings_pct"] > 0.0

    full_calc = bc.run_full_bridge_calculation(best["recommended_bridge_params"])
    assert full_calc["girder_checks"]["uls_flexure"]["passed"] is True
    assert full_calc["girder_checks"]["uls_shear"]["passed"] is True

    # Innovation Pillar 4c: Directed-graph HVAC economic DN sizer & balancing valve Kv/authority optimizer
    unbalanced_model = hm.HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="水力自动整定测试",
        organization="设计院",
        advisors="",
        design_standard="GB 50736-2012",
        parameters={"supply_temp_c": 75.0, "return_temp_c": 50.0, "return_arrangement": "direct", "story_height_m": 3.3},
        building_grid={"building_length_mm": 24000.0, "building_width_mm": 14000.0, "floors": {}},
        risers=[
            hm.RiserGroupNode(
                "L1", "1轴", "101~501", "north", 0, 6000.0, 13000.0, -150, 150, (1, 2, 3, 4, 5),
                29000, 1000, 50, {"1F": 10, "2F": 10, "3F": 10, "4F": 10, "5F": 10},
                {"5F_to_4F": "DN15", "4F_to_3F": "DN40", "3F_to_2F": "DN15", "2F_to_1F": "DN15"},
                14.0, 0,
            ),
            hm.RiserGroupNode(
                "L2", "2轴", "102~502", "north", 1, 12000.0, 13000.0, -150, 150, (1, 2, 3, 4, 5),
                29000, 1000, 50, {"1F": 10, "2F": 10, "3F": 10, "4F": 10, "5F": 10},
                {"5F_to_4F": "DN15", "4F_to_3F": "DN15", "3F_to_2F": "DN15", "2F_to_1F": "DN15"},
                22.0, 0,
            ),
            hm.RiserGroupNode(
                "L3", "3轴", "103~503", "south", 2, 20000.0, 1000.0, -150, 150, (1, 2, 3, 4, 5),
                43500, 1500, 75, {"1F": 15, "2F": 15, "3F": 15, "4F": 15, "5F": 15},
                {"5F_to_4F": "DN15", "4F_to_3F": "DN15", "3F_to_2F": "DN15", "2F_to_1F": "DN15"},
                34.0, 0,
            ),
        ],
        radiators=[
            hm.RadiatorGroupNode("R1", 1, "101", "室", "L1", "TZ", 10, (10,), 6000, 13000, 0.0, branch_dn="DN15"),
            hm.RadiatorGroupNode("R2", 1, "102", "室", "L2", "TZ", 10, (10,), 12000, 13000, 0.0, branch_dn="DN15"),
            hm.RadiatorGroupNode("R3", 1, "103", "室", "L3", "TZ", 15, (15,), 20000, 1000, 0.0, branch_dn="DN15"),
        ],
        pipe_segments=[
            hm.PipeSegmentEdge("g1", "supply_main", "DN20", (0, 7000, 16500), (6000, 7000, 16500), 12.0, 3500, from_node="THERMAL_ENTRANCE", to_node="MS0"),
            hm.PipeSegmentEdge("g2", "supply_main", "DN15", (6000, 7000, 16500), (12000, 7000, 16500), 18.0, 2500, from_node="MS0", to_node="MS1"),
            hm.PipeSegmentEdge("g3", "supply_main", "DN15", (12000, 7000, 16500), (20000, 7000, 16500), 25.0, 1500, from_node="MS1", to_node="MS2"),
            hm.PipeSegmentEdge("h1", "return_main", "DN20", (6000, 7000, -500), (0, 7000, -500), 12.0, 3500, from_node="MR0", to_node="THERMAL_ENTRANCE"),
            hm.PipeSegmentEdge("h2", "return_main", "DN15", (12000, 7000, -500), (6000, 7000, -500), 18.0, 2500, from_node="MR1", to_node="MR0"),
            hm.PipeSegmentEdge("h3", "return_main", "DN15", (20000, 7000, -500), (12000, 7000, -500), 25.0, 1500, from_node="MR2", to_node="MR1"),
            hm.PipeSegmentEdge("L1-S", "riser_supply", "DN15", (5850, 13000, 16500), (5850, 13000, 0), 16.5, 1000, from_node="MS0", to_node="L1_S"),
            hm.PipeSegmentEdge("L1-R", "riser_return", "DN15", (6150, 13000, 16500), (6150, 13000, -500), 17.0, 1000, from_node="L1_R", to_node="MR0"),
            hm.PipeSegmentEdge("L2-S", "riser_supply", "DN15", (11850, 13000, 16500), (11850, 13000, 0), 16.5, 1000, from_node="MS1", to_node="L2_S"),
            hm.PipeSegmentEdge("L2-R", "riser_return", "DN15", (12150, 13000, 16500), (12150, 13000, -500), 17.0, 1000, from_node="L2_R", to_node="MR1"),
            hm.PipeSegmentEdge("L3-S", "riser_supply", "DN15", (19850, 1000, 16500), (19850, 1000, 0), 16.5, 1500, from_node="MS2", to_node="L3_S"),
            hm.PipeSegmentEdge("L3-R", "riser_return", "DN15", (20150, 1000, 16500), (20150, 1000, -500), 17.0, 1500, from_node="L3_R", to_node="MR2"),
        ],
    )
    assert len(hm.check_model_hydraulic_limits(unbalanced_model)) >= 3

    opt_hvac = hm.auto_size_hvac_hydraulics(unbalanced_model)
    assert opt_hvac["status"] == "passed"
    assert opt_hvac["compliant"] is True
    assert opt_hvac["before_imbalance_pct"] > 50.0
    assert opt_hvac["after_imbalance_pct"] < 5.0
    assert opt_hvac["min_valve_authority"] >= 0.30
    assert opt_hvac["hydraulic_issues"] == []
    for sched in opt_hvac["riser_balancing_schedule"]:
        assert sched["valve_authority"] >= 0.30
        assert sched["kv_setting"] > 0.0
    assert hm.check_model_hydraulic_limits(opt_hvac["optimized_model"]) == []
