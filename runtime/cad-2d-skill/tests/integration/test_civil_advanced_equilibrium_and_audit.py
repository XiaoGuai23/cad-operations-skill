"""Analytical-solution equilibrium, multi-cell Bredt torsion, curved/skew stakeout, 3D tendon & retaining audits."""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.civil import (
    CIVIL_DRAWING_TYPES,
    audit_3d_tendon_spatial_collision,
    check_pile_bent_abutment,
    check_retaining_wall_stability,
    check_t_girder_uls_sls,
    compute_box_girder_section,
    compute_coulomb_active_earth_pressure,
    compute_curved_skew_bridge_layout,
    compute_prestress_estimation_and_loss,
    compute_subgrade_earthwork,
    compute_superstructure_envelopes,
    compute_t_girder_section,
    generate_civil_bridge_dxf,
    run_full_bridge_calculation,
    solve_continuous_bridge_superstructure,
    verify_civil_dxf,
)
from cad_skill_core.civil.pavement import make_pavement_dxf


def test_continuous_beam_3x30m_clapeyron_analytical_solution() -> None:
    """Verify 3x30m equal-span continuous beam matches Clapeyron three-moment analytical solution."""
    for ne in (10, 8, 6):
        res = solve_continuous_bridge_superstructure(
            spans_m=(30.0, 30.0, 30.0),
            construction_method="full_continuous",
            section_area_m2=1.20,
            section_ix_m4=0.50,
            concrete_unit_weight_kn_m3=25.0,
            superimposed_dead_kn_m=10.0,
            m_cq=0.0,
            m_oq=0.0,
            safety_factor_gamma0=1.0,
            elements_per_span=ne,
        )
        L = 30.0
        q = res["g1_dead_kn_m"] + res["g2_dead_kn_m"]  # 30.0 + 10.0 = 40.0 kN/m
        assert math.isclose(q, 40.0, rel_tol=1e-9)

        # 1. End pinned/roller supports must have strictly zero moment (|M| < 1e-6)
        assert abs(res["m_dead_knm"][0]) < 1e-6
        assert abs(res["m_dead_knm"][-1]) < 1e-6
        assert abs(res["envelope_m_uls_sag_knm"][0]) < 1e-6
        assert abs(res["envelope_m_uls_hog_knm"][0]) < 1e-6
        assert abs(res["envelope_m_uls_sag_knm"][-1]) < 1e-6
        assert abs(res["envelope_m_uls_hog_knm"][-1]) < 1e-6

        # 2. Interior pier hogging moment vs Clapeyron exact M_B = -0.100 * q * L^2 (< 0.5% rel error)
        m_pier_exact = -0.100 * q * L * L
        for sup_idx in (1, 2):
            m_pier_fem = res["support_envelopes"][sup_idx]["moment_dead_knm"]
            assert math.isclose(m_pier_fem, m_pier_exact, rel_tol=1e-4)

        # 3. Side-span max positive sagging moment vs exact +0.080 * q * L^2 (at x = 0.4 * L)
        m_side_exact = +0.080 * q * L * L
        assert math.isclose(res["span_summaries"][0]["max_sagging_dead_knm"], m_side_exact, rel_tol=1e-4)
        assert math.isclose(res["span_summaries"][2]["max_sagging_dead_knm"], m_side_exact, rel_tol=1e-4)
        # Even raw nodal array on 8 or 10 elements per span stays well within < 0.5% of +0.080 * q * L^2
        if ne >= 8:
            nodal_side_max = max(res["m_dead_knm"][: ne + 1])
            assert abs(nodal_side_max - m_side_exact) / m_side_exact < 0.005

        # 4. Center-span mid-span sagging moment vs exact +0.025 * q * L^2
        m_mid_exact = +0.025 * q * L * L
        assert math.isclose(res["span_summaries"][1]["max_sagging_dead_knm"], m_mid_exact, rel_tol=1e-4)

        # 5. Upward-positive support reactions vs exact [0.4, 1.1, 1.1, 0.4] * q * L
        expected_r = [0.4 * q * L, 1.1 * q * L, 1.1 * q * L, 0.4 * q * L]
        for r_got, r_exp in zip(res["reactions_dead_kn"], expected_r):
            assert r_got > 0.0
            assert math.isclose(r_got, r_exp, rel_tol=1e-6)


