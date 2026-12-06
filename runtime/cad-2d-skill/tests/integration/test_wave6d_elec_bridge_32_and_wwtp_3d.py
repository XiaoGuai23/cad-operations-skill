"""Wave 6D Integration Tests:
1. R7-P1-9 + R6-P1-8 (`electrical/diagram_engine.py` & `electrical/sld.py`):
   - Symmetric section distribution for horizontal feeders (`orientation="left"/"right"`) on `outer_bridge`,
     `inner_bridge`, and `sectionalized` busbars + `audit_electrical_sld` section-balance & unbreakered-short checks;
   - Single-voltage-level (`total == 1`) terminal substation main-transformer branches (`inner_bridge`, `outer_bridge`,
     `single`, `double`, `one_and_half`) + `audit_electrical_sld` `expected_transformer_count` & bridge-without-xfmr rejection;
   - Lower-level (`idx > 0`) `3/2接线` (`one_and_half`) bus PT placement (`I母PT` on `I母` upward, `II母PT` on `II母` downward),
     insulated jumper-arc crossovers (`0` unbridged `WIRE`-across-`BUS` crossings), and `sld.py` piercing/PT-imbalance checks.
2. R6-P1-9 (`electrical/short_circuit_and_secondary.py`):
   - IEC 60909-0 LV voltage factor `voltage_factor_c_lv` (`1.00`, `1.05`, `1.10`, and `0.95` min-fault), `uk_pct`/`ur_pct`
     parameter aliases, `K_T` transformer correction factor, and `z_sys_lv` impedance referral consistency.
3. R7-P1-10 + R6-P2-3 + R6-P2-4 (`environmental/wwtp_yard_and_storm.py` & `wwtp_drawings.py`):
   - Exact 2-parameter `(t, s)` 3D clearance between sloped pipes and flat-ended vertical risers;
   - Strict separation of `pressure_pipe=True` nodes from open gravity manholes (zero `<= 0.25 m` collar-trim clash bypass);
   - Exact tail-step integration & runoff volume conservation for non-divisor `(storm_duration_min, time_step_min)` pairs;
   - Coherent datum shifting of default flood level, water units, and sludge elevations under Yellow Sea / absolute `ground_elevation_m`.
"""

from __future__ import annotations

from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.electrical import (
    audit_electrical_sld,
    compute_short_circuit_and_breaker_check,
    draw_diagram,
    export_dxf,
    find_axis_crossings,
    generate_electrical_sld_bundle,
)
from cad_skill_core.environmental import (
    audit_wwtp_hydraulics,
    audit_yard_piping_clashes,
    generate_wwtp_hydraulic_bundle,
    simulate_wwtp_dynamic_storm_routing,
)


# ---------------------------------------------------------------------------
# 1. R7-P1-9: Horizontal Split/Bridge Feeder Balance & 1-Level Terminal Transformers
# ---------------------------------------------------------------------------


