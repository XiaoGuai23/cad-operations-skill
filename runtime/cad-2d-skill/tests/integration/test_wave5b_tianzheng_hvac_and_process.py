"""Wave 5B end-to-end integration tests for WP-5B (Round 4 P1-#6, P1-#7, P1-#8, P1-#9 & P2-#4).

Covers:
1. Block-internal Tianzheng `ACAD_PROXY_ENTITY` reconstruction (`STD_FLOOR_BLK` via `INSERT`, skipping `*D*`),
   real wall thickness (`80..500 mm` + `240 mm` fallback), watertight L-corner intersection mitering & end-cap
   closure, rectangular `w x h` (`LWPOLYLINE`) & circular (`CIRCLE`) columns, curved `TDbArcStair` (`ARC` +
   radial treads), and Chinese room names (`UTF-16LE`, `GB18030`, `UTF-8`), preserved end-to-end through
   `generate_hvac_floor_plan_sheet` and `audit_single_hvac_dxf(..., require_arch_layers=True)`.
2. `audit_single_hvac_dxf` single-file `MISSING_RISER_CALLOUTS` detection without explicit `model` or
   `expected_riser_ids` (variable-order dead-code fix + `HVAC-RISER-*` / `H-RISER*` station inference +
   radiator-and-pipe plan missing-riser fallback).
3. `/api/v1/hvac/generate` collision-free adaptive room IDs (`>= 10` and `>= 100` risers), dynamic N-story
   cumulative riser hydraulic sizing (`12F`, `18F`), `DN15..DN150` main pipe sizing (`v <= 1.2 m/s`,
   `R_m <= 70 Pa/m`), floor-plan radiator port connections without fin-cutting, and `同程式` / `异程式`
   consistency across notes, `Z1`, and `audit_single_hvac_dxf`.
4. `process/journal.py` exact `<stem>.journal.json` discovery in multi-DXF directories + safe single-DXF
   fallback + `write_json_atomic`, and `process/checks.py` `LWPOLYLINE` / `POLYLINE` wire crossings +
   exact rotated `TEXT` / multi-line `MTEXT` 2D OBB overlap detection.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import struct

import ezdxf
from ezdxf.entities import DXFClass
from fastapi.testclient import TestClient

from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
    audit_single_hvac_dxf,
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
)
from cad_skill_core.hvac.drafter import select_hvac_pipe_diameter
from cad_skill_core.hvac.tianzheng_proxy import (
    inspect_and_decode_tianzheng,
    reconstruct_tianzheng_proxies,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.process.checks import build_check_markers
from cad_skill_core.process.journal import (
    JOURNAL_SCHEMA,
    build_process_journal,
    discover_process_journal,
    find_task_process_files,
    load_task_process,
    write_json_atomic,
)


def _make_proxy_dxf_entity(
    handle_hex: str,
    owner_handle: str,
    layer: str,
    cid: int,
    payload: bytes,
) -> str:
    hex_s = payload.hex().upper()
    bit_len = len(payload) * 8
    return "\n".join(
        [
            "0",
            "ACAD_PROXY_ENTITY",
            "5",
            handle_hex,
            "330",
            owner_handle,
            "100",
            "AcDbEntity",
            "8",
            layer,
            "100",
            "AcDbProxyEntity",
            "90",
            "498",
            "91",
            str(cid),
            "92",
            "8",
            "310",
            "0800000000000000",
            "93",
            str(bit_len),
            "310",
            hex_s,
        ]
    )


def _inject_proxies_into_block(dxf_path: Path, block_name: str, proxy_blocks: list[str]) -> None:
    txt = dxf_path.read_text(encoding="utf-8")
    marker = f"AcDbBlockBegin\n  2\n{block_name}\n"
    idx = txt.index(marker)
    endblk_idx = txt.index("  0\nENDBLK\n", idx)
    injected = "\n".join(proxy_blocks) + "\n"
    dxf_path.write_text(txt[:endblk_idx] + injected + txt[endblk_idx:], encoding="utf-8")


def _register_tianzheng_classes(doc: ezdxf.document.Drawing) -> dict[str, int]:
    doc.classes.add_required_classes("AC1024")
    spec_list = [
        ("TCH_WALL", "TDbWall"),
        ("TCH_COLUMN", "TDbColumn"),
        ("TCH_ARCSTAIR", "TDbArcStair"),
        ("TCH_ROOM", "TDbRoom"),
        ("TCH_SPACE", "TDbSpace"),
        ("TCH_MTEXT", "TDbMText"),
        ("TCH_DIMENSION2", "TDbDimension2"),
    ]
    out: dict[str, int] = {}
    for dxf_name, cpp_name in spec_list:
        cls_ent = DXFClass.new(dxfattribs={"name": dxf_name, "cpp_class_name": cpp_name, "app_name": "TArch"})
        doc.classes.register(cls_ent)
    names = [str(c.dxf.name) for c in doc.classes]
    for dxf_name, _ in spec_list:
        out[dxf_name] = 500 + names.index(dxf_name)
    return out


def _build_two_riser_model(*, reverse_return: bool = True) -> HeatingNetworkModel:
    """Build a compact 2-riser model where L1 is LEFT of its radiator and L2 is RIGHT of its radiator."""
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="北侧左立管",
            room_range="101～201",
            side="north",
            bay_index=0,
            x_mm=2200.0,
            y_mm=7200.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=3200,
            flow_kg_h=110,
            total_room_sections=36,
            sections_by_floor={"1F": 18, "2F": 18},
            diameters_by_segment={"2F_to_1F": "DN20", "1F_to_main": "DN25"},
            loop_dp_kpa=15.0,
            balancing_dp_pa=0,
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧右立管",
            room_range="102～202",
            side="south",
            bay_index=1,
            x_mm=10600.0,
            y_mm=900.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=3200,
            flow_kg_h=110,
            total_room_sections=36,
            sections_by_floor={"1F": 18, "2F": 18},
            diameters_by_segment={"2F_to_1F": "DN20", "1F_to_main": "DN25"},
            loop_dp_kpa=14.6,
            balancing_dp_pa=400,
        ),
    ]
    # L1 at x=2200 is LEFT of RAD-101 (x=3600); L2 at x=10600 is RIGHT of RAD-102 (x=8800)!
    radiators = [
        RadiatorGroupNode("RAD-101", 1, "101", "卧室", "L1", "TZ4-6-5", 18, (18,), 3600.0, 7200.0, 0.0),
        RadiatorGroupNode("RAD-201", 2, "201", "卧室", "L1", "TZ4-6-5", 18, (18,), 3600.0, 7200.0, 3.3),
        RadiatorGroupNode("RAD-102", 1, "102", "客厅", "L2", "TZ4-6-5", 18, (18,), 8800.0, 900.0, 0.0),
        RadiatorGroupNode("RAD-202", 2, "202", "客厅", "L2", "TZ4-6-5", 18, (18,), 8800.0, 900.0, 3.3),
    ]
    segs = [
        PipeSegmentEdge("g1", "supply_main", "DN32", (0.0, 4000.0, 6200.0), (2200.0, 4000.0, 6200.0), 2.2, 220, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN25", (2200.0, 4000.0, 6200.0), (10600.0, 4000.0, 6200.0), 8.4, 110, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h1", "return_main", "DN25", (2200.0, 3800.0, -500.0), (10600.0, 3800.0, -500.0), 8.4, 110, from_node="MR0", to_node="MR1"),
        PipeSegmentEdge("h2", "return_main", "DN32", (10600.0, 3800.0, -500.0), (11800.0, 3800.0, -500.0), 1.2, 220, from_node="MR1", to_node="TURN"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN25", (2050.0, 7200.0, 6200.0), (2050.0, 7200.0, 200.0), 6.0, 110, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN25", (2350.0, 7200.0, 4000.0), (2350.0, 7200.0, -500.0), 4.5, 110, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN25", (10450.0, 900.0, 6200.0), (10450.0, 900.0, 200.0), 6.0, 110, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN25", (10750.0, 900.0, 4000.0), (10750.0, 900.0, -500.0), 4.5, 110, from_node="L2_R", to_node="MR1"),
    ]
    if reverse_return:
        segs.append(
            PipeSegmentEdge("Z1", "total_return_main", "DN32", (11800.0, 3500.0, -650.0), (0.0, 3500.0, -650.0), 11.8, 220, from_node="TURN", to_node="THERMAL_ENTRANCE")
        )
    for rad in radiators:
        rx = 2200.0 if rad.riser_id == "L1" else 10600.0
        ry = 7200.0 if rad.riser_id == "L1" else 900.0
        z_mm = round(rad.z_floor_m * 1000.0, 1)
        segs.append(
            PipeSegmentEdge(
                f"BS-{rad.node_id}",
                "branch_supply",
                "DN15",
                (rx - 150.0, ry, z_mm + 850.0),
                (rad.x_mm, rad.y_mm, z_mm + 850.0),
                1.6,
                55,
                from_node=f"{rad.riser_id}_S",
                to_node=rad.node_id,
            )
        )
        segs.append(
            PipeSegmentEdge(
                f"BR-{rad.node_id}",
                "branch_return",
                "DN15",
                (rad.x_mm, rad.y_mm, z_mm + 150.0),
                (rx + 150.0, ry, z_mm + 150.0),
                1.6,
                55,
                from_node=rad.node_id,
                to_node=f"{rad.riser_id}_R",
            )
        )

    return HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="Wave5B测试住宅",
        organization="测试设计院",
        advisors="",
        design_standard="GB 50736-2012",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "outdoor_temp_c": -5.0,
            "heated_area_m2": 220.0,
            "total_heat_load_kw": 6.4,
            "design_flow_kg_h": 220,
            "most_unfavorable_dp_kpa": 15.0,
            "total_radiator_sections": 72,
            "total_radiator_groups": 4,
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5铸铁散热器",
            "return_arrangement": "reverse" if reverse_return else "direct",
        },
        building_grid={
            "building_length_mm": 12000.0,
            "building_width_mm": 8000.0,
            "floors": {
                "1F": {
                    "sheet_outer_bounds_mm": [-6000.0, -5000.0, 18000.0, 14000.0],
                    "building_origin_mm": [0.0, 0.0],
                    "x_axes_mm": [0.0, 6000.0, 12000.0],
                    "x_axis_labels": ["1", "2", "3"],
                    "y_axes_mm": [0.0, 4000.0, 8000.0],
                    "y_axis_labels": ["A", "B", "C"],
                }
            },
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[SpecialtyDeviceNode("D1", "expansion_tank", "膨胀水箱", "0.2m³", 1, 2, (-800.0, 4000.0, 7000.0))],
        schedule_entries=[ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "72", "窗下明装")],
        design_notes=[
            f"1. 本工程采用机械循环上供下回{'同程式' if reverse_return else '异程式'}双管热水供暖系统。"
        ],
        discrepancy_notes=[],
    )


def test_p1_6_block_internal_tianzheng_proxy_wall_column_arc_stair_room_and_l_corner(tmp_path: Path) -> None:
    """Verify block-internal Tianzheng proxy reconstruction (`STD_FLOOR_BLK` via `INSERT`, skipping `*D*`),
    real wall thicknesses (`300 mm`, `240 mm`, `200 mm`), watertight L-corner closure, rectangular/circular
    columns, curved arc stair, UTF-16LE/GB18030/UTF-8 Chinese rooms, and end-to-end `drafter` + `auditor`.
    """
    doc = ezdxf.new("R2010")
    cids = _register_tianzheng_classes(doc)
    for lyr in ("A-WALL", "A-COLS", "A-STAIR", "A-ROOM", "A-TEXT"):
        if lyr not in doc.layers:
            doc.layers.add(lyr)

    std_blk = doc.blocks.new(name="STD_FLOOR_BLK")
    # Small non-proxy grid anchor inside block so container bounds cover building coordinates cleanly
    std_blk.add_line((-500.0, -500.0), (13000.0, 9000.0), dxfattribs={"layer": "0"})
    std_owner = str(std_blk.block_record.dxf.handle)

    anon_dim_blk = doc.blocks.new(name="*D1")
    anon_owner = str(anon_dim_blk.block_record.dxf.handle)

    msp = doc.modelspace()
    msp.add_blockref("STD_FLOOR_BLK", (0.0, 0.0))

    raw_dxf = tmp_path / "block_tianzheng_raw.dxf"
    doc.saveas(raw_dxf)
    # Re-read saved class IDs so DXF class table positions match exact serialized order
    saved_names = [str(c.dxf.name) for c in ezdxf.readfile(raw_dxf).classes]
    cids = {k: 500 + saved_names.index(k) for k in cids}

    # 1. South horizontal wall (0, 0) -> (12000, 0) with explicit 300 mm thickness (<2d half-widths 150.0, 150.0)
    wall_south_payload = (
        b"\x00" * 52
        + bytes(b ^ 0x5B for b in struct.pack("<6d2d", 0.0, 0.0, 0.0, 12000.0, 0.0, 0.0, 150.0, 150.0))
        + b"\x00" * 24
    )
    # 2. West vertical wall forming an L-corner with small endpoint offset (20, -25) -> (20, 8000), default 240 mm fallback
    wall_west_payload = (
        b"\x00" * 52
        + bytes(b ^ 0x5B for b in struct.pack("<6d", 20.0, -25.0, 0.0, 20.0, 8000.0, 0.0))
        + b"\x00" * 24
    )
    # 3. East vertical wall (12000, 0) -> (12000, 8000) with explicit single <d thickness = 300.0 mm
    wall_east_payload = (
        b"\x00" * 52
        + bytes(b ^ 0x5B for b in struct.pack("<6dd", 12000.0, 0.0, 0.0, 12000.0, 8000.0, 0.0, 300.0))
        + b"\x00" * 24
    )
    # 4. North horizontal wall (20, 8000) -> (12000, 8000) closing all 4 corners of the perimeter
    wall_north_payload = (
        b"\x00" * 52
        + bytes(b ^ 0x5B for b in struct.pack("<6d", 20.0, 8000.0, 0.0, 12000.0, 8000.0, 0.0))
        + b"\x00" * 24
    )
    # 5. Interior partition wall via parallel <4d boundary lines 200 mm apart: x=5900 and x=6100
    wall_part_payload = (
        b"\x00" * 32
        + struct.pack("<4d4d", 5900.0, 400.0, 5900.0, 7600.0, 6100.0, 400.0, 6100.0, 7600.0)
        + b"\x00" * 24
    )
    # 6. Rectangular column 600 x 800 mm at (6000, 4000)
    col_rect_payload = b"\x00" * 24 + struct.pack("<2d2d", 6000.0, 4000.0, 600.0, 800.0) + b"\x00" * 24
    # 7. Circular column Ø600 mm at (9200, 4000)
    col_circ_payload = b"CIRC_COL" + b"\x00" * 16 + struct.pack("<2dd", 9200.0, 4000.0, 600.0) + b"\x00" * 24
    # 8. Curved arc stair TDbArcStair at (10200, 6200) with r_in=1100, r_out=2500, 0..180 deg
    arc_stair_payload = (
        b"TDbArcStair\x00"
        + b"\x00" * 20
        + struct.pack("<2d4d", 10200.0, 6200.0, 1100.0, 2500.0, 0.0, 180.0)
        + b"\x00" * 24
    )
    # 9. Room labels in UTF-16LE ("卧室"), GB18030 ("客厅"), and UTF-8 ("办公室")
    room_utf16_payload = b"\x00" * 24 + struct.pack("<2d", 3000.0, 5500.0) + "卧室".encode("utf-16le") + b"\x00\x00" + b"\x00" * 16
    room_gbk_payload = b"\x00" * 24 + struct.pack("<2d", 8500.0, 2200.0) + "客厅".encode("gb18030") + b"\x00" + b"\x00" * 16
    room_utf8_payload = b"\x00" * 24 + struct.pack("<2d", 3000.0, 2200.0) + "办公室".encode("utf-8") + b"\x00" + b"\x00" * 16

    _inject_proxies_into_block(
        raw_dxf,
        "STD_FLOOR_BLK",
        [
            _make_proxy_dxf_entity("9FB1", std_owner, "A-WALL", cids["TCH_WALL"], wall_south_payload),
            _make_proxy_dxf_entity("9FB2", std_owner, "A-WALL", cids["TCH_WALL"], wall_west_payload),
            _make_proxy_dxf_entity("9FB3", std_owner, "A-WALL", cids["TCH_WALL"], wall_east_payload),
            _make_proxy_dxf_entity("9FB4", std_owner, "A-WALL", cids["TCH_WALL"], wall_north_payload),
            _make_proxy_dxf_entity("9FB5", std_owner, "A-WALL", cids["TCH_WALL"], wall_part_payload),
            _make_proxy_dxf_entity("9FB6", std_owner, "A-COLS", cids["TCH_COLUMN"], col_rect_payload),
            _make_proxy_dxf_entity("9FB7", std_owner, "A-COLS", cids["TCH_COLUMN"], col_circ_payload),
            _make_proxy_dxf_entity("9FB8", std_owner, "A-STAIR", cids["TCH_ARCSTAIR"], arc_stair_payload),
            _make_proxy_dxf_entity("9FB9", std_owner, "A-ROOM", cids["TCH_ROOM"], room_utf16_payload),
            _make_proxy_dxf_entity("9FBA", std_owner, "A-ROOM", cids["TCH_SPACE"], room_gbk_payload),
            _make_proxy_dxf_entity("9FBB", std_owner, "A-TEXT", cids["TCH_MTEXT"], room_utf8_payload),
        ],
    )
    # Also inject a proxy into anonymous dimension block `*D1` -> must NOT be touched!
    _inject_proxies_into_block(
        raw_dxf,
        "*D1",
        [_make_proxy_dxf_entity("9FBC", anon_owner, "A-WALL", cids["TCH_WALL"], wall_south_payload)],
    )

    loaded_doc = ezdxf.readfile(raw_dxf)
    assert len(list(loaded_doc.modelspace().query("ACAD_PROXY_ENTITY"))) == 0
    assert len(list(loaded_doc.blocks.get("STD_FLOOR_BLK").query("ACAD_PROXY_ENTITY"))) == 11
    assert len(list(loaded_doc.blocks.get("*D1").query("ACAD_PROXY_ENTITY"))) == 1

    diag = inspect_and_decode_tianzheng(loaded_doc)
    assert len(diag["walls"]) == 5
    assert all(w.block_name == "STD_FLOOR_BLK" for w in diag["walls"])
    half_thks = sorted(w.half_thickness_mm for w in diag["walls"])
    # 200mm (half=100), two 240mm fallbacks (half=120), two 300mm walls (half=150)
    assert half_thks == [100.0, 120.0, 120.0, 150.0, 150.0]

    rec_stats = reconstruct_tianzheng_proxies(loaded_doc, remove_proxies=True)
    assert rec_stats["walls_reconstructed"] == 5
    assert rec_stats["columns_reconstructed"] == 2
    assert rec_stats["stairs_reconstructed"] == 1
    assert rec_stats["texts_reconstructed"] == 3
    assert rec_stats["blocks_reconstructed"] == ["STD_FLOOR_BLK"]
    assert rec_stats["removed_proxy_count"] == 11

    blk_after = loaded_doc.blocks.get("STD_FLOOR_BLK")
    assert len(list(blk_after.query("ACAD_PROXY_ENTITY"))) == 0
    # Anonymous dimension block `*D1` was strictly skipped
    assert len(list(loaded_doc.blocks.get("*D1").query("ACAD_PROXY_ENTITY"))) == 1

    # Verify L-corner mitered closure at south-west corner (snapped center ~(10, -12.5) or (20, 0)):
    # Outer south line and outer west line MUST share an exact vertex (distance < 1e-2 mm), zero corner gap!
    wall_lines = [e for e in blk_after if e.dxftype() == "LINE" and e.dxf.layer == "ARCH-WALL"]
    assert len(wall_lines) >= 12  # 5 wall pairs (10 lines) + 2 end caps on interior partition wall
    endpoints = [(float(e.dxf.start.x), float(e.dxf.start.y)) for e in wall_lines] + [
        (float(e.dxf.end.x), float(e.dxf.end.y)) for e in wall_lines
    ]
    # Every perimeter corner endpoint must meet at least one orthogonal wall line endpoint within 1e-2 mm
    horiz_wall_lines = [
        e for e in wall_lines if abs(float(e.dxf.start.y) - float(e.dxf.end.y)) < 1e-3 and abs(float(e.dxf.start.x) - float(e.dxf.end.x)) > 1000.0
    ]
    vert_wall_lines = [
        e for e in wall_lines if abs(float(e.dxf.start.x) - float(e.dxf.end.x)) < 1e-3 and abs(float(e.dxf.start.y) - float(e.dxf.end.y)) > 1000.0
    ]
    assert len(horiz_wall_lines) == 4
    assert len(vert_wall_lines) >= 4
    for hl in horiz_wall_lines:
        for hx, hy in ((float(hl.dxf.start.x), float(hl.dxf.start.y)), (float(hl.dxf.end.x), float(hl.dxf.end.y))):
            min_corner_gap = min(
                min(
                    math.hypot(hx - float(vl.dxf.start.x), hy - float(vl.dxf.start.y)),
                    math.hypot(hx - float(vl.dxf.end.x), hy - float(vl.dxf.end.y)),
                )
                for vl in vert_wall_lines
            )
            assert min_corner_gap < 1e-2, f"L-corner gap {min_corner_gap} mm at ({hx}, {hy})"

    # Verify columns: 1 rectangular 600x800 LWPOLYLINE + 1 circular Ø600 (R=300) CIRCLE on ARCH-COLUMN
    col_polys = [e for e in blk_after if e.dxftype() == "LWPOLYLINE" and e.dxf.layer == "ARCH-COLUMN"]
    col_circs = [e for e in blk_after if e.dxftype() == "CIRCLE" and e.dxf.layer == "ARCH-COLUMN"]
    assert len(col_polys) == 1 and bool(col_polys[0].closed)
    c_xs = [float(p[0]) for p in col_polys[0].get_points("xy")]
    c_ys = [float(p[1]) for p in col_polys[0].get_points("xy")]
    assert abs((max(c_xs) - min(c_xs)) - 600.0) < 1e-2
    assert abs((max(c_ys) - min(c_ys)) - 800.0) < 1e-2
    assert len(col_circs) == 1 and abs(float(col_circs[0].dxf.radius) - 300.0) < 1e-2

    # Verify curved arc stair: real ARC entities on ARCH-STAIR (not flattened into a rectangular box)
    stair_arcs = [e for e in blk_after if e.dxftype() == "ARC" and e.dxf.layer == "ARCH-STAIR"]
    stair_lines = [e for e in blk_after if e.dxftype() == "LINE" and e.dxf.layer == "ARCH-STAIR"]
    assert len(stair_arcs) >= 2
    assert sorted(round(float(a.dxf.radius), 1) for a in stair_arcs[:2]) == [1100.0, 2500.0]
    assert len(stair_lines) >= 6

    # Verify UTF-16LE, GB18030, and UTF-8 Chinese room names inside block
    blk_texts = {str(e.dxf.text).strip() for e in blk_after if e.dxftype() == "TEXT" and e.dxf.layer == "ARCH-TEXT"}
    assert {"卧室", "客厅", "办公室"}.issubset(blk_texts)

    # End-to-end: pass raw_dxf (with proxies ONLY inside STD_FLOOR_BLK!) directly into generate_hvac_floor_plan_sheet
    model = _build_two_riser_model(reverse_return=True)
    out_plan = tmp_path / "plan_from_block_proxy_base.dxf"
    plan_meta = generate_hvac_floor_plan_sheet(
        model,
        raw_dxf,
        out_plan,
        plan_mode="ground_1f",
        drawing_no="暖施-01",
        sheet_title="首层供暖平面图",
    )
    assert plan_meta["radiator_stations"] == 2
    plan_doc = ezdxf.readfile(out_plan)
    assert len(list(plan_doc.modelspace().query("INSERT"))) >= 1
    assert len(list(plan_doc.blocks.get("STD_FLOOR_BLK").query("ACAD_PROXY_ENTITY"))) == 0

    audit_rep = audit_single_hvac_dxf(out_plan, require_arch_layers=True)
    assert audit_rep["passed"] is True, audit_rep["issues"]
    assert audit_rep["geometry_counts"]["radiators"] >= 2
    assert len([e for e in plan_doc.blocks.get("STD_FLOOR_BLK") if e.dxf.layer == "ARCH-WALL"]) >= 12


def test_p1_7_single_dxf_auditor_catches_missing_riser_callouts_without_explicit_ids(tmp_path: Path) -> None:
    """Verify `audit_single_hvac_dxf(dxf_path)` (with NO `model` and NO `expected_riser_ids`) detects
    missing `L1..Ln` riser callouts instead of skipping the check due to variable-order dead code.
    """
    base_dxf = tmp_path / "simple_base.dxf"
    bdoc = ezdxf.new("R2010")
    bdoc.layers.add("WALL")
    bmsp = bdoc.modelspace()
    for k in range(12):
        bmsp.add_line((k * 1000.0, 0.0), (k * 1000.0, 8000.0), dxfattribs={"layer": "WALL"})
    bdoc.saveas(base_dxf)

    model = _build_two_riser_model(reverse_return=True)
    plan_ok = tmp_path / "plan_ok.dxf"
    axon_ok = tmp_path / "axon_ok.dxf"
    generate_hvac_floor_plan_sheet(
        model,
        base_dxf,
        plan_ok,
        plan_mode="ground_1f",
        drawing_no="暖施-01",
        sheet_title="首层供暖平面图",
    )
    generate_hvac_axonometric_sheet(model, axon_ok)

    # 1. Valid floor plan and axonometric pass single-DXF audit WITHOUT explicit expected_riser_ids
    assert audit_single_hvac_dxf(plan_ok)["passed"] is True
    assert audit_single_hvac_dxf(axon_ok)["passed"] is True

    # 2. Strip `L1` / `L2` callouts from floor plan while keeping `HVAC-RISER-SUPP`/`RETN` circles -> MUST fail!
    plan_no_labels = tmp_path / "plan_missing_riser_labels.dxf"
    pdoc = ezdxf.readfile(plan_ok)
    pmsp = pdoc.modelspace()
    for ent in list(pmsp):
        if ent.dxftype() == "TEXT" and re.search(r"\bL\d+\b", str(ent.dxf.text)):
            pmsp.delete_entity(ent)
    pdoc.saveas(plan_no_labels)

    rep_missing = audit_single_hvac_dxf(plan_no_labels)
    assert rep_missing["passed"] is False
    codes_missing = {i["code"] for i in rep_missing["issues"]}
    assert "MISSING_RISER_CALLOUTS" in codes_missing

    # 3. Also test `H-RISER` layer naming convention without `L\d+` callouts -> MUST catch `MISSING_RISER_CALLOUTS`!
    h_riser_dxf = tmp_path / "plan_h_riser_layer.dxf"
    hdoc = ezdxf.readfile(plan_no_labels)
    if "H-RISER" not in hdoc.layers:
        hdoc.layers.add("H-RISER")
    for ent in hdoc.modelspace():
        if ent.dxftype() == "CIRCLE" and ent.dxf.layer in {"HVAC-RISER-SUPP", "HVAC-RISER-RETN"}:
            ent.dxf.layer = "H-RISER"
    hdoc.saveas(h_riser_dxf)
    rep_h_riser = audit_single_hvac_dxf(h_riser_dxf)
    assert rep_h_riser["passed"] is False
    assert any(i["code"] == "MISSING_RISER_CALLOUTS" for i in rep_h_riser["issues"])

    # 4. Floor plan with radiators + supply/return pipes where BOTH riser circles AND `L\d+` texts were omitted
    plan_no_risers_at_all = tmp_path / "plan_zero_risers_and_labels.dxf"
    zdoc = ezdxf.readfile(plan_no_labels)
    zmsp = zdoc.modelspace()
    for ent in list(zmsp):
        if ent.dxf.layer in {"HVAC-RISER-SUPP", "HVAC-RISER-RETN"}:
            zmsp.delete_entity(ent)
    zdoc.saveas(plan_no_risers_at_all)

    rep_zero = audit_single_hvac_dxf(plan_no_risers_at_all)
    assert rep_zero["passed"] is False
    zero_codes = {i["code"] for i in rep_zero["issues"]}
    assert "MISSING_RISER_CALLOUTS" in zero_codes
    assert "MISSING_HVAC_GEOMETRY_ENTITIES" in zero_codes


def test_p1_8_multi_story_hydraulics_unique_room_ids_dn65_velocity_branch_ports_and_return_arrangement(
    tmp_path: Path,
) -> None:
    """Verify `/api/v1/hvac/generate` on 12F x 12 risers, 18F x 12 risers (`direct`), and 2F x 100 risers,
    plus exact radiator port branch connections on floor plans.
    """
    # Direct unit verification on GB 50736 steel pipe selector (`DN15..DN150`)
    hyd_12x12 = select_hvac_pipe_diameter(6500, is_main=True)
    assert hyd_12x12["dn"] == "DN65"
    assert hyd_12x12["velocity_m_s"] <= 1.2
    assert hyd_12x12["specific_friction_pa_m"] <= 70.0
    hyd_large = select_hvac_pipe_diameter(45000, is_main=True)
    assert hyd_large["dn"] in {"DN125", "DN150"}
    assert hyd_large["velocity_m_s"] <= 1.5

    app = create_mcp_http_app(workspace_root=tmp_path)
    client = TestClient(app)

    # 1. 12-story x 12-riser reverse-return ("同程式") high-load building
    resp_12 = client.post(
        "/api/v1/hvac/generate",
        json={
            "mode": "axonometric",
            "project_name": "十二层综合办公楼",
            "riser_count": 12,
            "floors": 12,
            "return_arrangement": "reverse",
        },
    )
    assert resp_12.status_code == 200, resp_12.text
    body_12 = resp_12.json()
    assert body_12["hvac_audit"]["passed"] is True, body_12["hvac_audit"]["issues"]
    assert body_12["topology_validation"]["valid"] is True

    # Verify zero room ID collisions (`1F` #10 -> "110", `10F` #1 -> "1001", `10F` #10 -> "1010")
    out_dir_12 = Path(body_12["dxf_path"]).parent
    model_12 = json.loads((out_dir_12 / "hvac-network-model.json").read_text(encoding="utf-8"))
    rads_12 = model_12["radiators"]
    assert len(rads_12) == 144
    room_nos_12 = body_12["room_ids"]
    assert len(room_nos_12) == 144 and len(set(room_nos_12)) == 144
    by_fl_riser = {(r["floor"], r["riser_id"]): r["room_id"] for r in rads_12}
    assert by_fl_riser[(1, "L10")] == "110"
    assert by_fl_riser[(10, "L1")] == "1001"
    assert by_fl_riser[(10, "L10")] == "1010"
    assert by_fl_riser[(12, "L12")] == "1212"

    # Verify dynamic floor-by-floor cumulative riser sizing (12F -> 1F steps up across DN15/DN20/DN25/DN32)
    l1_segs = model_12["risers"][0]["diameters_by_segment"]
    assert "12F_to_11F" in l1_segs and "2F_to_1F" in l1_segs and "1F_to_main" in l1_segs
    assert len(l1_segs) == 12
    dn_order = ["DN15", "DN20", "DN25", "DN32", "DN40", "DN50"]
    top_dn_idx = dn_order.index(l1_segs["12F_to_11F"])
    mid_dn_idx = dn_order.index(l1_segs["7F_to_6F"])
    bot_dn_idx = dn_order.index(l1_segs["2F_to_1F"])
    assert top_dn_idx < mid_dn_idx <= bot_dn_idx
    assert l1_segs["1F_to_main"] in {"DN25", "DN32"}

    # Verify main pipe selects DN65 (never capped at DN40 @ 3.5 m/s!) and keeps velocity <= 1.2 m/s
    assert body_12["entrance_supply_dn"] in {"DN65", "DN80"}
    assert body_12["max_main_velocity_m_s"] <= 1.2
    main_hyd_12 = body_12["parameters"]["main_pipe_hydraulics"]
    assert all(v["specific_friction_pa_m"] <= 70.0 for v in main_hyd_12.values())
    assert any(s["role"] == "total_return_main" and s["segment_id"] == "Z1" for s in model_12["pipe_segments"])
    assert any("同程式" in n for n in model_12["design_notes"])

    # Verify real 3D coordinates on BS-*/BR-* branch edges (not dummy (0,0,0)->(1,1,0))
    branch_segs_12 = [s for s in model_12["pipe_segments"] if s["role"] in {"branch_supply", "branch_return"}]
    assert len(branch_segs_12) == 288
    assert all(s["start_xyz_mm"] != [0.0, 0.0, 0.0] and s["end_xyz_mm"] != [1.0, 1.0, 0.0] for s in branch_segs_12)

    # 2. 18-story x 12-riser direct-return ("异程式") high-rise building
    resp_18 = client.post(
        "/api/v1/hvac/generate",
        json={
            "mode": "axonometric",
            "project_name": "十八层公寓供暖",
            "riser_count": 12,
            "floors": 18,
            "return_arrangement": "direct",
        },
    )
    assert resp_18.status_code == 200, resp_18.text
    body_18 = resp_18.json()
    assert body_18["hvac_audit"]["passed"] is True, body_18["hvac_audit"]["issues"]
    assert body_18["parameters"]["return_arrangement"] == "direct"
    assert body_18["entrance_supply_dn"] in {"DN80", "DN100"}
    assert body_18["max_main_velocity_m_s"] <= 1.2
    out_dir_18 = Path(body_18["dxf_path"]).parent
    model_18 = json.loads((out_dir_18 / "hvac-network-model.json").read_text(encoding="utf-8"))
    assert len(set(body_18["room_ids"])) == 216
    assert not any(s["role"] == "total_return_main" for s in model_18["pipe_segments"])
    assert any("异程式" in n for n in model_18["design_notes"])
    assert not any("同程式" in n for n in model_18["design_notes"])

    # Contradiction check: adding "异程式" note onto a reverse-return DXF that draws `HVAC-PIPE-RETN-TOTAL` fails audit
    contradict_dxf = tmp_path / "contradict_return.dxf"
    cdoc = ezdxf.readfile(Path(body_12["dxf_path"]))
    cdoc.modelspace().add_text("注：本系统改为异程式循环", dxfattribs={"layer": "HVAC-TEXT", "height": 3.0}).set_placement((20.0, 20.0))
    cdoc.saveas(contradict_dxf)
    contradict_rep = audit_single_hvac_dxf(contradict_dxf)
    assert contradict_rep["passed"] is False
    assert any(i["code"] == "HVAC_RETURN_ARRANGEMENT_CONTRADICTION" for i in contradict_rep["issues"])

    # 3. 100-riser x 2-floor wide building -> adaptive 3-digit room numbers ("1001".."1100", "2001".."2100")
    resp_100 = client.post(
        "/api/v1/hvac/generate",
        json={"mode": "axonometric", "project_name": "百跨厂房办公区", "riser_count": 100, "floors": 2},
    )
    assert resp_100.status_code == 200, resp_100.text
    body_100 = resp_100.json()
    rooms_100 = body_100["room_ids"]
    assert len(rooms_100) == 200 and len(set(rooms_100)) == 200
    assert "1100" in rooms_100 and "2001" in rooms_100

    # 4. Floor-plan radiator port geometry check (both riser-left L1 and riser-right L2!)
    base_dxf = tmp_path / "port_check_base.dxf"
    bdoc = ezdxf.new("R2010")
    bdoc.layers.add("WALL")
    for k in range(13):
        bdoc.modelspace().add_line((k * 1000.0, 0.0), (k * 1000.0, 8000.0), dxfattribs={"layer": "WALL"})
    bdoc.saveas(base_dxf)

    port_plan = tmp_path / "port_check_plan.dxf"
    generate_hvac_floor_plan_sheet(
        _build_two_riser_model(reverse_return=True),
        base_dxf,
        port_plan,
        plan_mode="standard_2_4f",
        drawing_no="暖施-02",
        sheet_title="标准层供暖平面图",
    )
    pdoc = ezdxf.readfile(port_plan)
    pmsp = pdoc.modelspace()

    rad_boxes: list[tuple[float, float, float, float]] = []
    for e in pmsp:
        if e.dxftype() == "LWPOLYLINE" and e.dxf.layer == "HVAC-RADIATOR" and bool(e.closed):
            pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            rad_boxes.append((min(xs), min(ys), max(xs), max(ys)))
    assert len(rad_boxes) == 2

    branch_polys = [
        [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        for e in pmsp
        if e.dxftype() == "LWPOLYLINE" and e.dxf.layer in {"HVAC-BRANCH-SUPP", "HVAC-BRANCH-RETN"}
    ]
    assert len(branch_polys) == 4  # 2 radiators x (1 supply branch + 1 return branch)

    for rx0, ry0, rx1, ry1 in rad_boxes:
        connected = 0
        for pts in branch_polys:
            touches_boundary = any(
                ((abs(ex - rx0) < 1e-2 or abs(ex - rx1) < 1e-2) and (ry0 - 1e-2 <= ey <= ry1 + 1e-2))
                or ((abs(ey - ry0) < 1e-2 or abs(ey - ry1) < 1e-2) and (rx0 - 1e-2 <= ex <= rx1 + 1e-2))
                for ex, ey in (pts[0], pts[-1])
            )
            if touches_boundary:
                connected += 1
                # Ensure no vertex or midpoint of the branch cuts through the strict interior of the radiator box!
                for p1, p2 in zip(pts, pts[1:]):
                    mx, my = 0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1])
                    strictly_inside = (rx0 + 1.0 < mx < rx1 - 1.0) and (ry0 + 1.0 < my < ry1 - 1.0)
                    assert not strictly_inside, f"Branch pipe cut across radiator interior at ({mx}, {my}) in {(rx0, ry0, rx1, ry1)}"
        assert connected == 2, f"Expected 2 branch ports (supp+retn) touching radiator {(rx0, ry0, rx1, ry1)}, got {connected}"


def test_p1_9_p2_4_journal_exact_stem_isolation_polyline_crossings_and_rotated_mtext_obb(
    tmp_path: Path,
) -> None:
    """Verify multi-DXF journal stem isolation, atomic JSON writing, `LWPOLYLINE`/`POLYLINE` wire crossings,
    and rotated `TEXT` / multi-line `MTEXT` 2D OBB overlap checks.
    """
    # --- Part A: `process/journal.py` multi-DXF stem isolation & atomic write ---
    task_dir = tmp_path / "multi_sheet_task"
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True)

    dxf_1 = out_dir / "sheet_01.dxf"
    dxf_2 = out_dir / "sheet_02.dxf"
    for idx_s, dp in enumerate((dxf_1, dxf_2), start=1):
        sdoc = ezdxf.new("R2010")
        sdoc.modelspace().add_line((0.0, 0.0), (100.0 * idx_s, 50.0))
        sdoc.saveas(dp)

    j1_payload = build_process_journal(
        dxf_1,
        [{"key": "frame", "title": "Draw sheet 01 frame", "handles": []}],
        domain="electrical",
        generator="test",
    )
    j1_path = out_dir / "sheet_01.journal.json"
    c1_path = out_dir / "sheet_01.checks.json"
    write_json_atomic(j1_payload, j1_path)
    write_json_atomic({"schema": "cad-process-checks/v1", "dxf_name": "sheet_01.dxf", "dxf_sha256": j1_payload["dxf_sha256"], "markers": []}, c1_path)
    assert not list(out_dir.glob("*.tmp"))

    # Inspecting `sheet_01.dxf` finds `sheet_01.journal.json`
    assert discover_process_journal(dxf_1, task_dir) == j1_path
    assert find_task_process_files(task_dir, dxf_1) == (j1_path, c1_path)

    # Inspecting `sheet_02.dxf` (which has NO `sheet_02.journal.json`) MUST NOT cross-read `sheet_01.journal.json`!
    assert discover_process_journal(dxf_2, task_dir) is None
    assert find_task_process_files(task_dir, dxf_2) == (None, None)
    proc_2 = load_task_process(task_dir, dxf_2)
    assert proc_2["journal"]["inferred"] is True
    assert proc_2["journal"]["dxf_name"] == "sheet_02.dxf"
    assert "stale_recorded_journal" not in proc_2["journal"]["meta"]
    assert proc_2["checks"]["dxf_name"] == "sheet_02.dxf"

    # Single-DXF directory fallback: allowed ONLY when uniquely 1 `.dxf` and 1 `.journal.json` with no `dxf_name` conflict
    single_ok_dir = tmp_path / "single_ok"
    single_ok_dir.mkdir()
    only_dxf = single_ok_dir / "only_drawing.dxf"
    ezdxf.new("R2010").saveas(only_dxf)
    legacy_j = single_ok_dir / "task_run.journal.json"
    write_json_atomic({"schema": JOURNAL_SCHEMA, "dxf_name": "only_drawing.dxf", "stages": []}, legacy_j)
    assert discover_process_journal(only_dxf, single_ok_dir) == legacy_j

    # When `dxf_name` inside the single journal conflicts with `only_drawing.dxf`, fallback is rejected!
    write_json_atomic({"schema": JOURNAL_SCHEMA, "dxf_name": "different_drawing.dxf", "stages": []}, legacy_j)
    assert discover_process_journal(only_dxf, single_ok_dir) is None

    # --- Part B: `process/checks.py` `LWPOLYLINE`/`POLYLINE` crossings & rotated `TEXT`/`MTEXT` OBB ---
    chk_dxf = tmp_path / "checks_geometry.dxf"
    cdoc = ezdxf.new("R2010")
    for lyr in ("WIRE", "ANNO"):
        cdoc.layers.add(lyr)
    cmsp = cdoc.modelspace()

    # 1) Two orthogonal `LWPOLYLINE` wires crossing at (30, 30) WITHOUT junction dot -> MUST flag!
    cmsp.add_lwpolyline([(10.0, 30.0), (50.0, 30.0)], dxfattribs={"layer": "WIRE"})
    cmsp.add_lwpolyline([(30.0, 10.0), (30.0, 50.0)], dxfattribs={"layer": "WIRE"})

    # 2) A 2D `POLYLINE` wire and a `LINE` wire crossing at (80, 30) WITHOUT junction dot -> MUST flag!
    poly2d = cmsp.add_polyline2d([(65.0, 30.0), (95.0, 30.0)], dxfattribs={"layer": "WIRE"})
    assert poly2d.dxftype() == "POLYLINE"
    cmsp.add_line((80.0, 15.0), (80.0, 45.0), dxfattribs={"layer": "WIRE"})

    # 3) Two `LWPOLYLINE` wires crossing at (130, 30) WITH a junction `CIRCLE` (r=1.2) -> MUST NOT flag!
    cmsp.add_lwpolyline([(115.0, 30.0), (145.0, 30.0)], dxfattribs={"layer": "WIRE"})
    cmsp.add_lwpolyline([(130.0, 15.0), (130.0, 45.0)], dxfattribs={"layer": "WIRE"})
    cmsp.add_circle((130.0, 30.0), radius=1.2, dxfattribs={"layer": "WIRE"})

    # 4) Two adjacent 90°-rotated vertical `TEXT` labels 6.0 mm apart in X -> ZERO false-positive overlap!
    t_v1 = cmsp.add_text("立管回路编号 L101-DN25", dxfattribs={"layer": "ANNO", "height": 2.5, "rotation": 90.0})
    t_v1.dxf.insert = (30.0, 80.0)
    t_v2 = cmsp.add_text("立管回路编号 L102-DN25", dxfattribs={"layer": "ANNO", "height": 2.5, "rotation": 90.0})
    t_v2.dxf.insert = (36.0, 80.0)

    # 5) Two truly colliding 90°-rotated vertical `TEXT` labels at X=70.0 and X=71.0 -> MUST flag `text_overlap`!
    t_bad1 = cmsp.add_text("碰撞竖排标注A-DN32", dxfattribs={"layer": "ANNO", "height": 2.5, "rotation": 90.0})
    t_bad1.dxf.insert = (70.0, 80.0)
    t_bad2 = cmsp.add_text("碰撞竖排标注B-DN32", dxfattribs={"layer": "ANNO", "height": 2.5, "rotation": 90.0})
    t_bad2.dxf.insert = (71.0, 82.0)

    # 6) Multi-line `\P` `MTEXT` (top-left at (110, 110), 3 lines tall ~ 12.6 mm down to y ~ 97.4)
    #    colliding with a `TEXT` placed on its 3rd line at (112, 99), while a side `TEXT` at (165, 108) is clear!
    mt = cmsp.add_mtext(
        "{\\fSimSun;第一行供水干管 DN65\\P第二行回水干管 DN65\\P第三行立管编号 L1～L12}",
        dxfattribs={"layer": "ANNO", "char_height": 3.0, "attachment_point": 1},
    )
    mt.set_location((110.0, 110.0))
    t_mt_hit = cmsp.add_text("与第三行重叠文字", dxfattribs={"layer": "ANNO", "height": 2.8})
    t_mt_hit.dxf.insert = (112.0, 99.0)
    t_mt_clear = cmsp.add_text("右侧安全间距文字", dxfattribs={"layer": "ANNO", "height": 2.8})
    t_mt_clear.dxf.insert = (165.0, 108.0)

    cdoc.saveas(chk_dxf)
    report = build_check_markers(chk_dxf, {"domain": "electrical"})

    crossings = [m for m in report["markers"] if m["kind"] == "crossing_without_junction"]
    cross_pts = [(round(m["point"][0], 1), round(m["point"][1], 1)) for m in crossings]
    assert (30.0, 30.0) in cross_pts
    assert (80.0, 30.0) in cross_pts
    assert (130.0, 30.0) not in cross_pts

    overlaps = [m for m in report["markers"] if m["kind"] == "text_overlap"]
    # Exactly 2 true overlaps: (1) the colliding 90° vertical pair near x~67..72, and (2) the MTEXT 3rd-line collision near x~110..155
    assert len(overlaps) == 2, [(m["box"], m["message_zh"]) for m in overlaps]
    assert not any(25.0 <= 0.5 * (m["box"][0] + m["box"][2]) <= 42.0 for m in overlaps), "False-positive overlap on spaced 90° vertical TEXT!"
    assert any(65.0 <= 0.5 * (m["box"][0] + m["box"][2]) <= 75.0 for m in overlaps), "Missed true 90° vertical TEXT overlap!"
    assert any(108.0 <= 0.5 * (m["box"][0] + m["box"][2]) <= 155.0 for m in overlaps), "Missed multi-line MTEXT overlap!"
