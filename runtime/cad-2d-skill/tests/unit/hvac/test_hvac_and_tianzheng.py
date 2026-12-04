"""Unit and integration tests for reusable HVAC, Tianzheng proxy reconstruction, and document extensions."""

from __future__ import annotations

import json
import shutil
import struct
from pathlib import Path
from xml.etree import ElementTree as ET

import docx
from docx.oxml import parse_xml
import ezdxf
from PIL import Image
import pytest

from cad_skill_core.civil.symbols import draw_axis_bubble, setup_civil_dxf_document
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.fonts import build_font_search_roots
from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
    analyze_tianzheng_proxies,
    audit_single_hvac_dxf,
    ensure_hvac_linetypes_layers_and_styles,
    generate_hvac_axonometric_sheet,
    generate_hvac_notes_and_schedule_sheet,
    reconstruct_tianzheng_entities_in_doc,
    validate_heating_network_model,
)


def _build_synthetic_model() -> HeatingNetworkModel:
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
            floors_served=(1, 2),
            heat_load_w=4000,
            flow_kg_h=140,
            total_room_sections=48,
            sections_by_floor={"1F": 24, "2F": 24},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=18.5,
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
            floors_served=(1, 2),
            heat_load_w=3200,
            flow_kg_h=112,
            total_room_sections=32,
            sections_by_floor={"1F": 16, "2F": 16},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=18.0,
            balancing_dp_pa=500,
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-101", 1, "101", "办公室", "L1", "TZ4-6-5", 24, (12, 12), 7500.0, 15000.0, 0.0),
        RadiatorGroupNode("RAD-201", 2, "201", "办公室", "L1", "TZ4-6-5", 24, (12, 12), 7500.0, 15000.0, 3.3),
        RadiatorGroupNode("RAD-102", 1, "102", "办公室", "L2", "TZ4-6-5", 16, (16,), 11800.0, 600.0, 0.0),
        RadiatorGroupNode("RAD-202", 2, "202", "办公室", "L2", "TZ4-6-5", 16, (16,), 11800.0, 600.0, 3.3),
    ]
    segs = [
        PipeSegmentEdge("g1", "supply_main", "DN40", (0.0, 8000.0, 7000.0), (6000.0, 8000.0, 7000.0), 6.0, 252, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN25", (6000.0, 8000.0, 7000.0), (13200.0, 8000.0, 7000.0), 7.2, 112, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h1", "return_main", "DN25", (6000.0, 8000.0, -500.0), (13200.0, 8000.0, -500.0), 7.2, 140, from_node="MR0", to_node="MR1"),
        PipeSegmentEdge("h2", "return_main", "DN40", (13200.0, 8000.0, -500.0), (16000.0, 8000.0, -500.0), 2.8, 252, from_node="MR1", to_node="TURN"),
        PipeSegmentEdge("Z1", "total_return_main", "DN40", (16000.0, 7500.0, -650.0), (0.0, 7500.0, -650.0), 16.0, 252, from_node="TURN", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN20", (5850.0, 15000.0, 7000.0), (5850.0, 15000.0, 200.0), 6.8, 140, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN20", (6150.0, 15000.0, 4000.0), (6150.0, 15000.0, -500.0), 4.5, 140, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN20", (13050.0, 600.0, 7000.0), (13050.0, 600.0, 200.0), 6.8, 112, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN20", (13350.0, 600.0, 4000.0), (13350.0, 600.0, -500.0), 4.5, 112, from_node="L2_R", to_node="MR1"),
    ]
    for rad in radiators:
        segs.append(PipeSegmentEdge(f"BS-{rad.node_id}", "branch_supply", "DN15", (0, 0, 0), (1, 1, 0), 1.5, 50, from_node=f"{rad.riser_id}_S", to_node=rad.node_id))
        segs.append(PipeSegmentEdge(f"BR-{rad.node_id}", "branch_return", "DN15", (1, 1, 0), (0, 0, 0), 1.5, 50, from_node=rad.node_id, to_node=f"{rad.riser_id}_R"))

    return HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="单元测试综合楼",
        organization="测试设计院",
        advisors="测试导师",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "outdoor_temp_c": -3.4,
            "heated_area_m2": 400.0,
            "total_heat_load_kw": 7.2,
            "design_flow_kg_h": 252,
            "most_unfavorable_dp_kpa": 18.5,
            "total_radiator_sections": 80,
            "total_radiator_groups": 6,
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5铸铁散热器",
        },
        building_grid={"building_length_mm": 18000.0, "building_width_mm": 16000.0, "floors": {}},
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[SpecialtyDeviceNode("D1", "expansion_tank", "膨胀水箱", "0.15m³", 1, 2, (-1000.0, 8000.0, 8000.0))],
        schedule_entries=[ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "80", "窗下明装")],
        design_notes=["1. 测试设计说明条目。"],
        discrepancy_notes=[{"id": "T1", "summary_short": "测试核查记录。"}],
    )