def test_r7_p1_9_horizontal_bridge_and_sectionalized_symmetric_feeders_and_imbalance_rejection(
    tmp_path: Path,
) -> None:
    # 1) Exact TrackC-1a reproduction: Horizontal outer_bridge, inner_bridge, and sectionalized
    for idx_t, (topo, orient, feeders) in enumerate(
        (
            ("外桥", "left", ["110kV进1", "110kV进2"]),
            ("内桥", "right", ["110kV进1", "110kV进2"]),
            ("单母分段", "left", ["10kV出1", "10kV出2", "10kV出3", "10kV出4"]),
        )
    ):
        spec_h = {
            "title": f"110kV {topo}水平进出线主接线",
            "voltage_levels": [
                {
                    "name": "110kV",
                    "bus": topo,
                    "orientation": orient,
                    "feeders": feeders,
                    "transformers": ["1#主变", "2#主变"],
                },
                {"name": "10kV", "bus": "单母分段", "feeders": ["10kV馈1", "10kV馈2"]},
            ],
        }
        out_dir = tmp_path / f"horiz_case_{idx_t}"
        bundle = generate_electrical_sld_bundle(spec_h, out_dir, stem="horiz_ok")
        assert bundle["status"] == "passed", bundle["sld_audit"]

        dxf_p = out_dir / "horiz_ok.dxf"
        aud = audit_electrical_sld(dxf_p)
        assert aud["status"] == "passed", aud["connectivity_checks"]
        assert aud["connectivity_checks"]["section_balance_failures"] == []

        if topo in ("外桥", "内桥"):
            bchk = aud["connectivity_checks"]["bridge_topology_checks"][0]
            assert bchk["passed"] is True
            assert bchk["section_feeder_counts"] == [1, 1]
            assert bchk["section_transformer_hv_counts"] == [1, 1]

    # 2) Craft pre-fix defective DXF where BOTH disconnector-only outer_bridge feeders land on Section I (0 on Section II)
    bad_dxf = tmp_path / "bad_horiz_outer_both_sec1.dxf"
    good_diag = draw_diagram(
        {
            "title": "110kV 外桥水平进线主接线",
            "voltage_levels": [
                {
                    "name": "110kV",
                    "bus": "外桥",
                    "orientation": "left",
                    "feeders": ["110kV进1", "110kV进2"],
                    "transformers": ["1#主变", "2#主变"],
                },
                {"name": "10kV", "bus": "单母分段", "feeders": ["10kV出1", "10kV出2"]},
            ],
        }
    )
    export_dxf(good_diag, bad_dxf)
    doc = ezdxf.readfile(bad_dxf)
    msp = doc.modelspace()
    # Delete the right-hand horizontal feeder (> x=348) and add a second unbreakered feeder on Section I left end (x=92, y=236)
    for ent in list(msp):
        if ent.dxftype() == "LINE" and max(ent.dxf.start.x, ent.dxf.end.x) > 348.5 and ent.dxf.layer in {"WIRE", "EQUIP"}:
            msp.delete_entity(ent)
        elif ent.dxftype() == "CIRCLE" and abs(ent.dxf.center.x - 348.0) < 1.5 and abs(ent.dxf.center.y - 222.0) < 1.5:
            msp.delete_entity(ent)
    msp.add_line((92.0, 210.0), (92.0, 240.0), dxfattribs={"layer": "BUS"})
    msp.add_circle((92.0, 236.0), 0.6, dxfattribs={"layer": "EQUIP"})
    msp.add_line((92.0, 236.0), (82.0, 236.0), dxfattribs={"layer": "WIRE"})
    msp.add_line((82.0, 234.5), (82.0, 237.5), dxfattribs={"layer": "EQUIP"})
    msp.add_line((78.0, 234.5), (78.0, 237.5), dxfattribs={"layer": "EQUIP"})
    msp.add_line((78.0, 236.0), (81.5, 239.0), dxfattribs={"layer": "EQUIP"})
    msp.add_line((78.0, 236.0), (65.0, 236.0), dxfattribs={"layer": "WIRE"})
    doc.saveas(bad_dxf)

    bad_aud = audit_electrical_sld(bad_dxf, expected_topology="outer_bridge")
    assert bad_aud["status"] == "failed"
    issues_blob = " ".join(bad_aud["connectivity_checks"]["issues"])
    assert "multiple_unbreakered_feeders_shorted_on_section" in issues_blob
    assert "split_bus_feeder_imbalance" in issues_blob


