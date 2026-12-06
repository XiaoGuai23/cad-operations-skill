"""Wave 9 WP-9C integration & red-team verification suite.

Covers:
1. Pillar 4a: Declarative A3/A2/A1 `ViewBox` auto-packer (`civil/sheet_packer.py`),
   custom-span/column/width full bridge drawing sets (`3x40m/4-col`, `5x35m/16m-wide`)
   with zero border overflow, zero viewport collision, exact GB scales, and zero
   redundant `ezdxf.readfile` calls, plus `optimize_bridge_design` whole-bridge
   superstructure + pier + pile cost optimization under JTG D60 / JTG 3362 / JTG 3363.
2. Pillar 4c: Closed-loop HVAC auto-sizing drafter & auditor (`hvac/drafter.py`,
   `hvac/models.py`, `hvac/auditor.py`) with GB 50736 economic DNs, `HVAC_VALVE_BAL`
   symbols, `Kv` & `preset_turns` (`圈`) callouts, and 《水力平衡与阀门权度整定表》
   (`S >= 0.30`, parallel loop imbalance `< 5%`) + adversarial tamper detection.
3. Pillar 5a (BIM-Graph): Joint Tianzheng BIM semantic graph (`hvac/tianzheng_graph.py`,
   `hvac/tianzheng_proxy.py`, `build_hvac_load_model_from_bim_graph`) fusing `TDbAxis`,
   `TDbWall`, and eccentric `TDbColumn` entities into `cad-bim-semantic-graph/v1`.
4. Pillar 5a (P&ID Netlist): Curve-native P&ID topological netlist engine
   (`process/netlist.py`, `process/checks.py`) over `LINE`/`ARC`/`LWPOLYLINE`/`SPLINE`/`ELLIPSE`
   with jumper bridges and 4 exact coordinate/handle defect detectors.
"""

from __future__ import annotations

from pathlib import Path
import ezdxf
import pytest

from cad_skill_core.civil.bridge_calc import optimize_bridge_design, run_full_bridge_calculation
from cad_skill_core.civil.bridge_drawings import generate_full_bridge_drawing_set
from cad_skill_core.civil.sheet_packer import (
    STANDARD_GB_SCALES,
    ViewBox,
    pack_sheet_views,
    verify_packed_sheet_plan,
)
from cad_skill_core.hvac.auditor import audit_hvac_drawing_set, audit_single_hvac_dxf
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
    ScheduleEntry,
)


def test_wp9c_declarative_sheet_packer_gb_scales_and_collision_free() -> None:
    for sheet_size in ("A3", "A2", "A1"):
        plan = pack_sheet_views(
            sheet_size=sheet_size,
            views=[
                ViewBox("bridge_elevation", 120.0, 22.0, preferred_scales=(200, 300, 400, 500), margin_mm=8.0, real_unit="m", anchor_hint="top_left"),
                ViewBox("pier_detail", 15.5, 12.0, preferred_scales=(75, 100, 150, 200), margin_mm=8.0, real_unit="m", anchor_hint="bottom_left"),
                ViewBox("bearing_chain", 2.4, 0.8, preferred_scales=(20, 25, 50), margin_mm=8.0, real_unit="m", anchor_hint="top_right"),
            ],
        )
        ver = verify_packed_sheet_plan(plan)
        assert ver["passed"] is True, (sheet_size, ver)
        assert plan.overflow_count == 0
        assert plan.collision_count == 0
        for pv in plan.views:
            assert int(round(pv.scale_denom)) in STANDARD_GB_SCALES

    # Deliberately impossible min_scale constraint raises deterministic VIEWBOX_OVERFLOW
    with pytest.raises(ValueError, match="VIEWBOX_OVERFLOW"):
        pack_sheet_views(
            sheet_size="A3",
            views=[ViewBox("impossible_giant", 500.0, 200.0, min_scale="1:100", real_unit="m")],
        )