def test_docx_embedded_images_and_doc_conversion(tmp_path: Path) -> None:
    docx_p = tmp_path / "calc.docx"
    d = docx.Document()
    d.add_paragraph("热媒 75/50℃")
    img_p = tmp_path / "sys.png"
    Image.new("RGB", (80, 60), (255, 255, 255)).save(img_p)
    d.add_picture(str(img_p))
    d.save(docx_p)

    frags = extract_sources([docx_p], ocr=lambda _: ("L1～L16", 0.9))
    assert any(f.locator.startswith("embedded image 1") and "80 x 60" in f.text for f in frags)
    assert any(f.locator.endswith("OCR text") and "L1～L16" in f.text for f in frags)

    if shutil.which("textutil"):
        txt_p = tmp_path / "src.txt"
        doc_p = tmp_path / "legacy.doc"
        txt_p.write_text("供热工程任务书 1:100\n", encoding="utf-8")
        import subprocess
        subprocess.run(["textutil", "-convert", "doc", str(txt_p), "-output", str(doc_p)], check=True)
        doc_frags = extract_sources([doc_p])
        assert any("1:100" in f.text for f in doc_frags)
        assert all(f.file == str(doc_p.resolve()) for f in doc_frags)


def test_system_font_roots_and_horizontal_axis_bubble() -> None:
    roots = build_font_search_roots(include_system_roots=True)
    assert len(roots) >= 4
    doc, msp, _ = setup_civil_dxf_document(sheet_size="A4", title="轴网测试")
    draw_axis_bubble(msp, 25.0, 100.0, "A", stem_to_x=180.0)
    assert sum(1 for e in msp if e.dxftype() == "CIRCLE") == 1


def test_heating_network_topology_validation_catches_errors_and_passes_valid() -> None:
    model = _build_synthetic_model()
    res = validate_heating_network_model(model)
    assert res["valid"] is True
    assert res["total_radiator_sections"] == 80
    assert res["total_radiator_groups"] == 6

    # Inject intentional section mismatch & short circuit
    bad_model = _build_synthetic_model()
    bad_model.parameters["total_radiator_sections"] = 999
    bad_model.pipe_segments.append(
        PipeSegmentEdge("SHORT", "return_main", "DN20", (0, 0, 0), (1, 1, 0), 1.0, 10, from_node="MS0", to_node="MR0")
    )
    bad_res = validate_heating_network_model(bad_model)
    assert bad_res["valid"] is False
    codes = {i["code"] for i in bad_res["issues"]}
    assert "TOTAL_SECTIONS_MISMATCH" in codes
    assert "SUPPLY_RETURN_SHORT_CIRCUIT" in codes


def test_generate_and_audit_hvac_axonometric_and_schedule(tmp_path: Path) -> None:
    model = _build_synthetic_model()
    axon_dxf = tmp_path / "axon.dxf"
    sched_dxf = tmp_path / "sched.dxf"

    axon_meta = generate_hvac_axonometric_sheet(model, axon_dxf)
    sched_meta = generate_hvac_notes_and_schedule_sheet(model, sched_dxf)
    assert axon_meta["risers_drawn"] == 2
    assert axon_meta["radiator_sections_drawn"] == 80
    assert sched_meta["schedule_rows"] == 1

    rep_axon = audit_single_hvac_dxf(axon_dxf, expected_riser_ids=("L1", "L2"), expected_pipe_dns=("DN40", "DN25", "DN20"))
    rep_sched = audit_single_hvac_dxf(sched_dxf, expected_riser_ids=("L1", "L2"))
    assert rep_axon["passed"] is True
    assert rep_sched["passed"] is True