def test_r7_p1_9_single_level_terminal_substation_transformers_and_missing_xfmr_audit(
    tmp_path: Path,
) -> None:
    # 1) Exact TrackC-1b reproduction: 1-voltage-level terminal outer_bridge, inner_bridge, single, double, and 3/2 SLDs
    for topo, expect_hv_brk_prefix in (
        ("外桥接线", "隔离开关-断路器-主变"),
        ("内桥接线", "隔离开关-主变"),
        ("单母分段", "隔离开关-断路器-主变"),
        ("双母线", "隔离开关-断路器-主变"),
        ("3/2接线", None),
    ):
        spec_1lv = {
            "title": f"110kV 终端变电站{topo}主接线图",
            "voltage_levels": [
                {
                    "name": "110kV",
                    "bus": topo,
                    "feeders": ["110kV进线1", "110kV进线2"],
                    "transformers": ["1#主变", "2#主变"],
                }
            ],
        }
        diag = draw_diagram(spec_1lv)
        xfmr_texts = [e.data["text"] for e in diag.entities if e.kind == "text" and "主变" in e.data["text"]]
        assert "1#主变" in xfmr_texts and "2#主变" in xfmr_texts

        if expect_hv_brk_prefix is not None:
            tx1_stage = next(st for st in diag.stages if st["key"] == "L1-tx-1")
            assert tx1_stage["basis"]["设备"] == expect_hv_brk_prefix

        out_dir = tmp_path / f"term_{topo.replace('/', '_')}"
        bundle = generate_electrical_sld_bundle(spec_1lv, out_dir, stem="term_sld")
        assert bundle["status"] == "passed", bundle["sld_audit"]

        dxf_p = out_dir / "term_sld.dxf"
        aud = audit_electrical_sld(dxf_p, expected_topology=topo, expected_transformer_count=2)
        assert aud["status"] == "passed", aud
        assert aud["equipment_checks"]["detected_transformer_count"] == 2
        assert aud["equipment_checks"]["expected_transformer_count"] == 2

    # 2) Verify `audit_electrical_sld` FAILS when a 1-level outer_bridge / inner_bridge DXF omits main transformers!
    no_xfmr_spec = {
        "title": "110kV 终端变电站外桥主接线图",
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "外桥接线",
                "feeders": ["110kV进线1", "110kV进线2"],
            }
        ],
    }
    no_xfmr_dxf = tmp_path / "outer_bridge_missing_xfmr.dxf"
    export_dxf(draw_diagram(no_xfmr_spec), no_xfmr_dxf)

    aud_topo_fail = audit_electrical_sld(no_xfmr_dxf, expected_topology="outer_bridge")
    assert aud_topo_fail["status"] == "failed"
    assert any("BRIDGE_BREAKER_PLACEMENT_INVERTED" in iss for iss in aud_topo_fail["connectivity_checks"]["issues"])

    aud_cnt_fail = audit_electrical_sld(no_xfmr_dxf, expected_transformer_count=2)
    assert aud_cnt_fail["status"] == "failed"
    assert any("missing_main_transformer_symbols" in iss for iss in aud_cnt_fail["equipment_checks"]["issues"])


# ---------------------------------------------------------------------------
# 2. R6-P1-8: Non-Top-Level `3/2` PT Placement, Zero Wire-Bus Crossings & Piercing Audit
# ---------------------------------------------------------------------------