def test_wp9c_custom_bridges_zero_overflow_zero_readfile_and_whole_bridge_optimizer(tmp_path: Path) -> None:
    opt_auto = optimize_bridge_design(
        {"num_spans": 3, "standard_span_m": 40.0, "deck_width_m": 16.0, "pier_height_m": 7.5, "girder_type": "auto"}
    )
    assert opt_auto["status"] == "passed"
    assert opt_auto["feasible_combinations_count"] > 0
    best = opt_auto["best_design"]
    margins = best["compliance_margins"]
    assert margins["all_checks_passed"] is True
    assert margins["uls_flexure_ratio"] >= 1.0
    assert margins["uls_shear_ratio"] >= 1.0
    assert margins["sls_crack_reserve_mpa"] >= 0.0
    assert margins["sls_deflection_ratio"] >= 1.0
    assert margins["pier_axial_buckling_ratio"] >= 1.0
    assert margins["pile_bearing_ratio"] >= 1.0
    cb = best["cost_breakdown_cny"]
    assert cb["total_cost_cny"] == pytest.approx(
        cb["superstructure_cny"] + cb["substructure_pier_cny"] + cb["pile_foundation_cny"],
        abs=1.0,
    )

    opt_box = optimize_bridge_design(
        {"num_spans": 3, "standard_span_m": 40.0, "deck_width_m": 16.0, "girder_type": "box_girder"}
    )
    assert opt_box["status"] == "passed"
    assert opt_box["best_design"]["superstructure"]["girder_type"] == "box_girder"

    orig_readfile = ezdxf.readfile
    readfile_calls = [0]

    def _spy_readfile(*args, **kwargs):
        readfile_calls[0] += 1
        return orig_readfile(*args, **kwargs)

    for case_name, params in [
        ("3x40m_4col", {"preset": "custom", "num_spans": 3, "standard_span_m": 40.0, "deck_width_m": 15.0, "n_columns": 4}),
        ("5x35m_16m", {"preset": "custom", "num_spans": 5, "standard_span_m": 35.0, "deck_width_m": 16.0, "n_columns": 3}),
    ]:
        calc = run_full_bridge_calculation(params)
        assert calc["failed_checks"] == [], (case_name, calc["failed_checks"])

        readfile_calls[0] = 0
        ezdxf.readfile = _spy_readfile
        try:
            res = generate_full_bridge_drawing_set(
                params,
                tmp_path / case_name,
                render_png=False,
                generate_figures=False,
                generate_thesis_docx=False,
            )
        finally:
            ezdxf.readfile = orig_readfile

        assert readfile_calls[0] == 0, f"{case_name} unexpectedly invoked ezdxf.readfile {readfile_calls[0]} times"
        assert res["status"] == "passed", (case_name, res["failed_drawings"])
        assert res["failed_drawings"] == []
        packed_found = 0
        for sh in res["sheets"]:
            assert sh["verified"] is True, (case_name, sh["drawing_no"], sh["verify_issues"])
            p_plan = sh.get("packed_sheet_plan")
            if p_plan is not None:
                packed_found += 1
                assert p_plan["overflow_count"] == 0
                assert p_plan["collision_count"] == 0
                assert p_plan["scale_label"] == sh["scale_label"]
                for pv in p_plan["views"]:
                    assert int(round(pv["scale_denom"])) in STANDARD_GB_SCALES
        assert packed_found >= 6


