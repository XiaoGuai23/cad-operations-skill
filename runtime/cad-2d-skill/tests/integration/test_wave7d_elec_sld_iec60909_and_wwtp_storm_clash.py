"""Wave 7D Closeout Regression & Adversarial Suite (Round 8 Track D: 2 P0 + 6 P1 + 3 P2 + UX).

Covers:
1. R8-P0-5: 2-level (`110/10kV`) & 3-level (`110/35/10kV`) `单母分段 -> 单母分段` balanced `[1, 1]` main-transformer distribution across offset sectionalizer gaps;
2. R8-P0-6: 3-level `500kV(3/2) -> 220kV(3/2) -> 110kV(单母分段)` step-down transformer LV placement clear of lower sectionalizer gap across vertical / `left` / `right` middle orientations;
3. R8-P1-34 + R8-P2-15: `LWPOLYLINE` vertex-on-bus piercing detection, outside-bus `3.5mm` false-positive elimination, `expected_topology` enforcement across all 6 topologies, terminal + `left_vertical_bus`, A4 3-level horizontal sectionalized layout, bottom `right` feeder title-block clearance, double-bus horizontal feeder jump-free routing, `outer_bridge >= 3` feeders, integer `feeders`/`transformers` expansion, and `scripts/audit_sld.py` CLI parity;
4. R8-P1-35 + R8-P1-36 + R8-P2-13 + UX-Opt-2c: IEC 60909 `fault_mode="max"|"min"`, `>1kV` `c_min=1.00` non-cancellation, `voltage_factor_c` vs `voltage_factor_c_lv` parity, Eq. (17)/(18) `Z_Q / t_r^2` referral, GB/T 6451 MVA-scaled default load loss, and DL/T 5136 `TWJ->HQ` / `HWJ->TQ` secondary coil supervision;
5. R8-P1-37..39 + R8-P2-14 + UX-Opt-2b: Shared Yellow Sea / 1985 datum across WWTP drawings, yard piping, and storm routing; continuous physical-time tidal interpolation across non-divisor `dt`; `"pressure_pipe": "false"` & Chinese/English pressure-pipe inference & cross-system manhole isolation; sloped-pipe vs vertical-riser full Z-overlap horizontal clearance; `>=10`-unit river non-overlap; negative `lift_pump` head / `units=[]` / `dn_mm<=0` / zero-length pipe / `top_wall<=weir_crest` / GB 50289 potable-below-sewer checks.
"""

from __future__ import annotations

import inspect
import json
import math
import os
from pathlib import Path
import subprocess
import sys

import ezdxf
import pytest

from cad_skill_core.electrical.diagram_engine import (
    draw_diagram,
    export_dxf,
)
from cad_skill_core.electrical.short_circuit_and_secondary import (
    compute_short_circuit_and_breaker_check,
    generate_secondary_control_dxf,
)
from cad_skill_core.electrical.sld import (
    audit_electrical_sld,
    find_axis_crossings,
    generate_electrical_sld_bundle,
)
from cad_skill_core.environmental.wwtp_drawings import (
    audit_wwtp_hydraulics,
    generate_wwtp_hydraulic_bundle,
)
from cad_skill_core.environmental.wwtp_yard_and_storm import (
    audit_yard_piping_clashes,
    generate_wwtp_yard_piping_bundle,
    simulate_storm_detention_routing,
    simulate_wwtp_dynamic_storm_routing,
)


REPO_ROOT = Path(__file__).resolve().parents[4]


