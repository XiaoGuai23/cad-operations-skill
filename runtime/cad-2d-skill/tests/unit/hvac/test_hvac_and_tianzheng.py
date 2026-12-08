"""Unit and integration tests for reusable HVAC, Tianzheng proxy reconstruction, and document extensions."""

from __future__ import annotations

from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import shutil
import struct

import docx
from docx.oxml import parse_xml
import ezdxf
from PIL import Image
import pytest

from cad_skill_core.benchmark.skill_routing_eval import _find_repo_root, run_skill_routing_evaluation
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
    audit_hvac_drawing_set,
    audit_single_hvac_dxf,
    ensure_hvac_linetypes_layers_and_styles,
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
    generate_hvac_notes_and_schedule_sheet,
    reconstruct_tianzheng_entities_in_doc,
    validate_heating_network_model,
)
from cad_skill_core.hvac.tianzheng_proxy import _shift_bytes

REPO_ROOT = Path(__file__).resolve().parents[5]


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


def _inject_proxy_entities(base_dxf: Path, raw_entities: list[str]) -> None:
    txt = base_dxf.read_text(encoding="utf-8")
    ent_hdr = "  2\nENTITIES\n"
    assert ent_hdr in txt
    injected = "\n".join(raw_entities) + "\n"
    base_dxf.write_text(txt.replace(ent_hdr, ent_hdr + injected, 1), encoding="utf-8")


def _make_proxy_dxf_block(handle_hex: str, layer: str, cid: int, payload_hex: str, bit_len: int | None = None) -> str:
    eff_bits = bit_len if bit_len is not None else (len(payload_hex) // 2) * 8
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
            "93", str(eff_bits),
            "310", payload_hex,
        ]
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
    # Empty node strings on main segments must NOT trigger false-positive short-circuit
    model.pipe_segments.append(
        PipeSegmentEdge("g_tail", "supply_main", "DN20", (13200.0, 8000.0, 7000.0), (14000.0, 8000.0, 7000.0), 0.8, 20, from_node="", to_node="")
    )
    model.pipe_segments.append(
        PipeSegmentEdge("h_head", "return_main", "DN20", (5000.0, 8000.0, -500.0), (6000.0, 8000.0, -500.0), 1.0, 20, from_node="", to_node="")
    )
    res = validate_heating_network_model(model)
    assert res["valid"] is True
    assert res["total_radiator_sections"] == 80
    assert res["total_radiator_groups"] == 6

    # Inject intentional section mismatch & main-pipe short circuit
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

    # Inject branch_supply -> non-radiator node <- branch_return bypass short circuit
    bypass_model = _build_synthetic_model()
    bypass_model.pipe_segments.append(
        PipeSegmentEdge("BS-BYP", "branch_supply", "DN15", (0, 0, 0), (1, 1, 0), 1.0, 15, from_node="L1_S", to_node="BYPASS_JUNC")
    )
    bypass_model.pipe_segments.append(
        PipeSegmentEdge("BR-BYP", "branch_return", "DN15", (1, 1, 0), (0, 0, 0), 1.0, 15, from_node="BYPASS_JUNC", to_node="L1_R")
    )
    byp_res = validate_heating_network_model(bypass_model)
    assert byp_res["valid"] is False
    assert any(i["code"] == "SUPPLY_RETURN_SHORT_CIRCUIT" and "BYPASS_JUNC" in i["message"] for i in byp_res["issues"])


@pytest.mark.parametrize(
    ("collection", "id_field", "entity_type"),
    [
        ("risers", "riser_id", "riser"),
        ("radiators", "node_id", "radiator"),
        ("pipe_segments", "segment_id", "pipe_segment"),
        ("devices", "device_id", "device"),
    ],
)
def test_duplicate_hvac_object_ids_are_rejected(collection: str, id_field: str, entity_type: str) -> None:
    model = _build_synthetic_model()
    items = getattr(model, collection)
    obj = items[0]
    items.append(obj)
    if collection == "radiators":
        # Even with the correct numerical totals, two records cannot share a network ID.
        model.parameters["total_radiator_sections"] += obj.total_sections
        model.parameters["total_radiator_groups"] += len(obj.group_sections)

    result = validate_heating_network_model(model)
    assert not result["valid"]
    duplicates = [i for i in result["issues"] if i["code"] == "DUPLICATE_HVAC_ID"]
    assert [(i["entity_type"], i["entity_id"], i["count"]) for i in duplicates] == [
        (entity_type, getattr(obj, id_field), 2)
    ]


