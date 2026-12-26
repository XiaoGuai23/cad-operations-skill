"""End-to-end regression suite for all 11 GPT audit findings on commit 03bd4cd."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from unittest.mock import patch

import docx
from docx.oxml import parse_xml
import ezdxf
from ezdxf.acis import api as acis_api
from ezdxf.render import forms
from fastapi.testclient import TestClient
from pypdf import PdfReader
import pytest
from reportlab.pdfgen import canvas as rl_canvas

from cad_skill_core.cad_drivers.delivery_evidence import compare_pdf_pages_independent
from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    MM_TO_PT,
    run_opensource_vector_delivery_verification,
)
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.hvac.auditor import audit_hvac_drawing_set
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
    SpecialtyDeviceNode,
)
from cad_skill_core.hvac.tianzheng_proxy import reconstruct_tianzheng_file
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import call_mcp_tool, list_mcp_tools
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import _expand_leaf_primitives_with_boxes

REPO_ROOT = Path(__file__).resolve().parents[4]
FALLBACK_NODE_BIN = Path(
    "/Users/xiaoguai/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
)


def _find_node_bin() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    if FALLBACK_NODE_BIN.is_file() and os.access(FALLBACK_NODE_BIN, os.X_OK):
        return str(FALLBACK_NODE_BIN)
    return None


def _build_custom_z1_hvac_model(
    *, z1_dn: str = "DN80", z1_len_m: float = 62.4, main_slope: float = 0.004
) -> HeatingNetworkModel:
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="北侧1跨",
            room_range="101～501",
            side="north",
            bay_index=0,
            x_mm=6000.0,
            y_mm=15000.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2, 5),
            heat_load_w=4200,
            flow_kg_h=145,
            total_room_sections=36,
            sections_by_floor={"1F": 12, "2F": 12, "5F": 12},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=16.8,
            balancing_dp_pa=0,
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧1跨",
            room_range="102～502",
            side="south",
            bay_index=1,
            x_mm=13200.0,
            y_mm=600.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2, 5),
            heat_load_w=3600,
            flow_kg_h=125,
            total_room_sections=36,
            sections_by_floor={"1F": 12, "2F": 12, "5F": 12},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=17.2,
            balancing_dp_pa=400,
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-101", 1, "101", "办公室", "L1", "TZ4-6-5", 12, (12,), 7500.0, 15000.0, 0.0),
        RadiatorGroupNode("RAD-201", 2, "201", "办公室", "L1", "TZ4-6-5", 12, (12,), 7500.0, 15000.0, 3.3),
        RadiatorGroupNode("RAD-501", 5, "501", "办公室", "L1", "TZ4-6-5", 12, (12,), 7500.0, 15000.0, 13.2),
        RadiatorGroupNode("RAD-102", 1, "102", "办公室", "L2", "TZ4-6-5", 12, (12,), 11800.0, 600.0, 0.0),
        RadiatorGroupNode("RAD-202", 2, "202", "办公室", "L2", "TZ4-6-5", 12, (12,), 11800.0, 600.0, 3.3),
        RadiatorGroupNode("RAD-502", 5, "502", "办公室", "L2", "TZ4-6-5", 12, (12,), 11800.0, 600.0, 13.2),
    ]
    segs = [
        PipeSegmentEdge(
            "g1",
            "supply_main",
            z1_dn,
            (0.0, 8000.0, 16500.0),
            (6000.0, 8000.0, 16500.0),
            6.0,
            270,
            slope=main_slope,
            from_node="THERMAL_ENTRANCE",
            to_node="MS0",
        ),
        PipeSegmentEdge(
            "g2",
            "supply_main",
            "DN25",
            (6000.0, 8000.0, 16500.0),
            (13200.0, 8000.0, 16500.0),
            7.2,
            125,
            slope=main_slope,
            from_node="MS0",
            to_node="MS1",
        ),
        PipeSegmentEdge(
            "h1",
            "return_main",
            "DN25",
            (6000.0, 8000.0, -500.0),
            (13200.0, 8000.0, -500.0),
            7.2,
            145,
            slope=main_slope,
            from_node="MR0",
            to_node="MR1",
        ),
        PipeSegmentEdge(
            "h2",
            "return_main",
            z1_dn,
            (13200.0, 8000.0, -500.0),
            (16000.0, 8000.0, -500.0),
            2.8,
            270,
            slope=main_slope,
            from_node="MR1",
            to_node="TURN",
        ),
        PipeSegmentEdge(
            "Z1",
            "total_return_main",
            z1_dn,
            (16000.0, 7500.0, -650.0),
            (0.0, 7500.0, -650.0),
            z1_len_m,
            270,
            slope=main_slope,
            from_node="TURN",
            to_node="THERMAL_ENTRANCE",
        ),
        PipeSegmentEdge("L1-S", "riser_supply", "DN20", (5850.0, 15000.0, 16500.0), (5850.0, 15000.0, 200.0), 16.3, 145, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN20", (6150.0, 15000.0, 14000.0), (6150.0, 15000.0, -500.0), 14.5, 145, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN20", (13050.0, 600.0, 16500.0), (13050.0, 600.0, 200.0), 16.3, 125, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN20", (13350.0, 600.0, 14000.0), (13350.0, 600.0, -500.0), 14.5, 125, from_node="L2_R", to_node="MR1"),
    ]
    for rad in radiators:
        segs.append(PipeSegmentEdge(f"BS-{rad.node_id}", "branch_supply", "DN15", (0, 0, 0), (1, 1, 0), 1.5, 45, from_node=f"{rad.riser_id}_S", to_node=rad.node_id))
        segs.append(PipeSegmentEdge(f"BR-{rad.node_id}", "branch_return", "DN15", (1, 1, 0), (0, 0, 0), 1.5, 45, from_node=rad.node_id, to_node=f"{rad.riser_id}_R"))

    floor_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -10000.0, 32000.0, 26000.0],
        "building_origin_mm": [0.0, 0.0],
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
        "x_axis_labels": ["1", "2", "3", "4"],
        "y_axes_mm": [0.0, 6800.0, 9200.0, 16000.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    return HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="测试供暖工程",
        organization="测试设计院",
        advisors="王工",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "outdoor_temp_c": -3.4,
            "heated_area_m2": 600.0,
            "total_heat_load_kw": 7.8,
            "design_flow_kg_h": 270,
            "most_unfavorable_dp_kpa": 17.2,
            "total_radiator_sections": 72,
            "total_radiator_groups": 6,
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5铸铁散热器",
            "main_pipe_slope": main_slope,
        },
        building_grid={
            "building_length_mm": 18000.0,
            "building_width_mm": 16000.0,
            "floors": {"1F": floor_cfg, "3F": floor_cfg, "5F": floor_cfg},
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[SpecialtyDeviceNode("D1", "expansion_tank", "膨胀水箱", "0.15m³", 1, 5, (-1000.0, 8000.0, 17500.0))],
        schedule_entries=[
            ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "72", "窗下明装"),
            ScheduleEntry(2, "管材", "热镀锌钢管", f"{z1_dn}/DN25/DN20", "m", "120", "螺纹/焊接"),
        ],
        design_notes=["1. 供回水温度 75/50℃。"],
    )


def _make_base_arch_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2010")
    doc.layers.add("ARCH-WALL", color=8)
    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(0.0, 0.0), (18000.0, 0.0), (18000.0, 16000.0), (0.0, 16000.0)],
        close=True,
        dxfattribs={"layer": "ARCH-WALL"},
    )
    for k in range(25):
        msp.add_line((k * 600.0, 0.0), (k * 600.0, 16000.0), dxfattribs={"layer": "ARCH-WALL"})
    doc.saveas(path)
    return path


def test_p1_1_nested_block_array_marquee_delete_preserves_outside_hole_and_acceptance_catches_loss(
    tmp_path: Path,
) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (500, 0), (500, 120), (0, 120)], close=True)

    hole_blk = doc.blocks.new(name="HOLE_LEAF")
    hole_blk.add_circle((0.0, 0.0), radius=5.0)

    outer_blk = doc.blocks.new(name="OUTER_CARRIER")
    outer_blk.add_blockref(
        "HOLE_LEAF",
        insert=(10.0, 10.0),
        dxfattribs={
            "row_count": 1,
            "column_count": 2,
            "row_spacing": 0.0,
            "column_spacing": 100.0,
        },
    )
    # Apply xscale=2.0 so the two holes sit at WCS (20, 20) and (220, 20) with radius 10.0 (200 mm apart!)
    ins = msp.add_blockref("OUTER_CARRIER", insert=(0.0, 0.0), dxfattribs={"xscale": 2.0, "yscale": 2.0})
    ins_handle = str(ins.dxf.handle).upper()
    src_dxf = tmp_path / "nested_array.dxf"
    doc.saveas(src_dxf)

    out_dir = tmp_path / "rev_out"
    res = execute_nl_region_revision(
        src_dxf,
        out_dir,
        "删除这个孔",
        region_box=(0.0, 0.0, 50.0, 50.0),
    )
    out_dxf = Path(res["output_path"])
    after_doc = ezdxf.readfile(out_dxf)
    leaves: list[tuple[tuple[object, ...], tuple[float, float, float, float]]] = []
    for ent in after_doc.modelspace():
        assert _expand_leaf_primitives_with_boxes(ent, 1.0, leaves, doc=after_doc)
    circles = [item for item in leaves if item[0][0] == "CIRCLE"]
    assert len(circles) == 1
    assert circles[0][1][0] == pytest.approx(210.0, abs=0.2)
    assert circles[0][1][2] == pytest.approx(230.0, abs=0.2)

    acc_ok = run_unified_acceptance(
        out_dxf,
        tier="light",
        baseline_dxf=src_dxf,
        authorized_handles=[ins_handle],
        authorized_region_box=(0.0, 0.0, 50.0, 50.0),
    )
    assert acc_ok["status"] == "passed"
    checks_ok = {c["id"]: c for c in acc_ok["checks"]}
    assert checks_ok["modification_scope_untouched"]["status"] == "passed"

    # Also verify marquee-deleting the SECOND hole at (220, 20) preserves the FIRST hole at (20, 20)!
    res_second = execute_nl_region_revision(
        src_dxf,
        tmp_path / "rev_out_second",
        "删除这个孔",
        region_box=(200.0, 0.0, 245.0, 50.0),
    )
    doc_second = ezdxf.readfile(res_second["output_path"])
    leaves_second: list[tuple[tuple[object, ...], tuple[float, float, float, float]]] = []
    for ent in doc_second.modelspace():
        assert _expand_leaf_primitives_with_boxes(ent, 1.0, leaves_second, doc=doc_second)
    circles_second = [item for item in leaves_second if item[0][0] == "CIRCLE"]
    assert len(circles_second) == 1
    assert circles_second[0][1][0] == pytest.approx(10.0, abs=0.2)

    # Simulate the old buggy behavior (deleting the entire OUTER_CARRIER INSERT) -> acceptance MUST fail!
    bad_dxf = tmp_path / "bad_deleted_both.dxf"
    bad_doc = ezdxf.readfile(src_dxf)
    for ent in list(bad_doc.modelspace().query("INSERT")):
        bad_doc.modelspace().delete_entity(ent)
    bad_doc.saveas(bad_dxf)

    acc_bad = run_unified_acceptance(
        bad_dxf,
        tier="light",
        baseline_dxf=src_dxf,
        authorized_handles=[ins_handle],
        authorized_region_box=(0.0, 0.0, 50.0, 50.0),
    )
    assert acc_bad["status"] == "failed"
    checks_bad = {c["id"]: c for c in acc_bad["checks"]}
    assert checks_bad["modification_scope_untouched"]["status"] == "failed"


def test_p1_2_tianzheng_proxy_preserves_unrecognized_proxies_and_refuses_same_path_overwrite(
    tmp_path: Path,
) -> None:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (5000.0, 0.0))
    src_dxf = tmp_path / "unsupported_proxy.dxf"
    doc.saveas(src_dxf)

    payload = b"\xAB" * 80
    raw_proxy = "\n".join(
        [
            "0",
            "ACAD_PROXY_ENTITY",
            "5",
            "9FE1",
            "8",
            "CUSTOM_OBJ",
            "100",
            "AcDbEntity",
            "100",
            "AcDbProxyEntity",
            "90",
            "498",
            "91",
            "599",
            "92",
            "8",
            "310",
            "0800000000000000",
            "93",
            str(len(payload) * 8),
            "310",
            payload.hex().upper(),
        ]
    )
    raw_txt = src_dxf.read_text(encoding="utf-8")
    src_dxf.write_text(raw_txt.replace("  2\nENTITIES\n", f"  2\nENTITIES\n{raw_proxy}\n", 1), encoding="utf-8")
    orig_sha = sha256_file(src_dxf)

    # 1. Same-path overwrite via CLI and API MUST fail without touching source file
    rc_same = cli_main(["reconstruct-tianzheng", str(src_dxf), "--out", str(src_dxf), "--json"])
    assert rc_same != 0
    assert sha256_file(src_dxf) == orig_sha

    # 2. Unsupported proxy MUST be preserved and reported in `unrecognized_proxies`
    out_dxf = tmp_path / "reconstructed_out.dxf"
    stats = reconstruct_tianzheng_file(src_dxf, out_dxf, remove_proxies=True)
    assert stats["walls_reconstructed"] == 0
    assert stats["removed_proxy_count"] == 0
    assert stats["remaining_proxy_count"] == 1
    assert stats["unrecognized_proxy_count"] == 1
    assert stats["unrecognized_proxies"][0]["handle"] == "9FE1"

    out_doc = ezdxf.readfile(out_dxf)
    assert sum(1 for e in out_doc.modelspace() if e.dxftype() == "ACAD_PROXY_ENTITY") == 1


def test_p1_3_hvac_1f_and_axonometric_sheets_dynamically_reflect_z1_and_supply_main_parameters(
    tmp_path: Path,
) -> None:
    model = _build_custom_z1_hvac_model(z1_dn="DN80", z1_len_m=62.4, main_slope=0.004)
    base_dxf = _make_base_arch_dxf(tmp_path / "arch_base.dxf")
    p1 = tmp_path / "暖施-01_首层供暖平面图.dxf"
    p2 = tmp_path / "暖施-02_二至四层供暖平面图.dxf"
    p3 = tmp_path / "暖施-03_五层供暖平面图.dxf"
    p4 = tmp_path / "暖施-04_供暖系统轴测图.dxf"
    p5 = tmp_path / "暖施-05_设计说明及设备材料表.dxf"

    generate_hvac_floor_plan_sheet(model, base_dxf, p1, plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="首层供暖平面图")
    generate_hvac_floor_plan_sheet(model, base_dxf, p2, plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="二至四层供暖平面图")
    generate_hvac_floor_plan_sheet(model, base_dxf, p3, plan_mode="top_5f", drawing_no="暖施-03", sheet_title="五层供暖平面图")
    generate_hvac_axonometric_sheet(model, p4)
    generate_hvac_notes_and_schedule_sheet(model, p5)

    for sheet_path in (p1, p4):
        d = ezdxf.readfile(sheet_path)
        blob = "\n".join(
            (e.dxf.text if e.dxftype() == "TEXT" else e.plain_text())
            for e in d.modelspace()
            if e.dxftype() in {"TEXT", "MTEXT"}
        )
        assert "DN80" in blob
        assert "62.4m" in blob
        assert "0.004" in blob
        assert "DN65" not in blob
        assert "57.6m" not in blob
        assert "0.003" not in blob

    rep = audit_hvac_drawing_set(
        model,
        {"plan_1f": p1, "plan_2_4f": p2, "plan_5f": p3, "axonometric": p4, "notes_schedule": p5},
    )
    assert rep["overall_passed"] is True


def test_sparse_heating_floors_still_require_the_actual_top_storey(tmp_path: Path) -> None:
    from cad_skill_core.hvac.auditor import audit_single_hvac_dxf

    model = _build_custom_z1_hvac_model()
    assert list(model.inferred_floors()) == [1, 2, 5]
    src = tmp_path / "axonometric.dxf"
    generate_hvac_axonometric_sheet(model, src)
    doc = ezdxf.readfile(src)
    top = next(e for e in doc.modelspace().query("TEXT MTEXT") if e.plain_text().startswith("5F "))
    doc.modelspace().delete_entity(top)
    bad = tmp_path / "missing-5f.dxf"
    doc.saveas(bad)
    report = audit_single_hvac_dxf(bad, model=model, sheet_role="axonometric")
    issue = next(i for i in report["issues"] if i["code"] == "HVAC_MISSING_FLOOR_ELEVATION_LINES")
    assert issue["missing_floors"] == ["5F"]


def test_p1_4_hvac_auditor_fails_empty_directory_and_sheets_with_deleted_geometry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = _build_custom_z1_hvac_model()
    model_json = model.save_json(tmp_path / "model.json")
    empty_dir = tmp_path / "empty_dxfs"
    empty_dir.mkdir()

    # 1. Empty --dxf-dir MUST fail and report missing expected sheet numbers
    capsys.readouterr()
    rc_empty = cli_main(["audit-hvac", str(model_json), "--dxf-dir", str(empty_dir), "--json"])
    out_empty = json.loads(capsys.readouterr().out)
    assert rc_empty == 1
    assert out_empty["overall_passed"] is False
    missing_codes = [i["code"] for i in out_empty["issues"]]
    assert missing_codes.count("MISSING_EXPECTED_HVAC_SHEET") == 5

    # 2. Generate full valid 5-sheet set, then delete all pipe/riser/radiator/table geometry while keeping layers & text
    dxf_dir = tmp_path / "full_dxfs"
    base_dxf = _make_base_arch_dxf(tmp_path / "base.dxf")
    rc_gen = cli_main(
        ["generate-hvac", "--model", str(model_json), "--base-dxf", str(base_dxf), "--out", str(dxf_dir), "--json"]
    )
    capsys.readouterr()
    assert rc_gen == 0

    for dxf_file in sorted(dxf_dir.glob("*.dxf")):
        doc = ezdxf.readfile(dxf_file)
        msp = doc.modelspace()
        for ent in list(msp):
            if ent.dxftype() not in {"TEXT", "MTEXT"}:
                msp.delete_entity(ent)
        doc.saveas(dxf_file)

    rc_stripped = cli_main(["audit-hvac", str(model_json), "--dxf-dir", str(dxf_dir), "--json"])
    out_stripped = json.loads(capsys.readouterr().out)
    assert rc_stripped == 1
    assert out_stripped["overall_passed"] is False
    # This fixture serves 1F, 2F and 5F. Only consecutive equivalent storeys are grouped.
    assert set(out_stripped["sheets"]) == {"plan_1f", "plan_2f", "plan_5f", "axonometric", "notes_schedule"}
    for skey in out_stripped["sheets"]:
        sheet_rep = out_stripped["sheets"][skey]
        assert sheet_rep["passed"] is False
        assert any(i["code"] == "MISSING_HVAC_GEOMETRY_ENTITIES" for i in sheet_rep["issues"])


def test_p1_5_formal_pdf_delivery_hides_off_frozen_noplot_layers_and_catches_leaked_draft_note(
    tmp_path: Path,
) -> None:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True)
    msp.add_text("VISIBLE-SPEC", dxfattribs={"height": 5.0}).set_placement((12, 12))

    lyr_off = doc.layers.add("DRAFT_OFF")
    lyr_off.off()
    msp.add_text("DRAFT-NOTE", dxfattribs={"layer": "DRAFT_OFF", "height": 5.0}).set_placement((15, 40))

    lyr_frz = doc.layers.add("DRAFT_FROZEN")
    lyr_frz.freeze()
    msp.add_text("FROZEN-NOTE", dxfattribs={"layer": "DRAFT_FROZEN", "height": 5.0}).set_placement((15, 55))

    lyr_np = doc.layers.add("DRAFT_NOPLOT")
    lyr_np.dxf.plot = 0
    msp.add_text("NOPLOT-NOTE", dxfattribs={"layer": "DRAFT_NOPLOT", "height": 5.0}).set_placement((15, 68))

    msp.add_text("DEFPOINTS-NOTE", dxfattribs={"layer": "Defpoints", "height": 5.0}).set_placement((65, 40))

    src_dxf = tmp_path / "hidden_notes.dxf"
    doc.saveas(src_dxf)

    out_dir = tmp_path / "delivery_p5"
    ev = run_opensource_vector_delivery_verification(src_dxf, out_dir)
    assert ev["checks"]["pdf_independent_replot_compare"]["status"] == "passed"

    delivered_pdf = out_dir / "hidden_notes.pdf"
    pdf_txt = PdfReader(delivered_pdf).pages[0].extract_text()
    assert "VISIBLE-SPEC" in pdf_txt
    for hidden_tok in ("DRAFT-NOTE", "FROZEN-NOTE", "NOPLOT-NOTE", "DEFPOINTS-NOTE"):
        assert hidden_tok not in pdf_txt

    # Forge a leaked PDF containing DRAFT-NOTE and verify cross-engine check catches it
    leaked_pdf = tmp_path / "leaked_draft.pdf"
    p0 = PdfReader(delivered_pdf).pages[0]
    w_pt, h_pt = float(p0.mediabox.width), float(p0.mediabox.height)
    c = rl_canvas.Canvas(str(leaked_pdf), pagesize=(w_pt, h_pt))
    c.rect(6 * MM_TO_PT, 6 * MM_TO_PT, 120 * MM_TO_PT, 80 * MM_TO_PT)
    c.setFont("Helvetica", 5 * MM_TO_PT)
    c.drawString((12 + 6) * MM_TO_PT, (12 + 6) * MM_TO_PT, "VISIBLE-SPEC")
    c.drawString((15 + 6) * MM_TO_PT, (40 + 6) * MM_TO_PT, "DRAFT-NOTE")
    c.showPage()
    c.save()

    replot_pdf = out_dir / ".opensource-delivery-work" / "hidden_notes.replot.pdf"
    cmp_leaked = compare_pdf_pages_independent(leaked_pdf, replot_pdf, cross_engine=True)
    assert cmp_leaked["status"] == "failed"
    assert "PDF_PAGE_UNMATCHED_TEXT_ANNOTATION" in cmp_leaked["pages"][0]["issues"]


def test_p1_6_paperspace_a3_layout_preserves_420x297_sheet_size_and_rejects_cropped_112x72_pdf(
    tmp_path: Path,
) -> None:
    doc = ezdxf.new("R2010")
    lay = doc.layouts.new("A3_Layout")
    lay.page_setup(size=(420, 297), margins=(0, 0, 0, 0), units="mm")
    lay.add_lwpolyline([(40, 30), (140, 30), (140, 90), (40, 90)], close=True)
    src_dxf = tmp_path / "a3_rect.dxf"
    doc.saveas(src_dxf)

    out_dir = tmp_path / "delivery_p6"
    ev = run_opensource_vector_delivery_verification(src_dxf, out_dir, layout_name="A3_Layout")
    assert ev["checks"]["pdf_independent_replot_compare"]["status"] == "passed"

    delivered_pdf = out_dir / "a3_rect.pdf"
    p0 = PdfReader(delivered_pdf).pages[0]
    w_mm = float(p0.mediabox.width) / MM_TO_PT
    h_mm = float(p0.mediabox.height) / MM_TO_PT
    assert w_mm == pytest.approx(420.0, abs=0.2)
    assert h_mm == pytest.approx(297.0, abs=0.2)

    # A wrongly cropped 112x72mm PDF MUST fail both replot page-size parity and expected A3 paper size check
    cropped_pdf = tmp_path / "cropped_112x72.pdf"
    c = rl_canvas.Canvas(str(cropped_pdf), pagesize=(112.0 * MM_TO_PT, 72.0 * MM_TO_PT))
    c.rect(6 * MM_TO_PT, 6 * MM_TO_PT, 100 * MM_TO_PT, 60 * MM_TO_PT)
    c.showPage()
    c.save()

    replot_pdf = out_dir / ".opensource-delivery-work" / "a3_rect.replot.pdf"
    cmp_crop = compare_pdf_pages_independent(
        cropped_pdf,
        replot_pdf,
        expected_page_sizes_mm=[(420.0, 297.0)],
        cross_engine=True,
    )
    assert cmp_crop["status"] == "failed"
    assert "PDF_PAGE_SIZE_MISMATCH" in cmp_crop["pages"][0]["issues"]
    assert "PDF_LAYOUT_PAPER_SIZE_MISMATCH" in cmp_crop["pages"][0]["issues"]


def test_p1_7_and_followup_9_studio_legacy_clean_export_binding_and_stale_diff_race_guard(
    tmp_path: Path,
) -> None:
    node_bin = _find_node_bin()
    assert node_bin is not None, "Node.js binary is required for Studio state verification"

    # Build real duplicate-line DXF and run real HTTP `/api/v1/tasks/legacy-audit` (`auto_clean=True`)
    dup_dxf = tmp_path / "dup_lines.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (100.0, 0.0))
    msp.add_line((0.0, 0.0), (100.0, 0.0))  # exact duplicate
    msp.add_line((100.0, 0.0), (100.0, 60.0))
    doc.saveas(dup_dxf)
    pre_clean_sha = sha256_file(dup_dxf)

    app = create_mcp_http_app(workspace_root=tmp_path)
    client = TestClient(app)
    r_clean = client.post(
        "/api/v1/tasks/legacy-audit",
        json={"dxf_path": str(dup_dxf), "auto_clean": True},
    )
    assert r_clean.status_code == 200
    clean_payload = r_clean.json()
    assert len(clean_payload["removed_duplicate_handles"]) == 1
    cleaned_sha = clean_payload["after_sha256"]
    assert cleaned_sha != pre_clean_sha

    html = render_studio_html()

    def section(start: str, end: str) -> str:
        s_idx = html.index(start)
        e_idx = html.index(end, s_idx)
        return html[s_idx:e_idx]

    js_slices = "\n".join(
        [
            section("function renderArtifactBar2D", "function findClickedPinIndex2D"),
            section('document.getElementById("btnQuickDiff2D").onclick', 'document.getElementById("pillSubmit2D")'),
            section('document.getElementById("btnLegacyClean2D").onclick', "function renderAcceptancePanel2D"),
            section("async function showBeforeAfterDiff", "// Send generated drawing directly"),
            section("async function exportCurrentDrawingAsDwg", "function renderEntityList"),
        ]
    )

    cjs_file = tmp_path / "verify_clean_and_diff_race.cjs"
    cjs_file.write_text(
        f"""