def test_r8_p0_5_sectionalized_to_sectionalized_two_and_three_level_transformer_balance(
    tmp_path: Path,
) -> None:
    # 1) 2-level 110kV(单母分段) -> 10kV(单母分段) textbook distribution substation
    spec_2lvl = {
        "title": "110/10kV 单母分段变电站主接线",
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "单母分段",
                "feeders": ["110kV进线1", "110kV进线2", "110kV备用1", "110kV备用2"],
                "transformers": ["1#主变", "2#主变"],
            },
            {
                "name": "10kV",
                "bus": "单母分段",
                "feeders": [f"10kV出线{i}" for i in range(1, 7)],
            },
        ],
    }
    b2 = generate_electrical_sld_bundle(spec_2lvl, tmp_path / "p0_5_2lvl", stem="sub_110_10")
    assert b2["status"] == "passed", b2["audit"]
    aud2 = audit_electrical_sld(
        tmp_path / "p0_5_2lvl" / "sub_110_10.dxf",
        expected_transformers=2,
        expected_topology=["sectionalized", "sectionalized"],
    )
    assert aud2["status"] == "passed", aud2["connectivity_checks"]["issues"]
    assert aud2["connectivity_checks"]["issues"] == []

    d2 = draw_diagram(spec_2lvl)
    tx_xs = sorted(
        next(round(e.data["x"], 1) for e in d2.entities[st["start"] : st["end"]] if e.kind == "circle" and e.data["r"] > 4.0)
        for st in d2.stages
        if "tx" in st["key"]
    )
    assert len(tx_xs) == 2
    assert tx_xs[0] < 209.0 and tx_xs[1] > 231.0  # 1#主变 on 110kV Sec I, 2#主变 on 110kV Sec II

    # 2) 3-level 110kV(单母分段) -> 35kV(单母分段) -> 10kV(单母分段)
    spec_3lvl = {
        "title": "110/35/10kV 三级单母分段主接线",
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "单母分段",
                "feeders": ["110进1", "110进2"],
                "transformers": ["1#主变(高-中)", "2#主变(高-中)"],
            },
            {
                "name": "35kV",
                "bus": "单母分段",
                "feeders": ["35出1", "35出2", "35出3", "35出4"],
                "transformers": ["1#主变(中-低)", "2#主变(中-低)"],
            },
            {
                "name": "10kV",
                "bus": "单母分段",
                "feeders": [f"10出{i}" for i in range(1, 7)],
            },
        ],
    }
    b3 = generate_electrical_sld_bundle(spec_3lvl, tmp_path / "p0_5_3lvl", stem="sub_110_35_10")
    assert b3["status"] == "passed", b3["audit"]
    aud3 = audit_electrical_sld(
        tmp_path / "p0_5_3lvl" / "sub_110_35_10.dxf",
        expected_transformers=4,
        expected_topology=["sectionalized", "sectionalized", "sectionalized"],
    )
    assert aud3["status"] == "passed", aud3["connectivity_checks"]["issues"]
    assert aud3["connectivity_checks"]["issues"] == []


@pytest.mark.parametrize("mid_orient", [None, "left", "right"])
def test_r8_p0_6_three_level_32_to_sectionalized_no_gap_drop_and_middle_orientations(
    tmp_path: Path,
    mid_orient: str | None,
) -> None:
    mid_lvl: dict[str, object] = {
        "name": "220kV",
        "bus": "3/2接线",
        "pt": ["I母PT", "II母PT"],
        "feeders": ["220出1", "220出2"],
        "transformers": ["1#降压变", "2#降压变"],
    }
    if mid_orient is not None:
        mid_lvl["orientation"] = mid_orient

    spec = {
        "title": f"500/220/110kV 枢纽变 ({mid_orient or 'vertical'})",
        "voltage_levels": [
            {
                "name": "500kV",
                "bus": "3/2接线",
                "pt": ["I母PT", "II母PT"],
                "feeders": ["500进1", "500进2"],
                "transformers": ["1#自耦变", "2#自耦变"],
            },
            mid_lvl,
            {
                "name": "110kV",
                "bus": "单母分段",
                "feeders": ["110出1", "110出2", "110出3", "110出4"],
            },
        ],
    }
    tag = mid_orient or "vert"
    dxf_p = tmp_path / f"hub_500_220_110_{tag}.dxf"
    d = draw_diagram(spec)
    export_dxf(d, dxf_p)

    aud = audit_electrical_sld(
        dxf_p,
        expected_transformers=4,
        expected_topology=["3/2", "3/2", "单母分段"],
    )
    assert aud["status"] == "passed", aud["connectivity_checks"]["issues"]
    assert aud["connectivity_checks"]["issues"] == []