def test_wp9c_hvac_auto_size_closed_loop_drafter_and_auditor(tmp_path: Path) -> None:
    base_doc = ezdxf.new("R2010")
    bmsp = base_doc.modelspace()
    for x in range(0, 25000, 6000):
        bmsp.add_line((x, 0), (x, 14000), dxfattribs={"layer": "WALL"})
    for y in (0, 6000, 8000, 14000):
        bmsp.add_line((0, y), (24000, y), dxfattribs={"layer": "WALL"})
    for cx in (0, 6000, 12000, 18000, 24000):
        for cy in (0, 14000):
            bmsp.add_lwpolyline(
                [(cx - 250, cy - 250), (cx + 250, cy - 250), (cx + 250, cy + 250), (cx - 250, cy + 250)],
                close=True,
                dxfattribs={"layer": "COLUMN"},
            )
    base_dxf = tmp_path / "arch_base.dxf"
    base_doc.saveas(base_dxf)

    fl_grid = {
        "sheet_outer_bounds_mm": [-15000.0, -12000.0, 69100.0, 47400.0],
        "building_origin_mm": [0.0, 0.0],
        "building_length_mm": 24000.0,
        "building_width_mm": 14000.0,
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0, 24000.0],
        "x_axis_labels": ["1", "2", "3", "4", "5"],
        "y_axes_mm": [0.0, 6000.0, 8000.0, 14000.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    rads: list[RadiatorGroupNode] = []
    segs: list[PipeSegmentEdge] = [
        PipeSegmentEdge("G1", "supply_main", "DN15", (0, 7000, 16000), (6000, 7000, 16000), 12.0, 3500, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("G2", "supply_main", "DN15", (6000, 7000, 16000), (12000, 7000, 16000), 18.0, 2500, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("G3", "supply_main", "DN15", (12000, 7000, 16000), (20000, 7000, 16000), 25.0, 1500, from_node="MS1", to_node="MS2"),
        PipeSegmentEdge("H1", "return_main", "DN15", (6000, 7000, -500), (0, 7000, -500), 12.0, 3500, from_node="MR0", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("H2", "return_main", "DN15", (12000, 7000, -500), (6000, 7000, -500), 18.0, 2500, from_node="MR1", to_node="MR0"),
        PipeSegmentEdge("H3", "return_main", "DN15", (20000, 7000, -500), (12000, 7000, -500), 25.0, 1500, from_node="MR2", to_node="MR1"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN15", (5850, 13000, 16000), (5850, 13000, 0), 16.5, 1000, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN15", (6150, 13000, 16000), (6150, 13000, -500), 17.0, 1000, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN15", (11850, 13000, 16000), (11850, 13000, 0), 16.5, 1000, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN15", (12150, 13000, 16000), (12150, 13000, -500), 17.0, 1000, from_node="L2_R", to_node="MR1"),
        PipeSegmentEdge("L3-S", "riser_supply", "DN15", (19850, 1000, 16000), (19850, 1000, 0), 16.5, 1500, from_node="MS2", to_node="L3_S"),
        PipeSegmentEdge("L3-R", "riser_return", "DN15", (20150, 1000, 16000), (20150, 1000, -500), 17.0, 1500, from_node="L3_R", to_node="MR2"),
    ]
    for fl in range(1, 6):
        z_m = (fl - 1) * 3.3
        for rid, rx, ry, secs in [("L1", 6000, 13400, 10), ("L2", 12000, 13400, 10), ("L3", 20000, 600, 15)]:
            nid = f"RAD-{rid}-{fl}F"
            rads.append(RadiatorGroupNode(nid, fl, f"{fl}0{rid[-1]}", "室", rid, "TZ4-6-5", secs, (secs,), rx, ry, z_m))
            segs.append(PipeSegmentEdge(f"BS-{nid}", "branch_supply", "DN15", (rx - 150, ry, z_m * 1000), (rx, ry, z_m * 1000), 1.0, 200, from_node=f"{rid}_S", to_node=nid))
            segs.append(PipeSegmentEdge(f"BR-{nid}", "branch_return", "DN15", (rx, ry, z_m * 1000), (rx + 150, ry, z_m * 1000), 1.0, 200, from_node=nid, to_node=f"{rid}_R"))

    undersized_model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="暖通自动选径闭环出图测试",
        organization="测试设计院",
        advisors="李工",
        design_standard="GB 50736-2012",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "return_arrangement": "direct",
            "story_height_m": 3.3,
            "total_heat_load_kw": 101.5,
            "total_radiator_sections": 175,
            "total_radiator_groups": 15,
            "entrance_supply_dn": "DN15",
        },
        building_grid={"building_length_mm": 24000.0, "building_width_mm": 14000.0, "floors": {f"{f}F": fl_grid for f in range(1, 6)}},
        risers=[
            RiserGroupNode("L1", "2轴", "101~501", "north", 0, 6000.0, 13000.0, -150, 150, (1, 2, 3, 4, 5), 29000, 1000, 50, {f"{f}F": 10 for f in range(1, 6)}, {"5F_to_4F": "DN15", "4F_to_3F": "DN15", "3F_to_2F": "DN15", "2F_to_1F": "DN15"}, 14.0, 0),
            RiserGroupNode("L2", "3轴", "102~502", "north", 1, 12000.0, 13000.0, -150, 150, (1, 2, 3, 4, 5), 29000, 1000, 50, {f"{f}F": 10 for f in range(1, 6)}, {"5F_to_4F": "DN15", "4F_to_3F": "DN15", "3F_to_2F": "DN15", "2F_to_1F": "DN15"}, 22.0, 0),
            RiserGroupNode("L3", "4轴", "103~503", "south", 2, 20000.0, 1000.0, -150, 150, (1, 2, 3, 4, 5), 43500, 1500, 75, {f"{f}F": 15 for f in range(1, 6)}, {"5F_to_4F": "DN15", "4F_to_3F": "DN15", "3F_to_2F": "DN15", "2F_to_1F": "DN15"}, 34.0, 0),
        ],
        radiators=rads,
        pipe_segments=segs,
        schedule_entries=[ScheduleEntry(1, "散热器", "四柱散热器", "TZ4-6-5", "片", "175", "全楼")],
    )

    p1 = generate_hvac_floor_plan_sheet(undersized_model, base_dxf, tmp_path / "暖施-01.dxf", plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="首层供暖平面图", auto_size=True)
    p2 = generate_hvac_floor_plan_sheet(undersized_model, base_dxf, tmp_path / "暖施-02.dxf", plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="二至四层供暖平面图", auto_size=True)
    p3 = generate_hvac_floor_plan_sheet(undersized_model, base_dxf, tmp_path / "暖施-03.dxf", plan_mode="top_5f", drawing_no="暖施-03", sheet_title="五层供暖平面图", auto_size=True)
    p4 = generate_hvac_axonometric_sheet(undersized_model, tmp_path / "暖施-04.dxf", auto_size=True)
    p5 = generate_hvac_notes_and_schedule_sheet(undersized_model, tmp_path / "暖施-05.dxf", auto_size=True)

    opt_model = p4["optimized_model"]
    assert p4["hydraulic_sizing"]["min_valve_authority"] >= 0.30
    assert p4["hydraulic_sizing"]["after_imbalance_pct"] < 5.0
    assert all(r["preset_turns"] >= 1.0 for r in p4["hydraulic_sizing"]["riser_balancing_schedule"])

    audit_res = audit_hvac_drawing_set(
        opt_model,
        {
            "plan_1f": Path(p1["dxf_path"]),
            "plan_2_4f": Path(p2["dxf_path"]),
            "plan_5f": Path(p3["dxf_path"]),
            "axonometric": Path(p4["dxf_path"]),
            "notes_schedule": Path(p5["dxf_path"]),
        },
        require_balancing_audit=True,
    )
    assert audit_res["overall_passed"] is True, audit_res["issues"]
    assert audit_res["error_count"] == 0
    assert audit_res["warning_count"] == 0
    for sk, srep in audit_res["sheets"].items():
        assert srep["text_overlap_count"] == 0
        assert srep["balancing_audit"]["has_balancing_schedule_table"] is True
        if sk != "notes_schedule":
            assert srep["balancing_audit"]["balancing_valve_symbol_count"] >= 3

    # Adversarial red-team tamper check: corrupt valve authority S=0.18 (<0.30) & stale pipe DN on axonometric DXF
    tampered_doc = ezdxf.readfile(p4["dxf_path"])
    for ent in tampered_doc.modelspace():
        if ent.dxftype() == "TEXT":
            t_s = str(ent.dxf.text)
            if t_s.startswith("S="):
                ent.dxf.text = "S=0.18"
            elif t_s.startswith("G1 "):
                ent.dxf.text = "G1 DN15"
    tampered_path = tmp_path / "tampered_axon.dxf"
    tampered_doc.saveas(tampered_path)
    tampered_rep = audit_single_hvac_dxf(tampered_path, model=opt_model, sheet_role="axonometric", require_balancing_audit=True)
    assert tampered_rep["passed"] is False
    codes = {i["code"] for i in tampered_rep["issues"]}
    assert "HVAC_VALVE_AUTHORITY_TOO_LOW" in codes
    assert "HVAC_PIPE_DN_CALLOUT_MISMATCH" in codes


def test_wp9c_curve_native_pid_netlist_clean_and_four_defect_detectors(tmp_path: Path) -> None:
    import math
    from cad_skill_core.process.checks import build_check_markers
    from cad_skill_core.process.netlist import extract_pid_netlist, verify_pid_netlist

    def _add_pid_blocks(doc: ezdxf.document.Drawing) -> None:
        blk_p = doc.blocks.new(name="PID_PUMP")
        blk_p.add_circle((0.0, 0.0), 6.0, dxfattribs={"layer": "0"})
        blk_p.add_lwpolyline([(-6.0, -6.0), (6.0, -6.0), (0.0, -9.0)], close=True, dxfattribs={"layer": "0"})

        blk_r = doc.blocks.new(name="PID_REACTOR")
        blk_r.add_lwpolyline([(-10.0, -16.0), (10.0, -16.0), (10.0, 16.0), (-10.0, 16.0)], close=True, dxfattribs={"layer": "0"})

        blk_cv = doc.blocks.new(name="PID_CHECK_VALVE")
        blk_cv.add_lwpolyline([(-4.0, -3.0), (-4.0, 3.0), (4.0, 0.0)], close=True, dxfattribs={"layer": "0"})
        blk_cv.add_line((4.0, -3.5), (4.0, 3.5), dxfattribs={"layer": "0"})

        blk_hv = doc.blocks.new(name="PID_HAND_VALVE")
        blk_hv.add_lwpolyline([(-4.0, -2.8), (-4.0, 2.8), (4.0, -2.8), (4.0, 2.8)], close=True, dxfattribs={"layer": "0"})

        blk_ft = doc.blocks.new(name="PID_INSTRUMENT")
        blk_ft.add_circle((0.0, 0.0), 4.5, dxfattribs={"layer": "0"})

    # 1. Clean curve-native P&ID (SPLINE + ARC + ELLIPSE + LWPOLYLINE bulge + ARC jumper bridge -> 0 violations)
    clean_doc = ezdxf.new("R2010", setup=True)
    _add_pid_blocks(clean_doc)
    msp = clean_doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)], close=True, dxfattribs={"layer": "FRAME"})

    msp.add_blockref("PID_PUMP", (40.0, 120.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("P-101", dxfattribs={"height": 3.0, "layer": "TEXT", "insert": (34.0, 104.0)})

    msp.add_blockref("PID_CHECK_VALVE", (105.0, 120.0), dxfattribs={"layer": "VALVE", "rotation": 0.0})
    msp.add_text("CV-101", dxfattribs={"height": 2.5, "layer": "TEXT", "insert": (100.0, 126.0)})

    msp.add_blockref("PID_HAND_VALVE", (165.0, 120.0), dxfattribs={"layer": "VALVE", "rotation": 0.0})
    msp.add_text("HV-101", dxfattribs={"height": 2.5, "layer": "TEXT", "insert": (160.0, 126.0)})

    msp.add_blockref("PID_REACTOR", (250.0, 120.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("R-101", dxfattribs={"height": 3.2, "layer": "TEXT", "insert": (244.0, 140.0)})

    # SPLINE process line passing cleanly from P-101 through CV-101 & HV-101 into R-101
    msp.add_spline([(46.0, 120.0), (80.0, 120.0), (165.0, 120.0), (240.0, 120.0)], dxfattribs={"layer": "PIPE-MAIN"})
    msp.add_text("PL-101-DN80-CS", dxfattribs={"height": 2.8, "layer": "TEXT", "insert": (118.0, 122.5)})

    # Instrument impulse + dashed signal line
    msp.add_blockref("PID_INSTRUMENT", (135.0, 152.0), dxfattribs={"layer": "INSTR"})
    msp.add_text("FT-101", dxfattribs={"height": 2.4, "layer": "TEXT", "insert": (131.0, 151.0)})
    msp.add_line((135.0, 120.0), (135.0, 147.5), dxfattribs={"layer": "INSTR-SIG", "linetype": "DASHED"})

    # Orthogonal cooling-water pipe stepping OVER PL-101 at x=195 via a semicircular ARC jumper bridge!
    msp.add_blockref("PID_PUMP", (195.0, 55.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("P-201", dxfattribs={"height": 3.0, "layer": "TEXT", "insert": (190.0, 41.0)})
    msp.add_blockref("PID_REACTOR", (195.0, 210.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("E-201", dxfattribs={"height": 3.0, "layer": "TEXT", "insert": (190.0, 230.0)})
    msp.add_line((195.0, 61.0), (195.0, 116.5), dxfattribs={"layer": "PIPE-CW"})
    msp.add_arc((195.0, 120.0), 3.5, start_angle=-90.0, end_angle=90.0, dxfattribs={"layer": "PIPE-CW"})
    msp.add_line((195.0, 123.5), (195.0, 194.0), dxfattribs={"layer": "PIPE-CW"})
    msp.add_text("CW-201-DN50", dxfattribs={"height": 2.6, "layer": "TEXT", "insert": (198.0, 165.0)})

    # ELLIPSE + ARC overhead vapor return line from R-101 top (250, 136) to E-201 right (205, 214)
    msp.add_ellipse(
        center=(250.0, 175.0),
        major_axis=(0.0, 39.0),
        ratio=0.5,
        start_param=0.0,
        end_param=math.pi,
        dxfattribs={"layer": "PIPE-VAP"},
    )
    msp.add_lwpolyline([(250.0, 214.0, 0.0, 0.0, 0.15), (205.0, 214.0, 0.0, 0.0, 0.0)], dxfattribs={"layer": "PIPE-VAP"})
    msp.add_text("VP-301-DN65", dxfattribs={"height": 2.6, "layer": "TEXT", "insert": (222.0, 218.0)})

    clean_path = tmp_path / "pid_clean.dxf"
    clean_doc.saveas(clean_path)

    netlist_clean = extract_pid_netlist(clean_path, snap_tol_mm=2.0)
    assert netlist_clean["schema"] == "cad-pid-netlist/v1"
    assert netlist_clean["jumper_bridge_count"] >= 1
    ver_clean = verify_pid_netlist(netlist_clean)
    assert ver_clean["passed"] is True, ver_clean["violations"]
    assert ver_clean["violation_count"] == 0

    # 2. Defective P&ID injecting all 4 topological hazards -> verify exact (x, y) & handle witnesses
    bad_doc = ezdxf.new("R2010", setup=True)
    _add_pid_blocks(bad_doc)
    bmsp = bad_doc.modelspace()

    bmsp.add_blockref("PID_PUMP", (40.0, 100.0), dxfattribs={"layer": "EQUIP"})
    bmsp.add_text("P-101", dxfattribs={"height": 3.0, "layer": "TEXT", "insert": (34.0, 84.0)})
    # Reversed check valve (rotation=180 points back toward pump P-101!)
    cv_rev = bmsp.add_blockref("PID_CHECK_VALVE", (110.0, 100.0), dxfattribs={"layer": "VALVE", "rotation": 180.0})
    bmsp.add_text("CV-101", dxfattribs={"height": 2.5, "layer": "TEXT", "insert": (105.0, 106.0)})
    bmsp.add_blockref("PID_REACTOR", (220.0, 100.0), dxfattribs={"layer": "EQUIP"})
    bmsp.add_text("R-101", dxfattribs={"height": 3.0, "layer": "TEXT", "insert": (214.0, 120.0)})
    bmsp.add_spline([(46.0, 100.0), (110.0, 100.0), (210.0, 100.0)], dxfattribs={"layer": "PIPE-MAIN"})
    bmsp.add_text("PL-101-DN80", dxfattribs={"height": 2.8, "layer": "TEXT", "insert": (140.0, 103.0)})

    # Defect 1: Dangling unterminated branch ending in mid-air at (155.0, 58.0)
    dangling_ent = bmsp.add_line((155.0, 100.0), (155.0, 58.0), dxfattribs={"layer": "PIPE-MAIN"})

    # Defect 2 + Defect 4: Unlabelled curved SPLINE crossing straight across PL-101 at (175.0, 100.0) without jumper!
    bmsp.add_blockref("PID_PUMP", (175.0, 40.0), dxfattribs={"layer": "EQUIP"})
    bmsp.add_text("P-301", dxfattribs={"height": 2.8, "layer": "TEXT", "insert": (170.0, 26.0)})
    bmsp.add_blockref("PID_REACTOR", (175.0, 170.0), dxfattribs={"layer": "EQUIP"})
    bmsp.add_text("V-301", dxfattribs={"height": 2.8, "layer": "TEXT", "insert": (170.0, 190.0)})
    cross_spline = bmsp.add_spline([(175.0, 46.0), (175.0, 100.0), (175.0, 154.0)], dxfattribs={"layer": "PIPE-PROC"})

    bad_path = tmp_path / "pid_defective.dxf"
    bad_doc.saveas(bad_path)

    ver_bad = verify_pid_netlist(bad_path, snap_tol_mm=2.0)
    assert ver_bad["passed"] is False
    by_code: dict[str, list[dict]] = {}
    for v in ver_bad["violations"]:
        by_code.setdefault(v["code"], []).append(v)
        assert v["handle"]
        assert len(v["handles"]) >= 1

    assert "DANGLING_NET_END" in by_code
    assert any(math.hypot(v["x"] - 155.0, v["y"] - 58.0) <= 2.5 and str(dangling_ent.dxf.handle) in v["handles"] for v in by_code["DANGLING_NET_END"])

    assert "UNLABELLED_STREAM" in by_code
    assert any(str(cross_spline.dxf.handle) in v["handles"] for v in by_code["UNLABELLED_STREAM"])

    assert "CHECK_VALVE_DIRECTION_CONFLICT" in by_code
    assert any(math.hypot(v["x"] - 110.0, v["y"] - 100.0) <= 2.5 and str(cv_rev.dxf.handle) in v["handles"] for v in by_code["CHECK_VALVE_DIRECTION_CONFLICT"])

    assert "UNINTENDED_CROSS_CONNECTION" in by_code
    assert any(math.hypot(v["x"] - 175.0, v["y"] - 100.0) <= 2.5 and str(cross_spline.dxf.handle) in v["handles"] for v in by_code["UNINTENDED_CROSS_CONNECTION"])

    # Also verify wiring through process/checks.py (`include_pid_netlist=True`)
    chk_markers = build_check_markers(bad_path, journal={"domain": "pid", "stages": []}, include_pid_netlist=True)
    assert "pid_netlist" in chk_markers
    assert chk_markers["pid_verification"]["passed"] is False


def test_wp9c_tianzheng_bim_graph_eccentric_column_snapping_rooms_and_hvac_load(tmp_path: Path) -> None:
    import math
    import struct
    from ezdxf.entities import DXFClass
    from cad_skill_core.hvac.models import build_hvac_load_model_from_bim_graph
    from cad_skill_core.hvac.tianzheng_graph import build_tianzheng_bim_graph
    from cad_skill_core.hvac.tianzheng_proxy import (
        inspect_and_decode_tianzheng,
        reconstruct_tianzheng_entities_in_doc,
    )

    def _make_proxy_block(handle_hex: str, layer: str, cid: int, payload: bytes) -> str:
        return "\n".join(
            [
                "0", "ACAD_PROXY_ENTITY",
                "5", handle_hex,
                "8", layer,
                "100", "AcDbEntity",
                "100", "AcDbProxyEntity",
                "90", "498",
                "91", str(cid),
                "92", "8",
                "310", "0800000000000000",
                "93", str(len(payload) * 8),
                "310", payload.hex().upper(),
            ]
        )

    doc = ezdxf.new("R2010")
    doc.classes.add_required_classes("AC1024")
    cls_axis = DXFClass.new(dxfattribs={"name": "TCH_AXIS", "cpp_class_name": "TDbAxis", "app_name": "TArch"})
    cls_wall = DXFClass.new(dxfattribs={"name": "TCH_WALL", "cpp_class_name": "TDbWall", "app_name": "TArch"})
    cls_col = DXFClass.new(dxfattribs={"name": "TCH_COLUMN", "cpp_class_name": "TDbColumn", "app_name": "TArch"})
    cls_dim = DXFClass.new(dxfattribs={"name": "TCH_DIMENSION2", "cpp_class_name": "TDbDimension2", "app_name": "TArch"})
    for c in (cls_axis, cls_wall, cls_col, cls_dim):
        doc.classes.register(c)
    for lyr in ("AXIS", "WALL", "COLUMN", "PUB_DIM", "ARCH-TEXT"):
        if lyr not in doc.layers:
            doc.layers.add(lyr)

    msp = doc.modelspace()
    msp.add_lwpolyline([(-2500.0, -2500.0), (12500.0, -2500.0), (12500.0, 10500.0), (-2500.0, 10500.0)], close=True, dxfattribs={"layer": "PUB_DIM"})
    # Room labels inside 2x2 grid bays: X in [0, 5000, 10000], Y in [0, 4000, 8000] (each room = 5m x 4m = 20 m^2)
    msp.add_text("101 办公室", dxfattribs={"layer": "ARCH-TEXT", "height": 300.0, "insert": (2000.0, 1800.0)})
    msp.add_text("102 会议室", dxfattribs={"layer": "ARCH-TEXT", "height": 300.0, "insert": (7000.0, 1800.0)})
    msp.add_text("103 研发室", dxfattribs={"layer": "ARCH-TEXT", "height": 300.0, "insert": (2000.0, 5800.0)})
    msp.add_text("104 实验室", dxfattribs={"layer": "ARCH-TEXT", "height": 300.0, "insert": (7000.0, 5800.0)})

    dxf_p = tmp_path / "messy_tianzheng_2x2.dxf"
    doc.saveas(dxf_p)
    saved_classes = [str(c.dxf.name) for c in ezdxf.readfile(dxf_p).classes]
    cid_axis = 500 + saved_classes.index("TCH_AXIS")
    cid_wall = 500 + saved_classes.index("TCH_WALL")
    cid_col = 500 + saved_classes.index("TCH_COLUMN")
    cid_dim = 500 + saved_classes.index("TCH_DIMENSION2")

    raw_blocks: list[str] = []
    h_seq = 0xA100

    # 1. Six TDbAxis proxies (X = 0, 5000, 10000; Y = 0, 4000, 8000)
    for xv, lbl in [(0.0, "1"), (5000.0, "2"), (10000.0, "3")]:
        h_seq += 1
        pay = b"\x00" * 48 + struct.pack("<6d", xv, -1200.0, 0.0, xv, 9200.0, 0.0) + b"\x00" * 8 + lbl.encode("utf-8") + b"\x00" * 16
        raw_blocks.append(_make_proxy_block(f"{h_seq:X}", "AXIS", cid_axis, pay))
    for yv, lbl in [(0.0, "A"), (4000.0, "B"), (8000.0, "C")]:
        h_seq += 1
        pay = b"\x00" * 48 + struct.pack("<6d", -1200.0, yv, 0.0, 11200.0, yv, 0.0) + b"\x00" * 8 + lbl.encode("utf-8") + b"\x00" * 16
        raw_blocks.append(_make_proxy_block(f"{h_seq:X}", "AXIS", cid_axis, pay))

    # 2. Twelve TDbWall proxies stopping 220 mm short at column faces (realistic unjoined CAD wall gaps!)
    wall_segs = [
        # Horizontal walls along Y = 0, 4000, 8000 across bays [0..5000] and [5000..10000]
        (220.0, 0.0, 4780.0, 0.0), (5220.0, 0.0, 9780.0, 0.0),
        (220.0, 4000.0, 4780.0, 4000.0), (5220.0, 4000.0, 9780.0, 4000.0),
        (220.0, 8000.0, 4780.0, 8000.0), (5220.0, 8000.0, 9780.0, 8000.0),
        # Vertical walls along X = 0, 5000, 10000 across bays [0..4000] and [4000..8000]
        (0.0, 220.0, 0.0, 3780.0), (0.0, 4220.0, 0.0, 7780.0),
        (5000.0, 220.0, 5000.0, 3780.0), (5000.0, 4220.0, 5000.0, 7780.0),
        (10000.0, 220.0, 10000.0, 3780.0), (10000.0, 4220.0, 10000.0, 7780.0),
    ]
    for x1, y1, x2, y2 in wall_segs:
        h_seq += 1
        coords = struct.pack("<6d", x1, y1, 0.0, x2, y2, 0.0)
        pay = b"\x00" * 56 + bytes(b ^ 0x5B for b in coords) + b"\x00" * 24
        raw_blocks.append(_make_proxy_block(f"{h_seq:X}", "WALL", cid_wall, pay))

    # 3. Nine eccentric off-grid 500x500 mm TDbColumn proxies shifted by (+150, -120) mm from grid intersections
    for gx in (0.0, 5000.0, 10000.0):
        for gy in (0.0, 4000.0, 8000.0):
            h_seq += 1
            pay = b"\xff" * 24 + struct.pack("<6d", gx + 150.0, gy - 120.0, 0.0, 500.0, 500.0, 0.0) + b"\xff" * 16
            raw_blocks.append(_make_proxy_block(f"{h_seq:X}", "COLUMN", cid_col, pay))

    # 4. Unsupported TCH_DIMENSION2 proxy that MUST remain preserved when remove_all_proxies=False
    h_seq += 1
    dim_pay = b"\x00" * 48 + struct.pack("<6d", 0.0, -800.0, 0.0, 5000.0, -800.0, 0.0) + b"\x00" * 16
    raw_blocks.append(_make_proxy_block(f"{h_seq:X}", "PUB_DIM", cid_dim, dim_pay))

    txt = dxf_p.read_text(encoding="utf-8")
    dxf_p.write_text(txt.replace("  2\nENTITIES\n", "  2\nENTITIES\n" + "\n".join(raw_blocks) + "\n", 1), encoding="utf-8")

    decoded = inspect_and_decode_tianzheng(dxf_p)
    assert decoded["decoded_axis_count"] == 6
    assert len(decoded["walls"]) == 12
    assert len(decoded["columns"]) == 9

    bim = build_tianzheng_bim_graph(dxf_p, axis_snap_tol_mm=350.0, wall_gap_heal_mm=350.0)
    assert bim["schema"] == "cad-bim-semantic-graph/v1"
    assert bim["summary"]["axis_count"] == 6
    assert bim["summary"]["grid_node_count"] == 9
    assert bim["summary"]["column_count"] == 9
    assert bim["summary"]["snapped_column_count"] == 9
    for col in bim["columns"]:
        assert col["snap_mode"] == "grid_node"
        assert col["snap_confidence"] >= 0.80
        assert col["snapped_axis_id"] not in {"", "UNSNAPPED"}
        assert col["offset_mm"] == pytest.approx(math.hypot(150.0, 120.0), abs=1.5)

    assert bim["summary"]["room_count"] == 4
    assert bim["summary"]["total_room_area_m2"] == pytest.approx(80.0, abs=0.2)
    room_ids = {r["room_id"] for r in bim["rooms"]}
    for rm in bim["rooms"]:
        assert rm["area_m2"] == pytest.approx(20.0, abs=0.05)
        assert rm["perimeter_m"] == pytest.approx(18.0, abs=0.05)
        assert rm["exterior_wall_length_m"] == pytest.approx(9.0, abs=0.05)
        assert len(rm["adjacent_rooms"]) == 2
        assert set(rm["adjacent_rooms"]).issubset(room_ids - {rm["room_id"]})

    # Verify selective proxy preservation in reconstruct_tianzheng_entities_in_doc
    doc_rec = ezdxf.readfile(dxf_p)
    rec_stats = reconstruct_tianzheng_entities_in_doc(doc_rec, remove_proxies=True, remove_all_proxies=False)
    assert rec_stats["axes_reconstructed"] == 6
    assert rec_stats["preserved_proxy_count"] == 1

    # End-to-end BIM-Graph -> room-by-room heating/cooling load model -> auto-sized HVAC DXFs & audit!
    load_res = build_hvac_load_model_from_bim_graph(bim, floors=3, auto_size=True)
    assert load_res["schema"] == "cad-bim-hvac-load-report/v1"
    assert load_res["room_count_per_floor"] == 4
    assert load_res["total_floor_area_m2"] == pytest.approx(240.0, abs=0.5)
    assert load_res["total_heating_load_kw"] > 5.0
    assert load_res["total_cooling_load_kw"] > 5.0
    assert load_res["validation"]["valid"] is True, load_res["validation"]["issues"]

    bim_model = load_res["model"]
    ax_out = generate_hvac_axonometric_sheet(bim_model, tmp_path / "bim_暖施-04.dxf", auto_size=True)
    ns_out = generate_hvac_notes_and_schedule_sheet(bim_model, tmp_path / "bim_暖施-05.dxf", auto_size=True)
    bim_audit = audit_hvac_drawing_set(
        ax_out["optimized_model"],
        {"axonometric": Path(ax_out["dxf_path"]), "notes_schedule": Path(ns_out["dxf_path"])},
        expected_sheet_keys=["axonometric", "notes_schedule"],
        require_balancing_audit=True,
    )
    assert bim_audit["overall_passed"] is True, bim_audit["issues"]
    assert bim_audit["error_count"] == 0