const assert = require("node:assert/strict");
const cleanPayload = {json.dumps(clean_payload, ensure_ascii=False)};
const preCleanSha = {json.dumps(pre_clean_sha)};
const cleanedSha = {json.dumps(cleaned_sha)};

const els = new Map();
function makeEl(id) {{
  const obj = {{
    id,
    style: {{ display: id === "vp2d" ? "block" : "none" }},
    dataset: {{}},
    classList: {{ add(){{}}, remove(){{}}, toggle(){{}} }},
    value: "",
    textContent: "",
    _innerHTML: "",
    get innerHTML() {{ return this._innerHTML; }},
    set innerHTML(v) {{ this._innerHTML = String(v ?? ""); if (this._innerHTML === "") this.children = []; }},
    children: [],
    appendChild(ch) {{ this.children.push(ch); }},
    replaceChildren() {{ this.children = []; }},
    addEventListener() {{}},
    setAttribute() {{}},
    click() {{ if (typeof this.onclick === "function") return this.onclick(); }}
  }};
  return obj;
}}
function el(id) {{
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}}
global.document = {{
  getElementById: el,
  createElement: (tag) => makeEl(tag),
  querySelectorAll: () => [],
  addEventListener() {{}}
}};
global.window = {{ addEventListener() {{}} }};
global.URL = {{ createObjectURL: () => "blob:diff-img", revokeObjectURL() {{}} }};