def test_r6_p1_8_lower_level_one_and_half_pt_placement_zero_bus_crossings_and_piercing_audit(
    tmp_path: Path,
) -> None:
    # 1) Wave4B-1 verification: inner_bridge omits HV xfmr breaker while outer_bridge includes HV xfmr breaker
    d_in = draw_diagram(
        {
            "title": "110kV 内桥变电站",
            "voltage_levels": [
                {"name": "110kV", "bus": "内桥接线", "feeders": ["110kV进线1", "110kV进线2"], "transformers": ["#1主变", "#2主变"]},
                {"name": "10kV", "bus": "单母线分段", "feeders": ["10kV出线1", "10kV出线2"]},
            ],
        }
    )
    d_out = draw_diagram(
        {
            "title": "110kV 外桥变电站",
            "voltage_levels": [
                {"name": "110kV", "bus": "外桥接线", "feeders": ["110kV进线1", "110kV进线2"], "transformers": ["#1主变", "#2主变"]},
                {"name": "10kV", "bus": "单母线分段", "feeders": ["10kV出线1", "10kV出线2"]},
            ],
        }
    )
    tx_in_basis = next(st["basis"] for st in d_in.stages if st["key"] == "L1-tx-1")
    tx_out_basis = next(st["basis"] for st in d_out.stages if st["key"] == "L1-tx-1")
    assert tx_in_basis["设备"].startswith("隔离开关-主变")
    assert tx_out_basis["设备"].startswith("隔离开关-断路器-主变")

    # 2) Exact Wave4B-2 reproduction: 500kV/220kV dual 3/2 substation with 220kV (idx=1) I母PT & II母PT + left hfeeders
    spec_3_2 = {
        "title": "500kV/220kV 3/2接线变电站",
        "voltage_levels": [
            {"name": "500kV", "bus": "3/2接线", "feeders": ["500kV进线1", "500kV进线2"], "transformers": ["#1主变", "#2主变"]},
            {
                "name": "220kV",
                "bus": "3/2接线",
                "orientation": "left",
                "pt": ["220kV I母PT", "220kV II母PT"],
                "feeders": ["220kV出线1", "220kV出线2"],
            },
        ],
    }
    d = draw_diagram(spec_3_2)
    bundle = generate_electrical_sld_bundle(spec_3_2, tmp_path / "sld_500_220_3_2", stem="sld_500_220")
    assert bundle["status"] == "passed", bundle["sld_audit"]
    assert bundle["process"]["checks_summary"]["error"] == 0

    dxf_p = tmp_path / "sld_500_220_3_2" / "sld_500_220.dxf"
    aud = audit_electrical_sld(dxf_p)
    assert aud["status"] == "passed", aud["connectivity_checks"]
    assert aud["connectivity_checks"]["wire_bus_crossing_count"] == 0

    pt1_stage = next(st for st in d.stages if st["key"] == "L2-pt-1")
    pt2_stage = next(st for st in d.stages if st["key"] == "L2-pt-2")
    assert pt1_stage["basis"]["母线"] == "I母"
    assert pt2_stage["basis"]["母线"] == "II母"

    l2_bus_ys = sorted(
        {round(e.data["y1"], 2) for e in d.entities if e.kind == "line" and e.data.get("layer") == "BUS" and e.data["y1"] < 150.0}
    )
    assert len(l2_bus_ys) == 2  # [105.0 (II母), 129.0 (I母)]
    y_ii_bus, y_i_bus = l2_bus_ys[0], l2_bus_ys[1]

    pt1_jys = [round(e.data["y"], 2) for e in d.entities[pt1_stage["start"] : pt1_stage["end"]] if e.kind == "circle" and e.data["r"] < 0.8]
    pt2_jys = [round(e.data["y"], 2) for e in d.entities[pt2_stage["start"] : pt2_stage["end"]] if e.kind == "circle" and e.data["r"] < 0.8]
    assert pt1_jys == [y_i_bus]
    assert pt2_jys == [y_ii_bus]

    # Verify ZERO unbridged straight WIRE-across-BUS crossings across the entire diagram!
    bus_segs = [
        (float(e.data["x1"]), float(e.data["y1"]), float(e.data["x2"]), float(e.data["y2"]))
        for e in d.entities
        if e.kind == "line" and e.data.get("layer") == "BUS"
    ]
    wire_segs = [
        (float(e.data["x1"]), float(e.data["y1"]), float(e.data["x2"]), float(e.data["y2"]))
        for e in d.entities
        if e.kind == "line" and e.data.get("layer") == "WIRE"
    ]
    assert find_axis_crossings(bus_segs + wire_segs) == []

    # 3) Mutate DXF with an unbridged vertical WIRE piercing straight across 220kV I母 (y=129.0) -> MUST FAIL!
    pierced_dxf = tmp_path / "pierced_bus.dxf"
    doc_p = ezdxf.readfile(dxf_p)
    doc_p.modelspace().add_line((115.0, 120.0), (115.0, 138.0), dxfattribs={"layer": "WIRE"})
    doc_p.saveas(pierced_dxf)
    aud_pierced = audit_electrical_sld(pierced_dxf)
    assert aud_pierced["status"] == "failed"
    assert aud_pierced["connectivity_checks"]["wire_bus_crossing_count"] >= 1
    assert any("wire_piercing_busbar_without_junction" in iss for iss in aud_pierced["connectivity_checks"]["issues"])


# ---------------------------------------------------------------------------
# 3. R6-P1-9: IEC 60909 LV Voltage Factor `c_max_lv` & Impedance Referral
# ---------------------------------------------------------------------------


