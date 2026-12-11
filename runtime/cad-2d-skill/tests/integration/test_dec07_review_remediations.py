"""Regression suite for `# CAD 技能审查 · 2026-12-07` (4 findings + P&ID routing documentation):

1. P1 · 旋转红线改错孔仍能销项 (`revision/redline_pdf.py`):
   - 4-hole base DXF (`(105, 125)`, `(76.47, 103.91)`, `(65, 145)`, `(125, 95)`) vs 45°-rotated redline PDF.
   - 2-point calibration preserves exact 2D similarity rotation; both 2-point and 3-point calibration mutate ONLY
     target hole `(105, 125)` (`Ø8 -> Ø18`) while reading back every hole's coordinates and diameter.
   - Fitting a general affine transform (`transform_model="affine"`) requires >= 3 non-collinear points.
2. P1 · 散热器与热源断开，整套暖通图仍通过 (`hvac/models.py`, `cli.py`, `mcp/registry.py`):
   - Changing a single 1F radiator's `branch_supply.from_node` (or `branch_return.to_node`) to an isolated node
     in the valid 100 kW model is rejected with `UNREACHABLE_RADIATOR` by `audit-hvac`, `generate-hvac`, and
     `cad_generate_hvac` (including when `auto_size=True`), and `0` or `1 kg/h` trunk flow is rejected.
3. P1 · P&ID 没有可验证管网时也报通过 (`process/netlist.py`, `mcp/registry.py`, `mcp/http_app.py`):
   - Via `cad_get_drawing_process(..., verify_pid_netlist=True)` and `POST /api/v1/process`:
     2 equipment + 1 dangling pipe -> `failed` (`DANGLING_NET_END`);
     2 equipment + 0 pipes + 0 nets -> `unverified` (`passed=False`) with recognized counts;
     title-only DXF -> `unverified` (`passed=False`) with recognized counts.
4. P2 · 接口一致性检查遗漏影响出图的默认值 + P&ID 路由文档补齐 (`mcp/schema_parity.py`, `mcp/http_app.py`, docs):
   - Empty `GenerateHVACArgs()` and `WebHVACRequest()` resolve identical deliverable-controlling defaults.
   - `audit_surface_schema_parity()` enforces default parity across all 42 tools and flags `MCP_HTTP_DEFAULT_DRIFT`.
   - `SKILL.md`, `cad-revision-and-acceptance/SKILL.md`, `references/unified-acceptance-and-delivery.md`,
     `README.md`, and `README_ZH.md` document `verify_pid_netlist` and `"unverified"` handling.
"""

from __future__ import annotations

import json
import math
from math import isclose
from pathlib import Path
import subprocess
import sys
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)
import pytest