let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let currentAcceptance2D = null, highlightedHandle = null, highlightedHandleSet = null;
let savedRegionPins2D = [], editingPinIndex2D = null, savedStageStateBeforeEnv = null;
let currentVectorDiff2D = null, vectorDiffActive2D = false, legacyAuditIssues2D = [];
let versionStack2D = [], versionCursor2D = -1, hiddenLayers = new Set();
let measure2D = {{ mode: null }};
let cadScene = {{ sha256: preCleanSha, dxf_path: "dup_lines.dxf" }};
let revState = {{ dxfPath: "dup_lines.dxf", units: "mm", sha256: preCleanSha, entities: [] }};

let pendingDiffResolve = null;
const exportCalls = [];
function authHeaders() {{ return {{}}; }}
function readJsonSafe(r) {{ return r.json(); }}
function apiErrorText(d, s) {{ return String(d?.error || s); }}
function renderReviseSidebar() {{}}
function renderSidebar() {{}}
function renderLayerPanel() {{}}
function draw2DScene() {{}}
function syncVersionButtons2D() {{}}
function setAlert() {{}}

async function fetch(url, opts = {{}}) {{
  const body = opts.body ? JSON.parse(opts.body) : null;
  if (url.endsWith("/legacy-audit") && body?.auto_clean) {{
    return {{ ok: true, status: 200, json: async () => cleanPayload }};
  }}
  if (url.endsWith("/tasks/diff")) {{
    return await new Promise(resolve => {{
      pendingDiffResolve = () => resolve({{
        ok: true,
        status: 200,
        json: async () => ({{
          issues: [],
          artifacts: [
            {{ name: "before.png", download_url: "/img/before.png" }},
            {{ name: "after.png", download_url: "/img/after.png" }}
          ]
        }})
      }});
    }});
  }}
  if (url.startsWith("/img/")) {{
    return {{ ok: true, status: 200, blob: async () => new Blob(["png"]) }};
  }}
  if (url.endsWith("/export-dwg")) {{
    exportCalls.push(body);
    return {{ ok: true, status: 200, json: async () => ({{ artifacts: [{{ name: "cleaned.dwg", download_url: "/img/x" }}] }}) }};
  }}
  throw new Error("Unexpected URL: " + url);
}}
"""
        + js_slices
        + """
