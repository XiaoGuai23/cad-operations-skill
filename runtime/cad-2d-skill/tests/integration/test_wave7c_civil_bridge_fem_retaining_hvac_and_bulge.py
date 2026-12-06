"""Wave 7C (Round 8 Red-Team Closeout) integration tests covering:
- R8-P0-4, R8-P1-25, R8-P2-11: Cantilever L/reverse-L retaining walls, `embedment_depth_mm`, groundwater buoyant `gamma'`,
  Mononobe-Okabe seismic pressure, heel surcharge bearing, plumb stem on tilted base, `H=6000` DXF dimension, & prismoidal zero-grade split;
- R8-P1-24: Pavement `width_m` + `width_unit="m"` unit conversion without 1000x double multiplication;
- R8-P0-7: Prestress `lf > L/2` fold-over trapezoid anchorage slip loss, `sigma_l4` elastic shortening, & dynamic `sigma_l6` creep/shrinkage;
- R8-P0-8: 3D tendon clearance soffit wing-air check, sloped bulb chamfer perpendicular cover, inter-duct clear spacing, & non-mutating idempotency;
- R8-P0-9, R8-P0-10, R8-P1-23: Seismic E1/E2 `n_columns>=1`, crushing axial load collapse, spiral hoop shear; continuous girder JTG `gamma_G=1.0`
  favorable dead load & `g2` impact factor; box girder sloped web soffit geometry + `shear_lag` + `warping_torsion`; partial/disjoint 3D tendon collision;
  T-girder custom web thicknesses, transfer ungrouted net stress, & JTG frequent SLS deflection;
- R8-P0-11: Bridge planar frame FEM arbitrary `n_columns=1` & `n_columns>=3`, signed sagging vs hogging cap moments, & frequent live deflection;
- R8-P0-12, R8-P1-22, UX-Opt-2a: `run_full_bridge_calculation` `n_columns=3` default spacing, connected seismic/continuous/BOQ params,
  customized `30m/3%/240mm/C40/Highway-II/3-col` drawing set + calc book + `verify_civil_dxf` parameter parity gate;
- R8-P1-26: Tianzheng axis-origin (`cx=0`/`cy=0`) & geodetic columns, plus radian (`7.5°/15°/22.5°..359°`) & degree oblique rotations;
- R8-P1-27, R8-P2-12: HVAC `DN025` rejection, `main_to_5F` & inverted riser taper, negative flow, `branch_dn` & loop imbalance checks,
  cross-sheet `片` & `kW` tamper detection, and 45°-rotated / nested / mixed radiator contour counting;
- R8-P1-28: Process CW `bulge < 0` smooth arc sampling, jumper over curved wire exemption, reflex `bulge=3.0` rejection,
  standalone `ARC` wire crossings, and 2D `POLYLINE` `extrusion=(0,0,-1)` WCS crossings.
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
import struct

import ezdxf
import pytest

from cad_skill_core.civil.bridge_advanced import (
    audit_3d_tendon_spatial_collision,
    check_bridge_seismic_e1_e2,
    compute_box_girder_section,
    solve_continuous_bridge_superstructure,
)
from cad_skill_core.civil.bridge_calc import (
    compute_prestress_estimation_and_loss,
    compute_superstructure_envelopes,
    compute_t_girder_section,
    run_full_bridge_calculation,
)
from cad_skill_core.civil.bridge_checks import check_t_girder_uls_sls
from cad_skill_core.civil.bridge_drawings import generate_full_bridge_drawing_set, verify_civil_dxf
from cad_skill_core.civil.bridge_fem_solver import solve_independent_frame_fem
from cad_skill_core.civil.bridge_tendon_and_support import (
    audit_tendon_3d_section_clearance,
    build_bridge_tendon_3d_geometry,
)
from cad_skill_core.civil.pavement import make_pavement_dxf
from cad_skill_core.civil.subgrade_and_retaining import (
    check_retaining_wall_stability,
    compute_subgrade_earthwork,
    draft_retaining_wall_section_dxf,
)
from cad_skill_core.hvac.auditor import _count_hvac_geometry_by_category, audit_hvac_drawing_set
from cad_skill_core.hvac.drafter import (
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
    generate_hvac_notes_and_schedule_sheet,
)
from cad_skill_core.hvac.models import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    _estimate_riser_segment_flows,
    evaluate_hvac_pipe_hydraulics,
    validate_heating_network_model,
)
from cad_skill_core.hvac.tianzheng_proxy import _decode_column_entity, _shift_bytes
from cad_skill_core.process.checks import _axis_segments, build_check_markers


def test_r8_p0_4_and_p1_25_and_p2_11_retaining_wall_and_earthwork(tmp_path: Path) -> None:
    # 1. L-shaped (toe=0) & Reverse-L (heel=0) cantilever walls never crash on zero-length edge
    r_l = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.5,
        base_width_m=3.6,
        toe_projection_m=0.0,
        heel_projection_m=3.0,
        base_slab_thick_m=0.5,
    )
    r_rev_l = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.5,
        base_width_m=2.6,
        toe_projection_m=2.0,
        heel_projection_m=0.0,
        base_slab_thick_m=0.5,
    )
    assert r_l["wall_type"] == "cantilever" and r_l["sliding_check"]["kc_factor"] > 1.3
    assert r_rev_l["wall_type"] == "cantilever" and r_rev_l["section_geometry"]["area_m2"] > 0

    # 2. embedment_depth_mm wired in dict & DXF paths
    p_dict = {
        "wall_height_m": 6.0,
        "top_width_m": 0.5,
        "base_width_m": 4.2,
        "toe_projection_m": 0.9,
        "heel_projection_m": 2.7,
        "base_slab_thick_m": 0.6,
        "passive_earth_pressure_coeff": 3.0,
        "embedment_depth_mm": 800.0,
    }
    r_from_dict = check_retaining_wall_stability(p_dict)
    r_from_kw = check_retaining_wall_stability(**p_dict)
    assert r_from_dict["sliding_check"]["kc_factor"] == pytest.approx(r_from_kw["sliding_check"]["kc_factor"], abs=1e-4)
    assert r_from_dict["sliding_check"]["kc_factor"] > 1.70

    # 3. Groundwater buoyant unit weight + Mononobe-Okabe seismic + cantilever heel surcharge
    r_dry = check_retaining_wall_stability(wall_height_m=5.0, top_width_m=0.8, base_width_m=2.6, groundwater_depth_m=None)
    r_wet = check_retaining_wall_stability(wall_height_m=5.0, top_width_m=0.8, base_width_m=2.6, groundwater_depth_m=0.0)
    assert r_wet["earth_pressure"]["ea_total_kn_m"] < r_dry["earth_pressure"]["ea_total_kn_m"]

    r_s0 = check_retaining_wall_stability(wall_height_m=5.0, top_width_m=0.8, base_width_m=2.6, seismic_kh=0.0)
    r_s2 = check_retaining_wall_stability(wall_height_m=5.0, top_width_m=0.8, base_width_m=2.6, seismic_kh=0.20)
    assert r_s2["earth_pressure"]["ea_total_kn_m"] > r_s0["earth_pressure"]["ea_total_kn_m"] * 1.35

    r_q0 = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.5,
        base_width_m=4.2,
        toe_projection_m=0.9,
        heel_projection_m=2.7,
        base_slab_thick_m=0.6,
        vehicle_surcharge_q=0.0,
    )
    r_q30 = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.5,
        base_width_m=4.2,
        toe_projection_m=0.9,
        heel_projection_m=2.7,
        base_slab_thick_m=0.6,
        vehicle_surcharge_q=30.0,
    )
    assert (
        r_q30["loads_kn_per_m"]["normal_base_service_kn_m"] - r_q0["loads_kn_per_m"]["normal_base_service_kn_m"]
        == pytest.approx(81.0, abs=0.2)
    )
    assert r_q30["bearing_check"]["p_max_kpa"] > r_q0["bearing_check"]["p_max_kpa"] + 30.0

    # 4. Cantilever DXF total height H=6000 & plumb stem on tilted base
    dxf_cant = tmp_path / "cantilever_h6000.dxf"
    draft_retaining_wall_section_dxf(
        {
            "wall_height_m": 6.0,
            "top_width_m": 0.5,
            "base_width_m": 4.2,
            "toe_projection_m": 0.9,
            "heel_projection_m": 2.7,
            "base_slab_thick_m": 0.6,
            "base_tilt_tan_alpha0": 0.15,
        },
        dxf_cant,
    )
    doc_c = ezdxf.readfile(dxf_cant)
    dim_meas = [round(float(d.get_measurement()), 1) for d in doc_c.modelspace().query("DIMENSION")]
    assert 6000.0 in dim_meas

    r_uni = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.6,
        base_width_m=4.2,
        toe_projection_m=0.9,
        heel_projection_m=2.7,
        base_slab_thick_m=0.6,
        base_tilt_tan_alpha0=0.20,
    )
    verts_uni = r_uni["section_geometry"]["vertices_m"]
    assert verts_uni[5][0] >= verts_uni[6][0] - 1e-6

    # 5. Subgrade prismoidal earthwork splits cut-to-fill zero-grade transition into two pyramid cones
    ew = compute_subgrade_earthwork(
        [{"station": 0.0, "cut_area": 20.0, "fill_area": 0.0}, {"station": 20.0, "cut_area": 0.0, "fill_area": 20.0}],
        method="prismoidal",
    )
    assert ew["total_cut_natural_m3"] == pytest.approx(200.0 / 3.0, abs=0.05)
    assert ew["total_fill_geom_m3"] == pytest.approx(200.0 / 3.0, abs=0.05)


def test_r8_p1_24_pavement_width_unit_meters(tmp_path: Path) -> None:
    pav_path = make_pavement_dxf(
        {
            "filename": "pavement_12m.dxf",
            "width_m": 12.0,
            "width_unit": "m",
            "layers": [{"name": "面层", "material": "AC-13", "thickness": 40, "unit": "mm"}],
        },
        tmp_path,
    )
    doc = ezdxf.readfile(pav_path)
    texts = [e.dxf.text for e in doc.modelspace().query("TEXT")] + [e.dxf.text for e in doc.modelspace().query("DIMENSION")]
    assert any("路面宽度12m" in t for t in texts)
    assert not any("12000m" in t for t in texts)


def test_r8_p0_7_prestress_fold_over_slip_elastic_shortening_and_dynamic_creep() -> None:
    ps_25 = compute_prestress_estimation_and_loss(
        beam_length_m=24.96,
        strands_per_tendon=6,
        n_tendons=3,
        anchorage_slip_mm=6.0,
    )
    mid_25 = ps_25["loss_profile"][5]
    assert mid_25["sigma_l2_anchorage_mpa"] == pytest.approx(18.03, abs=0.5)
    assert mid_25["sigma_l4_elastic_shortening_mpa"] > 0.0

    ps_16 = compute_prestress_estimation_and_loss(
        beam_length_m=15.96,
        strands_per_tendon=6,
        n_tendons=3,
        anchorage_slip_mm=6.0,
    )
    mid_16 = ps_16["loss_profile"][5]
    assert mid_16["sigma_l2_anchorage_mpa"] == pytest.approx(79.83, abs=0.5)

    ps_dry = compute_prestress_estimation_and_loss(
        beam_length_m=24.96,
        relative_humidity_pct=45.0,
        loading_age_days=7.0,
    )
    ps_humid = compute_prestress_estimation_and_loss(
        beam_length_m=24.96,
        relative_humidity_pct=85.0,
        loading_age_days=28.0,
    )
    l6_dry = ps_dry["loss_profile"][5]["sigma_l6_creep_shrink_mpa"]
    l6_humid = ps_humid["loss_profile"][5]["sigma_l6_creep_shrink_mpa"]
    assert l6_dry > l6_humid + 10.0


def test_r8_p0_8_tendon_3d_clearance_soffit_chamfer_spacing_and_idempotency() -> None:
    def _const_eval(y_val: float, z_val: float):
        return lambda _x_mm: (y_val, 0.0, z_val, 0.0)

    geom_adv = {
        "beam_length_mm": 24960.0,
        "calc_span_mm": 24000.0,
        "duct_diameter_mm": 70.0,
        "tendons": [
            {"tendon_id": "N_WING_AIR", "_eval_fn": _const_eval(1560.0, 600.0), "y_mid_mm": 1560.0, "y_end_mm": 1560.0, "z_mid_mm": 600.0, "z_end_mm": 600.0},
            {"tendon_id": "N_TAPER", "_eval_fn": _const_eval(200.0, 215.0), "y_mid_mm": 200.0, "y_end_mm": 200.0, "z_mid_mm": 215.0, "z_end_mm": 215.0},
            {"tendon_id": "N_DUP_A", "_eval_fn": _const_eval(120.0, 0.0), "y_mid_mm": 120.0, "y_end_mm": 120.0, "z_mid_mm": 0.0, "z_end_mm": 0.0},
            {"tendon_id": "N_DUP_B", "_eval_fn": _const_eval(120.0, 0.0), "y_mid_mm": 120.0, "y_end_mm": 120.0, "z_mid_mm": 0.0, "z_end_mm": 0.0},
        ],
    }
    audit = audit_tendon_3d_section_clearance(geom_adv)
    assert audit["passed"] is False
    by_id = {t["tendon_id"]: t for t in audit["per_tendon_summary"]}
    assert by_id["N_WING_AIR"]["min_duct_cover_mm"] == pytest.approx(-25.0, abs=0.5) and by_id["N_WING_AIR"]["passed"] is False
    assert by_id["N_TAPER"]["min_duct_cover_mm"] == pytest.approx(13.31, abs=0.5) and by_id["N_TAPER"]["passed"] is False
    assert by_id["N_DUP_A"]["passed"] is False and by_id["N_DUP_B"]["passed"] is False

    # Caller dict never mutated (`_eval_fn` preserved) & repeated calls are idempotent
    t3d = build_bridge_tendon_3d_geometry(n_tendons=3, strands_per_tendon=6, beam_length_mm=24960.0, calc_span_mm=24000.0)
    t3d["tendons"][0]["_eval_fn"] = lambda _x_mm: (40.0, 0.0, 0.0, 0.0)
    res1 = audit_tendon_3d_section_clearance(t3d)
    assert "_eval_fn" in t3d["tendons"][0]
    res2 = audit_tendon_3d_section_clearance(t3d)
    assert res1["passed"] is False and res2["passed"] is False
    assert res1["per_tendon_summary"][0]["min_duct_cover_mm"] == res2["per_tendon_summary"][0]["min_duct_cover_mm"]


def test_r8_p0_9_and_p0_10_and_p1_23_seismic_continuous_box_and_t_girder_checks() -> None:
    # 1. Seismic E1/E2: n_columns=0 raises ValueError; concrete crushing fails & collapses My
    with pytest.raises(ValueError, match="n_columns"):
        check_bridge_seismic_e1_e2(n_columns=0)

    s_ok = check_bridge_seismic_e1_e2(
        pier_clear_height_m=9.0,
        column_diameter_m=1.4,
        n_columns=2,
        tributary_superstructure_weight_kn=6800.0,
        pga_e1_g=0.05,
        pga_e2_g=0.10,
    )
    s_crush = check_bridge_seismic_e1_e2(
        pier_clear_height_m=9.0,
        column_diameter_m=1.4,
        n_columns=2,
        tributary_superstructure_weight_kn=50000.0,
        pga_e1_g=0.05,
        pga_e2_g=0.10,
    )
    assert s_ok["status"] == "passed"
    assert s_crush["status"] == "failed"
    assert s_crush["e1_check"]["moment_yield_capacity_knm"] < s_ok["e1_check"]["moment_yield_capacity_knm"]

    # 2. Continuous girder: JTG D60 Table 4.1.6 gamma_G=1.0 on favorable negative dead load + g2 in mu
    cont = solve_continuous_bridge_superstructure(
        spans_m=[18.0, 42.0, 18.0],
        construction_method="full_continuous",
        section_area_m2=5.5,
        section_ix_m4=3.2,
        superimposed_dead_kn_m=30.0,
    )
    idx_side = min(range(len(cont["stations_x_m"])), key=lambda i: abs(cont["stations_x_m"][i] - 9.0))
    m_d = cont["m_dead_knm"][idx_side]
    m_l_max = cont["m_live_max_kNm"][idx_side]
    assert m_d < 0.0
    expected_jtg_sag = 1.1 * (1.0 * m_d + 1.4 * m_l_max)
    assert cont["envelope_m_uls_sag_knm"][idx_side] == pytest.approx(expected_jtg_sag, abs=1.0)

    cont_g0 = solve_continuous_bridge_superstructure(spans_m=[30.0, 45.0, 30.0], section_area_m2=5.5, section_ix_m4=3.2, superimposed_dead_kn_m=0.0)
    cont_g80 = solve_continuous_bridge_superstructure(spans_m=[30.0, 45.0, 30.0], section_area_m2=5.5, section_ix_m4=3.2, superimposed_dead_kn_m=80.0)
    assert cont_g80["impact_factor_mu"] < cont_g0["impact_factor_mu"]

    # 3. Box girder sloped exterior web geometry + shear_lag + warping_torsion
    box = compute_box_girder_section(
        n_cells=1,
        height_mm=2000.0,
        top_width_mm=12000.0,
        bottom_width_mm=6000.0,
        cantilever_width_mm=2000.0,
        web_thick_mm=400.0,
        top_slab_thick_mm=250.0,
        bottom_slab_thick_mm=250.0,
    )
    void_v = box["void_polygons_mm"][0]
    outer_x_at_250 = 3000.0 + 250.0 * 0.5
    void_bot_x = max(v[0] for v in void_v if abs(v[1] - 250.0) < 1e-3)
    assert (outer_x_at_250 - void_bot_x) == pytest.approx(400.0 * math.hypot(1.0, 0.5), abs=0.2)
    assert "shear_lag" in box and "warping_torsion" in box

    # 4. 3D tendon spatial collision: partial-span & disjoint-span tendons never clamped across full bridge
    partial_res = audit_3d_tendon_spatial_collision(
        spans_m=[30.0, 30.0],
        girder_height_mm=2000.0,
        web_width_mm=450.0,
        tendons=[
            {
                "tendon_id": "T_NEG_PIER",
                "duct_diameter_mm": 90.0,
                "waypoints": [
                    {"x_m": 20.0, "y_mm": 1820.0, "z_mm": 0.0},
                    {"x_m": 25.0, "y_mm": 1850.0, "z_mm": 0.0},
                    {"x_m": 35.0, "y_mm": 1850.0, "z_mm": 0.0},
                    {"x_m": 40.0, "y_mm": 1820.0, "z_mm": 0.0},
                ],
            }
        ],
    )
    assert partial_res["status"] == "passed"
    assert partial_res["sampled_profiles"][0]["y_mm"][0] is None

    disjoint_res = audit_3d_tendon_spatial_collision(
        spans_m=[30.0, 30.0],
        girder_height_mm=2000.0,
        web_width_mm=450.0,
        tendons=[
            {
                "tendon_id": "T_LEFT",
                "duct_diameter_mm": 90.0,
                "waypoints": [{"x_m": 2.0, "y_mm": 200.0, "z_mm": 0.0}, {"x_m": 15.0, "y_mm": 180.0, "z_mm": 0.0}, {"x_m": 28.0, "y_mm": 200.0, "z_mm": 0.0}],
            },
            {
                "tendon_id": "T_RIGHT",
                "duct_diameter_mm": 90.0,
                "waypoints": [{"x_m": 32.0, "y_mm": 200.0, "z_mm": 0.0}, {"x_m": 45.0, "y_mm": 180.0, "z_mm": 0.0}, {"x_m": 58.0, "y_mm": 200.0, "z_mm": 0.0}],
            },
        ],
    )
    assert disjoint_res["status"] == "passed"
    assert disjoint_res["min_duct_clear_spacing_mm"] is None

    # 5. T-girder custom web thicknesses & JTG frequent SLS deflection
    sec_std = compute_t_girder_section(flange_width_mm=1700.0, height_mm=1700.0, web_thick_mm=200.0, end_web_thick_mm=600.0, bulb_width_mm=500.0)
    sec_cus = compute_t_girder_section(flange_width_mm=1700.0, height_mm=1700.0, web_thick_mm=280.0, end_web_thick_mm=450.0, bulb_width_mm=500.0)
    env = compute_superstructure_envelopes(
        calc_span_m=24.0,
        section_area_m2=sec_cus["mid_span_m"]["area_m2"],
        section_ix_m4=sec_cus["mid_span_m"]["ix_m4"],
    )
    ps = compute_prestress_estimation_and_loss(beam_length_m=24.96)
    chk_std = check_t_girder_uls_sls(section=sec_std, envelopes=env, prestress=ps, beam_length_m=24.96)
    chk_cus = check_t_girder_uls_sls(section=sec_cus, envelopes=env, prestress=ps, beam_length_m=24.96)
    assert chk_cus["uls_shear"]["vcs_kn"] > chk_std["uls_shear"]["vcs_kn"]
    assert chk_cus["uls_shear"]["size_upper_limit_kn"] > chk_std["uls_shear"]["size_upper_limit_kn"]
    assert chk_cus["sls_crack_and_stress"]["principal_tensile_mpa"] > chk_std["sls_crack_and_stress"]["principal_tensile_mpa"]
    assert chk_cus["sls_deflection"]["live_deflection_mm"] < 16.0


def test_r8_p0_11_bridge_fem_arbitrary_columns_signed_moments_and_sls_deflection() -> None:
    base_rep = run_full_bridge_calculation({"preset": "wenchang"})

    # 1. Single-column hammerhead pier (n_columns == 1)
    rep_1col = copy.deepcopy(base_rep)
    rep_1col["pier_cap_beam_1d"]["column_positions_m"] = [5.5]
    fem_1col = solve_independent_frame_fem(rep_1col)["metrics"]
    assert fem_1col["cap_sagging_moment_uls_knm"] == 0.0
    assert fem_1col["cap_hogging_moment_uls_knm"] > 3000.0

    # 2. 3-column vs 2-column pier frame
    rep_2col = copy.deepcopy(base_rep)
    rep_2col["pier_cap_beam_1d"]["cap_length_m"] = 12.0
    rep_2col["pier_cap_beam_1d"]["column_positions_m"] = [2.5, 9.5]
    rep_2col["pier_cap_beam_1d"]["girder_positions_m"] = [1.5, 4.0, 6.0, 8.0, 10.5]
    rep_2col["pier_reaction_summary"]["two_span_pier_uls_per_girder_kn"] = [1000.0] * 5

    rep_3col = copy.deepcopy(rep_2col)
    rep_3col["pier_cap_beam_1d"]["column_positions_m"] = [2.5, 6.0, 9.5]
    f2 = solve_independent_frame_fem(rep_2col)["metrics"]
    f3 = solve_independent_frame_fem(rep_3col)["metrics"]
    assert f3["cap_sagging_moment_uls_knm"] < 0.25 * f2["cap_sagging_moment_uls_knm"]
    assert f3["pier_column_axial_uls_kn"] < f2["pier_column_axial_uls_kn"]

    # 3. Pure overhang loads -> pure hogging, M_sag == 0.0
    rep_ov = copy.deepcopy(base_rep)
    rep_ov["pier_cap_beam_1d"]["cap_length_m"] = 14.0
    rep_ov["pier_cap_beam_1d"]["column_positions_m"] = [4.5, 9.5]
    rep_ov["pier_cap_beam_1d"]["girder_positions_m"] = [0.5, 13.5]
    rep_ov["pier_reaction_summary"]["two_span_pier_uls_per_girder_kn"] = [2000.0, 2000.0]
    fov = solve_independent_frame_fem(rep_ov)["metrics"]
    assert fov["cap_sagging_moment_uls_knm"] == 0.0
    assert fov["cap_hogging_moment_uls_knm"] > 5000.0

    # 4. SLS live deflection independent of impact_factor_mu
    rep_mu0 = copy.deepcopy(base_rep)
    rep_mu0["superstructure_envelopes"]["impact_factor_mu"] = 0.0
    rep_mu3 = copy.deepcopy(base_rep)
    rep_mu3["superstructure_envelopes"]["impact_factor_mu"] = 0.30
    d0 = solve_independent_frame_fem(rep_mu0)["metrics"]["girder_live_deflection_mm"]
    d3 = solve_independent_frame_fem(rep_mu3)["metrics"]["girder_live_deflection_mm"]
    assert d0 == pytest.approx(d3, abs=1e-4)


def test_r8_p0_12_and_p1_22_and_ux_opt_2a_full_bridge_wiring_custom_drawings_and_parity_gate(tmp_path: Path) -> None:
    # 1. Default column spacing works seamlessly for n_columns=3 on wenchang preset
    rep_3col_default = run_full_bridge_calculation({"preset": "wenchang", "cap_beam": {"n_columns": 3}})
    assert len(rep_3col_default["pier_cap_beam_1d"]["support_reactions"]) == 3

    # 2. Connected continuous/box/seismic/BOQ parameters in run_full_bridge_calculation
    full_custom = run_full_bridge_calculation(
        {
            "preset": "wenchang",
            "girder_type": "box_girder",
            "structural_system": "continuous",
            "continuous_spans_m": [30.0, 45.0, 30.0],
            "superstructure": {"load_grade": "highway-II", "safety_factor_gamma0": 1.0, "superimposed_dead_kn_m": 25.0},
            "girder_checks": {"concrete_grade": "C40"},
            "cap_beam": {"n_columns": 3, "cap_length_m": 12.0},
            "substructure": {"column_height_m": 14.0, "column_diameter_m": 1.8},
            "abutment": {"cap_width_m": 2.4, "cap_height_m": 1.8, "backwall_thick_m": 0.80, "backwall_height_m": 2.20},
            "pga_e2_g": 0.25,
        }
    )
    assert full_custom["continuous_superstructure"]["g2_dead_kn_m"] == pytest.approx(25.0, abs=1e-3)
    assert full_custom["seismic_e1_e2_check"]["fundamental_period_s"] != pytest.approx(1.052, abs=0.05)
    assert full_custom["bill_of_quantities"]["volume_breakdown"]["abut_cap_m3"] > 60.0

    # 2. Custom bridge drawing set + calculation book single-source-of-truth parity
    br_dir = tmp_path / "custom_30m_bridge"
    br_params = {
        "preset": "wenchang",
        "project_name": "自定义30m三柱桥测试",
        "standard_span_m": 30.0,
        "beam_length_m": 29.96,
        "calc_span_m": 29.0,
        "t_girder": {"height_mm": 2000.0, "web_thick_mm": 240.0},
        "cross_slope_pct": 3.0,
        "superstructure": {"load_grade": "highway-II", "safety_factor_gamma0": 1.0},
        "girder_checks": {"concrete_grade": "C40"},
        "cap_beam": {"n_columns": 3, "column_spacing_m": 3.2},
        "substructure": {"column_height_m": 12.0, "column_diameter_m": 1.6},
        "abutment": {"pile_length_m": 22.0, "cap_height_m": 1.8, "cap_width_m": 2.4},
    }
    res_set = generate_full_bridge_drawing_set(
        br_params, br_dir, render_png=False, generate_figures=False, generate_thesis_docx=False
    )
    assert all(s["verify_status"] == "passed" for s in res_set["sheets"])
    calc_book = (br_dir / "bridge_calculation_book.md").read_text(encoding="utf-8")
    assert not any(stale in calc_book for stale in ("C50混凝土", "公路-I级", "双柱墩"))

    # 3. UX-Opt-2a: Tampering cross-slope or concrete grade on DXF triggers verify_civil_dxf error
    pier_sheet = next(s for s in res_set["sheets"] if s["role_key"] == "pier_general")
    tampered_pier = tmp_path / "tampered_pier.dxf"
    doc_p = ezdxf.readfile(pier_sheet["dxf_path"])
    for ent in doc_p.modelspace().query("TEXT"):
        if "3%" in ent.dxf.text:
            ent.dxf.text = ent.dxf.text.replace("3%", "2%")
    doc_p.saveas(tampered_pier)
    v_rep = verify_civil_dxf(tampered_pier, expected_spec={"cross_slope_pct": 3.0})
    assert v_rep["status"] == "failed"
    assert any(i["code"] == "CROSS_SLOPE_LABEL_MISMATCH" for i in v_rep["issues"])


def test_r8_p1_26_tianzheng_axis_origin_columns_and_oblique_radians() -> None:
    bounds = (-1e6, -1e6, 1e6, 1e6)
    for name, cx, cy in [
        ("cx=0", 0.0, 4000.0),
        ("cy=0", 4000.0, 0.0),
        ("cx=cy=0", 0.0, 0.0),
        ("cx==width", 600.0, 4000.0),
        ("neg", -3500.0, -4200.0),
    ]:
        raw = b"\x00" * 24 + struct.pack("<2d2dd", cx, cy, 600.0, 800.0, math.pi / 4.0) + b"\x00" * 24
        col = _decode_column_entity(f"H_{name}", [_shift_bytes(raw, s) for s in range(8)], len(raw) * 8, bounds, [], None)
        assert col is not None
        assert (col.x, col.y) == pytest.approx((cx, cy), abs=1e-2)
        assert col.shape == "rect" and (col.width_mm, col.height_mm) == pytest.approx((600.0, 800.0), abs=1e-2)
        assert col.rotation_deg == pytest.approx(45.0, abs=0.05)

    for deg in (7.5, 15.0, 22.5, 30.0, 45.0, 60.0, 135.0, 225.0, 315.0, 345.0, 359.0):
        raw_r = b"\x00" * 24 + struct.pack("<2d2dd", 5000.0, 6000.0, 600.0, 800.0, math.radians(deg)) + b"\x00" * 24
        col_r = _decode_column_entity(f"HR_{deg}", [_shift_bytes(raw_r, s) for s in range(8)], len(raw_r) * 8, bounds, [], None)
        exp_norm = ((deg + 90.0) % 180.0) - 90.0
        if exp_norm <= -90.0 + 1e-9:
            exp_norm += 180.0
        assert col_r is not None and col_r.rotation_deg == pytest.approx(exp_norm, abs=0.05)


def test_r8_p1_27_and_p2_12_hvac_hydraulics_cross_sheet_tampering_and_radiator_contours(tmp_path: Path) -> None:
    # 1. Leading-zero DN025 rejected
    assert evaluate_hvac_pipe_hydraulics("DN025", 200.0) is None
    assert evaluate_hvac_pipe_hydraulics("dn25", 200.0) is not None

    # 2. Hydraulic validation catches top-fed supply taper, inverted DNs, negative flow, invalid branch/valve DN, & 70% imbalance
    bad_model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="水力异常测试",
        organization="院",
        advisors="",
        design_standard="GB 50736",
        parameters={"supply_temp_c": 75.0, "return_temp_c": 50.0, "return_arrangement": "direct"},
        building_grid={"building_length_mm": 18000.0, "building_width_mm": 14000.0, "floors": {}},
        risers=[
            RiserGroupNode(
                "L1", "1跨", "101~501", "north", 0, 6000.0, 13000.0, -150, 150, (1, 2, 3, 4, 5),
                29000, 1000, 50,
                {"1F": 10, "2F": 10, "3F": 10, "4F": 10, "5F": 10},
                {"main_to_5F": "DN40", "5F_to_4F": "DN15", "4F_to_3F": "DN25", "3F_to_2F": "DN25", "2F_to_1F": "DN25"},
                15.0, 0, balancing_valve_dn="INVALID_BAL_DN",
            ),
            RiserGroupNode(
                "L2", "2跨", "102~502", "south", 1, 12000.0, 1000.0, -150, 150, (1, 2, 3, 4, 5),
                29000, 1000, 50,
                {"1F": 10, "2F": 10, "3F": 10, "4F": 10, "5F": 10},
                {"5F_to_4F": "DN32", "4F_to_3F": "DN25", "3F_to_2F": "DN20", "2F_to_1F": "DN15"},
                50.0, 0,
            ),
        ],
        radiators=[
            RadiatorGroupNode("R1", 1, "101", "室", "L1", "TZ", 10, (10,), 6000, 13000, 0.0, branch_dn="Φ15_BAD"),
            RadiatorGroupNode("R2", 1, "102", "室", "L2", "TZ", 10, (10,), 12000, 1000, 0.0, branch_dn="DN15"),
        ],
        pipe_segments=[
            PipeSegmentEdge("g1", "supply_main", "DN50", (0, 7000, 15000), (6000, 7000, 15000), 6.0, 2000, from_node="THERMAL_ENTRANCE", to_node="MS0"),
            PipeSegmentEdge("g2", "supply_main", "DN15", (6000, 7000, 15000), (12000, 7000, 15000), 6.0, -5000, from_node="MS0", to_node="MS1"),
            PipeSegmentEdge("h1", "return_main", "DN50", (6000, 7000, -500), (0, 7000, -500), 6.0, 2000, from_node="MR0", to_node="THERMAL_ENTRANCE"),
            PipeSegmentEdge("h2", "return_main", "DN40", (12000, 7000, -500), (6000, 7000, -500), 6.0, 1000, from_node="MR1", to_node="MR0"),
            PipeSegmentEdge("L1-S", "riser_supply", "DN40", (5850, 13000, 15000), (5850, 13000, 0), 15.0, 1000, from_node="MS0", to_node="L1_S"),
            PipeSegmentEdge("L1-R", "riser_return", "DN40", (6150, 13000, 15000), (6150, 13000, -500), 15.0, 1000, from_node="L1_R", to_node="MR0"),
            PipeSegmentEdge("L2-S", "riser_supply", "DN40", (11850, 1000, 15000), (11850, 1000, 0), 15.0, 1000, from_node="MS1", to_node="L2_S"),
            PipeSegmentEdge("L2-R", "riser_return", "DN40", (12150, 1000, 15000), (12150, 1000, -500), 15.0, 1000, from_node="L2_R", to_node="MR1"),
            PipeSegmentEdge("BS1", "branch_supply", "DN15", (0, 0, 0), (1, 0, 0), 1.0, 200, from_node="L1_S", to_node="R1"),
            PipeSegmentEdge("BR1", "branch_return", "DN15", (1, 0, 0), (0, 0, 0), 1.0, 200, from_node="R1", to_node="L1_R"),
            PipeSegmentEdge("BS2", "branch_supply", "DN15", (0, 0, 0), (1, 0, 0), 1.0, 200, from_node="L2_S", to_node="R2"),
            PipeSegmentEdge("BR2", "branch_return", "DN15", (1, 0, 0), (0, 0, 0), 1.0, 200, from_node="R2", to_node="L2_R"),
        ],
    )
    l1_flows = dict((k, f) for k, _, f in _estimate_riser_segment_flows(bad_model, bad_model.risers[0]))
    assert l1_flows["main_to_5F"] == 1000.0 and l1_flows["5F_to_4F"] == 800.0
    val = validate_heating_network_model(bad_model)
    codes = {i["code"] for i in val["issues"]}
    assert {
        "INVALID_PIPE_DIAMETER_FORMAT",
        "HVAC_HYDRAULIC_LIMIT_EXCEEDED",
        "NEGATIVE_OR_INVALID_PIPE_FLOW",
        "RISER_DIAMETER_TAPER_INVERSION",
        "HVAC_LOOP_HYDRAULIC_IMBALANCE",
    }.issubset(codes)

    # 3. R8-P2-12: Rotated 4-LINE, nested LWPOLYLINE, and mixed LWPOLYLINE + 4-LINE radiator contour counting
    doc_rot = ezdxf.new("R2010")
    doc_rot.layers.add("HVAC-RADIATOR")
    ca, sa = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
    pts_rot = [(1000 + x * ca - y * sa, 1000 + x * sa + y * ca) for x, y in [(0, 0), (800, 0), (800, 160), (0, 160)]]
    for p1, p2 in zip(pts_rot, pts_rot[1:] + pts_rot[:1]):
        doc_rot.modelspace().add_line(p1, p2, dxfattribs={"layer": "HVAC-RADIATOR"})
    assert _count_hvac_geometry_by_category(doc_rot)["radiators"] == 1

    doc_nest = ezdxf.new("R2010")
    doc_nest.layers.add("HVAC-RADIATOR")
    doc_nest.modelspace().add_lwpolyline([(0, 0), (800, 0), (800, 160), (0, 160)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
    doc_nest.modelspace().add_lwpolyline([(20, 20), (780, 20), (780, 140), (20, 140)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
    assert _count_hvac_geometry_by_category(doc_nest)["radiators"] == 1

    doc_mix = ezdxf.new("R2010")
    doc_mix.layers.add("HVAC-RADIATOR")
    doc_mix.modelspace().add_lwpolyline([(0, 0), (800, 0), (800, 160), (0, 160)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
    for a, b in [((2000, 0), (2800, 0)), ((2800, 0), (2800, 160)), ((2800, 160), (2000, 160)), ((2000, 160), (2000, 0))]:
        doc_mix.modelspace().add_line(a, b, dxfattribs={"layer": "HVAC-RADIATOR"})
    assert _count_hvac_geometry_by_category(doc_mix)["radiators"] == 2

    # 4. Cross-sheet radiator section count (16片 -> 2片) and heat load (26 -> 999kW) tamper detection
    arch_dxf = tmp_path / "arch.dxf"
    adoc = ezdxf.new("R2010")
    adoc.layers.add("WALL")
    adoc.modelspace().add_lwpolyline([(0, 0), (18000, 0), (18000, 14000), (0, 14000)], close=True, dxfattribs={"layer": "WALL"})
    adoc.saveas(arch_dxf)

    rads_clean = []
    segs_clean = [
        PipeSegmentEdge("g1", "supply_main", "DN40", (0, 7000, 9500), (6000, 7000, 9500), 6.0, 900, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN32", (6000, 7000, 9500), (12000, 7000, 9500), 6.0, 450, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h1", "return_main", "DN40", (6000, 7000, -500), (0, 7000, -500), 6.0, 900, from_node="MR0", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("h2", "return_main", "DN32", (12000, 7000, -500), (6000, 7000, -500), 6.0, 450, from_node="MR1", to_node="MR0"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN25", (5850, 13000, 9500), (5850, 13000, 0), 10.0, 450, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN25", (6150, 13000, 9500), (6150, 13000, -500), 10.0, 450, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN25", (11850, 1000, 9500), (11850, 1000, 0), 10.0, 450, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN25", (12150, 1000, 9500), (12150, 1000, -500), 10.0, 450, from_node="L2_R", to_node="MR1"),
    ]
    for fl in (1, 2, 3):
        r1 = RadiatorGroupNode(f"R1_{fl}", fl, f"{fl}01", "办公室", "L1", "TZ4-6-5", 16, (16,), 6000, 13000, (fl - 1) * 3.3, branch_dn="DN15")
        r2 = RadiatorGroupNode(f"R2_{fl}", fl, f"{fl}02", "办公室", "L2", "TZ4-6-5", 16, (16,), 12000, 1000, (fl - 1) * 3.3, branch_dn="DN15")
        rads_clean.extend([r1, r2])
        segs_clean.extend(
            [
                PipeSegmentEdge(f"BS1_{fl}", "branch_supply", "DN15", (5850, 13000, (fl - 1) * 3300), (6000, 13000, (fl - 1) * 3300), 1.0, 150, from_node="L1_S", to_node=r1.node_id),
                PipeSegmentEdge(f"BR1_{fl}", "branch_return", "DN15", (6000, 13000, (fl - 1) * 3300), (6150, 13000, (fl - 1) * 3300), 1.0, 150, from_node=r1.node_id, to_node="L1_R"),
                PipeSegmentEdge(f"BS2_{fl}", "branch_supply", "DN15", (11850, 1000, (fl - 1) * 3300), (12000, 1000, (fl - 1) * 3300), 1.0, 150, from_node="L2_S", to_node=r2.node_id),
                PipeSegmentEdge(f"BR2_{fl}", "branch_return", "DN15", (12000, 1000, (fl - 1) * 3300), (12150, 1000, (fl - 1) * 3300), 1.0, 150, from_node=r2.node_id, to_node="L2_R"),
            ]
        )
    fl_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -5000.0, 30000.0, 22000.0],
        "building_origin_mm": [0.0, 0.0],
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
        "x_axis_labels": ["1", "2", "3", "4"],
        "y_axes_mm": [0.0, 5800.0, 8200.0, 14000.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    clean_model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="一致性测试",
        organization="院",
        advisors="",
        design_standard="GB 50736",
        parameters={"supply_temp_c": 75.0, "return_temp_c": 50.0, "return_arrangement": "direct", "total_heat_load_kw": 26.0, "design_flow_kg_h": 900, "story_height_m": 3.3},
        building_grid={"building_length_mm": 18000.0, "building_width_mm": 14000.0, "floors": {"1F": fl_cfg, "2F": fl_cfg, "3F": fl_cfg}},
        risers=[
            RiserGroupNode("L1", "1跨", "101~301", "north", 0, 6000.0, 13000.0, -150, 150, (1, 2, 3), 13000, 450, 48, {"1F": 16, "2F": 16, "3F": 16}, {"3F_to_2F": "DN20", "2F_to_1F": "DN25", "1F_to_main": "DN25"}, 18.0, 0),
            RiserGroupNode("L2", "2跨", "102~302", "south", 1, 12000.0, 1000.0, -150, 150, (1, 2, 3), 13000, 450, 48, {"1F": 16, "2F": 16, "3F": 16}, {"3F_to_2F": "DN20", "2F_to_1F": "DN25", "1F_to_main": "DN25"}, 20.0, 0),
        ],
        radiators=rads_clean,
        pipe_segments=segs_clean,
    )
    sheets = {
        "plan_1f": tmp_path / "plan_1f.dxf",
        "plan_2_4f": tmp_path / "plan_2_4f.dxf",
        "plan_5f": tmp_path / "plan_5f.dxf",
        "axonometric": tmp_path / "axonometric.dxf",
        "notes_schedule": tmp_path / "notes_schedule.dxf",
    }
    generate_hvac_floor_plan_sheet(clean_model, arch_dxf, sheets["plan_1f"], plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="一层平面")
    generate_hvac_floor_plan_sheet(clean_model, arch_dxf, sheets["plan_2_4f"], plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="二层平面")
    generate_hvac_floor_plan_sheet(clean_model, arch_dxf, sheets["plan_5f"], plan_mode="top_5f", drawing_no="暖施-03", sheet_title="三层平面")
    generate_hvac_axonometric_sheet(clean_model, sheets["axonometric"], drawing_no="暖施-04")
    generate_hvac_notes_and_schedule_sheet(clean_model, sheets["notes_schedule"], drawing_no="暖施-05")

    audit_clean = audit_hvac_drawing_set(clean_model, sheets)
    assert audit_clean["overall_passed"] is True, audit_clean["issues"]

    for tp in (sheets["plan_2_4f"], sheets["axonometric"]):
        td = ezdxf.readfile(tp)
        for ent in td.modelspace().query("TEXT"):
            if "16片" in ent.dxf.text:
                ent.dxf.text = ent.dxf.text.replace("16片", "2片")
        td.saveas(tp)
    tds = ezdxf.readfile(sheets["notes_schedule"])
    for ent in tds.modelspace().query("TEXT"):
        if "26" in ent.dxf.text:
            ent.dxf.text = ent.dxf.text.replace("26", "999")
    tds.saveas(sheets["notes_schedule"])

    audit_tampered = audit_hvac_drawing_set(clean_model, sheets)
    assert audit_tampered["overall_passed"] is False
    tamper_codes = {i["code"] for i in audit_tampered["issues"]}
    assert "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH" in tamper_codes
    assert "HVAC_CROSS_SHEET_HEAT_LOAD_MISMATCH" in tamper_codes


def test_r8_p1_28_process_cw_bulge_curved_jumper_reflex_arc_and_ocs_polyline(tmp_path: Path) -> None:
    # 1. CW bulge=-1.0 smooth segment sampling (no 39.85mm diameter jump)
    doc_cw = ezdxf.new("R2010")
    doc_cw.modelspace().add_lwpolyline([(10.0, 30.0, -1.0), (50.0, 30.0, 0.0)], format="xyb", dxfattribs={"layer": "WIRE"})
    segs_cw = _axis_segments(doc_cw.modelspace(), frozenset())
    assert max(math.hypot(s[4] - s[2], s[5] - s[3]) for s in segs_cw) < 5.0

    # 2. Jumper hopping cleanly over a curved R=100 arc wire -> 0 crossing markers
    p_aa = tmp_path / "jumper_over_arc.dxf"
    doc_aa = ezdxf.new("R2010")
    doc_aa.modelspace().add_lwpolyline([(130.0, -70.0, -1.0), (130.0, 130.0, 0.0)], format="xyb", dxfattribs={"layer": "WIRE"})
    doc_aa.modelspace().add_lwpolyline(
        [(10.0, 30.0, 0.0), (28.0, 30.0, -1.0), (32.0, 30.0, 0.0), (50.0, 30.0, 0.0)],
        format="xyb",
        dxfattribs={"layer": "WIRE"},
    )
    doc_aa.saveas(p_aa)
    assert build_check_markers(p_aa, {"domain": "electrical"})["markers"] == []

    # 3. Reflex bulge=3.0 (>180 deg) NOT upgraded to jumper -> crossing detected
    p_ref = tmp_path / "reflex_bulge.dxf"
    doc_ref = ezdxf.new("R2010")
    doc_ref.modelspace().add_line((10.0, 30.0), (28.0, 30.0), dxfattribs={"layer": "WIRE"})
    doc_ref.modelspace().add_line((32.0, 30.0), (50.0, 30.0), dxfattribs={"layer": "WIRE"})
    doc_ref.modelspace().add_lwpolyline([(28.0, 30.0, 3.0), (32.0, 30.0, 0.0)], format="xyb", dxfattribs={"layer": "WIRE"})
    doc_ref.modelspace().add_line((30.0, 10.0), (30.0, 50.0), dxfattribs={"layer": "WIRE"})
    doc_ref.saveas(p_ref)
    assert [m["kind"] for m in build_check_markers(p_ref, {"domain": "electrical"})["markers"]] == ["crossing_without_junction"]

    # 4. Standalone ARC wire crossing LINE at (30, 50)
    p_arc = tmp_path / "standalone_arc.dxf"
    doc_arc = ezdxf.new("R2010")
    doc_arc.modelspace().add_arc(center=(30.0, 30.0), radius=20.0, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "WIRE"})
    doc_arc.modelspace().add_line((30.0, 40.0), (30.0, 60.0), dxfattribs={"layer": "WIRE"})
    doc_arc.saveas(p_arc)
    assert [m["kind"] for m in build_check_markers(p_arc, {"domain": "electrical"})["markers"]] == ["crossing_without_junction"]

    # 5. 2D POLYLINE with extrusion=(0, 0, -1) transformed to WCS
    p_p2n = tmp_path / "poly2d_ocs_neg.dxf"
    doc_p2n = ezdxf.new("R2010")
    pl2n = doc_p2n.modelspace().add_polyline2d([(-50.0, 30.0), (-10.0, 30.0)], dxfattribs={"layer": "WIRE", "extrusion": (0.0, 0.0, -1.0)})
    list(pl2n.vertices)[0].dxf.bulge = 1.0
    doc_p2n.modelspace().add_line((30.0, 0.0), (30.0, 60.0), dxfattribs={"layer": "WIRE"})
    doc_p2n.saveas(p_p2n)
    assert [m["kind"] for m in build_check_markers(p_p2n, {"domain": "electrical"})["markers"]] == ["crossing_without_junction"]