from cad_skill_core.hvac.models import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    SpecialtyDeviceNode,
    validate_heating_network_model,
)
from cad_skill_core.mcp import http_app, registry, schema_parity
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.revision.redline_pdf import (
    register_pdf_to_dxf_transform,
    run_redline_pdf_to_closeout,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cad_skill_core.cli", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


# ==============================================================================
# 1. P1 · 旋转红线改错孔仍能销项 (45° rotated 4-hole DXF, 2-point vs 3-point)
# ==============================================================================
def _make_four_hole_dxf_and_rotated_45deg_pdf(
    dxf_path: Path,
    pdf_path: Path,
) -> tuple[dict[str, tuple[float, float]], list[dict[str, list[float]]]]:
    holes_cad: dict[str, tuple[float, float]] = {
        "target": (105.0, 125.0),
        "wrong_neighbor": (76.47, 103.91),
        "upper_left": (65.0, 145.0),
        "lower_right": (125.0, 95.0),
    }
    doc = ezdxf.new("R2010", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(20.0, 40.0), (180.0, 40.0), (180.0, 190.0), (20.0, 190.0)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    handles_to_expected_xy: dict[str, tuple[float, float]] = {}
    for _name, (hx, hy) in holes_cad.items():
        c_ent = msp.add_circle((hx, hy), 4.0, dxfattribs={"layer": "OUTLINE"})  # Ø8.0 mm
        handles_to_expected_xy[str(c_ent.dxf.handle).upper()] = (hx, hy)
    doc.saveas(dxf_path)

    # Rotate CAD -> PDF by +45° around `(100, 115)` with scale `2.0 pt/mm`, centered at `(300, 300) pt`
    theta = math.radians(45.0)
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    scale_pt_per_mm = 2.0

    def _cad_to_pdf(cx: float, cy: float) -> list[float]:
        dx, dy = cx - 100.0, cy - 115.0
        px = 300.0 + scale_pt_per_mm * (cos_t * dx - sin_t * dy)
        py = 300.0 + scale_pt_per_mm * (sin_t * dx + cos_t * dy)
        return [round(px, 6), round(py, 6)]

    tx_p, ty_p = _cad_to_pdf(*holes_cad["target"])
    writer = PdfWriter()
    page = writer.add_blank_page(width=600.0, height=600.0)
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            # Wide callout box covering ONLY target hole `(105, 125)` in rotated PDF space
            NameObject("/Rect"): ArrayObject(
                [
                    FloatObject(tx_p - 14.0),
                    FloatObject(ty_p - 14.0),
                    FloatObject(tx_p + 42.0),
                    FloatObject(ty_p + 14.0),
                ]
            ),
            NameObject("/C"): ArrayObject([FloatObject(0.95), FloatObject(0.05), FloatObject(0.05)]),
            NameObject("/Contents"): TextStringObject("改为 Ø18"),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    with pdf_path.open("wb") as fh:
        writer.write(fh)

    # Three distinct control points whose 2-point subset varies on BOTH PDF X and PDF Y axes!
    ctrl_cad = [(20.0, 40.0), (180.0, 40.0), (20.0, 190.0)]
    control_pairs = [{"pdf": _cad_to_pdf(cx, cy), "cad": [cx, cy]} for cx, cy in ctrl_cad]
    assert abs(control_pairs[1]["pdf"][0] - control_pairs[0]["pdf"][0]) > 50.0
    assert abs(control_pairs[1]["pdf"][1] - control_pairs[0]["pdf"][1]) > 50.0
    return handles_to_expected_xy, control_pairs


def _read_back_all_holes(dxf_file: Path) -> list[tuple[float, float, float]]:
    doc = ezdxf.readfile(dxf_file)
    circles = [
        (
            round(float(e.dxf.center.x), 2),
            round(float(e.dxf.center.y), 2),
            round(2.0 * float(e.dxf.radius), 4),
        )
        for e in doc.modelspace()
        if e.is_alive and e.dxftype() == "CIRCLE"
    ]
    return sorted(circles)


def test_dec07_p1_rotated_45deg_four_hole_redline_two_vs_three_points_and_affine_gate(tmp_path: Path) -> None:
    dxf_p = tmp_path / "four_holes.dxf"
    pdf_p = tmp_path / "rotated_45deg_redline.pdf"
    _handles_map, control_pairs = _make_four_hole_dxf_and_rotated_45deg_pdf(dxf_p, pdf_p)

    # 1. Two-point calibration preserves 45° similarity rotation and mutates ONLY `(105, 125)` -> Ø18
    res_two = run_redline_pdf_to_closeout(
        dxf_p,
        pdf_p,
        tmp_path / "out_two_pts",
        calibration_points=control_pairs[:2],
    )
    assert res_two["status"] == "checks_passed", res_two
    assert res_two["checks_passed"] is True
    assert res_two["executed_count"] == 1

    holes_after_two = _read_back_all_holes(Path(res_two["revised_dxf"]))
    assert holes_after_two == sorted(
        [
            (65.0, 145.0, 8.0),
            (76.47, 103.91, 8.0),
            (105.0, 125.0, 18.0),
            (125.0, 95.0, 8.0),
        ]
    )

    # 2. Three-point control produces the exact same hole coordinates and diameters
    res_three = run_redline_pdf_to_closeout(
        dxf_p,
        pdf_p,
        tmp_path / "out_three_pts",
        calibration_points=control_pairs[:3],
    )
    assert res_three["status"] == "checks_passed", res_three
    assert res_three["checks_passed"] is True
    assert _read_back_all_holes(Path(res_three["revised_dxf"])) == holes_after_two

    # 3. General affine fitting explicitly requires >= 3 non-collinear points
    base_doc = ezdxf.readfile(dxf_p)
    with pytest.raises(ValueError, match="at least 3 non-collinear"):
        register_pdf_to_dxf_transform(
            [0.0, 0.0, 600.0, 600.0],
            base_doc,
            calibration_points=control_pairs[:2],
            transform_model="affine",
        )

    collinear_three = [
        control_pairs[0],
        {
            "pdf": [
                0.5 * (control_pairs[0]["pdf"][0] + control_pairs[1]["pdf"][0]),
                0.5 * (control_pairs[0]["pdf"][1] + control_pairs[1]["pdf"][1]),
            ],
            "cad": [100.0, 40.0],
        },
        control_pairs[1],
    ]
    with pytest.raises(ValueError, match="at least 3 non-collinear"):
        register_pdf_to_dxf_transform(
            [0.0, 0.0, 600.0, 600.0],
            base_doc,
            calibration_points=collinear_three,
        )


# ==============================================================================
# 2. P1 · 散热器与热源断开，整套暖通图仍通过 (per-radiator supply & return paths)
# ==============================================================================
def _make_100kw_hvac_model_and_base(tmp_path: Path) -> tuple[HeatingNetworkModel, Path]:
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="南侧1轴",
            room_range="101-201",
            side="south",
            bay_index=0,
            x_mm=6000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN40"},
            loop_dp_kpa=28.0,
            balancing_dp_pa=4000,
            balancing_valve_dn="DN40",
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧2轴",
            room_range="102-202",
            side="south",
            bay_index=1,
            x_mm=12000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN40"},
            loop_dp_kpa=31.0,
            balancing_dp_pa=1000,
            balancing_valve_dn="DN40",
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-L1-1F", 1, "101", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 0.0, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L1-2F", 2, "201", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 3.3, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L2-1F", 1, "102", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 0.0, branch_dn="DN32"),
        RadiatorGroupNode("RAD-L2-2F", 2, "202", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 3.3, branch_dn="DN32"),
    ]
    segs = [
        PipeSegmentEdge("G1", "supply_main", "DN50", (-3500.0, 8400.0, 6100.0), (6000.0, 8400.0, 6100.0), 9.5, 3440, from_node="THERMAL_ENTRANCE", to_node="NODE_G1", floor_visibility=(2,)),
        PipeSegmentEdge("G2", "supply_main", "DN40", (6000.0, 8400.0, 6100.0), (12000.0, 8400.0, 6100.0), 6.0, 1720, from_node="NODE_G1", to_node="NODE_G2", floor_visibility=(2,)),
        PipeSegmentEdge("RS-L1", "riser_supply", "DN40", (6000.0, 8400.0, 6100.0), (6000.0, 900.0, 300.0), 5.8, 1720, from_node="NODE_G1", to_node="L1_S", floor_visibility=(1, 2)),
        PipeSegmentEdge("RS-L2", "riser_supply", "DN40", (12000.0, 8400.0, 6100.0), (12000.0, 900.0, 300.0), 5.8, 1720, from_node="NODE_G2", to_node="L2_S", floor_visibility=(1, 2)),
        PipeSegmentEdge("BS-L1-1F", "branch_supply", "DN32", (6000.0, 900.0, 800.0), (6000.0, 500.0, 800.0), 0.8, 860, from_node="L1_S", to_node="RAD-L1-1F", floor_visibility=(1,)),
        PipeSegmentEdge("BS-L1-2F", "branch_supply", "DN32", (6000.0, 900.0, 4100.0), (6000.0, 500.0, 4100.0), 0.8, 860, from_node="L1_S", to_node="RAD-L1-2F", floor_visibility=(2,)),
        PipeSegmentEdge("BS-L2-1F", "branch_supply", "DN32", (12000.0, 900.0, 800.0), (12000.0, 500.0, 800.0), 0.8, 860, from_node="L2_S", to_node="RAD-L2-1F", floor_visibility=(1,)),
        PipeSegmentEdge("BS-L2-2F", "branch_supply", "DN32", (12000.0, 900.0, 4100.0), (12000.0, 500.0, 4100.0), 0.8, 860, from_node="L2_S", to_node="RAD-L2-2F", floor_visibility=(2,)),
        PipeSegmentEdge("BR-L1-1F", "branch_return", "DN32", (6000.0, 500.0, 200.0), (6000.0, 900.0, 200.0), 0.8, 860, from_node="RAD-L1-1F", to_node="L1_R", floor_visibility=(1,)),
        PipeSegmentEdge("BR-L1-2F", "branch_return", "DN32", (6000.0, 500.0, 3500.0), (6000.0, 900.0, 3500.0), 0.8, 860, from_node="RAD-L1-2F", to_node="L1_R", floor_visibility=(2,)),
        PipeSegmentEdge("BR-L2-1F", "branch_return", "DN32", (12000.0, 500.0, 200.0), (12000.0, 900.0, 200.0), 0.8, 860, from_node="RAD-L2-1F", to_node="L2_R", floor_visibility=(1,)),
        PipeSegmentEdge("BR-L2-2F", "branch_return", "DN32", (12000.0, 500.0, 3500.0), (12000.0, 900.0, 3500.0), 0.8, 860, from_node="RAD-L2-2F", to_node="L2_R", floor_visibility=(2,)),
        PipeSegmentEdge("RR-L1", "riser_return", "DN40", (6000.0, 900.0, 3500.0), (6000.0, 8400.0, -1380.0), 5.8, 1720, from_node="L1_R", to_node="NODE_H1", floor_visibility=(1, 2)),
        PipeSegmentEdge("RR-L2", "riser_return", "DN40", (12000.0, 900.0, 3500.0), (12000.0, 8400.0, -1380.0), 5.8, 1720, from_node="L2_R", to_node="NODE_H2", floor_visibility=(1, 2)),
        PipeSegmentEdge("H1", "return_main", "DN40", (6000.0, 8400.0, -1380.0), (12000.0, 8400.0, -1380.0), 6.0, 1720, from_node="NODE_H1", to_node="NODE_H2", floor_visibility=(1,)),
        PipeSegmentEdge("Z1", "total_return_main", "DN50", (12000.0, 8400.0, -1820.0), (-3500.0, 8400.0, -1820.0), 15.5, 3440, from_node="NODE_H2", to_node="THERMAL_ENTRANCE", floor_visibility=(1,)),
    ]
    devices = [
        SpecialtyDeviceNode("ENT-1", "thermal_entrance", "热力入口装置", "DN50", 1, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("PMP-1", "circulating_pump", "循环水泵", "", 2, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("ET-1", "expansion_tank", "膨胀水箱", "V=0.5m³", 1, 2, (-6000.0, 8400.0, 8200.0)),
        SpecialtyDeviceNode("AV-1", "air_vent", "自动排气阀", "DN15", 1, 2, (12000.0, 8400.0, 6100.0)),
    ]
    floor_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -10000.0, 72100.0, 49400.0],
        "building_origin_mm": [0.0, 12000.0],
        "building_length_mm": 18000.0,
        "building_width_mm": 16800.0,
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
        "x_axis_labels": ["1", "2", "3", "4"],
        "y_axes_mm": [12000.0, 18600.0, 22200.0, 28800.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    model = HeatingNetworkModel(
        schema="cad-hvac-network/v1",
        project_name="100kW连通性验证楼",
        organization="测试设计院",
        advisors="测试审核",
        design_standard="GB 50736-2012",
        parameters={
            "supply_temp_c": 85.0,
            "return_temp_c": 60.0,
            "total_heat_load_kw": 100.0,
            "most_unfavorable_dp_kpa": 32.0,
            "story_height_m": 3.3,
        },
        building_grid={
            "building_length_mm": 18000.0,
            "building_width_mm": 16800.0,
            "floors": {"1F": dict(floor_cfg), "2F": dict(floor_cfg)},
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=devices,
    )
    base_dxf = tmp_path / "arch_base_dec07.dxf"
    doc = ezdxf.new("R2010", setup=True)
    for lyr in ("WALL", "WINDOW", "PUB_TEXT"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    for xv in (0.0, 6000.0, 12000.0, 18000.0):
        msp.add_line((xv, 12000.0), (xv, 28800.0), dxfattribs={"layer": "WALL"})
    for yv in (12000.0, 18600.0, 22200.0, 28800.0):
        for j in range(6):
            msp.add_line((j * 3000.0, yv), ((j + 1) * 3000.0, yv), dxfattribs={"layer": "WALL"})
    for w_i in range(6):
        msp.add_line((1000.0 + w_i * 2800.0, 12000.0), (2200.0 + w_i * 2800.0, 12000.0), dxfattribs={"layer": "WINDOW"})
    doc.saveas(base_dxf)
    return model, base_dxf


def test_dec07_p1_hvac_isolated_1f_radiator_supply_branch_rejected_by_audit_and_generate(tmp_path: Path) -> None:
    valid_model, base_dxf = _make_100kw_hvac_model_and_base(tmp_path)
    assert validate_heating_network_model(valid_model)["valid"] is True

    # 1. Change ONLY 1F radiator `BS-L1-1F` supply branch `from_node` to an isolated node
    orphan_supp_dict = valid_model.to_dict()
    for seg in orphan_supp_dict["pipe_segments"]:
        if seg["segment_id"] == "BS-L1-1F":
            seg["from_node"] = "ISOLATED_ORPHAN_1F"
            break
    p_orphan = tmp_path / "missing_branch_source.json"
    p_orphan.write_text(json.dumps(orphan_supp_dict, ensure_ascii=False, indent=2), encoding="utf-8")

    aud_cli = _run_cli(["audit-hvac", str(p_orphan), "--json"])
    assert aud_cli.returncode == 1, aud_cli.stdout
    aud_body = json.loads(aud_cli.stdout)
    assert aud_body["passed"] is False
    assert aud_body["valid"] is False
    assert any(
        i["code"] == "UNREACHABLE_RADIATOR" and any("RAD-L1-1F" in r for r in i.get("unreachable_radiators", ()))
        for i in aud_body["issues"]
    )

    out_orphan_dir = tmp_path / "out_orphan_cli"
    gen_cli = _run_cli(["generate-hvac", "--model", str(p_orphan), "--base-dxf", str(base_dxf), "--out", str(out_orphan_dir), "--json"])
    assert gen_cli.returncode == 1, gen_cli.stdout
    assert not list(out_orphan_dir.glob("*.dxf"))

    # Verify MCP `cad_generate_hvac` also blocks delivery even when `auto_size=True`
    sb = MCPWorkspaceSandbox(tmp_path)
    for auto_sz_flag in (False, True):
        mcp_res = registry.call_mcp_tool(
            sb,
            "cad_generate_hvac",
            {"model": orphan_supp_dict, "base_dxf_path": str(base_dxf), "auto_size": auto_sz_flag},
            include_ui_views=False,
        )
        assert mcp_res["isError"] is True
        assert mcp_res["structuredContent"]["status"] == "failed"
        assert mcp_res["structuredContent"]["sheets"] == []

    # 2. Disconnecting return branch `BR-L2-1F.to_node` to an isolated node also fails with `UNREACHABLE_RADIATOR`
    orphan_retn_dict = valid_model.to_dict()
    for seg in orphan_retn_dict["pipe_segments"]:
        if seg["segment_id"] == "BR-L2-1F":
            seg["to_node"] = "ISOLATED_RETURN_NODE"
            break
    retn_val = validate_heating_network_model(HeatingNetworkModel.from_dict(orphan_retn_dict))
    assert retn_val["valid"] is False
    assert any(
        i["code"] == "UNREACHABLE_RADIATOR" and any("RAD-L2-1F" in r for r in i.get("unreachable_radiators", ()))
        for i in retn_val["issues"]
    )

    # 3. Dec-07 re-test table: 0 kg/h or 1 kg/h trunk flow when downstream needs 1720 + 1720 = 3440 kg/h MUST fail
    for bad_trunk_flow in (0, 1):
        bad_flow_dict = valid_model.to_dict()
        bad_flow_dict["pipe_segments"][0]["flow_kg_h"] = bad_trunk_flow
        p_bf = tmp_path / f"trunk_flow_{bad_trunk_flow}.json"
        p_bf.write_text(json.dumps(bad_flow_dict, ensure_ascii=False, indent=2), encoding="utf-8")
        assert _run_cli(["audit-hvac", str(p_bf), "--json"]).returncode == 1
        assert _run_cli(["generate-hvac", "--model", str(p_bf), "--base-dxf", str(base_dxf), "--out", str(tmp_path / f"out_bf_{bad_trunk_flow}"), "--json"]).returncode == 1


# ==============================================================================
# 3. P1 · P&ID 没有可验证管网时也报通过 (`status="unverified"`, `passed=False`)
# ==============================================================================
def _make_pid_equipment_dxf(path: Path, *, pipe_mode: str) -> Path:
    doc = ezdxf.new("R2010")
    doc.layers.add("EQUIP", color=2)
    doc.layers.add("PROCESS", color=7)
    for bname in ("TANK_SYM", "PUMP_SYM"):
        blk = doc.blocks.new(bname)
        blk.add_lwpolyline([(-8.0, -8.0), (8.0, -8.0), (8.0, 8.0), (-8.0, 8.0)], close=True)
    msp = doc.modelspace()
    msp.add_blockref("TANK_SYM", (30.0, 60.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("TK-101", dxfattribs={"insert": (24.0, 74.0), "height": 3.0})
    msp.add_blockref("PUMP_SYM", (140.0, 60.0), dxfattribs={"layer": "EQUIP"})
    msp.add_text("P-101", dxfattribs={"insert": (134.0, 74.0), "height": 3.0})
    if pipe_mode == "connected":
        msp.add_line((38.0, 60.0), (132.0, 60.0), dxfattribs={"layer": "PROCESS"})
        msp.add_text("P-101-DN100", dxfattribs={"insert": (72.0, 64.0), "height": 3.0})
    elif pipe_mode == "dangling":
        msp.add_line((38.0, 60.0), (92.0, 60.0), dxfattribs={"layer": "PROCESS"})
        msp.add_text("P-101-DN100", dxfattribs={"insert": (55.0, 64.0), "height": 3.0})
    doc.saveas(path)
    return path


def test_dec07_p1_pid_netlist_zero_pipes_or_title_only_marked_unverified_with_counts(tmp_path: Path) -> None:
    dxf_connected = _make_pid_equipment_dxf(tmp_path / "pid_connected.dxf", pipe_mode="connected")
    dxf_dangling = _make_pid_equipment_dxf(tmp_path / "pid_dangling.dxf", pipe_mode="dangling")
    dxf_zero_pipes = _make_pid_equipment_dxf(tmp_path / "pid_two_equip_no_pipes.dxf", pipe_mode="none")

    dxf_title_only = tmp_path / "pid_title_only.dxf"
    doc_t = ezdxf.new("R2010")
    doc_t.modelspace().add_text("工艺管道及仪表流程图 P&ID-01", dxfattribs={"insert": (20.0, 20.0), "height": 5.0})
    doc_t.saveas(dxf_title_only)

    sb = MCPWorkspaceSandbox(tmp_path)

    # Case A: Connected valid P&ID -> `passed`
    r_ok = registry.call_mcp_tool(
        sb,
        "cad_get_drawing_process",
        {"dxf_path": str(dxf_connected), "verify_pid_netlist": True},
        include_ui_views=False,
    )
    ver_ok = r_ok["structuredContent"]["pid_verification"]
    assert ver_ok["status"] == "passed"
    assert ver_ok["passed"] is True
    assert ver_ok["verified"] is True

    # Case B: 2 equipment + 1 dangling pipe -> `failed` with `DANGLING_NET_END`
    r_dang = registry.call_mcp_tool(
        sb,
        "cad_get_drawing_process",
        {"dxf_path": str(dxf_dangling), "verify_pid_netlist": True},
        include_ui_views=False,
    )
    ver_dang = r_dang["structuredContent"]["pid_verification"]
    assert ver_dang["status"] == "failed"
    assert ver_dang["passed"] is False
    assert ver_dang["counts_by_code"]["DANGLING_NET_END"] >= 1

    # Case C: Delete last pipe -> 2 equipment, 0 pipes, 0 nets -> `unverified`, `passed=False`, with counts!
    r_zero = registry.call_mcp_tool(
        sb,
        "cad_get_drawing_process",
        {"dxf_path": str(dxf_zero_pipes), "verify_pid_netlist": True},
        include_ui_views=False,
    )
    sc_zero = r_zero["structuredContent"]
    ver_zero = sc_zero["pid_verification"]
    assert sc_zero["pid_verification_status"] == "unverified"
    assert ver_zero["status"] == "unverified"
    assert ver_zero["verified"] is False
    assert ver_zero["passed"] is False
    assert ver_zero["ok"] is False
    assert ver_zero["netlist_summary"]["component_count"] == 2
    assert ver_zero["netlist_summary"]["conductor_count"] == 0
    assert ver_zero["netlist_summary"]["net_count"] == 0
    assert ver_zero["recognized_counts"] == {
        "equipment_and_component_count": 2,
        "pipe_line_count": 0,
        "network_count": 0,
        "node_count": 0,
        "jumper_bridge_count": 0,
    }

    # Case D: Title-text-only DXF via both MCP and HTTP `/api/v1/process` -> `unverified`, `passed=False`
    r_title = registry.call_mcp_tool(
        sb,
        "cad_get_drawing_process",
        {"dxf_path": str(dxf_title_only), "verify_pid_netlist": True},
        include_ui_views=False,
    )
    ver_title = r_title["structuredContent"]["pid_verification"]
    assert ver_title["status"] == "unverified"
    assert ver_title["passed"] is False
    assert ver_title["netlist_summary"]["conductor_count"] == 0
    assert ver_title["netlist_summary"]["net_count"] == 0

    app = http_app.create_mcp_http_app(workspace_root=tmp_path)
    try:
        with TestClient(app) as client:
            http_res = client.post(
                "/api/v1/process",
                json={"dxf_path": str(dxf_title_only), "verify_pid_netlist": True},
            )
            assert http_res.status_code == 200, http_res.text
            assert http_res.json()["pid_verification"]["status"] == "unverified"
            assert http_res.json()["pid_verification"]["passed"] is False
    finally:
        app.state.job_manager.shutdown()


# ==============================================================================
# 4. P2 · 接口一致性检查覆盖影响出图的默认值 + P&ID 技能路由文档
# ==============================================================================
def test_dec07_p2_surface_schema_parity_enforces_deliverable_defaults_and_routing_docs() -> None:
    mcp_hvac = registry.GenerateHVACArgs()
    http_hvac = http_app.WebHVACRequest()
    for field_name in (
        "mode",
        "auto_size",
        "export_pdf_png",
        "project_name",
        "organization",
        "riser_count",
        "floors",
        "supply_temp_c",
        "return_temp_c",
        "return_arrangement",
        "include_audit",
        "tianzheng_bim_graph",
        "include_image_base64",
    ):
        assert getattr(mcp_hvac, field_name) == getattr(http_hvac, field_name), field_name
    assert mcp_hvac.mode == "suite"
    assert mcp_hvac.auto_size is False
    assert mcp_hvac.export_pdf_png is False

    rep = schema_parity.audit_surface_schema_parity()
    assert rep["passed"] is True, rep["issues"]
    assert rep["tool_count"] == 42
    assert rep["issue_count"] == 0

    # Negative detector: drifting a deliverable-controlling default on an HTTP model triggers `MCP_HTTP_DEFAULT_DRIFT`
    orig_bindings = schema_parity.SURFACE_BINDINGS
    try:
        class _DriftedDoctorDefaults(BaseModel):
            skip_native: bool = False  # MCP DoctorArgs default is True
            refresh: bool = False

        drifted = schema_parity.SurfaceBindingSpec(
            mcp_tool="cad_doctor",
            enum_field=None,
            http_model=_DriftedDoctorDefaults,
            http_enum_field=None,
            http_route="/api/v1/doctor",
        )
        schema_parity.SURFACE_BINDINGS = tuple(
            drifted if s.mcp_tool == "cad_doctor" else s for s in orig_bindings
        )
        rep_bad = schema_parity.audit_surface_schema_parity()
        assert rep_bad["passed"] is False
        assert any(
            i["code"] == "MCP_HTTP_DEFAULT_DRIFT"
            and i["mcp_tool"] == "cad_doctor"
            and i["field"] == "skip_native"
            for i in rep_bad["issues"]
        )
    finally:
        schema_parity.SURFACE_BINDINGS = orig_bindings

    # Verify P&ID `verify_pid_netlist` workflow & `"unverified"` rule are documented across router, companion, reference, and READMEs
    for rel_doc in (
        "SKILL.md",
        "companion-skills/cad-revision-and-acceptance/SKILL.md",
        "references/unified-acceptance-and-delivery.md",
        "README.md",
        "README_ZH.md",
    ):
        doc_txt = (REPO_ROOT / rel_doc).read_text(encoding="utf-8")
        assert "verify_pid_netlist" in doc_txt, f"Missing verify_pid_netlist in {rel_doc}"