def test_tianzheng_xor_wall_proxy_reconstruction(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.layers.add("WALL")
    msp = doc.modelspace()
    msp.add_line((1000.0, 1000.0), (20000.0, 16000.0))  # bounds anchor
    base_p = tmp_path / "proxy_wall.dxf"
    doc.saveas(base_p)

    # Inject a synthetic ACAD_PROXY_ENTITY with 0x5B-XORed 6-double wall endpoints at byte 65
    prefix = b"\x00" * 65
    coords = struct.pack("<6d", 5000.0, 6000.0, 0.0, 12200.0, 6000.0, 0.0)
    xored = bytes(b ^ 0x5B for b in coords)
    payload = prefix + xored + b"\x00" * 32
    hex_str = payload.hex().upper()

    raw_dxf_entity = "\n".join(
        [
            "0", "ACAD_PROXY_ENTITY",
            "5", "9FE0",
            "8", "WALL",
            "100", "AcDbEntity",
            "100", "AcDbProxyEntity",
            "90", "498",
            "91", "515",
            "92", "8",
            "310", "0800000000000000",
            "93", str(len(payload) * 8),
            "310", hex_str,
        ]
    )
    txt = base_p.read_text(encoding="utf-8")
    ent_hdr = "  2\nENTITIES\n"
    assert ent_hdr in txt
    base_p.write_text(txt.replace(ent_hdr, ent_hdr + raw_dxf_entity + "\n", 1), encoding="utf-8")

    doc2 = ezdxf.readfile(base_p)
    msp2 = doc2.modelspace()
    assert sum(1 for e in msp2 if e.dxftype() == "ACAD_PROXY_ENTITY") == 1
    diag = analyze_tianzheng_proxies(doc2)
    assert len(diag["walls"]) == 1

    stats = reconstruct_tianzheng_entities_in_doc(doc2, remove_proxies=True)
    assert stats["walls_reconstructed"] == 1
    assert sum(1 for e in msp2 if e.dxftype() == "ACAD_PROXY_ENTITY") == 0
    assert sum(1 for e in msp2 if e.dxf.layer == "ARCH-WALL") == 2


def test_hvac_cli_subcommands_omml_math_and_blocks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. OMML math `<m:oMath>` extraction inside `.docx`
    docx_math = tmp_path / "math.docx"
    d = docx.Document()
    p = d.add_paragraph("水力计算：")
    p._p.append(
        parse_xml(
            '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:r><m:t>ΔP=18.5kPa</m:t></m:r>"
            "</m:oMath>"
        )
    )
    d.save(docx_math)
    frags = extract_sources([docx_math])
    assert any("ΔP=18.5kPa" in f.text for f in frags)

    # 2. All 8 documented GB/T 50114 HVAC blocks exist (including HVAC_STRAINER)
    bdoc = ezdxf.new("R2010")
    ensure_hvac_linetypes_layers_and_styles(bdoc)
    for bname in (
        "HVAC_VALVE_GATE",
        "HVAC_VALVE_TRV",
        "HVAC_VALVE_LOCK",
        "HVAC_VALVE_BAL",
        "HVAC_AIR_VENT",
        "HVAC_ANCHOR_FIXED",
        "HVAC_SQUARE_COMP",
        "HVAC_STRAINER",
    ):
        assert bname in bdoc.blocks

    # 3. CLI `reconstruct-tianzheng`, `generate-hvac`, `audit-hvac` end-to-end on synthetic model
    base_raw = tmp_path / "base_raw.dxf"
    raw_doc = ezdxf.new("R2010")
    raw_doc.layers.add("WALL")
    raw_msp = raw_doc.modelspace()
    raw_msp.add_lwpolyline([(0.0, 0.0), (18000.0, 0.0), (18000.0, 16000.0), (0.0, 16000.0)], close=True, dxfattribs={"layer": "WALL"})
    for k in range(25):
        raw_msp.add_line((k * 500.0, 0.0), (k * 500.0, 16000.0), dxfattribs={"layer": "WALL"})
    raw_doc.saveas(base_raw)

    clean_base = tmp_path / "base_clean.dxf"
    capsys.readouterr()
    assert cli_main(["reconstruct-tianzheng", str(base_raw), "--out", str(clean_base), "--json"]) == 0
    tz_out = json.loads(capsys.readouterr().out)
    assert tz_out["status"] == "succeeded" and clean_base.is_file()

    model = _build_synthetic_model()
    floor_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -10000.0, 32000.0, 26000.0],
        "building_origin_mm": [0.0, 0.0],
        "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
        "x_axis_labels": ["1", "2", "3", "4"],
        "y_axes_mm": [0.0, 6800.0, 9200.0, 16000.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    model.building_grid["floors"] = {"1F": floor_cfg, "3F": floor_cfg, "5F": floor_cfg}
    # Add an extra split segment on supply_main to verify axonometric fallback when len(supp_segs) > len(bays)
    model.pipe_segments.append(
        PipeSegmentEdge("g3", "supply_main", "DN20", (13200.0, 8000.0, 7000.0), (15000.0, 8000.0, 7000.0), 1.8, 60, from_node="MS1", to_node="MS1_EXT")
    )
    model_json = model.save_json(tmp_path / "model.json")
    out_sheets = tmp_path / "hvac_sheets"

    capsys.readouterr()
    assert cli_main(["generate-hvac", "--model", str(model_json), "--base-dxf", str(clean_base), "--out", str(out_sheets), "--json"]) == 0
    gen_res = json.loads(capsys.readouterr().out)
    assert len(gen_res["sheets"]) == 5

    capsys.readouterr()
    assert cli_main(["audit-hvac", str(model_json), "--dxf-dir", str(out_sheets), "--json"]) == 0
    aud_res = json.loads(capsys.readouterr().out)
    assert aud_res["overall_passed"] is True