def test_r8_p1_34_and_p2_15_sld_auditor_lwpolyline_piercing_outside_bus_and_topology(
    tmp_path: Path,
) -> None:
    # 1) LWPOLYLINE with vertex landing squarely on I母 y_bus without junction dot MUST fail
    base_d = draw_diagram(
        {
            "title": "220kV 3/2 Probe",
            "voltage_levels": [
                {
                    "name": "220kV",
                    "bus": "3/2接线",
                    "pt": ["I母PT", "II母PT"],
                    "feeders": ["F1", "F2"],
                    "transformers": ["T1", "T2"],
                }
            ],
        }
    )
    p_base = tmp_path / "base_32.dxf"
    export_dxf(base_d, p_base)
    doc = ezdxf.readfile(p_base)
    bus_ys = sorted(
        {round(float(e.dxf.start.y), 2) for e in doc.modelspace().query("LINE") if e.dxf.layer == "BUS"},
        reverse=True,
    )
    y_i = bus_ys[0]
    doc.modelspace().add_lwpolyline(
        [(118.0, y_i + 10.0), (118.0, y_i), (118.0, y_i - 10.0)],
        dxfattribs={"layer": "WIRE"},
    )
    p_pierce = tmp_path / "pierce_poly.dxf"
    doc.saveas(p_pierce)
    aud_pierce = audit_electrical_sld(p_pierce)
    assert aud_pierce["status"] == "failed"
    assert aud_pierce["connectivity_checks"]["wire_bus_crossing_count"] >= 1

    # 2) Vertical wire 3.5 mm outside left end of busbar (`x = 44.5 < x1 = 48.0`) routed to II母 MUST NOT false-positive
    doc2 = ezdxf.readfile(p_base)
    bus_x1 = min(min(float(e.dxf.start.x), float(e.dxf.end.x)) for e in doc2.modelspace().query("LINE") if e.dxf.layer == "BUS")
    y_ii = bus_ys[-1]
    x_out = bus_x1 - 3.5
    doc2.modelspace().add_line((bus_x1, y_ii), (x_out, y_ii), dxfattribs={"layer": "WIRE"})
    doc2.modelspace().add_line((x_out, y_ii), (x_out, y_i + 6.0), dxfattribs={"layer": "WIRE"})
    p_out = tmp_path / "outside_35mm.dxf"
    doc2.saveas(p_out)
    aud_out = audit_electrical_sld(p_out)
    assert aud_out["status"] == "passed", aud_out["connectivity_checks"]["issues"]
    assert aud_out["connectivity_checks"]["wire_bus_crossing_count"] == 0

    # 3) Non-bridge topologies strictly enforce expected_topology
    p_single = tmp_path / "single_bus.dxf"
    export_dxf(
        draw_diagram({"title": "Single", "voltage_levels": [{"name": "10kV", "bus": "单母线", "feeders": ["F1", "F2"]}]}),
        p_single,
    )
    assert audit_electrical_sld(p_single, expected_topology="single")["status"] == "passed"
    for wrong_topo in ("sectionalized", "double", "one_and_half", "inner_bridge", "outer_bridge"):
        res_w = audit_electrical_sld(p_single, expected_topology=wrong_topo)
        assert res_w["status"] == "failed"
        assert res_w["connectivity_checks"]["issues"] != []

    # 4) 1-level terminal substation with left_vertical_bus passes without false LV disconnection
    p_lvb = tmp_path / "term_lvb.dxf"
    export_dxf(
        draw_diagram(
            {
                "title": "Terminal + LVB",
                "voltage_levels": [
                    {"name": "110kV", "bus": "单母分段", "feeders": ["F1", "F2"], "transformers": ["T1", "T2"]}
                ],
                "left_vertical_bus": {"x": 55, "y1": 30, "y2": 120, "label": "10kV", "feeders": ["L1", "L2"]},
            }
        ),
        p_lvb,
    )
    aud_lvb = audit_electrical_sld(p_lvb, expected_transformers=2, expected_topology="sectionalized")
    assert aud_lvb["status"] == "passed", aud_lvb["connectivity_checks"]["issues"]