def test_hvac_ids_are_scoped_to_their_object_type() -> None:
    model = _build_synthetic_model()
    model.devices[0] = replace(model.devices[0], device_id=model.risers[0].riser_id)
    assert validate_heating_network_model(model)["valid"]


@pytest.mark.parametrize("sides", [("supply",), ("return",), ("supply", "return")])
def test_unreachable_radiator_branch_on_otherwise_healthy_riser(sides: tuple[str, ...]) -> None:
    model = _build_synthetic_model()
    # The radiator ends still match and RAD-201 still serves the same riser on both sides.
    for i, seg in enumerate(model.pipe_segments):
        if "supply" in sides and seg.role == "branch_supply" and seg.to_node == "RAD-101":
            model.pipe_segments[i] = replace(seg, from_node="ISLAND_S")
        if "return" in sides and seg.role == "branch_return" and seg.from_node == "RAD-101":
            model.pipe_segments[i] = replace(seg, to_node="ISLAND_R")

    result = validate_heating_network_model(model)
    assert not result["valid"]
    assert {
        (issue["radiator_id"], issue["side"], issue["segment_id"])
        for issue in result["issues"] if issue["code"] == "UNREACHABLE_RADIATOR_BRANCH"
    } == {("RAD-101", side, ("BS" if side == "supply" else "BR") + "-RAD-101") for side in sides}
    assert all(issue["code"] != "UNREACHABLE_ISLAND_RISER" for issue in result["issues"])


def test_parallel_valid_branch_does_not_hide_unreachable_branch() -> None:
    model = _build_synthetic_model()
    healthy = next(seg for seg in model.pipe_segments if seg.segment_id == "BS-RAD-101")
    model.pipe_segments.append(replace(healthy, segment_id="BS-SPARE", from_node="ISLAND_S"))

    issues = validate_heating_network_model(model)["issues"]
    assert [i["segment_id"] for i in issues if i["code"] == "UNREACHABLE_RADIATOR_BRANCH"] == ["BS-SPARE"]


def test_radiator_reachability_with_inferred_main_source_and_sink() -> None:
    model = _build_synthetic_model()
    for i, seg in enumerate(model.pipe_segments):
        if seg.from_node == "THERMAL_ENTRANCE":
            model.pipe_segments[i] = replace(seg, from_node="HEAT_SOURCE")
        elif seg.to_node == "THERMAL_ENTRANCE":
            model.pipe_segments[i] = replace(seg, to_node="RETURN_SINK")
    assert validate_heating_network_model(model)["valid"]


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

    prefix = b"\x00" * 65
    coords = struct.pack("<6d", 5000.0, 6000.0, 0.0, 12200.0, 6000.0, 0.0)
    xored = bytes(b ^ 0x5B for b in coords)
    payload = prefix + xored + b"\x00" * 32

    _inject_proxy_entities(base_p, [_make_proxy_dxf_block("9FE0", "WALL", 515, payload.hex().upper())])

    doc2 = ezdxf.readfile(base_p)
    msp2 = doc2.modelspace()
    assert sum(1 for e in msp2 if e.dxftype() == "ACAD_PROXY_ENTITY") == 1
    diag = analyze_tianzheng_proxies(doc2)
    assert len(diag["walls"]) == 1

    stats = reconstruct_tianzheng_entities_in_doc(doc2, remove_proxies=True)
    assert stats["walls_reconstructed"] == 1
    assert sum(1 for e in msp2 if e.dxftype() == "ACAD_PROXY_ENTITY") == 0
    assert sum(1 for e in msp2 if e.dxf.layer == "ARCH-WALL") == 2


