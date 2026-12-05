"""GPT-6.2 Round-5 Integration Tests:
1. Electrical 220 kV `inner_bridge` (`内桥`) vs `outer_bridge` (`外桥`) HV breaker placement & DXF connectivity-graph audit (`BRIDGE_BREAKER_PLACEMENT_INVERTED`);
2. Entity-agnostic `audit_electrical_sld` double-bus short detection across `LINE`, classical 2D/3D `POLYLINE`, `SPLINE`, and `"0"`/`"BUS"`-layer `INSERT` blocks;
3. Environmental WWTP signed vertical gravity drop shaft (`-1 m -> -6 m` pass) vs uphill reverse-flow riser (`-6 m -> -1 m` fail);
4. Civil JTG D30-2015 retaining wall `min_fs_sliding=5.0` parameter parity & honest outer/inner verdict in `draft_retaining_wall_section_dxf`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ezdxf
import pytest

from cad_skill_core.civil import check_retaining_wall_stability
from cad_skill_core.civil.subgrade_and_retaining import (
    _build_retaining_wall_stability_kwargs,
    draft_retaining_wall_section_dxf,
)
from cad_skill_core.electrical import (
    audit_electrical_sld,
    draw_diagram,
    export_dxf,
    generate_electrical_sld_bundle,
)
from cad_skill_core.environmental import (
    audit_yard_piping_clashes,
    generate_wwtp_yard_piping_bundle,
)


def _breaker_centers_in_diagram(diag: Any) -> list[tuple[float, float]]:
    """Extract `(cx, cy)` centers of `draw_breaker` X-cross pairs from a `Diagram`."""
    diags = [
        e.data
        for e in diag.entities
        if e.kind == "line"
        and e.data.get("layer") == "EQUIP"
        and abs(abs(e.data["x2"] - e.data["x1"]) - abs(e.data["y2"] - e.data["y1"])) <= 1e-3
        and abs(e.data["x2"] - e.data["x1"]) > 0.2
    ]
    assert len(diags) % 2 == 0
    centers: list[tuple[float, float]] = []
    for k in range(0, len(diags), 2):
        a = diags[k]
        centers.append((0.5 * (a["x1"] + a["x2"]), 0.5 * (a["y1"] + a["y2"])))
    return centers


# ---------------------------------------------------------------------------
# 1. Electrical Inner Bridge vs Outer Bridge Breaker Placement & Graph Audit
# ---------------------------------------------------------------------------


def test_220kv_inner_vs_outer_bridge_breaker_placement_and_swapped_rejection(tmp_path: Path) -> None:
    inner_spec = {
        "title": "220kV 内桥接线变电站主接线图",
        "voltage_levels": [
            {
                "name": "220kV",
                "bus": "内桥接线",
                "feeders": ["220kV进线1", "220kV进线2"],
                "transformers": ["1#主变", "2#主变"],
            },
            {
                "name": "110kV",
                "bus": "单母分段",
                "feeders": ["110kV出线1", "110kV出线2"],
            },
        ],
    }
    outer_spec = {
        "title": "220kV 外桥接线变电站主接线图",
        "voltage_levels": [
            {
                "name": "220kV",
                "bus": "外桥接线",
                "feeders": ["220kV进线1", "220kV进线2"],
                "transformers": ["1#主变", "2#主变"],
            },
            {
                "name": "110kV",
                "bus": "单母分段",
                "feeders": ["110kV出线1", "110kV出线2"],
            },
        ],
    }

    # Verify Diagram geometry directly: y_upper_bus == 222.0 on default 440x317 sheet
    diag_inner = draw_diagram(inner_spec)
    diag_outer = draw_diagram(outer_spec)
    y_hv_bus = 222.0

    inner_hv_brks = [(x, y) for x, y in _breaker_centers_in_diagram(diag_inner) if y >= 180.0]
    outer_hv_brks = [(x, y) for x, y in _breaker_centers_in_diagram(diag_outer) if y >= 180.0]
    assert len(inner_hv_brks) == 3
    assert len(outer_hv_brks) == 3

    # 内桥: 2 breakers in incoming line bays (y > y_hv_bus + 15) + 1 inner bridge tie breaker (y < y_hv_bus) + 0 xfmr HV breakers
    assert sum(1 for _, y in inner_hv_brks if y > y_hv_bus + 15.0) == 2
    assert sum(1 for _, y in inner_hv_brks if 200.0 <= y < y_hv_bus) == 1
    assert sum(1 for _, y in inner_hv_brks if 180.0 <= y < 200.0) == 0

    # 外桥: 0 breakers in incoming line bays + 1 outer bridge tie breaker (y_hv_bus < y < y_hv_bus + 15) + 2 xfmr HV breakers (180 <= y < 200)
    assert sum(1 for _, y in outer_hv_brks if y > y_hv_bus + 15.0) == 0
    assert sum(1 for _, y in outer_hv_brks if y_hv_bus < y <= y_hv_bus + 15.0) == 1
    assert sum(1 for _, y in outer_hv_brks if 180.0 <= y < 200.0) == 2

    # Generate full bundles and verify DXF connectivity-graph reconstruction
    inner_bundle = generate_electrical_sld_bundle(inner_spec, tmp_path / "inner_220", stem="inner_220")
    outer_bundle = generate_electrical_sld_bundle(outer_spec, tmp_path / "outer_220", stem="outer_220")
    assert inner_bundle["status"] == "passed", inner_bundle["sld_audit"]
    assert outer_bundle["status"] == "passed", outer_bundle["sld_audit"]

    inner_dxf = Path(next(a["path"] for a in inner_bundle["artifacts"] if a["name"].endswith(".dxf")))
    outer_dxf = Path(next(a["path"] for a in outer_bundle["artifacts"] if a["name"].endswith(".dxf")))

    inner_aud = audit_electrical_sld(inner_dxf)
    outer_aud = audit_electrical_sld(outer_dxf)
    assert inner_aud["status"] == "passed"
    assert outer_aud["status"] == "passed"

    ib_chk = inner_aud["connectivity_checks"]["bridge_topology_checks"][0]
    assert ib_chk["expected_bridge_topology"] == "inner_bridge"
    assert ib_chk["reconstructed_bridge_topology"] == "inner_bridge"
    assert ib_chk["feeder_branch_count"] == 2
    assert ib_chk["feeder_breaker_branch_count"] == 2
    assert ib_chk["transformer_hv_branch_count"] == 2
    assert ib_chk["transformer_hv_breaker_branch_count"] == 0
    assert ib_chk["bridge_tie_breaker_count"] == 1
    assert ib_chk["passed"] is True

    ob_chk = outer_aud["connectivity_checks"]["bridge_topology_checks"][0]
    assert ob_chk["expected_bridge_topology"] == "outer_bridge"
    assert ob_chk["reconstructed_bridge_topology"] == "outer_bridge"
    assert ob_chk["feeder_branch_count"] == 2
    assert ob_chk["feeder_breaker_branch_count"] == 0
    assert ob_chk["transformer_hv_branch_count"] == 2
    assert ob_chk["transformer_hv_breaker_branch_count"] == 2
    assert ob_chk["bridge_tie_breaker_count"] == 1
    assert ob_chk["passed"] is True

    # Cross-auditing inner_bridge DXF as outer_bridge (and vice versa) MUST fail with BRIDGE_BREAKER_PLACEMENT_INVERTED!
    swap_1 = audit_electrical_sld(inner_dxf, expected_topology="outer_bridge")
    assert swap_1["status"] == "failed"
    assert any("BRIDGE_BREAKER_PLACEMENT_INVERTED" in iss for iss in swap_1["connectivity_checks"]["issues"])

    swap_2 = audit_electrical_sld(outer_dxf, expected_topology="内桥接线")
    assert swap_2["status"] == "failed"
    assert any("BRIDGE_BREAKER_PLACEMENT_INVERTED" in iss for iss in swap_2["connectivity_checks"]["issues"])

    # Standalone DXF audit (no expected_topology arg!) on a DXF labeled "内桥" whose breakers sit on the transformer side
    # (exact reproduction of the pre-fix inverted generator bug!) MUST ALSO fail with BRIDGE_BREAKER_PLACEMENT_INVERTED!
    inverted_inner_dxf = tmp_path / "inverted_inner_labeled.dxf"
    doc_inv = ezdxf.readfile(outer_dxf)
    for ent in doc_inv.modelspace():
        if ent.dxftype() == "TEXT" and "外桥" in str(ent.dxf.text):
            ent.dxf.text = str(ent.dxf.text).replace("外桥", "内桥")
    doc_inv.saveas(inverted_inner_dxf)

    inv_aud = audit_electrical_sld(inverted_inner_dxf)
    assert inv_aud["status"] == "failed"
    assert any("BRIDGE_BREAKER_PLACEMENT_INVERTED" in iss for iss in inv_aud["connectivity_checks"]["issues"])


def test_bridge_horizontal_orientation_and_square_qf_box_breaker_recognition(tmp_path: Path) -> None:
    # Horizontal orientation ("left") on inner_bridge vs outer_bridge also places breakers on the textbook side
    for topo in ("内桥", "外桥"):
        diag = draw_diagram(
            {
                "title": f"110kV {topo}水平进线主接线",
                "voltage_levels": [
                    {
                        "name": "110kV",
                        "bus": topo,
                        "orientation": "left",
                        "feeders": ["110kV进1", "110kV进2"],
                        "transformers": ["1#主变", "2#主变"],
                    },
                    {"name": "10kV", "bus": "单母分段", "feeders": ["10kV出1", "10kV出2"]},
                ],
            }
        )
        dxf_p = tmp_path / f"horiz_{topo}.dxf"
        export_dxf(diag, dxf_p)
        aud = audit_electrical_sld(dxf_p)
        assert aud["status"] == "passed", aud["connectivity_checks"]

    # Also verify rectangular/square `QF` box symbols (4-line box without X diagonals) are recognized as breakers
    diag_ib = draw_diagram(
        {
            "title": "110kV 内桥方框断路器测试",
            "voltage_levels": [
                {"name": "110kV", "bus": "内桥", "feeders": ["进线1", "进线2"], "transformers": ["1#主变", "2#主变"]},
                {"name": "10kV", "bus": "单母线", "feeders": ["出线1"]},
            ],
        }
    )
    sq_dxf = tmp_path / "square_qf_inner.dxf"
    export_dxf(diag_ib, sq_dxf)
    doc_sq = ezdxf.readfile(sq_dxf)
    msp_sq = doc_sq.modelspace()
    # Replace X-cross diagonal EQUIP lines with closed 4-edge square QF boxes at the exact same centers
    diag_lines = [
        e
        for e in list(msp_sq)
        if e.dxftype() == "LINE"
        and e.dxf.layer == "EQUIP"
        and abs(abs(e.dxf.end.x - e.dxf.start.x) - abs(e.dxf.end.y - e.dxf.start.y)) <= 1e-3
    ]
    assert len(diag_lines) >= 6
    for k in range(0, len(diag_lines), 2):
        l1, l2 = diag_lines[k], diag_lines[k + 1]
        x0 = min(l1.dxf.start.x, l1.dxf.end.x)
        x1 = max(l1.dxf.start.x, l1.dxf.end.x)
        y0 = min(l1.dxf.start.y, l1.dxf.end.y)
        y1 = max(l1.dxf.start.y, l1.dxf.end.y)
        msp_sq.delete_entity(l1)
        msp_sq.delete_entity(l2)
        for p_a, p_b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
            msp_sq.add_line(p_a, p_b, dxfattribs={"layer": "EQUIP"})
    doc_sq.saveas(sq_dxf)

    sq_aud = audit_electrical_sld(sq_dxf)
    assert sq_aud["status"] == "passed", sq_aud["connectivity_checks"]
    assert sq_aud["connectivity_checks"]["bridge_topology_checks"][0]["feeder_breaker_branch_count"] == 2
    assert audit_electrical_sld(sq_dxf, expected_topology="outer_bridge")["status"] == "failed"


# ---------------------------------------------------------------------------
# 2. Entity-Agnostic Double-Busbar Short Detection (`POLYLINE` & `INSERT`)
# ---------------------------------------------------------------------------


def test_audit_electrical_sld_catches_line_polyline2d_polyline3d_and_insert_bus_shorts(tmp_path: Path) -> None:
    base_diag = draw_diagram(
        {
            "title": "220kV 双母线主接线图",
            "voltage_levels": [
                {
                    "name": "220kV",
                    "bus": "双母线",
                    "feeders": ["出线1", "出线2"],
                    "transformers": ["1#主变", "2#主变"],
                },
                {"name": "110kV", "bus": "单母分段", "feeders": ["110kV出1", "110kV出2"]},
            ],
        }
    )
    clean_dxf = tmp_path / "clean_double_bus.dxf"
    export_dxf(base_diag, clean_dxf)
    clean_aud = audit_electrical_sld(clean_dxf)
    assert clean_aud["status"] == "passed"
    assert clean_aud["connectivity_checks"]["same_voltage_bus_short_count"] == 0

    # Coordinates bridging 220kV I母 (y=222.0) and II母 (y=228.0) at x=120.0
    p_bot = (120.0, 222.0)
    p_top = (120.0, 228.0)

    def _mutate_and_audit(case_name: str, mutator: Any) -> dict[str, Any]:
        out_f = tmp_path / f"short_{case_name}.dxf"
        doc = ezdxf.readfile(clean_dxf)
        mutator(doc, doc.modelspace())
        doc.saveas(out_f)
        return audit_electrical_sld(out_f)

    # 1) Direct LINE on layer BUS
    aud_line = _mutate_and_audit(
        "line",
        lambda _doc, msp: msp.add_line(p_bot, p_top, dxfattribs={"layer": "BUS"}),
    )
    assert aud_line["status"] == "failed"
    assert aud_line["connectivity_checks"]["same_voltage_bus_short_count"] >= 1

    # 2) Classical 2D POLYLINE (`AcDb2dPolyline`) on layer BUS
    aud_poly2d = _mutate_and_audit(
        "polyline2d",
        lambda _doc, msp: msp.add_polyline2d([p_bot, p_top], dxfattribs={"layer": "BUS"}),
    )
    assert aud_poly2d["status"] == "failed"
    assert aud_poly2d["connectivity_checks"]["same_voltage_bus_short_count"] >= 1
    assert any("double_bus_direct_short_circuit" in iss for iss in aud_poly2d["connectivity_checks"]["issues"])

    # 3) Classical 3D POLYLINE (`AcDb3dPolyline`) on layer WIRE
    aud_poly3d = _mutate_and_audit(
        "polyline3d",
        lambda _doc, msp: msp.add_polyline3d([(120.0, 222.0, 0.0), (120.0, 228.0, 0.0)], dxfattribs={"layer": "WIRE"}),
    )
    assert aud_poly3d["status"] == "failed"
    assert aud_poly3d["connectivity_checks"]["same_voltage_bus_short_count"] >= 1

    # 4) SPLINE jumper on layer BUS
    aud_spline = _mutate_and_audit(
        "spline",
        lambda _doc, msp: msp.add_spline([(120.0, 222.0, 0.0), (120.5, 225.0, 0.0), (120.0, 228.0, 0.0)], dxfattribs={"layer": "BUS"}),
    )
    assert aud_spline["status"] == "failed"
    assert aud_spline["connectivity_checks"]["same_voltage_bus_short_count"] >= 1

    # 5) `"0"`-layer INSERT wrapping a block containing a `"BUS"`-layer LINE
    def _add_zero_insert_with_bus_line(doc: Any, msp: Any) -> None:
        blk = doc.blocks.new(name="BUS_SHORT_IN_ZERO_INS")
        blk.add_line((0.0, 0.0), (0.0, 6.0), dxfattribs={"layer": "BUS"})
        blk.add_text("块内标签", dxfattribs={"layer": "TEXT", "height": 2.5}).set_placement((2.0, 3.0))
        ins = msp.add_blockref("BUS_SHORT_IN_ZERO_INS", p_bot, dxfattribs={"layer": "0"})
        ins.add_attrib("TAG1", "属性标签QF", (122.0, 225.0))

    out_ins0 = tmp_path / "short_ins0_bus.dxf"
    doc_ins0 = ezdxf.readfile(clean_dxf)
    _add_zero_insert_with_bus_line(doc_ins0, doc_ins0.modelspace())
    doc_ins0.saveas(out_ins0)
    aud_ins0 = audit_electrical_sld(out_ins0, expectations=[("块内标签", 1), ("属性标签QF", 1)])
    assert aud_ins0["failed_expectations"] == []
    assert aud_ins0["status"] == "failed"
    assert aud_ins0["connectivity_checks"]["same_voltage_bus_short_count"] >= 1

    # 6) `"BUS"`-layer INSERT wrapping a block containing a `"0"`-layer classical POLYLINE (DXF `"0"`-layer inheritance!)
    def _add_bus_insert_with_zero_poly(doc: Any, msp: Any) -> None:
        blk = doc.blocks.new(name="ZERO_POLY_IN_BUS_INS")
        blk.add_polyline2d([(0.0, 0.0), (0.0, 6.0)], dxfattribs={"layer": "0"})
        msp.add_blockref("ZERO_POLY_IN_BUS_INS", p_bot, dxfattribs={"layer": "BUS"})

    aud_ins_inherit = _mutate_and_audit("bus_ins_zero_poly", _add_bus_insert_with_zero_poly)
    assert aud_ins_inherit["status"] == "failed"
    assert aud_ins_inherit["connectivity_checks"]["same_voltage_bus_short_count"] >= 1


# ---------------------------------------------------------------------------
# 3. WWTP Signed Vertical Gravity Drop Shaft vs Uphill Riser
# ---------------------------------------------------------------------------


def test_wwtp_dn600_vertical_gravity_drop_shaft_passes_and_uphill_riser_fails(tmp_path: Path) -> None:
    # 1) Downward vertical gravity drop shaft: z1 = -1.0 m -> z2 = -6.0 m (drop_m = +5.0 m > 0) => PASSES
    drop_pipes = [
        {
            "id": "P-DROP-600",
            "dn_mm": 600,
            "pressure_pipe": False,
            "x1_m": 40.0,
            "y1_m": 30.0,
            "z1_invert_m": -1.0,
            "x2_m": 40.0,
            "y2_m": 30.0,
            "z2_invert_m": -6.0,
        }
    ]
    aud_drop = audit_yard_piping_clashes(drop_pipes, tanks=[])
    assert aud_drop["status"] == "passed", aud_drop["issues"]
    assert aud_drop["passed"] is True
    assert aud_drop["issues"] == []
    assert aud_drop["pipes"][0]["drop_m"] == pytest.approx(5.0)
    assert aud_drop["manholes"][0]["min_invert_m"] == pytest.approx(-6.0)

    bundle_drop = generate_wwtp_yard_piping_bundle(
        {"tanks": [], "pipes": drop_pipes},
        tmp_path / "wwtp_drop_ok",
        stem="drop_ok",
    )
    assert bundle_drop["status"] == "passed"
    assert bundle_drop["passed"] is True

    # 2) Uphill vertical gravity riser: z1 = -6.0 m -> z2 = -1.0 m (drop_m = -5.0 m < 0, climb against gravity!) => FAILS
    uphill_pipes = [
        {
            "id": "P-UPHILL-600",
            "dn_mm": 600,
            "pressure_pipe": False,
            "x1_m": 40.0,
            "y1_m": 30.0,
            "z1_invert_m": -6.0,
            "x2_m": 40.0,
            "y2_m": 30.0,
            "z2_invert_m": -1.0,
        }
    ]
    aud_uphill = audit_yard_piping_clashes(uphill_pipes, tanks=[])
    assert aud_uphill["status"] == "failed"
    assert aud_uphill["passed"] is False
    assert len(aud_uphill["issues"]) == 1
    iss = aud_uphill["issues"][0]
    assert iss["code"] == "REVERSE_GRAVITY_RISER"
    assert iss["drop_m"] == pytest.approx(-5.0)
    assert iss["z1_invert_m"] == pytest.approx(-6.0)
    assert iss["z2_invert_m"] == pytest.approx(-1.0)

    bundle_uphill = generate_wwtp_yard_piping_bundle(
        {"tanks": [], "pipes": uphill_pipes},
        tmp_path / "wwtp_uphill_fail",
        stem="uphill_fail",
    )
    assert bundle_uphill["status"] == "failed"
    assert bundle_uphill["passed"] is False
    assert any(i["code"] == "REVERSE_GRAVITY_RISER" for i in bundle_uphill["clash_audit"]["issues"])

    # 3) Zero-drop vertical non-pressure pipe (-3.0 -> -3.0) and near-vertical uphill gravity pipe ALSO fail
    aud_flat_v = audit_yard_piping_clashes(
        [{"id": "P-FLAT-V", "dn_mm": 600, "x1_m": 10.0, "y1_m": 10.0, "z1_invert_m": -3.0, "x2_m": 10.0, "y2_m": 10.0, "z2_invert_m": -3.0}],
        tanks=[],
    )
    assert aud_flat_v["status"] == "failed"
    assert aud_flat_v["issues"][0]["code"] == "PIPE_SLOPE_INSUFFICIENT"

    aud_near_v_up = audit_yard_piping_clashes(
        [{"id": "P-NEAR-V-UP", "dn_mm": 600, "x1_m": 10.0, "y1_m": 10.0, "z1_invert_m": -6.0, "x2_m": 10.2, "y2_m": 10.0, "z2_invert_m": -1.0}],
        tanks=[],
    )
    assert aud_near_v_up["status"] == "failed"
    assert aud_near_v_up["issues"][0]["reverse_flow"] is True

    # 4) Pressurized vertical pump riser (`pressure_pipe=True`, -6.0 m -> -1.0 m) passes cleanly
    aud_pump = audit_yard_piping_clashes(
        [{"id": "P-PUMP-600", "dn_mm": 600, "pressure_pipe": True, "x1_m": 40.0, "y1_m": 30.0, "z1_invert_m": -6.0, "x2_m": 40.0, "y2_m": 30.0, "z2_invert_m": -1.0}],
        tanks=[],
    )
    assert aud_pump["status"] == "passed"
    assert aud_pump["passed"] is True


# ---------------------------------------------------------------------------
# 4. Civil Retaining Wall Parameter Parity & Honest Outer/Inner Verdict
# ---------------------------------------------------------------------------


def test_retaining_wall_min_fs_sliding_parity_and_honest_dxf_verdict(tmp_path: Path) -> None:
    base_wall = {
        "wall_height_m": 5.0,
        "top_width_m": 0.90,
        "base_width_m": 2.60,
        "wall_back_alpha_deg": 10.0,
        "base_tilt_tan_alpha0": 0.10,
    }

    # 1) Exact parity on `min_fs_sliding=5.0` (Kc = 2.2167 < 5.0 => MUST fail both stability & outer DXF verdict!)
    params_strict = {**base_wall, "min_fs_sliding": 5.0}
    stab_direct = check_retaining_wall_stability(**_build_retaining_wall_stability_kwargs(params_strict))
    stab_alias_kw = check_retaining_wall_stability(**base_wall, min_fs_sliding=5.0)
    stab_dict_call = check_retaining_wall_stability(params_strict)
    assert stab_direct == stab_alias_kw == stab_dict_call
    assert 1.30 < stab_direct["sliding_check"]["kc_factor"] < 5.0
    assert stab_direct["sliding_check"]["required_kc"] == pytest.approx(5.0)
    assert stab_direct["sliding_check"]["passed"] is False
    assert stab_direct["status"] == "failed"
    assert stab_direct["overall_passed"] is False

    # Test both `(params, out_path)` and `(out_path, params)` call orders on `draft_retaining_wall_section_dxf`
    dxf_fail_1 = draft_retaining_wall_section_dxf(params_strict, tmp_path / "rw_strict_1.dxf")
    dxf_fail_2 = draft_retaining_wall_section_dxf(tmp_path / "rw_strict_2.dxf", params_strict)
    for res_f in (dxf_fail_1, dxf_fail_2):
        assert res_f["stability"] == stab_direct
        assert res_f["dxf_generated"] is True
        assert res_f["dxf_audit_passed"] is True
        assert res_f["engineering_passed"] is False
        assert res_f["passed"] is False
        assert res_f["status"] == "failed"

        doc_f = ezdxf.readfile(res_f["dxf_path"])
        texts_f = "\n".join(str(e.dxf.text) for e in doc_f.modelspace().query("TEXT"))
        assert "Kc_min=5" in texts_f
        assert "验算结论: 不合格" in texts_f

    # 2) Additional load & threshold aliases (`min_fs_overturning`, `concrete_gamma_kn_m3`, `water_table_height_m`, `seismic_kh`)
    rich_params = {
        **base_wall,
        "concrete_gamma_kn_m3": 22.0,
        "min_fs_overturning": 4.5,
        "water_table_height_m": 2.0,
        "seismic_kh": 0.12,
    }
    stab_rich = check_retaining_wall_stability(rich_params)
    dxf_rich = draft_retaining_wall_section_dxf(rich_params, tmp_path / "rw_rich.dxf")
    assert dxf_rich["stability"] == stab_rich
    assert stab_rich["overturning_check"]["required_k0"] == pytest.approx(4.5)
    assert stab_rich["status"] == "failed"
    assert dxf_rich["status"] == "failed"
    assert dxf_rich["engineering_passed"] is False

    # 3) Passing wall (`min_fs_sliding=1.30`, `min_fs_overturning=1.50`) stamps `验算结论: 合格` and returns `status == "passed"`
    dxf_pass = draft_retaining_wall_section_dxf(base_wall, tmp_path / "rw_pass.dxf")
    assert dxf_pass["status"] == "passed"
    assert dxf_pass["passed"] is True
    assert dxf_pass["dxf_generated"] is True
    assert dxf_pass["engineering_passed"] is True
    doc_p = ezdxf.readfile(dxf_pass["dxf_path"])
    texts_p = "\n".join(str(e.dxf.text) for e in doc_p.modelspace().query("TEXT"))
    assert "验算结论: 合格" in texts_p