def test_r6_p1_9_iec60909_lv_voltage_factor_c_max_lv_and_z_sys_lv_consistency() -> None:
    # 1) Exact Wave4B-3 reproduction (`10kV / 0.4kV` with `uk_pct=6.0, ur_pct=0.7` and `voltage_factor_c_lv` = 1.00, 1.05, 1.10)
    for c_lv_explicit in (1.00, 1.05, 1.10):
        res = compute_short_circuit_and_breaker_check(
            {
                "hv_voltage_kv": 10.0,
                "lv_voltage_kv": 0.4,
                "system_short_circuit_mva": 500.0,
                "system_x_over_r": 10.0,
                "transformer_mva": 2.0,
                "uk_pct": 6.0,
                "ur_pct": 0.7,
                "voltage_factor_c_lv": c_lv_explicit,
                "lv_breaker": {"rated_breaking_ka": 65.0, "rated_peak_ka": 150.0, "rated_thermal_ka": 65.0},
            }
        )
        lv = res["lv_fault_k2"]
        assert res["voltage_factor_c_lv"] == pytest.approx(c_lv_explicit)
        assert res["c_max_lv"] == pytest.approx(c_lv_explicit)
        assert lv["c_max"] == pytest.approx(c_lv_explicit)
        assert lv["ur_pct"] == pytest.approx(0.7)

        ux_exact = (6.0**2 - 0.7**2) ** 0.5
        assert lv["ux_pct"] == pytest.approx(ux_exact, abs=1e-4)
        expected_kt = 0.95 * c_lv_explicit / (1.0 + 0.6 * (ux_exact / 100.0))
        assert lv["kt_factor"] == pytest.approx(expected_kt, abs=2e-5)

        # IEC 60909-0 Eq. (17)/(18): Z_Q_lv = Z_Q / t_r^2 = (c_hv * U_lv^2) / S_kQ"
        expected_z_sys_lv = (1.10 * 0.4 * 0.4) / 500.0
        assert lv["system_impedance_lv_ohm"] == pytest.approx(expected_z_sys_lv, abs=1e-6)

    # 2) Minimum short-circuit calculation (`voltage_factor_c_lv=0.95 < 1.0`) keeps `c_max_lv=1.05` anchored!
    res_min = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.4,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 2.0,
            "uk_pct": 6.0,
            "ur_pct": 0.7,
            "voltage_factor_c_lv": 0.95,
        }
    )
    res_105 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.4,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 2.0,
            "uk_pct": 6.0,
            "ur_pct": 0.7,
            "voltage_factor_c_lv": 1.05,
        }
    )
    assert res_min["lv_fault_k2"]["c_max"] == pytest.approx(1.05)
    assert res_min["lv_fault_k2"]["kt_factor"] == pytest.approx(res_105["lv_fault_k2"]["kt_factor"])
    assert res_min["lv_fault_k2"]["ik_initial_ka"] == pytest.approx(
        res_105["lv_fault_k2"]["ik_initial_ka"] * (0.95 / 1.05), rel=1e-3
    )


# ---------------------------------------------------------------------------
# 4. R7-P1-10 + R6-P2-3 + R6-P2-4: WWTP 3D Clash, Storm Volume & Yellow Sea Datum
# ---------------------------------------------------------------------------


def test_r7_p1_10_wwtp_sloped_pipe_vs_vertical_riser_and_pressure_near_manhole_clash() -> None:
    # 1) Exact TrackC-2a reproduction: sloped DN800 penetrating vertical DN600 riser off-center from `t_proj`
    pipes_riser = [
        {"id": "P-RISER", "dn_mm": 600, "pressure_pipe": True, "x1_m": 50.0, "y1_m": 50.0, "z1_invert_m": -6.00, "x2_m": 50.0, "y2_m": 50.0, "z2_invert_m": -3.05},
        {"id": "P-SLOPE", "dn_mm": 800, "pressure_pipe": False, "x1_m": 45.0, "y1_m": 50.15, "z1_invert_m": -0.80, "x2_m": 55.0, "y2_m": 50.15, "z2_invert_m": -4.80},
    ]
    res_r = audit_yard_piping_clashes(pipes_riser, tanks=[])
    assert res_r["status"] == "failed"
    assert res_r["passed"] is False
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in res_r["issues"])
    assert res_r["crossings"][0]["outer_wall_clear_m"] < 0.0

    # 2) Exact TrackC-2b reproduction: pressurized force main starting 0.18m from gravity manhole & crossing sewer barrel
    pipes_mh = [
        {"id": "P-SEWER", "dn_mm": 800, "pressure_pipe": False, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -2.05},
        {"id": "P-FORCE", "dn_mm": 800, "pressure_pipe": True, "x1_m": 0.15, "y1_m": -0.18, "z1_invert_m": -2.00, "x2_m": 0.15, "y2_m": 20.0, "z2_invert_m": -2.05},
    ]
    res_m = audit_yard_piping_clashes(pipes_mh, tanks=[])
    assert res_m["status"] == "failed"
    assert res_m["passed"] is False
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in res_m["issues"])
    sewer_p = next(p for p in res_m["pipes"] if p["id"] == "P-SEWER")
    force_p = next(p for p in res_m["pipes"] if p["id"] == "P-FORCE")
    assert sewer_p["start_mh"] != force_p["start_mh"]

    # Even at 0.00 m XY offset from gravity manhole, a pressurized pipe piercing a gravity sewer is caught!
    pipes_zero_off = [
        {"id": "P-GRAV", "dn_mm": 800, "pressure_pipe": False, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -2.05},
        {"id": "P-PRESS", "dn_mm": 600, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 0.0, "y2_m": 18.0, "z2_invert_m": -2.00},
    ]
    res_z = audit_yard_piping_clashes(pipes_zero_off, tanks=[])
    assert res_z["status"] == "failed"
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in res_z["issues"])