def test_tianzheng_dynamic_classes_nonzero_z_cgcs2000_selective_preserve_and_dos_guards(tmp_path: Path) -> None:
    """Verify P0-2 & P1-3:
    1. `_shift_bytes` matches exact bit-slice across all 8 bit shifts;
    2. Dynamic `doc.classes` (`TCH_WALL` at custom cid, `TCH_DIMENSION2` at cid=515 NOT misclassified as wall);
    3. Non-zero elevation walls (`z1 == z2 == 3300.0` AND repeating fraction `z1 == z2 == 3.3` with custom XOR mask) + CGCS2000 mm coords;
    4. Selective `reconstructed_handles` deletion preserves unsupported `TCH_DIMENSION2` proxy unless `remove_all_proxies=True`;
    5. 64 KiB entity cap, malformed hex handling, and document budget guard.
    """
    sample = bytes(range(1, 40))
    bits = "".join(f"{b:08b}" for b in sample)
    for sh in range(8):
        expected_sb = bytes(int(bits[sh + k : sh + k + 8], 2) for k in range(0, len(bits) - sh - 7, 8))
        assert _shift_bytes(sample, sh) == expected_sb

    from ezdxf.entities import DXFClass

    doc = ezdxf.new("R2010")
    doc.classes.add_required_classes("AC1024")
    # Place TCH_DIMENSION2 right at cid=515 (old hardcoded wall slot!) and TCH_WALL at cid>=525 (outside 515..521)
    idx_cur = len(list(doc.classes))
    assert idx_cur <= 15
    for pad_i in range(idx_cur, 15):
        doc.classes.register(
            DXFClass.new(dxfattribs={"name": f"TCH_PAD_{pad_i}", "cpp_class_name": f"TDbPad{pad_i}", "app_name": "TArch"})
        )
    cls_dim = DXFClass.new(dxfattribs={"name": "TCH_DIMENSION2", "cpp_class_name": "TDbDimension2", "app_name": "TArch"})
    doc.classes.register(cls_dim)
    assert 500 + list(doc.classes).index(cls_dim) == 515

    for pad_i in range(len(list(doc.classes)), 25):
        doc.classes.register(
            DXFClass.new(dxfattribs={"name": f"TCH_PAD_{pad_i}", "cpp_class_name": f"TDbPad{pad_i}", "app_name": "TArch"})
        )
    cls_wall = DXFClass.new(dxfattribs={"name": "TCH_WALL", "cpp_class_name": "TDbWall", "app_name": "TArch"})
    doc.classes.register(cls_wall)
    wall_cid = 500 + list(doc.classes).index(cls_wall)
    assert wall_cid == 525

    # No non-proxy entities in modelspace -> triggers CGCS2000 (-1e11..1e11) default bounds!
    base_p = tmp_path / "dynamic_tz.dxf"
    doc.saveas(base_p)
    saved_names = [str(c.dxf.name) for c in ezdxf.readfile(base_p).classes]
    assert 500 + saved_names.index("TCH_DIMENSION2") == 515
    assert 500 + saved_names.index("TCH_WALL") == wall_cid

    # Entity A: TCH_WALL (cid=wall_cid, layer="0") at CGCS2000 coords & non-zero repeating elevation z=3.3, mask=0xA7
    cgcs_x1, cgcs_y1 = 500_120_000.0, 3_812_340_000.0
    cgcs_x2, cgcs_y2 = 500_127_800.0, 3_812_340_000.0
    wall_a_raw = b"\x00" * 52 + bytes(b ^ 0xA7 for b in struct.pack("<6d", cgcs_x1, cgcs_y1, 3.3, cgcs_x2, cgcs_y2, 3.3)) + b"\x00" * 24
    # Entity B: TCH_WALL at z=3300.0 mm, mask=0x5B, bit-shifted by 3 bits!
    wall_b_unshifted = b"\x00" * 56 + bytes(b ^ 0x5B for b in struct.pack("<6d", cgcs_x1, cgcs_y1 + 6000.0, 3300.0, cgcs_x2, cgcs_y1 + 6000.0, 3300.0)) + b"\x00" * 24
    # Right-shift by 3 bits so decoder recovers it at bit_shift == 3
    b_bits = "000" + "".join(f"{b:08b}" for b in wall_b_unshifted) + "00000"
    wall_b_raw = bytes(int(b_bits[k : k + 8], 2) for k in range(0, len(b_bits) - 7, 8))

    # Entity C: TCH_DIMENSION2 at cid=515 EVEN ON layer "WALL" -> must NOT be decoded as wall AND must be preserved!
    dim_fake_wall_raw = b"\x00" * 52 + bytes(b ^ 0x5B for b in struct.pack("<6d", cgcs_x1, cgcs_y1 + 9000.0, 0.0, cgcs_x2, cgcs_y1 + 9000.0, 0.0)) + b"\x00" * 24

    # Entity D: Malformed hex in group code 310 -> gracefully skipped
    # Entity E: Oversize > 64 KiB payload -> gracefully skipped
    oversize_hex = ("AA" * (65 * 1024))

    _inject_proxy_entities(
        base_p,
        [
            _make_proxy_dxf_block("9FA1", "0", wall_cid, wall_a_raw.hex().upper()),
            _make_proxy_dxf_block("9FA2", "A-WALL", wall_cid, wall_b_raw.hex().upper()),
            _make_proxy_dxf_block("9FA3", "WALL", 515, dim_fake_wall_raw.hex().upper()),
            _make_proxy_dxf_block("9FA4", "0", wall_cid, "AABBCCDD", bit_len=64),
            _make_proxy_dxf_block("9FA5", "0", wall_cid, oversize_hex),
        ],
    )

    from ezdxf.lldxf.types import DXFTag

    doc_loaded = ezdxf.readfile(base_p)
    # Simulate an uncompiled/recovered malformed hex tag in 9FA4's AcDbProxyEntity subclass
    for p_ent in doc_loaded.modelspace().query("ACAD_PROXY_ENTITY"):
        if str(p_ent.dxf.handle) == "9FA4":
            for t_idx, tag in enumerate(p_ent.acdb_proxy_entity):
                if tag.code == 310:
                    p_ent.acdb_proxy_entity[t_idx] = DXFTag(310, "ZZZZ_NOT_HEX")

    diag = analyze_tianzheng_proxies(doc_loaded)
    assert len(diag["walls"]) == 2
    assert {w.z_mm for w in diag["walls"]} == {3.3, 3300.0}
    assert diag["skipped_malformed_count"] == 1
    assert diag["skipped_oversize_count"] == 1

    diag_budget = analyze_tianzheng_proxies(doc_loaded, max_doc_payload_bytes=150)
    assert diag_budget["skipped_budget_count"] >= 1

    # Selective proxy removal: removes 2 reconstructed walls, preserves 9FA3 (TCH_DIMENSION2) + 9FA4 + 9FA5
    rec_stats = reconstruct_tianzheng_entities_in_doc(doc_loaded, remove_proxies=True, remove_all_proxies=False)
    assert rec_stats["walls_reconstructed"] == 2
    assert rec_stats["removed_proxy_count"] == 2
    assert rec_stats["preserved_proxy_count"] == 3
    remaining_handles = {str(p.dxf.handle) for p in doc_loaded.modelspace().query("ACAD_PROXY_ENTITY")}
    assert "9FA3" in remaining_handles

    # Explicit remove_all_proxies=True cleans all remaining proxies when requested
    reconstruct_tianzheng_entities_in_doc(doc_loaded, remove_proxies=True, remove_all_proxies=True)
    assert sum(1 for _ in doc_loaded.modelspace().query("ACAD_PROXY_ENTITY")) == 0