def test_r8_p1_34_and_p2_15_sld_horizontal_a4_titleblock_double_bus_outer_bridge_int_spec_and_cli(
    tmp_path: Path,
) -> None:
    # 1) A4 3-level horizontal sectionalized SLD: zero cross-voltage bus short
    p_a4 = tmp_path / "a4_3lvl_horiz.dxf"
    export_dxf(
        draw_diagram(
            {
                "title": "A4 3-level Horiz",
                "sheet": {"width_mm": 297, "height_mm": 210},
                "voltage_levels": [
                    {"name": "110kV", "bus": "单母分段", "orientation": "left", "feeders": [f"H{i}" for i in range(1, 9)], "transformers": ["T1", "T2"]},
                    {"name": "35kV", "bus": "单母分段", "orientation": "left", "feeders": [f"M{i}" for i in range(1, 13)], "transformers": ["T3", "T4"]},
                    {"name": "10kV", "bus": "单母分段", "orientation": "left", "feeders": [f"L{i}" for i in range(1, 9)]},
                ],
            }
        ),
        p_a4,
    )
    aud_a4 = audit_electrical_sld(p_a4, expected_transformers=4)
    assert aud_a4["status"] == "passed", aud_a4["connectivity_checks"]["issues"]

    # 2) Bottom single-bus right 10 feeders: zero intrusion into [width-148..width, 0..70] title block
    d_tb = draw_diagram(
        {
            "title": "Single Bottom Right 10F",
            "voltage_levels": [
                {"name": "110kV", "bus": "单母分段", "feeders": ["进1", "进2"], "transformers": ["1#主变", "2#主变"]},
                {"name": "10kV", "bus": "单母线", "orientation": "right", "feeders": [f"出{i}" for i in range(1, 11)]},
            ],
        }
    )
    tb_hits = [
        e
        for e in d_tb.entities
        if e.kind == "line"
        and e.data.get("layer") in {"WIRE", "BUS", "EQUIP"}
        and max(e.data["x1"], e.data["x2"]) > d_tb.width - 148.0 + 0.1
        and min(e.data["y1"], e.data["y2"]) < 70.0 - 0.1
    ]
    assert tb_hits == []

    # 3) Double-bus lower horizontal feeders + upper transformers: 0 unbridged WIRE-WIRE crossings
    d_dh = draw_diagram(
        {
            "title": "110/10 Double Horiz",
            "voltage_levels": [
                {"name": "110kV", "bus": "单母分段", "feeders": ["进1", "进2"], "transformers": ["1#主变", "2#主变"]},
                {"name": "10kV", "bus": "双母线", "orientation": "left", "feeders": ["出1", "出2", "出3", "出4"]},
            ],
        }
    )
    p_dh = tmp_path / "dbl_horiz.dxf"
    export_dxf(d_dh, p_dh)
    wx = find_axis_crossings(
        [(e.data["x1"], e.data["y1"], e.data["x2"], e.data["y2"]) for e in d_dh.entities if e.kind == "line" and e.data.get("layer") == "WIRE"]
    )
    assert wx == []
    assert audit_electrical_sld(p_dh, expected_topology=["sectionalized", "double"])["status"] == "passed"

    # 4) outer_bridge with 3 and 4 feeders passes audit
    for n_f in (3, 4):
        p_ob = tmp_path / f"ob_{n_f}f.dxf"
        export_dxf(
            draw_diagram(
                {
                    "title": f"Outer Bridge {n_f}F",
                    "voltage_levels": [
                        {"name": "110kV", "bus": "外桥", "orientation": "left", "feeders": [f"F{i}" for i in range(1, n_f + 1)], "transformers": ["T1", "T2"]},
                        {"name": "10kV", "bus": "单母分段", "feeders": ["L1", "L2"]},
                    ],
                }
            ),
            p_ob,
        )
        aud_ob = audit_electrical_sld(p_ob, expected_topology=["外桥", "单母分段"])
        assert aud_ob["status"] == "passed", aud_ob["connectivity_checks"]["issues"]

    # 5) Integer feeders=4, transformers=2 expand into ["1#出线".."4#出线"] and ["1#主变", "2#主变"]
    d_int = draw_diagram({"title": "IntCounts", "voltage_levels": [{"name": "110kV", "bus": "单母分段", "feeders": 4, "transformers": 2}]})
    texts = {e.data["text"] for e in d_int.entities if e.kind == "text"}
    assert {"1#出线", "2#出线", "3#出线", "4#出线", "1#主变", "2#主变"}.issubset(texts)
    assert "4" not in texts and "2" not in texts

    # 6) scripts/audit_sld.py signature parity & CLI --expected-topology / --expected-transformers
    import importlib.util

    cli_path = REPO_ROOT / "scripts" / "audit_sld.py"
    spec_cli = importlib.util.spec_from_file_location("cli_audit_sld", cli_path)
    assert spec_cli is not None and spec_cli.loader is not None
    mod_cli = importlib.util.module_from_spec(spec_cli)
    spec_cli.loader.exec_module(mod_cli)
    assert list(inspect.signature(mod_cli.audit).parameters.keys()) == list(
        inspect.signature(audit_electrical_sld).parameters.keys()
    )

    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "runtime" / "cad-2d-skill" / "src")}
    ok_proc = subprocess.run(
        [sys.executable, str(cli_path), str(p_dh), "--expected-transformers", "2", "--expected-topology", "sectionalized,double"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(ok_proc.stdout)["status"] == "passed"

    fail_proc = subprocess.run(
        [sys.executable, str(cli_path), str(p_dh), "--expected-topology", "single,single"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1
    assert json.loads(fail_proc.stdout)["status"] == "failed"


def test_r8_p1_35_and_p1_36_iec60909_fault_mode_cmin_global_c_z_referral_and_mva_scaled_pk() -> None:
    # 1) >1kV (110kV / 10.5kV) minimum short-circuit: c_min=1.00 MUST NOT cancel out c_max=1.10!
    base_110 = {
        "hv_voltage_kv": 110.0,
        "lv_voltage_kv": 10.5,
        "system_short_circuit_mva": 3500.0,
        "system_x_over_r": 12.0,
        "transformer_mva": 50.0,
        "transformer_uk_pct": 10.5,
        "transformer_load_loss_kw": 195.0,
    }
    r_max = compute_short_circuit_and_breaker_check(base_110, fault_mode="max")
    r_min_mode = compute_short_circuit_and_breaker_check(base_110, fault_mode="min")
    r_min_exp = compute_short_circuit_and_breaker_check(
        {**base_110, "voltage_factor_c_hv": 1.00, "voltage_factor_c_lv": 1.00}
    )
    assert r_min_mode["fault_mode"] == "min"
    assert r_min_mode["c_max_hv"] == pytest.approx(1.10)
    assert r_min_mode["c_max_lv"] == pytest.approx(1.10)
    assert r_min_exp["c_max_hv"] == pytest.approx(1.10)
    assert r_min_exp["c_max_lv"] == pytest.approx(1.10)
    assert r_min_mode["hv_fault_k1"]["ik_initial_ka"] == pytest.approx(
        r_max["hv_fault_k1"]["ik_initial_ka"] * (1.00 / 1.10), rel=1e-3
    )
    assert r_min_mode["lv_fault_k2"]["ik_initial_ka"] == pytest.approx(
        r_max["lv_fault_k2"]["ik_initial_ka"] * (1.00 / 1.10), rel=1e-3
    )
    assert r_min_exp["lv_fault_k2"]["ik_initial_ka"] == pytest.approx(
        r_min_mode["lv_fault_k2"]["ik_initial_ka"], rel=1e-6
    )

    # 2) Global voltage_factor_c=1.10 matches explicit voltage_factor_c_lv=1.10 & Z_Qt = Z_Q / t_r^2 (Eq. 17-18)
    base_04 = {
        "hv_voltage_kv": 10.0,
        "lv_voltage_kv": 0.4,
        "system_short_circuit_mva": 500.0,
        "system_x_over_r": 10.0,
        "transformer_mva": 2.0,
        "uk_pct": 6.0,
        "ur_pct": 0.7,
    }
    r_exp110 = compute_short_circuit_and_breaker_check({**base_04, "voltage_factor_c_lv": 1.10})
    r_glb110 = compute_short_circuit_and_breaker_check({**base_04, "voltage_factor_c": 1.10})
    assert r_glb110["c_max_lv"] == pytest.approx(1.10)
    assert r_glb110["lv_fault_k2"]["ik_initial_ka"] == pytest.approx(
        r_exp110["lv_fault_k2"]["ik_initial_ka"], rel=1e-6
    )

    r_def04 = compute_short_circuit_and_breaker_check(base_04)
    expected_zq_lv = (1.10 * (10.0**2) / 500.0) / ((10.0 / 0.4) ** 2)
    assert r_def04["lv_fault_k2"]["system_impedance_lv_ohm"] == pytest.approx(expected_zq_lv, abs=1e-6)

    # 3) GB/T 6451 MVA-scaled default load_loss_kw: 0.63..4.0 MVA never crash and match realistic kappa / ip
    for s_mva in (0.63, 1.0, 2.0, 4.0):
        spec_d = {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.4,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": s_mva,
            "uk_pct": 6.5,
        }
        r_d = compute_short_circuit_and_breaker_check(spec_d)["lv_fault_k2"]
        r_ref = compute_short_circuit_and_breaker_check({**spec_d, "ur_pct": 0.8})["lv_fault_k2"]
        assert 0.50 <= r_d["ur_pct"] <= 1.20
        assert abs(r_d["ip_peak_ka"] / r_ref["ip_peak_ka"] - 1.0) <= 0.04


def test_r8_p2_13_secondary_control_dlt5136_hq_tq_coil_supervision(tmp_path: Path) -> None:
    sec_dxf = tmp_path / "sec_dlt5136.dxf"
    res = generate_secondary_control_dxf(sec_dxf)
    assert res["status"] == "passed"
    assert res["audit_error_count"] == 0
    assert res["anti_pumping_standard"] == "DL/T 5136"
    topo = res["anti_pumping_topology"]
    assert "TWJ(跳位)" in topo["twj_supervision_branch"]
    assert "HQ(合闸线圈)" in topo["twj_supervision_branch"]
    assert "HWJ(合位)" in topo["hwj_supervision_branch"]
    assert "TQ(跳闸线圈)" in topo["hwj_supervision_branch"]

    doc = ezdxf.readfile(sec_dxf)
    assert len(doc.audit().errors) == 0
    texts = {e.dxf.text for e in doc.modelspace().query("TEXT")}
    assert any("TWJ" in t for t in texts)
    assert any("HWJ" in t for t in texts)


def test_r8_p1_37_and_p1_38_wwtp_pressure_strings_cross_system_manholes_and_riser_z_overlap() -> None:
    # 1) Pressure-pipe string variants & explicit "false"
    for extra, exp_press in [
        ({"system": "回流污泥压力管"}, True),
        ({"system": "加压出水管"}, True),
        ({"system": "PRESSURE"}, True),
        ({"system": "RisingMain"}, True),
        ({"pressure_pipe": "false"}, False),
    ]:
        r = audit_yard_piping_clashes(
            [
                {
                    "id": "P-SEWER",
                    "system": "污水主干管",
                    "dn_mm": 800,
                    "pressure_pipe": False,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": -2.00,
                    "x2_m": 20.0,
                    "y2_m": 0.0,
                    "z2_invert_m": -2.05,
                },
                {
                    "id": "P-OTHER",
                    "dn_mm": 800,
                    "x1_m": 0.15,
                    "y1_m": -0.18,
                    "z1_invert_m": -2.00,
                    "x2_m": 0.15,
                    "y2_m": 20.0,
                    "z2_invert_m": -2.05,
                    **extra,
                },
            ],
            tanks=[],
        )
        p_other = next(p for p in r["pipes"] if p["id"] == "P-OTHER")
        assert p_other["pressure_pipe"] is exp_press
        assert r["pipes"][0]["start_mh"] != p_other["start_mh"]
        assert r["status"] == "failed"
        assert any(iss["code"] == "PIPE_3D_CLASH" for iss in r["issues"])

    # 2) Cross-system gravity (污水管 vs 雨水管) & cross-system pressure (污泥压力管 vs 给水压力管)
    r_grav = audit_yard_piping_clashes(
        [
            {"id": "P-SEWER", "system": "污水管", "dn_mm": 800, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -2.05},
            {"id": "P-STORM", "system": "雨水管", "dn_mm": 800, "x1_m": 0.15, "y1_m": -0.18, "z1_invert_m": -2.00, "x2_m": 0.15, "y2_m": 20.0, "z2_invert_m": -2.05},
        ],
        tanks=[],
    )
    assert r_grav["status"] == "failed"
    assert r_grav["pipes"][0]["start_mh"] != r_grav["pipes"][1]["start_mh"]
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in r_grav["issues"])

    r_press = audit_yard_piping_clashes(
        [
            {"id": "P-SL", "system": "污泥压力管", "dn_mm": 600, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -1.50, "x2_m": 20.0, "y2_m": 0.0, "z2_invert_m": -1.50},
            {"id": "P-W", "system": "给水压力管", "dn_mm": 600, "pressure_pipe": True, "x1_m": 0.01, "y1_m": -0.01, "z1_invert_m": -1.70, "x2_m": 0.01, "y2_m": 20.0, "z2_invert_m": -1.70},
        ],
        tanks=[],
    )
    assert r_press["status"] == "failed"
    assert r_press["pipes"][0]["start_mh"] != r_press["pipes"][1]["start_mh"]
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in r_press["issues"])

    # 3) Sloped DN300 pipe entering vertical DN300 riser Z-span [-6, -3] at x=50.571m with hc=0.350m < 0.500m
    r_slope_riser = audit_yard_piping_clashes(
        [
            {"id": "P-RISER", "dn_mm": 300, "pressure_pipe": True, "x1_m": 50.0, "y1_m": 50.0, "z1_invert_m": -6.00, "x2_m": 50.0, "y2_m": 50.0, "z2_invert_m": -3.00},
            {"id": "P-SLOPE", "dn_mm": 300, "pressure_pipe": False, "x1_m": 48.0, "y1_m": 50.40, "z1_invert_m": -2.576 + 1.40, "x2_m": 52.0, "y2_m": 50.40, "z2_invert_m": -2.576 - 1.40},
        ],
        tanks=[],
    )
    assert r_slope_riser["status"] == "failed"
    assert any(iss["code"] == "PIPE_HORIZONTAL_CLEARANCE_LOW" for iss in r_slope_riser["issues"])
    cr = r_slope_riser["crossings"][0]
    expected_hc = math.hypot(0.40 / 0.70, 0.40) - 0.348
    assert cr["horizontal_clear_m"] == pytest.approx(expected_hc, abs=2e-3)
    assert cr["vertical_clear_m"] == pytest.approx(0.0, abs=1e-3)
    assert cr["required_clear_m"] == pytest.approx(0.50, abs=1e-3)


def test_r8_p1_39_and_p2_14_wwtp_yellow_sea_datum_tide_phase_10_units_and_gb50289(
    tmp_path: Path,
) -> None:
    # 1) Shared Yellow Sea / 1985 datum across storm routing & yard piping
    r_rel = simulate_wwtp_dynamic_storm_routing(
        {
            "ground_elevation_m": 0.0,
            "receiving_flood_level_m": 1.10,
            "design_flow_m3_d": 25000.0,
            "storm_peak_factor": 2.6,
            "storm_duration_min": 60.0,
            "time_step_min": 5.0,
        }
    )
    r_ys = simulate_storm_detention_routing(
        {
            "elevation_datum": "1985国家高程基准",
            "ground_elevation_m": 20.0,
            "receiving_flood_level_m": 21.10,
            "design_flow_m3_d": 25000.0,
            "storm_peak_factor": 2.6,
            "storm_duration_min": 60.0,
            "time_step_min": 5.0,
        }
    )
    assert r_ys["status"] == "passed"
    assert r_ys["total_backflow_volume_m3"] == pytest.approx(r_rel["total_backflow_volume_m3"], abs=1e-3)
    assert sum(b["overflow_volume_m3"] for b in r_ys["basins"]) == 0.0
    assert r_ys["basins"][0]["peak_water_level_m"] == pytest.approx(
        r_rel["basins"][0]["peak_water_level_m"] + 20.0, abs=1e-3
    )

    yard_ys = generate_wwtp_yard_piping_bundle(
        {"elevation_datum": "黄海高程", "ground_elevation_m": 20.0},
        tmp_path / "yard_ys",
        stem="yard_ys",
    )
    assert yard_ys["status"] == "passed"
    assert yard_ys["clash_audit"]["pipes"][0]["z1_invert_m"] == pytest.approx(20.0 - 1.20, abs=1e-3)

    # 2) Continuous physical-time tidal curve invariance across dt = 5, 25, 35 min
    tide_cfg = {
        "design_flow_m3_d": 25000.0,
        "storm_peak_factor": 2.6,
        "storm_duration_min": 60.0,
        "normal_tailwater_m": 1.10,
        "receiving_high_tide_m": 2.80,
    }
    r_t5 = simulate_wwtp_dynamic_storm_routing({**tide_cfg, "time_step_min": 5.0})
    r_t25 = simulate_wwtp_dynamic_storm_routing({**tide_cfg, "time_step_min": 25.0})
    r_t35 = simulate_wwtp_dynamic_storm_routing({**tide_cfg, "time_step_min": 35.0})
    assert abs(r_t25["total_backflow_volume_m3"] / r_t5["total_backflow_volume_m3"] - 1.0) < 0.015
    assert abs(r_t35["total_backflow_volume_m3"] / r_t5["total_backflow_volume_m3"] - 1.0) < 0.015
    assert abs(r_t35["first_overflow"]["time_min"] - r_t5["first_overflow"]["time_min"]) <= 0.50

    # 3) 10-unit hydraulic sheet keeps basins strictly left of receiving river box + pump/empty validation
    units_10 = [
        {"id": f"U{i:02d}", "name": f"构筑物{i}", "water_level_m": 25.0 - 0.3 * i, "bottom_level_m": 21.0 - 0.3 * i, "lift_pump": False}
        for i in range(1, 11)
    ]
    b10 = generate_wwtp_hydraulic_bundle(
        {"elevation_datum": "1985国家高程基准", "ground_elevation_m": 20.0, "units": units_10},
        tmp_path / "wwtp_10u",
        stem="wwtp_10u",
    )
    assert b10["status"] == "passed"
    doc10 = ezdxf.readfile(b10["dxf_path"])
    tank_max_x = max(
        max(pt[0] for pt in e.get_points("xy"))
        for e in doc10.modelspace().query("LWPOLYLINE")
        if e.dxf.layer == "TANK_OUTLINE" and len(list(e.get_points("xy"))) >= 6
    )
    river_x0 = min(
        pt[0]
        for e in doc10.modelspace().query("LWPOLYLINE")
        if e.dxf.layer == "TANK_OUTLINE" and len(list(e.get_points("xy"))) == 3
        for pt in e.get_points("xy")
    )
    assert tank_max_x + 5.0 <= river_x0

    aud_neg_pump = audit_wwtp_hydraulics(
        {
            "units": [
                {"id": "U01", "name": "提升泵房", "water_level_m": 24.0, "bottom_level_m": 21.0, "lift_pump": True},
                {"id": "U02", "name": "沉砂池", "water_level_m": 22.0, "bottom_level_m": 19.0, "lift_pump": False},
            ]
        }
    )
    assert aud_neg_pump["status"] == "failed"
    assert any(i["code"] == "INVALID_PUMP_LIFT_HEAD" for i in aud_neg_pump["issues"])

    aud_empty = audit_wwtp_hydraulics({"units": []})
    assert aud_empty["status"] == "failed"
    assert aud_empty["unit_count"] == 0
    assert any(i["code"] == "EMPTY_TREATMENT_UNITS" for i in aud_empty["issues"])

    # 4) Degenerate pipes, GB 50289 potable-below-sewer, and top_wall <= weir_crest
    r_deg = audit_yard_piping_clashes(
        [
            {"id": "P-ZERO", "dn_mm": 500, "pressure_pipe": True, "x1_m": 10.0, "y1_m": 10.0, "z1_invert_m": -2.0, "x2_m": 10.0, "y2_m": 10.0, "z2_invert_m": -2.0},
            {"id": "P-NEGDN", "dn_mm": -500, "pressure_pipe": True, "x1_m": 20.0, "y1_m": 10.0, "z1_invert_m": -2.0, "x2_m": 30.0, "y2_m": 10.0, "z2_invert_m": -2.0},
        ],
        tanks=[],
    )
    assert r_deg["status"] == "failed"
    deg_codes = {i["code"] for i in r_deg["issues"]}
    assert {"ZERO_LENGTH_PIPE", "INVALID_PIPE_DIAMETER"}.issubset(deg_codes)
    assert all(p["outer_d_m"] > 0.0 for p in r_deg["pipes"])

    r_gb_bad = audit_yard_piping_clashes(
        [
            {"id": "P-SEWER", "system": "污水主干管", "dn_mm": 600, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -1.50, "x2_m": 20.0, "y2_m": 10.0, "z2_invert_m": -1.55},
            {"id": "P-POTABLE", "system": "生活给水管", "dn_mm": 300, "pressure_pipe": True, "x1_m": 10.0, "y1_m": 0.0, "z1_invert_m": -2.20, "x2_m": 10.0, "y2_m": 20.0, "z2_invert_m": -2.20},
        ],
        tanks=[],
    )
    assert r_gb_bad["status"] == "failed"
    assert any(i["code"] == "POTABLE_BELOW_SEWER_GB50289" for i in r_gb_bad["issues"])

    r_gb_ok = audit_yard_piping_clashes(
        [
            {"id": "P-SEWER", "system": "污水主干管", "dn_mm": 600, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -2.20, "x2_m": 20.0, "y2_m": 10.0, "z2_invert_m": -2.25},
            {"id": "P-POTABLE", "system": "生活给水管", "dn_mm": 300, "pressure_pipe": True, "x1_m": 10.0, "y1_m": 0.0, "z1_invert_m": -1.20, "x2_m": 10.0, "y2_m": 20.0, "z2_invert_m": -1.20},
        ],
        tanks=[],
    )
    assert r_gb_ok["status"] == "passed"

    with pytest.raises(ValueError, match="top_wall_m"):
        simulate_wwtp_dynamic_storm_routing(
            {
                "inflow_m3_s": [0.1, 0.1],
                "time_step_min": 5.0,
                "basins": [{"id": "B1", "name": "BadBasin", "area_m2": 100.0, "weir_crest_m": 3.0, "top_wall_m": 2.5, "weir_width_m": 2.0}],
            }
        )

    with pytest.raises(ValueError, match="basins"):
        simulate_wwtp_dynamic_storm_routing({"inflow_m3_s": [0.1, 0.1], "basins": []})