def test_continuous_beam_unequal_30_50_30_equilibrium_continuity_and_live_patterns() -> None:
    """Verify unequal 30+50+30m vertical reaction equilibrium, pier moment continuity, and live envelopes."""
    spans = (30.0, 50.0, 30.0)
    total_l = sum(spans)

    # Analytical Clapeyron solution for symmetric 3-span (L1, L2, L1) under uniform load q:
    # M_B = -q * (L1^3 + L2^3) / (4 * (2*L1 + 3*L2))
    L1, L2 = 30.0, 50.0

    for method in ("full_continuous", "precast_then_continuous", "simply_supported_to_continuous"):
        res = solve_continuous_bridge_superstructure(
            spans_m=spans,
            construction_method=method,  # type: ignore[arg-type]
            section_area_m2=1.15,
            section_ix_m4=0.48,
            concrete_unit_weight_kn_m3=26.0,
            superimposed_dead_kn_m=14.0,
        )
        g1 = res["g1_dead_kn_m"]
        g2 = res["g2_dead_kn_m"]
        total_dead = (g1 + g2) * total_l

        # All dead reactions are upward positive and sum strictly to total dead load (< 1e-4)
        assert all(r > 0.0 for r in res["reactions_g1_kn"])
        assert all(r > 0.0 for r in res["reactions_g2_kn"])
        assert all(r > 0.0 for r in res["reactions_dead_kn"])
        assert abs(sum(res["reactions_g1_kn"]) - g1 * total_l) < 1e-4
        assert abs(sum(res["reactions_g2_kn"]) - g2 * total_l) < 1e-4
        assert abs(sum(res["reactions_dead_kn"]) - total_dead) < 1e-4

        # Stage-2 superimposed dead load g2 must have zero moment at end pins and exact Clapeyron M_B at piers
        assert abs(res["m_g2_knm"][0]) < 1e-6
        assert abs(res["m_g2_knm"][-1]) < 1e-6
        mb_g2_exact = -g2 * (L1**3 + L2**3) / (4.0 * (2.0 * L1 + 3.0 * L2))
        assert math.isclose(res["support_envelopes"][1]["moment_g2_knm"], mb_g2_exact, rel_tol=1e-5)
        assert math.isclose(res["support_envelopes"][2]["moment_g2_knm"], mb_g2_exact, rel_tol=1e-5)

        # Nodal moment continuity across interior piers (zero jump between 30m side span and 50m main span)
        assert res["max_nodal_moment_discontinuity_knm"] < 1e-6
        for sup in res["support_envelopes"][1:-1]:
            assert abs(sup["moment_left_dead_knm"] - sup["moment_right_dead_knm"]) < 1e-6

        if method == "full_continuous":
            q_tot = g1 + g2
            mb_tot_exact = -q_tot * (L1**3 + L2**3) / (4.0 * (2.0 * L1 + 3.0 * L2))
            r0_exact = 0.5 * q_tot * L1 + mb_tot_exact / L1
            r1_exact = (0.5 * q_tot * L1 - mb_tot_exact / L1) + 0.5 * q_tot * L2
            assert math.isclose(res["support_envelopes"][1]["moment_dead_knm"], mb_tot_exact, rel_tol=1e-5)
            assert math.isclose(res["reactions_dead_kn"][0], r0_exact, rel_tol=1e-5)
            assert math.isclose(res["reactions_dead_kn"][1], r1_exact, rel_tol=1e-5)
        else:
            # In two-stage construction, stage-1 precast self-weight produces zero pier moment
            assert abs(res["support_envelopes"][1]["moment_g1_knm"]) < 1e-8
            assert abs(res["support_envelopes"][2]["moment_g1_knm"]) < 1e-8

        # Live-load pattern envelope checks (m_live_max_kNm, m_live_min_kNm, v_live_max_kN)
        m_pos = res["m_live_max_kNm"]
        m_neg = res["m_live_min_kNm"]
        v_max = res["v_live_max_kN"]
        assert abs(m_pos[0]) < 1e-6 and abs(m_pos[-1]) < 1e-6
        assert abs(m_neg[0]) < 1e-6 and abs(m_neg[-1]) < 1e-6
        assert all(v >= -1e-9 for v in m_pos)
        assert all(v <= 1e-9 for v in m_neg)
        # Unloaded side-span mid-span experiences negative live moment when 50m main span is loaded!
        ne = res["elements_per_span"]
        assert m_neg[ne // 2] < -50.0
        # Interior piers experience both negative hogging (adjacent two-span load) and positive sagging (remote span load)
        assert m_neg[ne] < -500.0
        assert m_pos[ne] > 10.0
        assert all(v > 0.0 for v in v_max)
        assert all(r > 0.0 for r in res["reactions_live_max_kn"])


def test_box_girder_multicell_bredt_torsion_1_to_6_cells() -> None:
    """Verify exact n_cells x n_cells Bredt closed-cell torsion [S]{q_bar}=2{A_cell} + open flange 1/3*sum(b*t^3)."""
    # 1. Analytical 3-cell unit-thickness ratio benchmark:
    # Rectangular box without cantilevers: midline width B_m = 3000 mm, midline height H_m = 1000 mm, uniform t = 100 mm
    # => bottom_width = top_width = 3100 mm, height = 1100 mm, all slabs & webs = 100 mm, cantilevers = 0.
    # Each of the 3 cells has midline 1000 x 1000 mm (A_i = 1e6 mm2), ds/t = 10 on each side:
    # [S] = [[40, -10, 0], [-10, 40, -10], [0, -10, 40]], 2*A = [2e6, 2e6, 2e6]
    # Exact solution: q_bar = [5/7, 6/7, 5/7] * 1e5 mm => Jt = 2 * sum(A_i * q_bar_i) = (32/7) * 1e11 mm4!
    bg_3 = compute_box_girder_section(
        top_width_mm=3100.0,
        bottom_width_mm=3100.0,
        height_mm=1100.0,
        top_slab_thick_mm=100.0,
        bottom_slab_thick_mm=100.0,
        web_thick_mm=100.0,
        cantilever_width_mm=0.0,
        cantilever_tip_thick_mm=100.0,
        n_cells=3,
    )
    jt_exact_3 = (32.0 / 7.0) * 1e11
    assert bg_3["jt_cantilever_open_mm4"] == 0.0
    assert math.isclose(bg_3["jt_mm4"], jt_exact_3, rel_tol=1e-6)
    q_bar_3 = bg_3["bredt_torsion"]["normalized_shear_flows_mm"]
    assert math.isclose(q_bar_3[0], (5.0 / 7.0) * 1e5, rel_tol=1e-6)
    assert math.isclose(q_bar_3[1], (6.0 / 7.0) * 1e5, rel_tol=1e-6)
    assert math.isclose(q_bar_3[2], (5.0 / 7.0) * 1e5, rel_tol=1e-6)
    # Must strictly exceed naive single-cell outer contour approximation (4.5e11 mm4)
    assert bg_3["jt_mm4"] > 4.5e11 + 5e9

    # 2. Verify all 1..6 cells solve [S]{q_bar} = 2*{A_cell} accurately, preserve left-right symmetry, and add cantilever Jt
    prev_jt = 0.0
    for n_cells in range(1, 7):
        bg = compute_box_girder_section(
            top_width_mm=3200.0 * n_cells + 1200.0,
            bottom_width_mm=2400.0 * n_cells,
            height_mm=2000.0,
            top_slab_thick_mm=220.0,
            bottom_slab_thick_mm=220.0,
            web_thick_mm=240.0,
            inner_web_thick_mm=180.0,
            cantilever_width_mm=600.0,
            cantilever_tip_thick_mm=160.0,
            n_cells=n_cells,
        )
        bt = bg["bredt_torsion"]
        assert bt["n_cells"] == n_cells
        assert len(bt["normalized_shear_flows_mm"]) == n_cells
        # Symmetric shear flows q_bar[i] == q_bar[-1 - i]
        for i in range(n_cells):
            assert math.isclose(bt["normalized_shear_flows_mm"][i], bt["normalized_shear_flows_mm"][-1 - i], rel_tol=1e-7)
        # Verify linear compatibility residual [S]{q_bar} == 2 * {A_cell}
        s_mat = bt["compatibility_matrix_s"]
        q_vec = bt["normalized_shear_flows_mm"]
        a_vec = bt["cell_midline_areas_mm2"]
        for i in range(n_cells):
            lhs = sum(s_mat[i][j] * q_vec[j] for j in range(n_cells))
            assert math.isclose(lhs, 2.0 * a_vec[i], rel_tol=1e-5)
        # Verify open cantilever Saint-Venant term 1/3 * sum(b * t^3)
        t_cant = 0.5 * (220.0 + 160.0)
        expected_open = (2.0 / 3.0) * 600.0 * (t_cant**3)
        assert math.isclose(bt["jt_open_cantilever_mm4"], expected_open, rel_tol=1e-5)
        assert math.isclose(bg["jt_mm4"], bt["jt_closed_mm4"] + bt["jt_open_cantilever_mm4"], rel_tol=1e-5)
        assert bg["jt_mm4"] > prev_jt
        prev_jt = bg["jt_mm4"]

    for bad_cells in (0, 7, -1):
        with pytest.raises(ValueError, match="n_cells"):
            compute_box_girder_section(top_width_mm=20000.0, bottom_width_mm=15000.0, n_cells=bad_cells)


def test_curved_skew_bridge_bearing_chord_and_arc_self_consistency() -> None:
    """Verify curved/skewed bearing (bx, by) coordinates lie on concentric girder circles and match arc_length_m."""
    for radius_m in (260.0, -320.0):
        for skew_deg in (0.0, 22.5, -18.0):
            layout = compute_curved_skew_bridge_layout(
                spans_m=(30.0, 50.0, 30.0),
                curve_radius_m=radius_m,
                skew_angle_deg=skew_deg,
                n_girders=5,
                girder_spacing_m=2.40,
            )
            cx0, cy0 = layout["circle_center_xy_m"]
            assert (cx0, cy0) == (0.0, radius_m)

            # Every bearing on every pier must lie at exact concentric distance |R - off| from (0, R)
            for pier in layout["pier_stakeout"]:
                az_rad = math.radians(pier["pier_axis_azimuth_deg"])
                for brg in pier["bearings"]:
                    off = brg["transverse_offset_m"]
                    dist_center = math.hypot(brg["x_m"] - cx0, brg["y_m"] - cy0)
                    assert math.isclose(dist_center, abs(radius_m - off), abs_tol=1e-4)
                    # Bearing also lies strictly on the skewed pier axis passing through (center_x_m, center_y_m)
                    dx = brg["x_m"] - pier["center_x_m"]
                    dy = brg["y_m"] - pier["center_y_m"]
                    cross_err = abs(dx * math.sin(az_rad) - dy * math.cos(az_rad))
                    assert cross_err < 1e-4

            # Across every span, inner arc < outer arc, inner chord < outer chord, chord < arc, and chord->arc == arc_len
            for s_idx, sp_rec in enumerate(layout["girder_arc_lengths"]):
                b_start = layout["pier_stakeout"][s_idx]["bearings"]
                b_end = layout["pier_stakeout"][s_idx + 1]["bearings"]
                chords_measured: list[float] = []
                arcs_reported: list[float] = []
                radii: list[float] = []
                for g_idx, g_rec in enumerate(sp_rec["girders"]):
                    p0, p1 = b_start[g_idx], b_end[g_idx]
                    chord = math.hypot(p1["x_m"] - p0["x_m"], p1["y_m"] - p0["y_m"])
                    r_g = abs(radius_m - g_rec["transverse_offset_m"])
                    arc_from_chord = 2.0 * r_g * math.asin(chord / (2.0 * r_g))
                    assert chord < g_rec["arc_length_m"]
                    assert math.isclose(chord, g_rec["chord_length_m"], abs_tol=1e-5)
                    assert math.isclose(arc_from_chord, g_rec["arc_length_m"], abs_tol=1e-5)
                    assert math.isclose(layout["girder_arc_lengths_m"][s_idx][g_idx], g_rec["arc_length_m"], abs_tol=1e-6)
                    chords_measured.append(chord)
                    arcs_reported.append(g_rec["arc_length_m"])
                    radii.append(r_g)

                # Ordering: when R > 0, off increases -> r_g decreases (outer to inner); when R < 0, r_g increases (inner to outer)
                if radius_m > 0:
                    assert radii == sorted(radii, reverse=True)
                    assert chords_measured == sorted(chords_measured, reverse=True)
                    assert arcs_reported == sorted(arcs_reported, reverse=True)
                else:
                    assert radii == sorted(radii)
                    assert chords_measured == sorted(chords_measured)
                    assert arcs_reported == sorted(arcs_reported)


def test_3d_tendon_explicit_clearance_threshold_and_multispan_inflection_profiles() -> None:
    """Verify explicit min_clear_duct_spacing_mm is honored without silent override and multi-span inflection clash works."""
    # Two parallel 3-span continuous tendons (80mm ducts) separated vertically by 135mm everywhere -> 55mm clear spacing
    parallel_multispan = [
        {"id": "N1", "duct_diameter_mm": 80.0, "y_end_mm": 750.0, "y_mid_mm": 180.0, "y_pier_mm": 1360.0, "z_mid_mm": 0.0},
        {"id": "N2", "duct_diameter_mm": 80.0, "y_end_mm": 885.0, "y_mid_mm": 315.0, "y_pier_mm": 1495.0, "z_mid_mm": 0.0},
    ]

    # 1. Explicit threshold 50.0 mm MUST PASS (55.0 >= 50.0, NOT silently overridden to 0.5*(80+80)=80.0!)
    aud_explicit_pass = audit_3d_tendon_spatial_collision(
        parallel_multispan,
        spans_m=(30.0, 50.0, 30.0),
        web_width_mm=240.0,
        girder_height_mm=1800.0,
        min_clear_duct_spacing_mm=50.0,
    )
    assert aud_explicit_pass["status"] == "passed"
    assert aud_explicit_pass["clearance_mode"] == "explicit"
    assert math.isclose(aud_explicit_pass["min_duct_clear_spacing_mm"], 55.0, abs_tol=0.05)
    assert aud_explicit_pass["governing_pair"]["required_clear_mm"] == 50.0
    assert len(aud_explicit_pass["inflection_stations_m"]) == 4  # 1 in each side span + 2 in center span

    # 2. Explicit threshold 60.0 mm MUST FAIL with required_clear_mm == 60.0
    aud_explicit_fail = audit_3d_tendon_spatial_collision(
        parallel_multispan,
        spans_m=(30.0, 50.0, 30.0),
        web_width_mm=240.0,
        girder_height_mm=1800.0,
        min_clear_duct_spacing_mm=60.0,
    )
    assert aud_explicit_fail["status"] == "failed"
    assert aud_explicit_fail["governing_pair"]["required_clear_mm"] == 60.0
    assert aud_explicit_fail["issues"][0]["code"] == "TENDON_DUCT_CLEARANCE_LOW"

    # 3. Code default mode (clearance_mode="code_default" or min_clear_duct_spacing_mm=None) enforces max(base, 0.5*(d1+d2))=80mm
    aud_code = audit_3d_tendon_spatial_collision(
        parallel_multispan,
        spans_m=(30.0, 50.0, 30.0),
        web_width_mm=240.0,
        girder_height_mm=1800.0,
        min_clear_duct_spacing_mm=50.0,
        clearance_mode="code_default",
    )
    assert aud_code["status"] == "failed"
    assert aud_code["clearance_mode"] == "code_default"
    assert aud_code["governing_pair"]["required_clear_mm"] == 80.0

    # 4. Co-planar multi-span tendons that swap vertical order between mid-span and pier hogging zone collide in 3D!
    crossing_coplanar = [
        {"id": "N1", "duct_diameter_mm": 70.0, "y_end_mm": 750.0, "y_mid_mm": 180.0, "y_pier_mm": 1450.0, "z_mid_mm": 0.0},
        {"id": "N2", "duct_diameter_mm": 70.0, "y_end_mm": 900.0, "y_mid_mm": 340.0, "y_pier_mm": 1280.0, "z_mid_mm": 0.0},
    ]
    aud_clash = audit_3d_tendon_spatial_collision(
        crossing_coplanar,
        spans_m=(30.0, 40.0, 30.0),
        web_width_mm=300.0,
        girder_height_mm=1800.0,
        min_clear_duct_spacing_mm=45.0,
    )
    assert aud_clash["status"] == "failed"
    assert any(i["code"] == "TENDON_3D_CLASH" for i in aud_clash["issues"])

    # Staggering z laterally (+/- 65 mm in a 300 mm thickened box web) eliminates the 3D collision while preserving cover!
    staggered_3d = [
        {**crossing_coplanar[0], "z_end_mm": -65.0, "z_mid_mm": -65.0, "z_pier_mm": -65.0},
        {**crossing_coplanar[1], "z_end_mm": 65.0, "z_mid_mm": 65.0, "z_pier_mm": 65.0},
    ]
    aud_staggered = audit_3d_tendon_spatial_collision(
        staggered_3d,
        spans_m=(30.0, 40.0, 30.0),
        web_width_mm=300.0,
        girder_height_mm=1800.0,
        min_clear_duct_spacing_mm=45.0,
        min_concrete_cover_mm=45.0,
    )
    assert aud_staggered["status"] == "passed"
    assert aud_staggered["min_duct_clear_spacing_mm"] >= 60.0


def test_companion_modules_shear_formula_drawings_pavement_and_retaining_wall(tmp_path: Path) -> None:
    """Verify JTG shear sqrt(fcu_k), full-bridge DXF dimension alignment, pavement units, and JTG D30 retaining wall."""
    # 1. JTG 3362-2018 §5.2.9 Eq. (5.2.9-2) T-girder V_cs uses sqrt(fcu_k) (not raw fcu_k)
    t_sec = compute_t_girder_section()
    env = compute_superstructure_envelopes()
    ps = compute_prestress_estimation_and_loss()
    gc = check_t_girder_uls_sls(section=t_sec, envelopes=env, prestress=ps)
    assert gc["status"] == "passed"
    # With C50 (sqrt(50)=7.071) and 200mm web, V_cs is ~1780 kN (not inflated ~4733 kN)
    assert 1500.0 < gc["uls_shear"]["vcs_kn"] < 2200.0

    # 2. Both default (Wuqu 11.75m) and Wenchang (9.0m) pass all structural checks and all 11 DXF verifiers
    for tag, cfg in (("default", {}), ("wenchang", {"preset": "wenchang"})):
        calc = run_full_bridge_calculation(cfg)
        assert calc["status"] == "passed", calc["failed_checks"]
        assert calc["calculation_status"] == "passed", calc["failed_checks"]
        extra = {"preset": "wenchang"} if tag == "wenchang" else {}
        for dt in CIVIL_DRAWING_TYPES:
            dxf_p = generate_civil_bridge_dxf(dt, {**extra, "_calc_report": calc}, tmp_path / f"{tag}_{dt}")
            ver = verify_civil_dxf(dxf_p, calc_report=calc)
            assert ver["status"] == "passed" and not ver["issues"], f"[{tag}] {dt}: {ver['issues']}"

    # Also verify standalone abutment variant of pier_and_abutment matches calc_report pile_spacing_m
    calc_def = run_full_bridge_calculation()
    abut_dxf = generate_civil_bridge_dxf(
        "pier_and_abutment",
        {"variant": "abutment", "_calc_report": calc_def},
        tmp_path / "def_abut",
    )
    ver_abut = verify_civil_dxf(abut_dxf, calc_report=calc_def)
    assert ver_abut["status"] == "passed" and not ver_abut["issues"]

    # 3. Pavement layer unit normalization ('cm' and 'm' match 'mm' without 10x/1000x drawing error)
    pav_cm_dxf = make_pavement_dxf(
        {
            "output_basename": "pav_cm",
            "width": 10.5,
            "width_unit": "m",
            "layers": [
                {"name": "上面层", "material": "AC-13", "thickness": 4, "unit": "cm"},
                {"name": "下面层", "material": "AC-20", "thickness": 6, "unit": "cm"},
                {"name": "基层", "material": "水泥稳定碎石", "thickness": 0.36, "unit": "m"},
            ],
        },
        tmp_path / "pav",
    )
    pav_doc = ezdxf.readfile(pav_cm_dxf)
    pav_texts = [e.dxf.text for e in pav_doc.modelspace().query("TEXT")]
    assert any("总厚度：460mm" in t for t in pav_texts)

    # 4. JTG D30-2015 Retaining Wall Coulomb/Rankine, unit invariance, and strict favorable/unfavorable partial factors
    ep_rankine = compute_coulomb_active_earth_pressure(
        wall_height_m=5.0, backfill_phi_deg=30.0, method="rankine"
    )
    ep_coulomb_zero = compute_coulomb_active_earth_pressure(
        wall_height_m=5000.0,
        length_unit="mm",
        backfill_phi_deg=30.0,
        wall_back_alpha_deg=0.0,
        wall_friction_delta_deg=0.0,
        method="coulomb",
    )
    assert math.isclose(ep_rankine["ka"], 1.0 / 3.0, rel_tol=1e-6)
    assert math.isclose(ep_coulomb_zero["ka"], ep_rankine["ka"], rel_tol=1e-9)
    assert math.isclose(ep_coulomb_zero["ea_total_kn_m"], ep_rankine["ea_total_kn_m"], rel_tol=1e-9)

    # Leaning-back (仰斜 alpha > 0) < vertical (alpha == 0) < overhanging (俯斜 alpha < 0)
    ka_back = compute_coulomb_active_earth_pressure(wall_back_alpha_deg=12.0, backfill_phi_deg=34.0)["ka"]
    ka_vert = compute_coulomb_active_earth_pressure(wall_back_alpha_deg=0.0, backfill_phi_deg=34.0)["ka"]
    ka_over = compute_coulomb_active_earth_pressure(wall_back_alpha_deg=-12.0, backfill_phi_deg=34.0)["ka"]
    assert ka_back < ka_vert < ka_over

    # Reject unsafe amplification of favorable self-weight (gamma_g_favorable > 1.0)
    with pytest.raises(ValueError, match="gamma_g_favorable"):
        check_retaining_wall_stability(gamma_g_favorable=1.2)

    # Well-proportioned gravity & cantilever walls pass; undersized narrow wall fails sliding/overturning
    rw_grav = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.90,
        base_width_m=2.60,
        wall_back_alpha_deg=10.0,
        base_tilt_tan_alpha0=0.10,
    )
    assert rw_grav["status"] == "passed"
    assert rw_grav["sliding_check"]["kc_factor"] >= 1.30
    assert rw_grav["overturning_check"]["k0_factor"] >= 1.50

    rw_cant = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.50,
        base_width_m=3.80,
        toe_projection_m=0.90,
        heel_projection_m=2.30,
        base_slab_thick_m=0.60,
        base_friction_mu=0.50,
    )
    assert rw_cant["wall_type"] == "cantilever"
    assert rw_cant["status"] == "passed"

    rw_bad = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.50,
        base_width_m=1.10,
        wall_back_alpha_deg=0.0,
    )
    assert rw_bad["status"] == "failed"
    assert rw_bad["overturning_check"]["passed"] is False

    # Subgrade prismoidal vs average-end-area earthwork volume check
    ew_prism = compute_subgrade_earthwork(
        [
            {"station": 0.0, "fill_area": 12.0, "cut_area": 4.0},
            {"station": 50.0, "fill_area": 48.0, "cut_area": 4.0},
        ],
        method="prismoidal",
    )
    # Exact prismoidal volume for A0=12, A1=48, L=50: (50/3)*(12 + 48 + sqrt(576)) = (50/3)*84 = 1400.0 m3
    assert math.isclose(ew_prism["total_fill_geom_m3"], 1400.0, rel_tol=1e-9)
    assert math.isclose(ew_prism["total_cut_natural_m3"], 200.0, rel_tol=1e-9)

    # Also verify check_pile_bent_abutment directly on wide deck
    abut_direct = check_pile_bent_abutment(
        single_span_dead_per_girder_kn=495.0,
        single_span_live_per_girder_kn=[390.0, 340.0, 295.0, 340.0, 390.0],
        girder_spacing_m=2.348,
        deck_width_m=11.75,
    )
    assert abut_direct["status"] == "passed"
    assert abut_direct["abutment_cap"]["crack_width_mm"] <= 0.200