def test_dehardcoded_custom_3story_model_deterministic_save_mtext_and_empty_set_audit(tmp_path: Path) -> None:
    """Verify P1-1: zero hardcoded strings on custom 3-story 3.6m DN50/DN25/DN20 model, deterministic atomic save, MTEXT scan, and EMPTY_DRAWING_SET."""
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="北侧",
            room_range="101～301",
            side="north",
            bay_index=0,
            x_mm=5000.0,
            y_mm=13000.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2, 3),
            heat_load_w=4500,
            flow_kg_h=160,
            total_room_sections=30,
            sections_by_floor={"1F": 10, "2F": 10, "3F": 10},
            diameters_by_segment={"3F_to_2F": "DN25", "2F_to_1F": "DN25"},
            loop_dp_kpa=14.2,
            balancing_dp_pa=0,
            balancing_valve_dn="DN25",
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧",
            room_range="102～302",
            side="south",
            bay_index=1,
            x_mm=11000.0,
            y_mm=800.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2, 3),
            heat_load_w=4500,
            flow_kg_h=160,
            total_room_sections=30,
            sections_by_floor={"1F": 10, "2F": 10, "3F": 10},
            diameters_by_segment={"3F_to_2F": "DN25", "2F_to_1F": "DN25"},
            loop_dp_kpa=14.0,
            balancing_dp_pa=200,
            balancing_valve_dn="DN25",
        ),
    ]
    radiators: list[RadiatorGroupNode] = []
    segs: list[PipeSegmentEdge] = [
        PipeSegmentEdge("g1", "supply_main", "DN50", (0.0, 7000.0, 10200.0), (5000.0, 7000.0, 10200.0), 5.0, 320, from_node="THERMAL_ENTRANCE", to_node="S0"),
        PipeSegmentEdge("g2", "supply_main", "DN32", (5000.0, 7000.0, 10200.0), (11000.0, 7000.0, 10200.0), 6.0, 160, from_node="S0", to_node="S1"),
        PipeSegmentEdge("h1", "return_main", "DN32", (5000.0, 6500.0, -500.0), (11000.0, 6500.0, -500.0), 6.0, 160, from_node="R0", to_node="R1"),
        PipeSegmentEdge("h2", "return_main", "DN50", (11000.0, 6500.0, -500.0), (14000.0, 6500.0, -500.0), 3.0, 320, from_node="R1", to_node="TURN"),
        PipeSegmentEdge("Z2", "total_return_main", "DN50", (14000.0, 6000.0, -700.0), (0.0, 6000.0, -700.0), 24.5, 320, from_node="TURN", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN25", (4850.0, 13000.0, 10200.0), (4850.0, 13000.0, 200.0), 10.0, 160, from_node="S0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN25", (5150.0, 13000.0, 8000.0), (5150.0, 13000.0, -500.0), 8.5, 160, from_node="L1_R", to_node="R0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN25", (10850.0, 800.0, 10200.0), (10850.0, 800.0, 200.0), 10.0, 160, from_node="S1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN25", (11150.0, 800.0, 8000.0), (11150.0, 800.0, -500.0), 8.5, 160, from_node="L2_R", to_node="R1"),
    ]
    for fl in (1, 2, 3):
        z_m = (fl - 1) * 3.6
        r1 = RadiatorGroupNode(f"RAD-{fl}01", fl, f"{fl}01", "诊室", "L1", "GGZ2-600", 10, (10,), 6400.0, 13000.0, z_m, branch_dn="DN20")
        r2 = RadiatorGroupNode(f"RAD-{fl}02", fl, f"{fl}02", "诊室", "L2", "GGZ2-600", 10, (10,), 9600.0, 800.0, z_m, branch_dn="DN20")
        rc = RadiatorGroupNode(f"RAD-C{fl}", fl, f"C{fl}", "走廊", "L1", "GGZ2-600", 10, (10,), 6400.0, 8200.0, z_m, is_corridor=True, branch_dn="DN20")
        for rad in (r1, r2, rc):
            radiators.append(rad)
            segs.append(PipeSegmentEdge(f"BS-{rad.node_id}", "branch_supply", "DN20", (0, 0, 0), (1, 1, 0), 1.2, 40, from_node=f"{rad.riser_id}_S", to_node=rad.node_id))
            segs.append(PipeSegmentEdge(f"BR-{rad.node_id}", "branch_return", "DN20", (1, 1, 0), (0, 0, 0), 1.2, 40, from_node=rad.node_id, to_node=f"{rad.riser_id}_R"))

    floor_cfg = {
        "sheet_outer_bounds_mm": [-12000.0, -9000.0, 28000.0, 24000.0],
        "building_origin_mm": [0.0, 0.0],
        "building_length_mm": 16000.0,
        "building_width_mm": 14000.0,
        "x_axes_mm": [0.0, 8000.0, 16000.0],
        "x_axis_labels": ["1", "2", "3"],
        "y_axes_mm": [0.0, 5800.0, 8200.0, 14000.0],
        "y_axis_labels": ["A", "B", "C", "D"],
    }
    custom_model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="三层社区医院",
        organization="测试院",
        advisors="李工",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": 80.0,
            "return_temp_c": 60.0,
            "total_radiator_sections": 90,
            "total_radiator_groups": 9,
            "radiator_code": "GGZ2-600",
            "radiator_model_short": "钢制二柱600型",
            "design_flow_kg_h": 320,
            "total_heat_load_kw": 7.4,
            "most_unfavorable_dp_kpa": 14.2,
        },
        building_grid={"building_length_mm": 16000.0, "building_width_mm": 14000.0, "floors": {"1F": floor_cfg, "2F": floor_cfg, "3F": floor_cfg}},
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[
            SpecialtyDeviceNode("ET-1", "expansion_tank", "圆形膨胀水箱", "V=0.45m³", 1, 3, (-2000.0, 9000.0, 12500.0)),
            SpecialtyDeviceNode("PMP-1", "circulating_pump", "卧式循环水泵", "Q=11.5m³/h, H=9.0m", 2, 1, (-1800.0, 6000.0, -600.0)),
            SpecialtyDeviceNode("ENT-1", "thermal_entrance", "医院热力入口", "热量表DN40+压差阀DN40", 1, 1, (-2200.0, 7000.0, -500.0)),
        ],
        schedule_entries=[ScheduleEntry(1, "设备", "钢制散热器", "GGZ2-600", "片", "90", "明装")],
        design_notes=["1. 三层医院供暖说明。"],
    )

    # Empty drawing set must fail with EMPTY_DRAWING_SET
    empty_rep = audit_hvac_drawing_set(custom_model, {})
    assert empty_rep["overall_passed"] is False
    assert any(i["code"] == "EMPTY_DRAWING_SET" for i in empty_rep["issues"])

    base_dxf = tmp_path / "hosp_base.dxf"
    bdoc = ezdxf.new("R2010")
    bdoc.layers.add("WALL")
    bmsp = bdoc.modelspace()
    bmsp.add_lwpolyline([(0, 0), (16000, 0), (16000, 14000), (0, 14000)], close=True, dxfattribs={"layer": "WALL"})
    for k in range(22):
        bmsp.add_line((k * 700.0, 0.0), (k * 700.0, 14000.0), dxfattribs={"layer": "WALL"})
    bdoc.saveas(base_dxf)

    p1 = tmp_path / "p1.dxf"
    p2 = tmp_path / "p2.dxf"
    p3 = tmp_path / "p3.dxf"
    ax1 = tmp_path / "ax1.dxf"
    ax2 = tmp_path / "ax2.dxf"
    sc1 = tmp_path / "sc1.dxf"
    generate_hvac_floor_plan_sheet(custom_model, base_dxf, p1, plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="首层平面")
    generate_hvac_floor_plan_sheet(custom_model, base_dxf, p2, plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="标准层平面")
    generate_hvac_floor_plan_sheet(custom_model, base_dxf, p3, plan_mode="top_5f", drawing_no="暖施-03", sheet_title="三层平面")
    generate_hvac_axonometric_sheet(custom_model, ax1)
    generate_hvac_axonometric_sheet(custom_model, ax2)
    generate_hvac_notes_and_schedule_sheet(custom_model, sc1)

    # Deterministic byte-identical DXF generation
    assert ax1.read_bytes() == ax2.read_bytes()

    all_texts = "\n".join(
        str(e.dxf.text)
        for p in (p1, p2, p3, ax1, sc1)
        for e in ezdxf.readfile(p).modelspace()
        if e.dxftype() == "TEXT"
    )
    for expected_tok in ("0.45m³", "Q=11.5m³/h", "DN50", "Z2", "L=24.5m", "L1～L2", "廊10片", "3F +7.200", "屋面 +10.800", "引上至三层"):
        assert expected_tok in all_texts, f"Missing dynamic token: {expected_tok}"
    for stale_hardcoded in ("0.15m³", "Q=6.3m³/h", "DN65", "57.6m", "L1～L16", "廊6片", "5F +13.200"):
        assert stale_hardcoded not in all_texts, f"Found stale hardcoded token: {stale_hardcoded}"

    # Full set audit uses dynamic DN50/DN32/DN25/DN20 (no hardcoded DN15 requirement!)
    full_rep = audit_hvac_drawing_set(
        custom_model,
        {"plan_1f": p1, "plan_2_4f": p2, "plan_5f": p3, "axonometric": ax1, "notes_schedule": sc1},
    )
    assert full_rep["overall_passed"] is True, full_rep["issues"]

    # Verify MTEXT scanning in `_collect_doc_texts` / `audit_single_hvac_dxf`
    mtext_dxf = tmp_path / "mtext_only_riser.dxf"
    mdoc = ezdxf.readfile(sc1)
    mmsp = mdoc.modelspace()
    mt = mmsp.add_mtext("{\\fSimSun;补充立管 L99 与 DN80 干管说明}", dxfattribs={"layer": "HVAC-TEXT", "style": "HVAC_TEXT", "char_height": 2.5})
    mt.set_location((60.0, 80.0))
    mdoc.saveas(mtext_dxf)
    m_rep = audit_single_hvac_dxf(mtext_dxf, expected_riser_ids=("L1", "L2", "L99"), expected_pipe_dns=("DN80",))
    assert m_rep["passed"] is True