(async () => {
  // 1. P1 #7: Load pre-clean drawing, click btnLegacyClean2D, verify artifactBar & DWG export point to cleaned.dxf!
  initVersionStack2D("dup_lines.dxf", cadScene, preCleanSha, "v0 原图", [
    { name: "dup_lines.dxf", path: "dup_lines.dxf", sha256: preCleanSha, size: 500, download_url: "/dl/pre.dxf" }
  ]);
  assert.equal(el("artifactBar").children[0].dataset.sha256, preCleanSha);

  await el("btnLegacyClean2D").onclick();
  assert.equal(revState.sha256, cleanedSha);
  assert.equal(el("artifactBar").children[0].dataset.sha256, cleanedSha);
  assert.match(el("artifactBar").children[0].dataset.downloadUrl, /cleaned\\.dxf$/);

  // Re-syncing exports MUST still preserve cleaned.dxf!
  syncActiveVersionExports2D();
  assert.equal(el("artifactBar").children[0].dataset.sha256, cleanedSha);
  await exportCurrentDrawingAsDwg();
  assert.equal(exportCalls[0].expected_sha256, cleanedSha);
  assert.equal(exportCalls[0].dxf_path, cleanPayload.output_path);

  // 2. Follow-up #9: Start diff on Drawing A, switch to Drawing B before diff resolves -> vpDiff MUST NOT open over B!
  const diffPromise = el("btnQuickDiff2D").onclick();
  assert.equal(typeof pendingDiffResolve, "function");

  const sceneB = { sha256: "SHA_DRAWING_B", dxf_path: "drawing_B.dxf" };
  cadScene = sceneB;
  initVersionStack2D("drawing_B.dxf", sceneB, "SHA_DRAWING_B", "v0 图纸B", [
    { name: "drawing_B.dxf", path: "drawing_B.dxf", sha256: "SHA_DRAWING_B", size: 800, download_url: "/dl/B.dxf" }
  ]);

  pendingDiffResolve();
  await diffPromise;

  assert.equal(el("vpDiff").style.display, "none");
  assert.equal(el("vp2d").style.display, "block");
  assert.equal(cadScene, sceneB);
  assert.equal(el("artifactBar").children[0].dataset.sha256, "SHA_DRAWING_B");
})();
""",
        encoding="utf-8",
    )
    subprocess.run([node_bin, str(cjs_file)], check=True, capture_output=True, text=True)


def test_p1_8_docx_omml_fraction_preserved_in_paragraphs_and_tables_and_unverified_math_flagged(
    tmp_path: Path,
) -> None:
    omml_half = (
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        "<m:f><m:num><m:r><m:t>1</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f>"
        "</m:oMath>"
    )
    omml_rad = (
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        '<m:rad><m:radPr><m:degHide m:val="1"/></m:radPr><m:deg/>'
        "<m:e><m:sSup><m:e><m:r><m:t>d</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup></m:e>"
        "</m:rad></m:oMath>"
    )
    omml_matrix = (
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        "<m:m><m:mr><m:e><m:r><m:t>a</m:t></m:r></m:e><m:e><m:r><m:t>b</m:t></m:r></m:e></m:mr></m:m>"
        "</m:oMath>"
    )

    docx_path = tmp_path / "omml_spec.docx"
    d = docx.Document()
    p = d.add_paragraph("加工公差 ")
    p._p.append(parse_xml(omml_half))
    p.add_run(" mm，特征根 ")
    p._p.append(parse_xml(omml_rad))

    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "配合间隙"
    cp = tbl.cell(0, 1).paragraphs[0]
    cp._p.append(parse_xml(omml_half))
    cp.add_run(" mm")

    tbl.cell(1, 0).text = "矩阵项"
    cp2 = tbl.cell(1, 1).paragraphs[0]
    cp2._p.append(parse_xml(omml_matrix))
    d.save(docx_path)

    frags = extract_sources([docx_path])
    by_loc = {f.locator: f for f in frags}

    assert by_loc["paragraph 1"].text == "加工公差 1/2 mm，特征根 sqrt(d^2)"
    assert by_loc["paragraph 1"].confidence == 1.0
    assert "12 mm" not in by_loc["paragraph 1"].text

    assert by_loc["table 1 row 1"].text == "配合间隙 | 1/2 mm"
    assert by_loc["table 1 row 1"].confidence == 1.0

    assert "[OMML_UNVERIFIED:m:" in by_loc["table 1 row 2"].text
    assert by_loc["table 1 row 2"].confidence < 1.0


def test_followup_10_dwg_converter_failure_preserves_error_reason_and_fails_delivery(
    tmp_path: Path,
) -> None:
    dxf_path = tmp_path / "r2010_solid.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (80, 0), (80, 50), (0, 50)], close=True)
    solid = msp.add_3dsolid(dxfattribs={"layer": "0"})
    acis_api.export_dxf(solid, [acis_api.body_from_mesh(forms.cube())])
    doc.saveas(dxf_path)

    # 1. Deterministic converter verification failure check (works on every CI host)
    with (
        patch(
            "cad_skill_core.cad_drivers.native_ops.probe_dwg_converter_status",
            return_value={"export_ready": True, "active_driver": "libredwg"},
        ),
        patch(
            "cad_skill_core.cad_drivers.native_ops.convert_dxf_to_dwg_verified",
            return_value={
                "status": "failed",
                "message_zh": "ROUNDTRIP_ACIS_GEOMETRY_LOST: R2010 3DSOLID 几何体在转换中丢失",
            },
        ),
    ):
        ev_mock = run_opensource_vector_delivery_verification(dxf_path, tmp_path / "out_mock")

    assert ev_mock["status"] == "failed"
    for cid in ("dwg_reopen_audit", "representative_object_editability", "dxf_readback_equivalence"):
        assert ev_mock["checks"][cid]["status"] == "failed"
        assert "ROUNDTRIP_ACIS_GEOMETRY_LOST" in ev_mock["checks"][cid]["summary"]
        assert "No DWG binary converter installed" not in ev_mock["checks"][cid]["summary"]

    # 2. If real LibreDWG is installed on this host, verify unmocked R2010 ACIS 3DSOLID failure too
    real_status = probe_dwg_converter_status(libredwg_only=True)
    if real_status.get("export_ready") and real_status.get("active_driver") == "libredwg":
        ev_real = run_opensource_vector_delivery_verification(dxf_path, tmp_path / "out_real")
        assert ev_real["status"] == "failed"
        assert ev_real["checks"]["dwg_reopen_audit"]["status"] == "failed"
        assert "ROUNDTRIP_ACIS_GEOMETRY_LOST" in ev_real["checks"]["dwg_reopen_audit"]["summary"]
        assert "No DWG binary converter installed" not in ev_real["checks"]["dwg_reopen_audit"]["summary"]


def test_followup_11_hvac_and_tianzheng_mcp_tools_registered_executable_and_documented(
    tmp_path: Path,
) -> None:
    sandbox = MCPWorkspaceSandbox(workspace_root=tmp_path)
    tool_names = {t["name"] for t in list_mcp_tools(sandbox=sandbox)}
    assert {"cad_reconstruct_tianzheng", "cad_generate_hvac", "cad_audit_hvac"}.issubset(tool_names)

    ro_sandbox = MCPWorkspaceSandbox(workspace_root=tmp_path / "ro", read_only=True)
    ro_names = {t["name"] for t in list_mcp_tools(sandbox=ro_sandbox)}
    assert "cad_audit_hvac" in ro_names
    assert "cad_generate_hvac" not in ro_names
    assert "cad_reconstruct_tianzheng" not in ro_names

    # End-to-end MCP tool pipeline: cad_reconstruct_tianzheng -> cad_generate_hvac -> cad_audit_hvac
    inputs_dir = sandbox.workspace_root / "uploads"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    proxy_dxf = inputs_dir / "tz_wall_input.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("WALL")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (18000.0, 0.0), (18000.0, 16000.0), (0.0, 16000.0)], close=True, dxfattribs={"layer": "WALL"})
    for k in range(25):
        msp.add_line((k * 600.0, 0.0), (k * 600.0, 16000.0), dxfattribs={"layer": "WALL"})
    doc.saveas(proxy_dxf)

    prefix = b"\x00" * 65
    coords = struct.pack("<6d", 5000.0, 6000.0, 0.0, 12000.0, 6000.0, 0.0)
    payload = prefix + bytes(b ^ 0x5B for b in coords) + b"\x00" * 32
    raw_proxy = "\n".join(
        [
            "0",
            "ACAD_PROXY_ENTITY",
            "5",
            "9FE9",
            "8",
            "WALL",
            "100",
            "AcDbEntity",
            "100",
            "AcDbProxyEntity",
            "90",
            "498",
            "91",
            "515",
            "92",
            "8",
            "310",
            "0800000000000000",
            "93",
            str(len(payload) * 8),
            "310",
            payload.hex().upper(),
        ]
    )
    txt = proxy_dxf.read_text(encoding="utf-8")
    proxy_dxf.write_text(txt.replace("  2\nENTITIES\n", f"  2\nENTITIES\n{raw_proxy}\n", 1), encoding="utf-8")

    r_tz = call_mcp_tool(
        sandbox,
        "cad_reconstruct_tianzheng",
        {"source_path": str(proxy_dxf), "output_filename": "clean_arch.dxf"},
    )
    assert r_tz["isError"] is False
    tz_sc = r_tz["structuredContent"]
    assert tz_sc["walls_reconstructed"] == 1
    assert tz_sc["removed_proxy_count"] == 1

    model = _build_custom_z1_hvac_model(z1_dn="DN65", z1_len_m=58.0, main_slope=0.003)
    r_gen = call_mcp_tool(
        sandbox,
        "cad_generate_hvac",
        {
            "model": model.to_dict(),
            "base_task_id": tz_sc["task_id"],
            "base_artifact_name": "clean_arch.dxf",
            "include_audit": True,
        },
    )
    assert r_gen["isError"] is False
    gen_sc = r_gen["structuredContent"]
    assert len(gen_sc["sheets"]) == 5
    assert gen_sc["audit"]["overall_passed"] is True

    r_aud = call_mcp_tool(sandbox, "cad_audit_hvac", {"task_id": gen_sc["task_id"]})
    assert r_aud["isError"] is False
    assert r_aud["structuredContent"]["overall_passed"] is True

    # Skill documentation parity (source + synced web_assets bundle)
    for skill_doc in (
        REPO_ROOT / "SKILL.md",
        REPO_ROOT / "runtime/cad-2d-skill/src/cad_skill_core/web_assets/docs_bundle/SKILL.md",
    ):
        s_txt = skill_doc.read_text(encoding="utf-8")
        for expected_tok in ("cad_reconstruct_tianzheng", "cad_generate_hvac", "cad_audit_hvac"):
            assert expected_tok in s_txt