def test_r6_p2_3_and_p2_4_storm_non_divisor_volume_conservation_and_yellow_sea_datum(
    tmp_path: Path,
) -> None:
    # 1) Wave4B-4a: Non-divisor `time_step_min` (`dt=25` vs `dt=5` on 60 min, AND `duration=35, dt=10` vs `dt=5` vs `dt=1`)
    r60_5 = simulate_wwtp_dynamic_storm_routing(
        {"design_flow_m3_d": 25000.0, "storm_peak_factor": 2.6, "storm_duration_min": 60.0, "time_step_min": 5.0}
    )
    r60_25 = simulate_wwtp_dynamic_storm_routing(
        {"design_flow_m3_d": 25000.0, "storm_peak_factor": 2.6, "storm_duration_min": 60.0, "time_step_min": 25.0}
    )
    assert r60_25["storm_duration_min"] == pytest.approx(60.0)
    assert r60_25["step_durations_min"] == [25.0, 25.0, 10.0]
    assert r60_25["total_inflow_volume_m3"] == pytest.approx(r60_5["total_inflow_volume_m3"], rel=1e-5)

    r35_1 = simulate_wwtp_dynamic_storm_routing(
        {"design_flow_m3_d": 36000.0, "storm_peak_factor": 2.4, "storm_duration_min": 35.0, "time_step_min": 1.0}
    )
    r35_5 = simulate_wwtp_dynamic_storm_routing(
        {"design_flow_m3_d": 36000.0, "storm_peak_factor": 2.4, "storm_duration_min": 35.0, "time_step_min": 5.0}
    )
    r35_10 = simulate_wwtp_dynamic_storm_routing(
        {"design_flow_m3_d": 36000.0, "storm_peak_factor": 2.4, "storm_duration_min": 35.0, "time_step_min": 10.0}
    )
    assert r35_10["storm_duration_min"] == pytest.approx(35.0)
    assert r35_10["step_durations_min"] == [10.0, 10.0, 10.0, 5.0]
    assert r35_10["total_inflow_volume_m3"] == pytest.approx(r35_1["total_inflow_volume_m3"], rel=1e-5)
    assert r35_10["total_inflow_volume_m3"] == pytest.approx(r35_5["total_inflow_volume_m3"], rel=1e-5)

    # 2) Wave4B-4b: Yellow Sea datum (`elevation_datum="黄海高程"`, `ground_elevation_m=20.0`) without explicit flood/sludge
    y_units = [
        {"id": "U01", "name": "进水泵房", "water_level_m": 16.80, "bottom_level_m": 14.60, "lift_pump": True},
        {"id": "U02", "name": "二沉池", "water_level_m": 23.55, "bottom_level_m": 19.55, "lift_pump": False},
    ]
    ys_spec = {"elevation_datum": "黄海高程", "ground_elevation_m": 20.0, "units": y_units}
    hyd_aud = audit_wwtp_hydraulics(ys_spec)
    assert hyd_aud["status"] == "passed"
    assert hyd_aud["elevation_datum"] == "黄海高程"
    assert hyd_aud["receiving_flood_level_m"] == pytest.approx(21.10)
    assert hyd_aud["outlet_freeboard_m"] == pytest.approx(23.55 - 21.10)

    out_w = tmp_path / "wwtp_yellow_sea"
    bund = generate_wwtp_hydraulic_bundle(ys_spec, out_w, stem="wwtp_ys_datum")
    assert bund["status"] == "passed"
    doc_w = ezdxf.readfile(bund["dxf_path"])
    all_texts = [str(e.dxf.text) for e in doc_w.modelspace().query("TEXT")]
    dim_texts = [t for t in all_texts if "标高" in t]

    assert "标高 +18.80 m" in dim_texts
    assert "标高 +22.60 m" in dim_texts
    assert "标高 +20.00 m" in dim_texts
    assert "标高 -1.20 m" not in dim_texts
    assert "标高 +0.00 m" not in dim_texts
    assert any("黄海高程" in t for t in all_texts)