def test_sync_script_img_check_drift_and_10_skill_routing_eval(tmp_path: Path) -> None:
    """Verify P0-9, P1-10 & P2-6: `<img src>` check, `--check` drift detection, S17 routing, and out-of-tree fallback."""
    spec = importlib.util.spec_from_file_location("sync_agent_skills", REPO_ROOT / "scripts" / "sync_agent_skills.py")
    assert spec and spec.loader
    sync_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync_mod)

    # 1. `verify_no_broken_markdown_links` detects broken `<img src="...">`
    md_dir = tmp_path / "doc_chk"
    md_dir.mkdir()
    (md_dir / "ok.png").write_bytes(b"png")
    (md_dir / "page.md").write_text(
        'Valid <img src="ok.png" alt="ok"/> and broken <img width="100%" src="missing_pic.png"/>\n',
        encoding="utf-8",
    )
    broken = sync_mod.verify_no_broken_markdown_links(md_dir)
    assert len(broken) == 1 and "missing_pic.png" in broken[0]

    # 2. `check_in_repo_bundles_drift` detects missing/stale files on a synthetic repo layout
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "agents").mkdir(parents=True)
    (fake_repo / "references").mkdir(parents=True)
    (fake_repo / "companion-skills" / "cad-hvac-heating" / "agents").mkdir(parents=True)
    (fake_repo / "examples").mkdir(parents=True)
    (fake_repo / "runtime" / "cad-2d-skill" / "knowledge").mkdir(parents=True)
    (fake_repo / "runtime" / "cad-2d-skill" / "templates").mkdir(parents=True)
    (fake_repo / "assets" / "showcase").mkdir(parents=True)
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "SKILL.md").write_text("# Router\n", encoding="utf-8")
    (fake_repo / "agents" / "openai.yaml").write_text("interface: {}\n", encoding="utf-8")
    (fake_repo / "companion-skills" / "cad-hvac-heating" / "SKILL.md").write_text("# HVAC\n", encoding="utf-8")
    (fake_repo / "companion-skills" / "cad-hvac-heating" / "agents" / "openai.yaml").write_text("interface: {}\n", encoding="utf-8")
    (fake_repo / "runtime" / "cad-2d-skill" / "templates" / "t.dxf").write_text("0\nEOF\n", encoding="utf-8")
    (fake_repo / "assets" / "showcase" / "pic.png").write_bytes(b"123")

    drifts_before = sync_mod.check_in_repo_bundles_drift(fake_repo)
    assert any("templates/t.dxf" in d for d in drifts_before)
    assert any("assets/showcase/pic.png" in d for d in drifts_before)
    assert any("docs_bundle/agents/openai.yaml" in d for d in drifts_before)

    # 3. 10-skill routing evaluation with S17_hvac_tianzheng & out-of-tree fallback
    eval_rep = run_skill_routing_evaluation(REPO_ROOT)
    assert eval_rep["status"] == "passed"
    assert eval_rep["skill_count"] == 10
    assert eval_rep["scenario_count"] >= 20
    s17 = next(s for s in eval_rep["scenarios"] if s["id"] == "S17_hvac_tianzheng")
    assert s17["top2_predicted_skills"][0] == "cad-hvac-heating"
    assert s17["toolchain_covered_in_domain"] is True

    # Out-of-tree fallback: passing a directory without top-level SKILL.md but with runtime/.../docs_bundle
    detached_root = tmp_path / "detached"
    bundled_dir = detached_root / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets" / "docs_bundle"
    (bundled_dir / "companion-skills").mkdir(parents=True)
    (bundled_dir / "SKILL.md").write_text("---\nname: cad-operations\ndescription: router\n---\n", encoding="utf-8")
    assert _find_repo_root(detached_root) == bundled_dir.resolve()


def test_hvac_cli_subcommands_omml_math_and_blocks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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
