"""Wave 4B Integration Tests: Electrical IEC 60909 / 3-2 & Outer-Bridge SLD / DL/T 5136 Secondary
+ Municipal WWTP 3D Clash & Storm/Tide/Elevation Round-3 Remediations.

Covers all 5 engineering defect groups from Round-3 Red Team audit:
1. R3-7: IEC 60909 voltage factor `c` vs `c_max` non-cancellation, zero cross-side LV MVA shrinkage,
   purely resistive `kappa <= 1.02` DC thermal factor `m == 0.0`, and `kappa > 2.0` rejection;
2. R3-8 & R3-15: `3/2接线` & `双母线` `orientation="left"/"right"` zero metallic short, `audit_electrical_sld`
   direct double-bus/split-bus metallic short detector, shared 3-breaker strings (2 lines + 2 xfmrs = 6 breakers),
   lower-level `3/2接线` (`next_is_one_half`), `外桥` HV 3-breaker topology, `.ttc` `subfontIndex=0` & `U+2300`
   glyph protection across SVG/DXF/PDF, DL/T 5136 secondary anti-pumping loop with zero 1mm wire gap, and
   `references/electrical-main-sld.md` topology sync;
3. R3-9: WWTP 3D yard piping clash detection — micro-angle long-pipe mid-run 3D collision, pipe invert wall-thickness
   geometry, independent 0.50 m parallel trench clearance (no 2 cm bypass via small Z offset), vertical riser 0‰
   slope & flat-ended cylinder clearance, circular clarifier (`diameter_m`/`r_m`) + Z-range + outer-wall radius;
4. R3-10 & P2-5: Storm/tide unclipped peak water level ordering (`peak >= first_overflow > top_wall`), GB 50014
   `< 0.30 m` freeboard top-level compliance markers, `time_step_min=1` vs `15` rainfall volume conservation,
   `NaN`/`Inf` rejection, Yellow Sea `ground_elevation_m=20.0` double-subtraction fix, `sludge_units >= 5` fitting,
   and `stem` path-traversal rejection.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf import bbox
import pytest

from cad_skill_core.electrical import (
    audit_electrical_sld,
    compute_iec60909_thermal_factors,
    compute_short_circuit_and_breaker_check,
    generate_electrical_sld_bundle,
    generate_secondary_control_dxf,
)
from cad_skill_core.electrical.diagram_engine import (
    draw_diagram,
    export_dxf,
    export_pdf,
    export_svg,
    register_reportlab_font_file,
)
from cad_skill_core.environmental import (
    audit_yard_piping_clashes,
    generate_wwtp_hydraulic_bundle,
    generate_wwtp_yard_piping_bundle,
    simulate_wwtp_dynamic_storm_routing,
)


REPO_ROOT = Path(__file__).resolve().parents[4]


def _entity_xy_bounds(ent: Any) -> tuple[float, float, float, float] | None:
    ext = bbox.extents([ent], fast=True)
    if not ext.has_data:
        return None
    return float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)


def _count_breakers_in_diagram(diag: Any, *, y_min: float = -1e9, y_max: float = 1e9) -> int:
    """Count `draw_breaker` X-cross equipment pairs in `[y_min, y_max]`."""
    diag_equips = [
        e.data
        for e in diag.entities
        if e.kind == "line"
        and e.data.get("layer") == "EQUIP"
        and abs(abs(e.data["x2"] - e.data["x1"]) - abs(e.data["y2"] - e.data["y1"])) <= 1e-3
        and abs(e.data["x2"] - e.data["x1"]) > 0.2
        and y_min <= 0.5 * (e.data["y1"] + e.data["y2"]) <= y_max
    ]
    # Every `draw_breaker` emits exactly 2 crossed diagonal EQUIP lines
    assert len(diag_equips) % 2 == 0
    return len(diag_equips) // 2


# ---------------------------------------------------------------------------
# 1. 【R3-7】IEC 60909 Voltage Factor `c` & Purely Resistive Thermal `m`
# ---------------------------------------------------------------------------


def test_r3_7_iec60909_voltage_factor_c_scales_fault_current_and_preserves_lv_mva() -> None:
    base_cfg = {
        "hv_voltage_kv": 110.0,
        "lv_voltage_kv": 10.5,
        "system_short_circuit_mva": 4000.0,
        "system_x_over_r": 14.0,
        "transformer_mva": 63.0,
        "transformer_uk_pct": 10.5,
        "transformer_load_loss_kw": 210.0,
    }
    sc_max = compute_short_circuit_and_breaker_check({**base_cfg, "voltage_factor_c": 1.10})
    sc_min = compute_short_circuit_and_breaker_check({**base_cfg, "voltage_factor_c": 0.95})

    # System Z_Q and transformer K_T stay anchored on nominal c_max (1.10), so min-fault Ik'' scales by 0.95 / 1.10
    expected_ratio = 0.95 / 1.10
    assert sc_min["hv_fault_k1"]["impedance_ohm"] == pytest.approx(sc_max["hv_fault_k1"]["impedance_ohm"], rel=1e-9)
    assert sc_min["lv_fault_k2"]["impedance_ohm"] == pytest.approx(sc_max["lv_fault_k2"]["impedance_ohm"], rel=1e-9)
    assert sc_min["lv_fault_k2"]["kt_factor"] == pytest.approx(sc_max["lv_fault_k2"]["kt_factor"], rel=1e-9)
    assert sc_min["hv_fault_k1"]["ik_initial_ka"] == pytest.approx(
        sc_max["hv_fault_k1"]["ik_initial_ka"] * expected_ratio, rel=1e-3
    )
    assert sc_min["lv_fault_k2"]["ik_initial_ka"] == pytest.approx(
        sc_max["lv_fault_k2"]["ik_initial_ka"] * expected_ratio, rel=1e-3
    )

    # Infinite/ideal transformer between 110 kV (c_max=1.10) and 0.4 kV (c_max=1.05):
    # Per IEC 60909-0 Eq. (17)/(18), Z_Q_lv = Z_Q / t_r^2 = (c_hv * U_lv^2) / S_kQ", so S_k"(LV) = S_kQ" * (c_lv / c_hv)
    sc_inf_tx = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 110.0,
            "lv_voltage_kv": 0.4,
            "system_short_circuit_mva": 500.0,
            "system_x_over_r": 10.0,
            "transformer_mva": 1.0e6,
            "transformer_uk_pct": 0.01,
            "transformer_load_loss_kw": 0.0,
        }
    )
    assert sc_inf_tx["lv_fault_k2"]["sk_mva"] == pytest.approx(500.0 * (1.05 / 1.10), rel=5e-4)


def test_r3_7_iec60909_thermal_m_pure_resistive_zero_smooth_and_kappa_validation() -> None:
    # Purely resistive circuits (X/R -> 0 => kappa <= 1.02) must give m = 0.0 even at tiny clearing times!
    for tk_s in (0.0001, 0.005, 0.05, 0.5):
        for kap in (1.00, 1.01, 1.02, 1.02 + 5e-7):
            m_val, n_val = compute_iec60909_thermal_factors(kap, tk_s)
            assert m_val == 0.0
            assert n_val == pytest.approx(1.0)

    # Smooth monotonic convergence as kappa -> 1.02+ at tk = 5 ms
    m_grid = [compute_iec60909_thermal_factors(k, 0.005)[0] for k in (1.02, 1.0205, 1.025, 1.04, 1.06)]
    assert m_grid[0] == 0.0
    assert 0.0 < m_grid[1] < 0.01
    assert all(a <= b for a, b in zip(m_grid, m_grid[1:]))

    # Non-physical kappa > 2.0 or < 1.0 or NaN/Inf strictly rejected
    for bad_kappa in (0.98, 2.0001, 2.5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="kappa"):
            compute_iec60909_thermal_factors(bad_kappa, 0.1)


# ---------------------------------------------------------------------------
# 2. 【R3-8 & R3-15】SLD 3/2 & Outer-Bridge, Double-Bus Short Audit, Glyphs & DL/T 5136
# ---------------------------------------------------------------------------


def test_r3_8_sld_left_right_no_double_bus_short_and_auditor_catches_metallic_shorts(tmp_path: Path) -> None:
    for orient in ("left", "right"):
        for topo in ("3/2接线", "双母线"):
            out_dir = tmp_path / f"sld_{topo.replace('/', '_')}_{orient}"
            res = generate_electrical_sld_bundle(
                {
                    "title": f"220kV {topo} ({orient}) 主接线图",
                    "voltage_levels": [
                        {
                            "name": "220kV",
                            "bus": topo,
                            "orientation": orient,
                            "feeders": ["出线1", "出线2"],
                            "transformers": ["1#主变", "2#主变"],
                        },
                        {
                            "name": "110kV",
                            "bus": "单母分段",
                            "feeders": ["110kV出1", "110kV出2"],
                        },
                    ],
                },
                out_dir,
                stem="sld_ok",
            )
            assert res["status"] == "passed", res["sld_audit"]
            assert res["sld_audit"]["connectivity_checks"]["same_voltage_bus_short_count"] == 0

            # Mutate a copy of the generated DXF by bolting a vertical BUS bar across I母 and II母 (reproducing R3-8 bug!)
            dxf_ok = Path(next(a["path"] for a in res["artifacts"] if a["name"].endswith(".dxf")))
            bad_dxf = out_dir / "shorted_vbus.dxf"
            doc = ezdxf.readfile(dxf_ok)
            msp = doc.modelspace()
            # Draw vertical BUS line at x=120 bridging y=200..260 across the upper I母/II母 bars
            msp.add_line((120.0, 200.0), (120.0, 260.0), dxfattribs={"layer": "BUS"})
            doc.saveas(bad_dxf)

            bad_aud = audit_electrical_sld(bad_dxf)
            assert bad_aud["status"] == "failed"
            assert bad_aud["connectivity_checks"]["same_voltage_bus_short_count"] >= 1
            assert any("double_bus_direct_short_circuit" in iss for iss in bad_aud["connectivity_checks"]["issues"])


def test_r3_8_sld_3_2_shared_strings_lower_3_2_outer_bridge_and_u2300_glyphs(tmp_path: Path) -> None:
    # 1) 2-level 500kV (3/2接线, 2 lines + 2 transformers) -> 220kV (单母分段):
    #    Upper 500kV level MUST have 2 shared strings x 3 breakers = 6 breakers (NOT 16!)
    spec_3_2 = {
        "title": "500kV 3/2断路器变电站主接线",
        "voltage_levels": [
            {
                "name": "500kV",
                "bus": "3/2接线",
                "conductor": "\u2300120管母",
                "feeders": ["500kV进线1", "500kV进线2"],
                "transformers": ["1#主变", "2#主变"],
            },
            {
                "name": "220kV",
                "bus": "单母分段",
                "feeders": ["220kV出线1", "220kV出线2"],
            },
        ],
    }
    diag_3_2 = draw_diagram(spec_3_2)
    hv_breakers_3_2 = _count_breakers_in_diagram(diag_3_2, y_min=180.0, y_max=317.0)
    assert hv_breakers_3_2 == 6

    b_3_2 = generate_electrical_sld_bundle(
        spec_3_2,
        tmp_path / "sld_500_3_2",
        stem="sld_500",
        expect_text=[("\u2300120管母", 1), ("1#主变", 1), ("2#主变", 1)],
    )
    assert b_3_2["status"] == "passed", b_3_2["sld_audit"]

    # Check U+2300 (`⌀`) -> `Φ` glyph protection across SVG, DXF, and PDF
    svg_path = tmp_path / "sld_500_3_2" / "sld_500.svg"
    dxf_path = tmp_path / "sld_500_3_2" / "sld_500.dxf"
    pdf_path = tmp_path / "sld_500_3_2" / "sld_500.pdf"
    export_svg(diag_3_2, svg_path)
    export_dxf(diag_3_2, dxf_path)
    export_pdf(diag_3_2, pdf_path)

    svg_content = svg_path.read_text(encoding="utf-8")
    assert "\u2300" not in svg_content and "Φ120管母" in svg_content

    dxf_doc = ezdxf.readfile(dxf_path)
    dxf_texts = [str(e.dxf.text) for e in dxf_doc.modelspace() if e.dxftype() == "TEXT"]
    assert all("\u2300" not in t for t in dxf_texts)
    assert any("Φ120管母" in t for t in dxf_texts)

    # Check `.ttc` `subfontIndex=0` helper safely handles missing or real system .ttc fonts
    assert register_reportlab_font_file("MissingTTCProbe", tmp_path / "nonexistent.ttc", subfont_index=0) is False
    for mac_ttc in (Path("/System/Library/Fonts/Supplemental/Songti.ttc"), Path("/System/Library/Fonts/PingFang.ttc")):
        if mac_ttc.is_file():
            assert register_reportlab_font_file("Wave4BTTCProbe", mac_ttc, subfont_index=0) is True
            break

    # 2) Lower voltage level ALSO `3/2接线`: 500kV (3/2, 2 lines + 2 xfmrs) -> 220kV (3/2, 2 lines)
    spec_dual_3_2 = {
        "title": "500kV/220kV 双3/2接线主接线",
        "voltage_levels": [
            {"name": "500kV", "bus": "3/2接线", "feeders": ["500kV线1", "500kV线2"], "transformers": ["1#主变", "2#主变"]},
            {"name": "220kV", "bus": "3/2接线", "feeders": ["220kV线1", "220kV线2"]},
        ],
    }
    diag_dual_3_2 = draw_diagram(spec_dual_3_2)
    assert _count_breakers_in_diagram(diag_dual_3_2, y_min=180.0, y_max=317.0) == 6
    assert _count_breakers_in_diagram(diag_dual_3_2, y_min=50.0, y_max=160.0) == 6
    b_dual_3_2 = generate_electrical_sld_bundle(spec_dual_3_2, tmp_path / "dual_3_2", stem="dual32")
    assert b_dual_3_2["status"] == "passed", b_dual_3_2["sld_audit"]

    # 3) Outer-bridge (`外桥`): 2 main-transformer HV breakers + 1 outer-bridge tie breaker = 3 HV breakers (NOT 5!)
    spec_outer_br = {
        "title": "220kV 外桥接线变电站",
        "voltage_levels": [
            {"name": "220kV", "bus": "外桥接线", "feeders": ["220kV进线1", "220kV进线2"], "transformers": ["1#主变", "2#主变"]},
            {"name": "110kV", "bus": "单母分段", "feeders": ["110kV出线1", "110kV出线2"]},
        ],
    }
    diag_outer = draw_diagram(spec_outer_br)
    hv_breakers_outer = _count_breakers_in_diagram(diag_outer, y_min=180.0, y_max=317.0)
    assert hv_breakers_outer == 3
    b_outer = generate_electrical_sld_bundle(spec_outer_br, tmp_path / "outer_br", stem="outer_br")
    assert b_outer["status"] == "passed", b_outer["sld_audit"]


def test_r3_8_r3_15_secondary_dlt5136_anti_pumping_and_reference_doc_sync(tmp_path: Path) -> None:
    sec_dxf = tmp_path / "sec_dlt5136.dxf"
    res = generate_secondary_control_dxf(sec_dxf)
    assert res["status"] == "passed"
    assert res["anti_pumping_standard"] == "DL/T 5136"
    topo = res["anti_pumping_topology"]
    assert "TBJ2(常闭)" in topo["closing_branch"] and "HQ(合闸线圈)" in topo["closing_branch"]
    assert "TBJ1(自保持)" in topo["holding_branch"] and "TBJ-U(电压)" in topo["holding_branch"]
    assert "TBJ-I(电流)" in topo["tripping_branch"] and "TQ(跳闸线圈)" in topo["tripping_branch"]

    doc = ezdxf.readfile(sec_dxf)
    msp = doc.modelspace()
    texts_by_x: dict[int, list[str]] = {75: [], 135: [], 195: [], 240: []}
    wire_lines = []
    equip_lines = []
    for ent in msp:
        if ent.dxftype() == "TEXT":
            tx = float(ent.dxf.insert.x)
            for bx in texts_by_x:
                if bx - 15.0 <= tx <= bx + 32.0:
                    texts_by_x[bx].append(str(ent.dxf.text))
        elif ent.dxftype() == "LINE":
            seg = (float(ent.dxf.start.x), float(ent.dxf.start.y), float(ent.dxf.end.x), float(ent.dxf.end.y))
            if ent.dxf.layer == "WIRE":
                wire_lines.append(seg)
            elif ent.dxf.layer in {"EQUIP", "DC_BUS"}:
                equip_lines.append(seg)
        elif ent.dxftype() == "LWPOLYLINE" and ent.dxf.layer == "EQUIP":
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            equip_lines.extend((a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]))

    assert any("TBJ2(常闭)" in t for t in texts_by_x[75])
    assert any("HQ(合闸线圈)" in t for t in texts_by_x[75])
    assert any("TBJ1(自保持)" in t for t in texts_by_x[135])
    assert any("TBJ-U(电压)" in t for t in texts_by_x[135])
    assert any("TBJ-I(电流)" in t for t in texts_by_x[195])
    assert any("TQ(跳闸线圈)" in t for t in texts_by_x[195])

    # Cross-branch holding wire connects closing branch below SA(1-3) (x=75, y=198) to holding branch (x=135, y=198)
    assert any(
        abs(y1 - 198.0) < 1e-3 and abs(y2 - 198.0) < 1e-3 and {round(x1, 1), round(x2, 1)} == {75.0, 135.0}
        for x1, y1, x2, y2 in wire_lines
    )

    # Verify zero dangling 1.0 mm gap on every WIRE endpoint (every wire endpoint touches another WIRE, EQUIP, or DC_BUS!)
    all_other_pts: list[tuple[float, float]] = []
    for idx_w, (wx1, wy1, wx2, wy2) in enumerate(wire_lines):
        for ep_x, ep_y in ((wx1, wy1), (wx2, wy2)):
            connected = False
            for j_w, (ox1, oy1, ox2, oy2) in enumerate(wire_lines):
                if j_w == idx_w:
                    continue
                if math.hypot(ep_x - ox1, ep_y - oy1) <= 0.05 or math.hypot(ep_x - ox2, ep_y - oy2) <= 0.05:
                    connected = True
                    break
            if not connected:
                for ex1, ey1, ex2, ey2 in equip_lines:
                    # Point-to-segment distance <= 0.05 mm
                    dx, dy = ex2 - ex1, ey2 - ey1
                    l2 = dx * dx + dy * dy
                    t = 0.0 if l2 <= 1e-12 else max(0.0, min(1.0, ((ep_x - ex1) * dx + (ep_y - ey1) * dy) / l2))
                    if math.hypot(ep_x - (ex1 + t * dx), ep_y - (ey1 + t * dy)) <= 0.05:
                        connected = True
                        break
            assert connected, f"Open wire gap detected at ({ep_x}, {ep_y})"
            all_other_pts.append((ep_x, ep_y))

    # Verify references/electrical-main-sld.md documents 3/2, inner_bridge, and outer_bridge as supported
    ref_md = (REPO_ROOT / "references" / "electrical-main-sld.md").read_text(encoding="utf-8")
    assert "inner_bridge" in ref_md and "outer_bridge" in ref_md and "one_and_half" in ref_md
    unsupported_lines = [ln for ln in ref_md.splitlines() if "Unsupported topologies" in ln or "Unknown or unimplemented" in ln]
    assert unsupported_lines
    for ln in unsupported_lines:
        assert "3/2" not in ln and "one_and_half" not in ln


# ---------------------------------------------------------------------------
# 3. 【R3-9】WWTP 3D Yard Piping Clash Detection — 4 Defect Classes Zeroed
# ---------------------------------------------------------------------------


def test_r3_9_wwtp_3d_clash_micro_angle_invert_wall_parallel_trench_riser_and_circular_tank(tmp_path: Path) -> None:
    # 3a) Micro-angle (sin_theta = 0.0009 <= 1e-3) 2000 m pipes crossing head-on in 3D at midpoint (1000, 0)
    res_micro = audit_yard_piping_clashes(
        [
            {"id": "P-LONG-A", "dn_mm": 800, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.50, "x2_m": 2000.0, "y2_m": 0.0, "z2_invert_m": -2.50},
            {"id": "P-LONG-B", "dn_mm": 800, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 0.90, "z1_invert_m": -2.50, "x2_m": 2000.0, "y2_m": -0.90, "z2_invert_m": -2.50},
        ]
    )
    assert res_micro["status"] == "failed"
    assert any(iss["code"] == "PIPE_3D_CLASH" for iss in res_micro["issues"])
    assert res_micro["crossings"][0]["outer_wall_clear_m"] < 0.0
    assert res_micro["crossings"][0]["x_m"] == pytest.approx(1000.0, abs=1.0)

    # 3b) Pipe invert wall-thickness check:
    # Upper DN1200 (wall_t = 0.096 m, z_inv = -1.50 => z_outer_bot = -1.596 m)
    # Lower DN400  (wall_t = 0.032 m, z_inv = -2.14 => z_outer_top = -2.14 + 0.40 + 0.032 = -1.708 m)
    # True vertical clearance = -1.596 - (-1.708) = 0.112 m < 0.15 m (old +wall_t shift falsely gave 0.176 m => passed!)
    res_wall = audit_yard_piping_clashes(
        [
            {"id": "P-UP-1200", "dn_mm": 1200, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -1.50, "x2_m": 20.0, "y2_m": 10.0, "z2_invert_m": -1.50},
            {"id": "P-LO-400", "dn_mm": 400, "pressure_pipe": True, "x1_m": 10.0, "y1_m": 0.0, "z1_invert_m": -2.14, "x2_m": 10.0, "y2_m": 20.0, "z2_invert_m": -2.14},
        ]
    )
    assert res_wall["status"] == "failed"
    assert any(iss["code"] == "PIPE_VERTICAL_CLEARANCE_LOW" for iss in res_wall["issues"])
    assert res_wall["crossings"][0]["vertical_clear_m"] == pytest.approx(0.112, abs=2e-3)

    # 3c) Parallel buried pipes with 2 cm (0.02 m) horizontal gap and 0.80 m elevation offset:
    #     Horizontal clearance MUST independently satisfy 0.50 m (never relaxed to 0.15 m via max(horiz, vert)!)
    for y2_b in (0.60, 0.68):  # both exact parallel (collinear branch) and slight skew (skew_proximity branch)
        res_par = audit_yard_piping_clashes(
            [
                {"id": "P-PAR-1", "dn_mm": 500, "x1_m": 0.0, "y1_m": 0.0, "z1_invert_m": -2.00, "x2_m": 30.0, "y2_m": 0.0, "z2_invert_m": -2.06},
                {"id": "P-PAR-2", "dn_mm": 500, "x1_m": 0.0, "y1_m": 0.60, "z1_invert_m": -2.80, "x2_m": 30.0, "y2_m": y2_b, "z2_invert_m": -2.86},
            ]
        )
        assert res_par["status"] == "failed"
        assert any(iss["code"] in {"PIPE_HORIZONTAL_CLEARANCE_LOW", "PIPE_COLLINEAR_CLEARANCE_LOW"} for iss in res_par["issues"])
        assert res_par["crossings"][0]["required_clear_m"] == pytest.approx(0.50, abs=1e-3)

    # 3d-1) Vertical riser (horiz_len == 0): finite 0.0‰ slope (never 4e9‰) and NO +0.5*od spherical cap false clash!
    # Riser DN800 (od=0.928, r=0.464) spans z = -4.50 .. -2.20 m at (15, 10).
    # Horizontal pipe DN600 (wall_t=0.048) passes directly overhead with z_inv = -1.94 m => z_outer_bot = -1.988 m,
    # giving +0.212 m (>= 0.15 m, even though 0.212 < 0.464 hemisphere!) clear above the riser's flat top!
    res_riser_ok = audit_yard_piping_clashes(
        [
            {"id": "P-RISER", "dn_mm": 800, "x1_m": 15.0, "y1_m": 10.0, "z1_invert_m": -2.20, "x2_m": 15.0, "y2_m": 10.0, "z2_invert_m": -4.50},
            {"id": "P-OVER", "dn_mm": 600, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -1.92, "x2_m": 30.0, "y2_m": 10.0, "z2_invert_m": -1.96},
        ]
    )
    assert res_riser_ok["status"] == "passed", res_riser_ok["issues"]
    riser_rec = next(p for p in res_riser_ok["pipes"] if p["id"] == "P-RISER")
    assert riser_rec["is_vertical"] is True
    assert riser_rec["slope_permille"] == 0.0

    # 3d-2) Circular secondary clarifier (`diameter_m` / `r_m`) + Z-interval + outer-wall radius grazing
    circ_tanks = [
        {"id": "C01", "name": "幅流式二沉池1", "x_m": 50.0, "y_m": 50.0, "diameter_m": 28.0, "bottom_level_m": -3.50, "top_wall_m": 1.20},
        {"id": "C02", "name": "幅流式二沉池2", "x_m": 100.0, "y_m": 50.0, "r_m": 14.0, "bottom_level_m": -3.50, "top_wall_m": 1.20},
    ]
    # Pipe 1: DN1000 (r_pipe = 0.58 m) running along y = 64.30 m (centerline 0.30 m outside r=14m, outer wall cuts 0.28 m into C01 wall!)
    # Pipe 2: Deep siphon at z_invert = -6.20 m passing safely underneath C02's floor (-3.50 m) => must NOT clash!
    yard_circ = generate_wwtp_yard_piping_bundle(
        {
            "tanks": circ_tanks,
            "pipes": [
                {"id": "P-GRAZE", "dn_mm": 1000, "x1_m": 30.0, "y1_m": 64.30, "z1_invert_m": -2.00, "x2_m": 70.0, "y2_m": 64.30, "z2_invert_m": -2.08},
                {"id": "P-DEEP-OK", "dn_mm": 800, "pressure_pipe": True, "x1_m": 80.0, "y1_m": 50.0, "z1_invert_m": -6.20, "x2_m": 120.0, "y2_m": 50.0, "z2_invert_m": -6.20},
                {"id": "P-RISER-DXF", "dn_mm": 600, "x1_m": 25.0, "y1_m": 30.0, "z1_invert_m": -4.00, "x2_m": 25.0, "y2_m": 30.0, "z2_invert_m": -1.80},
            ],
        },
        tmp_path / "circ_yard",
        stem="circ_yard",
    )
    clashes = yard_circ["clash_audit"]["tank_clashes"]
    assert len(clashes) == 1
    assert clashes[0]["pipe_id"] == "P-GRAZE" and clashes[0]["tank_id"] == "C01"


# ---------------------------------------------------------------------------
# 4. 【R3-10 & P2-5】Storm Overflow Peak, Step Volume Conservation, NaN, Datum & Stem
# ---------------------------------------------------------------------------


def test_r3_10_storm_routing_overflow_peak_freeboard_status_volume_invariance_and_nan() -> None:
    # 4a) Unclipped peak_water_level_m >= first_overflow.water_level_m > top_wall_m on overflow!
    ov_res = simulate_wwtp_dynamic_storm_routing(
        {
            "time_step_min": 5.0,
            "inflow_m3_s": [3.6, 4.2, 4.5],
            "receiving_stage_m": [2.70, 2.85, 2.90],
            "basins": [
                {"id": "U06", "name": "紫外消毒渠", "area_m2": 80.0, "weir_crest_m": 1.75, "top_wall_m": 2.45, "weir_width_m": 2.5},
            ],
        }
    )
    assert ov_res["status"] == "overflow_detected"
    assert ov_res["first_overflow"] is not None
    b0 = ov_res["basins"][0]
    assert b0["peak_water_level_m"] >= ov_res["first_overflow"]["water_level_m"] > b0["top_wall_m"]
    assert b0["min_freeboard_m"] < 0.0

    # 4b) Non-overflowing run with freeboard < 0.30 m explicitly flags top-level compliance_status & strict_freeboard
    fb_spec = {
        "time_step_min": 5.0,
        "inflow_m3_s": [0.06, 0.06, 0.06, 0.06],
        "receiving_stage_m": [1.80, 2.25, 2.58, 2.62],
        "basins": [
            {"id": "U06", "name": "紫外消毒渠", "area_m2": 160.0, "weir_crest_m": 1.75, "top_wall_m": 2.45, "weir_width_m": 3.0, "initial_level_m": 1.82},
        ],
    }
    fb_res = simulate_wwtp_dynamic_storm_routing(fb_spec, flap_gate=True, min_required_freeboard_m=0.30)
    assert fb_res["first_overflow"] is None
    assert fb_res["compliance_status"] == "freeboard_insufficient"
    assert fb_res["gb50014_freeboard_status"] == "freeboard_insufficient"
    assert fb_res["check_status"] == "warning"
    assert fb_res["overall_passed"] is False

    fb_strict = simulate_wwtp_dynamic_storm_routing(
        fb_spec, flap_gate=True, min_required_freeboard_m=0.30, strict_freeboard=True
    )
    assert fb_strict["status"] == "freeboard_insufficient"

    # 4c) Default storm hydrograph conserves total inflow volume across time_step_min = 1, 5, and 15!
    for base_spec in ({}, {"design_flow_m3_d": 36000.0, "storm_peak_factor": 2.8}):
        r_dt1 = simulate_wwtp_dynamic_storm_routing({**base_spec, "time_step_min": 1.0})
        r_dt5 = simulate_wwtp_dynamic_storm_routing({**base_spec, "time_step_min": 5.0})
        r_dt15 = simulate_wwtp_dynamic_storm_routing({**base_spec, "time_step_min": 15.0})
        assert r_dt1["total_inflow_volume_m3"] == pytest.approx(r_dt5["total_inflow_volume_m3"], rel=1e-6)
        assert r_dt1["total_inflow_volume_m3"] == pytest.approx(r_dt15["total_inflow_volume_m3"], rel=1e-6)
        assert r_dt1["storm_duration_min"] == pytest.approx(r_dt15["storm_duration_min"], rel=1e-6)

    # 4d) NaN / Inf / non-positive time_step_min strictly rejected
    for bad_dt in (float("nan"), float("inf"), -float("inf"), 0.0, -2.0):
        with pytest.raises(ValueError, match="time_step_min"):
            simulate_wwtp_dynamic_storm_routing({"time_step_min": bad_dt})


def test_p2_5_wwtp_yellow_sea_datum_sludge_wrapping_and_stem_traversal_guard(tmp_path: Path) -> None:
    # 1) Yellow Sea datum `ground_elevation_m = 20.0 m` (both shifted Yellow Sea units AND unshifted relative units)
    #    plus `sludge_units = 8` (>= 5): every entity MUST stay strictly inside A3 [0..420, 0..297] and clear of title block!
    yellow_sea_units = [
        {"id": "U01", "name": "进水提升泵房", "water_level_m": 16.80, "bottom_level_m": 14.60, "lift_pump": True},
        {"id": "U02", "name": "旋流沉砂池", "water_level_m": 24.65, "bottom_level_m": 21.80},
        {"id": "U03", "name": "AAO生物池", "water_level_m": 24.15, "bottom_level_m": 18.65},
        {"id": "U04", "name": "二次沉淀池", "water_level_m": 23.55, "bottom_level_m": 19.55},
        {"id": "U05", "name": "紫外消毒渠", "water_level_m": 22.20, "bottom_level_m": 20.60},
    ]
    many_sludge = [
        {"id": f"S{k:02d}", "name": f"污泥处理单元{k}", "elevation_m": 20.0 + 0.4 * (k % 3)}
        for k in range(1, 9)
    ]

    for case_idx, spec_hyd in enumerate(
        (
            {
                "ground_elevation_m": 20.0,
                "receiving_flood_level_m": 21.10,
                "units": yellow_sea_units,
                "sludge_units": many_sludge[:6],
            },
            {
                "ground_elevation_m": 20.0,
                "sludge_units": many_sludge,
            },
        )
    ):
        out_h = tmp_path / f"hyd_ys_{case_idx}"
        res_h = generate_wwtp_hydraulic_bundle(spec_hyd, out_h, stem="wwtp_ys")
        dxf_h = Path(res_h["dxf_path"])
        doc_h = ezdxf.readfile(dxf_h)
        for ent in doc_h.modelspace():
            eb = _entity_xy_bounds(ent)
            if eb is None:
                continue
            assert eb[0] >= -0.5 and eb[2] <= 420.5, f"Entity X out of A3 frame: {ent.dxftype()} {eb}"
            assert eb[1] >= -0.5 and eb[3] <= 297.5, f"Entity Y out of A3 frame (double-subtraction regression!): {ent.dxftype()} {eb}"
            if ent.dxf.layer == "TANK_OUTLINE":
                assert 90.0 <= eb[1] and eb[3] <= 275.0
            if ent.dxf.layer == "SLUDGE_LINE" and ent.dxftype() == "LWPOLYLINE" and ent.closed:
                assert 25.0 <= eb[0] and eb[2] <= 410.0
                assert 47.0 <= eb[1] and eb[3] <= 86.0  # strictly above title block y=46!

    # 2) Path-traversal `stem` strictly rejected in both WWTP bundle generators
    for unsafe_stem in ("../escape", "..\\escape", "nested/stem", "..", ".", ""):
        with pytest.raises(ValueError, match="stem"):
            generate_wwtp_hydraulic_bundle({}, tmp_path / "sec_hyd", stem=unsafe_stem)
        with pytest.raises(ValueError, match="stem"):
            generate_wwtp_yard_piping_bundle({}, tmp_path / "sec_yard", stem=unsafe_stem)