def test_r6_p1_8_three_level_one_and_half_and_pt_imbalance_detector(tmp_path: Path) -> None:
    # 1) 3-voltage-level substation with `3/2接线` at idx=1 (middle) AND idx=2 (bottom, orientation="right")
    spec_3lvl = {
        "title": "500kV/220kV/110kV 三电压等级主接线",
        "voltage_levels": [
            {"name": "500kV", "bus": "3/2接线", "feeders": ["500kV进1", "500kV进2"], "transformers": ["1#自耦变", "2#自耦变"]},
            {
                "name": "220kV",
                "bus": "3/2接线",
                "pt": ["220kV I母PT", "220kV II母PT"],
                "feeders": ["220kV线1", "220kV线2"],
                "transformers": ["1#降压变", "2#降压变"],
            },
            {
                "name": "110kV",
                "bus": "3/2接线",
                "orientation": "right",
                "pt": ["110kV I母PT", "110kV II母PT"],
                "feeders": ["110kV出1", "110kV出2"],
            },
        ],
    }
    diag3 = draw_diagram(spec_3lvl)
    dxf3 = tmp_path / "three_lvl_3_2.dxf"
    export_dxf(diag3, dxf3)
    aud3 = audit_electrical_sld(dxf3, expected_transformer_count=4)
    assert aud3["status"] == "passed", aud3
    assert aud3["connectivity_checks"]["wire_bus_crossing_count"] == 0

    bus_segs3 = [
        (float(e.data["x1"]), float(e.data["y1"]), float(e.data["x2"]), float(e.data["y2"]))
        for e in diag3.entities
        if e.kind == "line" and e.data.get("layer") == "BUS"
    ]
    wire_segs3 = [
        (float(e.data["x1"]), float(e.data["y1"]), float(e.data["x2"]), float(e.data["y2"]))
        for e in diag3.entities
        if e.kind == "line" and e.data.get("layer") == "WIRE"
    ]
    assert find_axis_crossings(bus_segs3 + wire_segs3) == []

    # 2) Craft pre-fix defective 3/2 DXF where BOTH PTs sit downward on II母 (0 PTs on I母) -> `double_bus_pt_imbalance`!
    miswired_pt_dxf = tmp_path / "miswired_both_pts_ii_bus.dxf"
    d_base = draw_diagram(
        {
            "title": "220kV 3/2 PT错接测试",
            "voltage_levels": [
                {"name": "220kV", "bus": "3/2接线", "pt": ["I母PT", "II母PT"], "feeders": ["出线1", "出线2"]},
            ],
        }
    )
    # Shift L1-pt-1 entities down by -ONE_AND_HALF_GAP (-24.0 mm) and mirror vertically onto II母 so both PTs tap II母
    pt1_st = next(st for st in d_base.stages if st["key"] == "L1-pt-1")
    pt2_st = next(st for st in d_base.stages if st["key"] == "L1-pt-2")
    dx_pt = -12.0  # clone L1-pt-2 (downward on II母) shifted 12mm left to replace L1-pt-1!
    cloned = []
    for ent in d_base.entities[pt2_st["start"] : pt2_st["end"]]:
        nd = dict(ent.data)
        if ent.kind == "line":
            nd["x1"] -= dx_pt
            nd["x2"] -= dx_pt
        elif ent.kind in {"circle", "arc", "text"}:
            nd["x"] -= dx_pt
        cloned.append(type(ent)(ent.kind, nd))
    d_base.entities[pt1_st["start"] : pt1_st["end"]] = cloned
    export_dxf(d_base, miswired_pt_dxf)

    aud_miswired = audit_electrical_sld(miswired_pt_dxf)
    assert aud_miswired["status"] == "failed"
    assert any("double_bus_pt_imbalance" in iss for iss in aud_miswired["connectivity_checks"]["issues"])

