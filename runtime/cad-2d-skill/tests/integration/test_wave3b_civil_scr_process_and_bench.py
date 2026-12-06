"""Wave 3B integration tests: JTG D30 retaining walls, continuous beam/tendon/T-girder,
bridge album dynamic counts & inline Dr.Bridge R parser, 3D .scr safety, process/live_draw,
and CAD-1K / rubric / routing / Showcase UI hardening.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import sys
import time

import ezdxf
import pytest

from cad_skill_core.benchmark.cad1k_eval import (
    BUILTIN_CAD1K_TASKS,
    load_cad1k_task_bundle,
    run_cad1k_benchmark,
)
from cad_skill_core.benchmark.skill_routing_eval import run_skill_routing_evaluation
from cad_skill_core.cad_drivers.live_draw import _TEXT_ALIGN, build_com_replay_script, live_draw_journal
from cad_skill_core.cad_drivers.native_ops import validate_3dsolid_script_allowlist
from cad_skill_core.civil import (
    audit_3d_tendon_spatial_collision,
    audit_tendon_3d_section_clearance,
    check_retaining_wall_stability,
    check_t_girder_uls_sls,
    compute_prestress_estimation_and_loss,
    compute_superstructure_envelopes,
    compute_t_girder_section,
    generate_civil_bridge_dxf,
    parse_drbridge_tendon_and_section_model,
    run_full_bridge_calculation,
    solve_continuous_bridge_superstructure,
    verify_civil_dxf,
)
from cad_skill_core.civil.subgrade_and_retaining import draft_retaining_wall_section_dxf
from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.inspection.rubric_scorer import _extract_nominal_dimension_numbers, score_dxf_drawing
from cad_skill_core.mcp.showcase_ui import render_showcase_html
from cad_skill_core.modeling3d.adapters import _safe_scr_path, generate_autocad_3d_script
from cad_skill_core.modeling3d.models import Model3DSpec
from cad_skill_core.modeling3d.pipeline3d import run_3d_task
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.process.checks import _text_box, build_check_markers
from cad_skill_core.process.journal import infer_journal_from_dxf

REPO_ROOT = Path(__file__).resolve().parents[4]


# ---------------------------------------------------------------------------
# 1. JTG D30-2015 Retaining Wall True Geometry, Overhanging Uplift & DXF
# ---------------------------------------------------------------------------


def test_p1_5_retaining_wall_inclined_back_overhanging_uplift_and_uls_sync() -> None:
    # 1. Gravity wall centroid & self-weight shift monotonically with `wall_back_alpha_deg`
    rw_back = check_retaining_wall_stability(
        wall_height_m=5.0, top_width_m=0.80, base_width_m=2.60, wall_back_alpha_deg=14.0
    )
    rw_vert = check_retaining_wall_stability(
        wall_height_m=5.0, top_width_m=0.80, base_width_m=2.60, wall_back_alpha_deg=0.0
    )
    rw_over = check_retaining_wall_stability(
        wall_height_m=5.0, top_width_m=0.80, base_width_m=2.60, wall_back_alpha_deg=-14.0
    )
    assert (
        rw_back["section_geometry"]["centroid_x_m"]
        > rw_vert["section_geometry"]["centroid_x_m"]
        > rw_over["section_geometry"]["centroid_x_m"]
    )
    assert (
        rw_back["overturning_check"]["stabilizing_moment_knm_m"]
        > rw_vert["overturning_check"]["stabilizing_moment_knm_m"]
        > rw_over["overturning_check"]["stabilizing_moment_knm_m"]
    )

    # Reject negative top width & self-intersecting impossible cross-sections
    with pytest.raises(ValueError):
        check_retaining_wall_stability(wall_height_m=5.0, top_width_m=-0.20, base_width_m=2.40)
    with pytest.raises(ValueError, match="self-intersecting|top width"):
        check_retaining_wall_stability(
            wall_height_m=5.0,
            top_width_m=0.80,
            base_width_m=2.00,
            front_batter_slope=0.42,
            wall_back_alpha_deg=-10.0,
        )
    with pytest.raises(ValueError, match="overhangs past front toe"):
        check_retaining_wall_stability(
            wall_height_m=6.0, top_width_m=0.60, base_width_m=1.20, wall_back_alpha_deg=-30.0
        )

    # 2. Cantilever wall sloped backfill (`beta > 0`): virtual back H' = H + b_heel*tan(beta) & slope triangle weight
    rw_cant_flat = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.50,
        base_width_m=3.80,
        toe_projection_m=0.90,
        heel_projection_m=2.30,
        base_slab_thick_m=0.60,
        backfill_slope_beta_deg=0.0,
    )
    beta_deg = 15.0
    rw_cant_slope = check_retaining_wall_stability(
        wall_height_m=6.0,
        top_width_m=0.50,
        base_width_m=3.80,
        toe_projection_m=0.90,
        heel_projection_m=2.30,
        base_slab_thick_m=0.60,
        backfill_slope_beta_deg=beta_deg,
    )
    expected_h_virt = 6.0 + 2.30 * math.tan(math.radians(beta_deg))
    expected_tri_kn = 0.5 * (2.30**2) * math.tan(math.radians(beta_deg)) * 19.0
    assert math.isclose(rw_cant_slope["section_geometry"]["virtual_back_height_m"], expected_h_virt, abs_tol=1e-3)
    assert math.isclose(rw_cant_slope["earth_pressure"]["wall_height_m"], expected_h_virt, abs_tol=1e-3)
    assert math.isclose(
        rw_cant_slope["loads_kn_per_m"]["heel_soil_weight_kn_m"]
        - rw_cant_flat["loads_kn_per_m"]["heel_soil_weight_kn_m"],
        expected_tri_kn,
        abs_tol=1e-2,
    )

    # 3. Overhanging wall (`delta - alpha < 0`, `alpha = +22°`): upward surcharge `eay_q < 0` MUST reduce sliding normal force & overturning!
    rw_overhang_q0 = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.80,
        base_width_m=2.80,
        wall_back_alpha_deg=22.0,
        wall_friction_delta_deg=10.0,
        vehicle_surcharge_q=0.0,
    )
    rw_overhang_q25 = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.80,
        base_width_m=2.80,
        wall_back_alpha_deg=22.0,
        wall_friction_delta_deg=10.0,
        vehicle_surcharge_q=25.0,
    )
    eay_q = rw_overhang_q25["loads_kn_per_m"]["eay_surcharge_kn_m"]
    assert eay_q < -1.0
    # Characteristic normal force drops by |eay_q|, and ULS normal force drops by 1.4 * |eay_q|!
    dn_char = rw_overhang_q0["loads_kn_per_m"]["normal_base_char_kn_m"] - rw_overhang_q25["loads_kn_per_m"]["normal_base_char_kn_m"]
    dn_uls = rw_overhang_q0["loads_kn_per_m"]["normal_base_uls_kn_m"] - rw_overhang_q25["loads_kn_per_m"]["normal_base_uls_kn_m"]
    assert math.isclose(dn_char, abs(eay_q), abs_tol=1e-2)
    assert math.isclose(dn_uls, 1.4 * abs(eay_q), abs_tol=1e-2)

    # 4. Inclined base favorable normal force is NOT inflated by 1.4, and K0 < 1.50 (e.g. ~1.44) ALSO fails ULS!
    rw_tilted = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.80,
        base_width_m=2.50,
        wall_back_alpha_deg=0.0,
        base_tilt_tan_alpha0=0.15,
    )
    # Since psi_q = 0 and favorable permanent factor = 1.0, ULS normal force cannot exceed characteristic permanent normal force
    assert rw_tilted["loads_kn_per_m"]["normal_base_uls_kn_m"] <= rw_tilted["loads_kn_per_m"]["normal_base_char_kn_m"] + 1e-3

    # Construct a wall with 1.41 <= K0 < 1.50 (previously passed ULS because ~1.47 > 1.40!)
    rw_marginal_k0 = check_retaining_wall_stability(
        wall_height_m=5.0,
        top_width_m=0.60,
        base_width_m=1.80,
        wall_back_alpha_deg=0.0,
    )
    k0_val = rw_marginal_k0["overturning_check"]["k0_factor"]
    assert 1.40 < k0_val < 1.50
    assert rw_marginal_k0["overturning_check"]["characteristic_passed"] is False
    assert rw_marginal_k0["overturning_check"]["uls_partial_factor_passed"] is False


def test_p1_5_draft_retaining_wall_section_dxf_gravity_and_cantilever(tmp_path: Path) -> None:
    grav_res = draft_retaining_wall_section_dxf(
        {
            "wall_height_m": 5.0,
            "top_width_m": 0.90,
            "base_width_m": 2.60,
            "wall_back_alpha_deg": 10.0,
            "backfill_slope_beta_deg": 12.0,
        },
        tmp_path / "gravity_wall.dxf",
    )
    assert grav_res["status"] == "passed"
    assert grav_res["wall_type"] == "gravity"
    assert grav_res["audit_error_count"] == 0
    assert grav_res["weep_hole_count"] >= 2
    assert grav_res["has_inverted_filter"] is True
    assert grav_res["dimension_count"] >= 3

    doc_g = ezdxf.readfile(grav_res["dxf_path"])
    layers_g = {str(e.dxf.layer) for e in doc_g.modelspace()}
    assert {"OUTLINE", "HATCH", "BACKFILL", "DRAINAGE", "DIM", "FRAME", "TEXT"} <= layers_g
    texts_g = "\n".join(str(e.dxf.text) for e in doc_g.modelspace().query("TEXT"))
    assert "泄水孔" in texts_g and "反滤层" in texts_g

    cant_res = draft_retaining_wall_section_dxf(
        {
            "wall_height_m": 6.0,
            "top_width_m": 0.50,
            "base_width_m": 4.20,
            "toe_projection_m": 0.90,
            "heel_projection_m": 2.70,
            "base_slab_thick_m": 0.60,
            "backfill_slope_beta_deg": 15.0,
            "base_friction_mu": 0.55,
        },
        tmp_path / "cantilever_wall.dxf",
    )
    assert cant_res["status"] == "passed"
    assert cant_res["engineering_passed"] is True
    assert cant_res["wall_type"] == "cantilever"
    assert cant_res["audit_error_count"] == 0
    assert cant_res["dimension_count"] >= 5


# ---------------------------------------------------------------------------
# 2. Continuous Beam Intra-Element Sagging, Uplift, 3D Tendon & T-Girder
# ---------------------------------------------------------------------------


def test_p1_6_continuous_beam_intra_element_sagging_and_uplift_risk() -> None:
    coarse = solve_continuous_bridge_superstructure(
        spans_m=(30.0, 50.0, 30.0),
        construction_method="full_continuous",
        elements_per_span=2,
        m_cq=0.65,
    )
    fine = solve_continuous_bridge_superstructure(
        spans_m=(30.0, 50.0, 30.0),
        construction_method="full_continuous",
        elements_per_span=16,
        m_cq=0.65,
    )
    # Even with ne_span=2 (no node at x=0.4*L1=12m!), 7-point intra-element sampling matches fine mesh within < 1%!
    for s_i in range(3):
        c_sag = coarse["span_summaries"][s_i]["max_sagging_uls_knm"]
        f_sag = fine["span_summaries"][s_i]["max_sagging_uls_knm"]
        assert abs(c_sag - f_sag) / max(f_sag, 1.0) < 0.012
    assert coarse["uplift_risk"] is False
    assert all(s["uplift_risk"] is False and s["reaction_uls_min_kn"] > 0.0 for s in coarse["support_envelopes"])

    # Small side-span ratio (15m + 50m + 15m) triggers end-bearing uplift warning!
    short_side = solve_continuous_bridge_superstructure(
        spans_m=(15.0, 50.0, 15.0),
        construction_method="full_continuous",
        elements_per_span=6,
    )
    assert short_side["uplift_risk"] is True
    assert short_side["support_envelopes"][0]["reaction_uls_min_kn"] < 0.0
    assert short_side["support_envelopes"][0]["uplift_risk"] is True
    assert short_side["support_envelopes"][-1]["uplift_risk"] is True


def test_p2_3_tendon_waypoints_preserve_anchorage_angle_and_tgirder_transformed_section() -> None:
    # 30m parabolic tendon: y_end = 960 mm, y_mid = 180 mm => at x = 3.0m, exact y = 180 + 780 * 0.64 = 679.2 mm!
    # (Previously _eval_c1_reverse_parabola gave 897.6 mm = +218.4 mm error with zero end slope!)
    aud = audit_3d_tendon_spatial_collision(
        [
            {
                "id": "N1",
                "duct_diameter_mm": 70.0,
                "waypoints": [
                    {"x_m": 0.0, "y_mm": 960.0, "z_mm": 0.0},
                    {"x_m": 15.0, "y_mm": 180.0, "z_mm": 0.0},
                    {"x_m": 30.0, "y_mm": 960.0, "z_mm": 0.0},
                ],
            }
        ],
        beam_length_m=30.0,
        girder_height_mm=1800.0,
        n_samples=31,
    )
    assert aud["status"] == "passed"
    xs = aud["stations_x_m"]
    prof = aud["sampled_profiles"][0]
    idx_3m = xs.index(3.0)
    assert math.isclose(prof["y_mm"][idx_3m], 679.2, abs_tol=0.5)
    assert prof["end_angle_left_deg"] > 5.0
    assert prof["end_angle_right_deg"] > 5.0

    # T-girder transformed section centroid y0_trans_mm & parallel-axis ix_trans_mm4 include compression top steel
    t_sec = compute_t_girder_section()
    env = compute_superstructure_envelopes()
    ps = compute_prestress_estimation_and_loss()
    g_light_top = check_t_girder_uls_sls(
        section=t_sec, envelopes=env, prestress=ps, top_rebar_count=4, top_rebar_dia_mm=12.0
    )
    g_heavy_top = check_t_girder_uls_sls(
        section=t_sec, envelopes=env, prestress=ps, top_rebar_count=14, top_rebar_dia_mm=25.0
    )
    ts_l = g_light_top["transformed_section"]
    ts_h = g_heavy_top["transformed_section"]
    assert ts_h["y0_trans_mm"] > ts_l["y0_trans_mm"]
    assert ts_h["ix_trans_mm4"] > ts_l["ix_trans_mm4"]


# ---------------------------------------------------------------------------
# 3. Bridge Album Dynamic Bearing/Column/Taper Counts & Inline Dr.Bridge `R=`
# ---------------------------------------------------------------------------


def test_p1_7_bridge_3x30m_dynamic_counts_taper_station_and_drbridge_inline_r(tmp_path: Path) -> None:
    calc_3x30 = run_full_bridge_calculation(
        {
            "n_spans": 3,
            "standard_span_m": 30.0,
            "n_girders": 6,
            "deck_width_m": 13.5,
            "cap_beam": {"n_columns": 3, "column_spacing_m": 4.20},
        }
    )
    assert calc_3x30["bill_of_quantities"]["bearing_count"] == 36
    assert len(calc_3x30["pier_cap_beam_1d"]["column_positions_m"]) == 3
    ped_boq_row = next(r for r in calc_3x30["bill_of_quantities"]["rows"] if r["category"] == "支座垫石")
    assert "36块" in ped_boq_row["material"] and "40块" not in ped_boq_row["material"]

    boq_dxf = generate_civil_bridge_dxf(
        "notes_and_boq",
        {"variant": "boq", "_calc_report": calc_3x30},
        tmp_path / "boq_36",
    )
    brg_dxf = generate_civil_bridge_dxf(
        "bearing_layout",
        {"_calc_report": calc_3x30},
        tmp_path / "brg_36",
    )
    plan_dxf = generate_civil_bridge_dxf(
        "bridge_plan_section",
        {"_calc_report": calc_3x30},
        tmp_path / "plan_3col",
    )
    pier_dxf = generate_civil_bridge_dxf(
        "pier_and_abutment",
        {"variant": "pier", "_calc_report": calc_3x30},
        tmp_path / "pier_3col",
    )
    for p in (boq_dxf, brg_dxf, plan_dxf, pier_dxf):
        ver = verify_civil_dxf(p, calc_report=calc_3x30)
        assert ver["status"] == "passed", f"{p.name}: {ver['issues']}"

    brg_doc = ezdxf.readfile(brg_dxf)
    brg_all_txt = " | ".join(
        [str(e.dxf.text) for e in brg_doc.modelspace().query("TEXT")]
        + [str(e.dxf.get("text", "")) for e in brg_doc.modelspace().query("DIMENSION")]
    )
    assert "36块" in brg_all_txt and "40块" not in brg_all_txt

    # Tampering bearing text back to 40块 or deleting 1 column on QL-04 MUST fail verify_civil_dxf!
    for e in brg_doc.modelspace().query("TEXT"):
        if "36块" in str(e.dxf.text):
            e.dxf.text = str(e.dxf.text).replace("36块", "40块")
    tampered_brg = tmp_path / "tampered_brg_40.dxf"
    brg_doc.saveas(tampered_brg)
    ver_bad_brg = verify_civil_dxf(tampered_brg, calc_report=calc_3x30)
    assert ver_bad_brg["status"] == "failed"
    assert any(i["code"] == "BEARING_PEDESTAL_COUNT_MISMATCH" for i in ver_bad_brg["issues"])

    plan_doc = ezdxf.readfile(plan_dxf)
    col_polys = [
        e
        for e in plan_doc.modelspace().query("LWPOLYLINE")
        if str(e.dxf.layer) == "OUTLINE"
        and len(list(e.get_points("xy"))) == 4
        and (max(p[1] for p in e.get_points("xy")) - min(p[1] for p in e.get_points("xy"))) >= 20.0
        and (max(p[0] for p in e.get_points("xy")) - min(p[0] for p in e.get_points("xy"))) <= 35.0
    ]
    assert len(col_polys) == 3
    plan_doc.modelspace().delete_entity(col_polys[0])
    tampered_plan = tmp_path / "tampered_plan_2col.dxf"
    plan_doc.saveas(tampered_plan)
    ver_bad_plan = verify_civil_dxf(tampered_plan, calc_report=calc_3x30)
    assert ver_bad_plan["status"] == "failed"
    assert any(i["code"] == "PIER_COLUMN_COUNT_MISMATCH" for i in ver_bad_plan["issues"])

    # Sheet 09 dynamic web taper end station (replaces hardcoded x=2980)
    coord_dxf = generate_civil_bridge_dxf(
        "tendon_layout",
        {"variant": "coordinates", "taper_zone_end_mm": 3350.0, "_calc_report": calc_3x30},
        tmp_path / "coord_3350",
    )
    coord_txts = [str(e.dxf.text) for e in ezdxf.readfile(coord_dxf).modelspace().query("TEXT")]
    assert "x=3350" in coord_txts and "x=2980" not in coord_txts

    # Inline `[竖弯]\nN1: x=2500, y=100, R=10000` must parse R=10000 as vertical bend radius (NOT z_mm=10000!)
    drb_text = (
        "[竖弯]\n"
        "N1: x=0, y=540, R=0\n"
        "N1: x=2500, y=100, R=10000\n"
        "N1: x=22460, y=100, R=10000\n"
        "N1: x=24960, y=540, R=0\n"
    )
    parsed_drb = parse_drbridge_tendon_and_section_model(drb_text)
    n1_rec = parsed_drb["tendons_by_id"]["N1"]
    assert n1_rec["stations_3d"] == []
    assert len(n1_rec["vertical_points"]) == 4
    assert n1_rec["vertical_points"][1]["r_mm"] == 10000.0
    aud_drb = audit_tendon_3d_section_clearance(drb_text)
    assert aud_drb["status"] == "passed", aud_drb["issues"]


# ---------------------------------------------------------------------------
# 4. Native 3D `.scr` Control-Char Injection Guard & Special Workspace Paths
# ---------------------------------------------------------------------------


def test_p1_2_scr_control_char_injection_utf8sig_and_special_workspace_paths(tmp_path: Path) -> None:
    for bad_ch in ("\x00", "\x07", "\x0b", "\x1b", "\x7f", '"', ";", "\x85", "\u2028", "\u2029", "\n", "\r"):
        with pytest.raises(ValueError, match="unsafe path character"):
            _safe_scr_path(f"model{bad_ch}evil.dwg")

    spec_3d = Model3DSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "连接法兰", "drawing_number": "FLG-3D-01"},
            "body": {
                "kind": "flange_3d",
                "outer_diameter": 120.0,
                "bore_diameter": 40.0,
                "thickness": 18.0,
                "bolt_circle_diameter": 88.0,
                "hole_diameter": 12.0,
                "hole_count": 4,
                "source_id": "s1",
            },
            "provenance": [{"id": "s1", "file": "spec.md", "locator": "L1", "confidence": 1.0}],
        }
    )

    special_dir = tmp_path / "sh" / "load" / "法兰项目;二期(A版)"
    res_3d = run_3d_task(spec_3d, special_dir)
    assert res_3d["status"] == "passed"
    scr_path = special_dir / "autocad-3d.scr"
    raw_bytes = scr_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Chinese Windows AutoCAD
    scr_txt = scr_path.read_text(encoding="utf-8")
    assert "_SAVEAS\n2018\n\"model3d.dwg\"" in scr_txt

    # Allowlist succeeds on both relative UTF-8-BOM script and multiline SAVEAS with /sh/, /load/, and Chinese ';' dir
    sanitized_rel = validate_3dsolid_script_allowlist(scr_txt)
    assert "_.SAVEAS\n2018\nmodel3d.dwg" in sanitized_rel

    scr_with_special_saveas = (
        "_BOX -20,-20,0 20,20,10\n"
        "_SAVEAS\n"
        "2018\n"
        f'"{special_dir / "model3d.dwg"}"\n'
        "_QUIT _Y\n"
    )
    sanitized_abs = validate_3dsolid_script_allowlist(scr_with_special_saveas)
    assert "_.SAVEAS\n2018\nmodel3d.dwg" in sanitized_abs

    # Real command / Unicode line-separator injections remain strictly blocked
    for evil_scr in (
        "_BOX 0,0,0 10,10,10\nSH ls\n",
        "_BOX 0,0,0 10,10,10\nLOAD bad.lsp\n",
        "_BOX 0,0,0 10,10,10\u2028(startapp \"calc.exe\")\n",
        "_BOX 0,0,0 10,10,10\x85SHELL dir\n",
    ):
        with pytest.raises(ValueError):
            validate_3dsolid_script_allowlist(evil_scr)


# ---------------------------------------------------------------------------
# 5. Process Checks Zero False Positives & `live_draw.py` Bulge/Align/Timeout
# ---------------------------------------------------------------------------


def test_p2_4_and_5_process_checks_zero_false_positives_and_live_draw_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Centered texts (ent.dxf.insert == (0,0), real position in align_point) + %%c/%%p/%%d + mechanical CENTER lines
    mech_dxf = tmp_path / "mech_centerlines.dxf"
    doc = ezdxf.new("R2018")
    for lyr in ("OUTLINE", "CENTER", "TEXT"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_line((-60, 0), (60, 0), dxfattribs={"layer": "CENTER"})
    msp.add_line((0, -60), (0, 60), dxfattribs={"layer": "CENTER"})
    msp.add_line((-40, 20), (40, 20), dxfattribs={"layer": "OUTLINE"})
    msp.add_line((20, -40), (20, 40), dxfattribs={"layer": "OUTLINE"})
    t1 = msp.add_text("主视图 (1:1)", dxfattribs={"layer": "TEXT", "height": 3.5})
    t1.set_placement((50.0, -80.0), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    t2 = msp.add_text("左视图 (1:1)", dxfattribs={"layer": "TEXT", "height": 3.5})
    t2.set_placement((180.0, -80.0), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    t_sym = msp.add_text("%%c16%%p0.02", dxfattribs={"layer": "TEXT", "height": 3.0})
    t_sym.set_placement((50.0, 40.0), align=ezdxf.enums.TextEntityAlignment.CENTER)
    doc.saveas(mech_dxf)

    reopened_sym = next(e for e in ezdxf.readfile(mech_dxf).modelspace().query("TEXT") if "%%c" in e.dxf.text)
    box_sym = _text_box(reopened_sym)
    assert box_sym is not None
    # "⌀16±0.02" is 8 non-CJK chars => width == 8 * 0.6 * 3.0 = 14.4 mm (NOT 12 * 0.6 * 3.0 = 21.6 mm!)
    assert math.isclose(box_sym[2] - box_sym[0], 8 * 0.6 * 3.0, abs_tol=1e-4)

    mech_journal = infer_journal_from_dxf(mech_dxf, domain="mechanical")
    chk = build_check_markers(mech_dxf, mech_journal)
    assert [m for m in chk["markers"] if m["kind"] == "text_overlap"] == []
    assert [m for m in chk["markers"] if m["kind"] == "crossing_without_junction"] == []

    # 2. All 15 AcAlignment mappings + LWPOLYLINE SetBulge in live_draw.py
    assert set(_TEXT_ALIGN.values()) == set(range(15))
    slot_dxf = tmp_path / "slot_bulge_align.dxf"
    doc_s = ezdxf.new("R2018")
    doc_s.layers.add("OUTLINE")
    doc_s.layers.add("TEXT")
    msp_s = doc_s.modelspace()
    msp_s.add_lwpolyline(
        [(0.0, 0.0, 0.0), (40.0, 0.0, 1.0), (40.0, 20.0, 0.0), (0.0, 20.0, 1.0)],
        format="xyb",
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    t_tc = msp_s.add_text("TOP_CENTER_LBL", dxfattribs={"layer": "TEXT", "height": 3.0})
    t_tc.set_placement((20.0, 30.0), align=ezdxf.enums.TextEntityAlignment.TOP_CENTER)
    t_br = msp_s.add_text("BOT_RIGHT_LBL", dxfattribs={"layer": "TEXT", "height": 3.0})
    t_br.set_placement((40.0, -5.0), align=ezdxf.enums.TextEntityAlignment.BOTTOM_RIGHT)
    doc_s.saveas(slot_dxf)

    slot_journal = infer_journal_from_dxf(slot_dxf, domain="mechanical")
    com_built = build_com_replay_script(slot_dxf, slot_journal)
    ps_scr = com_built["script"]
    assert "$o.SetBulge(1, 1.0)" in ps_scr
    assert "$o.SetBulge(3, 1.0)" in ps_scr
    assert "$o.Alignment = 7;" in ps_scr   # acAlignmentTopCenter
    assert "$o.Alignment = 14;" in ps_scr  # acAlignmentBottomRight

    # 3. Non-blocking threaded reader kills hung modal COM process without newline output
    import subprocess as _real_subprocess

    real_popen = _real_subprocess.Popen

    def _hung_popen(_argv, **_kw):
        return real_popen(
            [
                sys.executable,
                "-c",
                "import sys, time; sys.stdout.write('MODAL_DIALOG_NO_NEWLINE'); sys.stdout.flush(); time.sleep(15)",
            ],
            stdout=_real_subprocess.PIPE,
            stderr=_real_subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    monkeypatch.setattr("cad_skill_core.cad_drivers.live_draw._is_windows", lambda: True)
    monkeypatch.setattr("cad_skill_core.cad_drivers.live_draw._resolve_windows_powershell", lambda: Path(sys.executable))
    monkeypatch.setattr("cad_skill_core.cad_drivers.live_draw._minimal_powershell_env", lambda *_a, **_k: {})
    monkeypatch.setattr("cad_skill_core.cad_drivers.live_draw.subprocess.Popen", _hung_popen)

    t0 = time.monotonic()
    hung_rep = live_draw_journal(slot_dxf, slot_journal, tmp_path / "hung_out", mode="com", timeout_s=0.35)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.5
    assert hung_rep["status"] == "failed"
    assert hung_rep["timed_out"] is True
    assert "timed out" in (hung_rep["error"] or "")


# ---------------------------------------------------------------------------
# 6. CAD-1K Isolation, Anti-Tamper Rubric, Skill Routing & Showcase Portal
# ---------------------------------------------------------------------------


def test_p2_6_and_7_cad1k_isolation_anti_tamper_rev004_routing_and_showcase_sync(tmp_path: Path) -> None:
    # 1. External incomplete bundle with missing dimensions is isolated as 0-score (never crashes batch)
    bad_bundle_dir = tmp_path / "ext_missing_bundle"
    bad_bundle_dir.mkdir(parents=True)
    (bad_bundle_dir / "task_desc.json").write_text(
        json.dumps(
            {
                "task_id": "EXT-MISSING-001",
                "title": "缺外径内孔参数的残缺法兰任务",
                "prompt": "# 连接法兰盘\n材料：45钢\n",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (bad_bundle_dir / "rubrics.json").write_text(json.dumps({"criteria": []}), encoding="utf-8")
    load_cad1k_task_bundle(bad_bundle_dir)
    bench_ext = run_cad1k_benchmark(tmp_path / "bench_ext", external_bundle_dirs=[bad_bundle_dir])
    assert bench_ext["task_count"] == 1
    assert bench_ext["passed_count"] == 0
    assert bench_ext["tasks"][0]["pipeline_status"] == "failed"
    assert bench_ext["tasks"][0]["total_score"] == 0.0
    assert bench_ext["tasks"][0]["grade"] == "D"

    # 2. Tampered fake dimension text ("150" on a 40mm line) MUST be rejected by _extract_nominal_dimension_numbers
    fake_dxf = tmp_path / "tampered_dim.dxf"
    doc_f = ezdxf.new("R2018")
    doc_f.layers.add("OUTLINE", lineweight=50)
    doc_f.layers.add("DIM", lineweight=25)
    msp_f = doc_f.modelspace()
    msp_f.add_line((0.0, 0.0), (40.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    dim_f = msp_f.add_linear_dim(base=(20.0, -10.0), p1=(0.0, 0.0), p2=(40.0, 0.0), text="150", dxfattribs={"layer": "DIM"})
    dim_f.render()
    doc_f.saveas(fake_dxf)

    reopened_dim = next(e for e in ezdxf.readfile(fake_dxf).modelspace().query("DIMENSION"))
    extracted_vals = _extract_nominal_dimension_numbers(reopened_dim)
    assert 150.0 not in extracted_vals
    assert any(math.isclose(v, 40.0, abs_tol=0.1) for v in extracted_vals)
    fake_score = score_dxf_drawing(
        fake_dxf,
        custom_rubric={"criteria": [{"id": "C-FAKE", "weight": 100, "expected_dimension_values": [150.0]}]},
    )
    assert fake_score.custom_criteria[0].passed is False

    # 3. CAD1K-REV-004: unedited 6-hole baseline DXF MUST NOT score 100 / S, while revised 5-hole DXF passes with S!
    rev004_def = next(t for t in BUILTIN_CAD1K_TASKS if t["task_id"] == "CAD1K-REV-004")
    base_dir = tmp_path / "rev004_unchanged"
    (base_dir / "input").mkdir(parents=True)
    (base_dir / "work").mkdir(parents=True)
    brief_p = base_dir / "input" / "brief.md"
    brief_p.write_text(rev004_def["prompt"], encoding="utf-8")
    compile_spec_from_files([brief_p], output_path=base_dir / "work" / "drawing-spec.json")
    run_task(base_dir, PipelineOptions(run_autocad=False))
    unchanged_dxf = base_dir / "output" / "drawing.dxf"
    unchanged_rep = score_dxf_drawing(unchanged_dxf, custom_rubric=rev004_def["rubrics"])
    assert unchanged_rep.total_score < 85.0
    assert unchanged_rep.grade != "S"
    r05 = next(c for c in unchanged_rep.custom_criteria if c.criterion_id == "R-05")
    assert r05.passed is False

    full_builtin = run_cad1k_benchmark(tmp_path / "bench_builtin")
    assert full_builtin["passed_count"] == full_builtin["task_count"] == 4
    rev004_res = next(t for t in full_builtin["tasks"] if t["task_id"] == "CAD1K-REV-004")
    assert rev004_res["total_score"] >= 95.0 and rev004_res["grade"] == "S"

    # 4. 10-Skill routing evaluation covers retaining wall, multi-cell box girder torsion & live process replay at 100%
    routing_rep = run_skill_routing_evaluation(REPO_ROOT)
    assert routing_rep["status"] == "passed"
    assert routing_rep["scenario_count"] >= 20
    assert routing_rep["top1_skill_accuracy"] == 1.0
    assert routing_rep["toolchain_coverage"] == 1.0
    sc_ids = {s["id"] for s in routing_rep["scenarios"]}
    assert {
        "S18_highway_retaining_wall",
        "S19_multicell_box_girder_torsion",
        "S20_drawing_process_live_replay",
    } <= sc_ids

    # 5. Showcase UI & docs/index.html byte-for-byte sync + 1240/2032 kN + ON_GITHUB_PAGES + setZoneMedia + 51.0 mm
    docs_html = (REPO_ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    rendered_zh = render_showcase_html(initial_lang="zh")
    assert docs_html == rendered_zh
    assert "1240 / 2032 kN" in docs_html and "1240 / 5014 kN" not in docs_html
    assert 'style="width:61%;"' in docs_html
    assert 'querySelectorAll("img.asset-img")' in docs_html
    assert 'querySelectorAll("a.asset-href")' in docs_html
    assert 'scope.querySelectorAll("a.asset-href")' in docs_html
    assert "(svgX - 175) * 0.75" in docs_html
    assert "X: 51.0 mm, Y: 0.0 mm" in docs_html
    # Verify cx=243, cy=132 arithmetic matches 51.0 mm, 0.0 mm
    m_scale = re.search(r"\(svgX\s*-\s*175\)\s*\*\s*([0-9.]+)", docs_html)
    assert m_scale is not None
    scale_factor = float(m_scale.group(1))
    assert math.isclose((243.0 - 175.0) * scale_factor, 51.0, abs_tol=1e-6)
