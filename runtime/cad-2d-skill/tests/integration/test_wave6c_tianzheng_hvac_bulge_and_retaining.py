"""Wave 6C Integration Regression Suite (WP-C: R7-P1-11, R7-P1-12 & R7-P2-6).

Covers:
1. R7-P1-11 (`hvac/tianzheng_proxy.py`):
   - 45 deg oblique-grid irrational column coordinates (`3000 * sqrt(2) = 4242.6407...`) without teleporting to `(600, 800)`;
   - Rectangular columns where `cx == width` or `cy == height` (`600 x 800` at `x = 600.0`) preserved as `"rect"`, never `"circle"`;
   - Full-quadrant binary column rotation angles across `[0 deg, 360 deg)` (including `[150 deg, 360 deg)`) and `(-pi, pi]` / `[0, 2*pi)` radians;
   - `INSERT` block affine transformation matrices (`xscale`, `yscale` including mirror `-1.0`, `rotation`, `base_point`, and multi-`INSERT` expansion), keeping in-place block reconstruction local while projecting `inspect_and_decode_tianzheng` into exact world coordinates.
2. R7-P1-12 (`hvac/drafter.py`, `hvac/models.py`, `hvac/auditor.py`):
   - Direct-return (`异程式` / `return_arrangement="direct"`) axonometric return main (`h1..hk`) aligned bay-for-bay with `g1..gk` directly into Thermal Entrance without East dead-end shift;
   - `check_model_hydraulic_limits` enforcing GB 50736 velocity & friction limits on `RiserGroupNode.diameters_by_segment` and rejecting malformed `DN` strings (`"Φ25"`, `"abc"`) instead of silently skipping;
   - Exact closed-contour / block radiator counting in `_count_hvac_geometry_by_category` (ignoring internal decorative fin `LINE`s) and `plan_2_4f` model-consistent radiator count verification in `audit_single_hvac_dxf`.
3. R7-P2-6 (`process/checks.py`, `civil/subgrade_and_retaining.py`):
   - True circular-arc geometry for `LWPOLYLINE` / `POLYLINE` segments with `bulge != 0` (eliminating false crossings on standard semicircular wire jumper bridges and curved route-around arcs while catching real arc-line / arc-arc crossings);
   - Unified inclined-base (`base_tilt_tan_alpha0 != 0`) section geometry, lever arms, and aligned dimensions on cantilever retaining walls, plus `length_unit="mm"` parity for `embedment_depth_m`, `filter_thick_m`, and `cushion_thick_m`.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct

import ezdxf
from ezdxf import bbox as ez_bbox
from ezdxf.entities import DXFClass
import pytest

from cad_skill_core.civil import check_retaining_wall_stability
from cad_skill_core.civil.subgrade_and_retaining import draft_retaining_wall_section_dxf
from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
    audit_hvac_drawing_set,
    audit_single_hvac_dxf,
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
    validate_heating_network_model,
)
from cad_skill_core.hvac.auditor import _count_hvac_geometry_by_category
from cad_skill_core.hvac.tianzheng_proxy import (
    _decode_column_entity,
    _shift_bytes,
    inspect_and_decode_tianzheng,
    reconstruct_tianzheng_proxies,
)
from cad_skill_core.process.checks import build_check_markers


def _make_proxy_dxf_entity(
    handle_hex: str,
    owner_handle: str,
    layer: str,
    cid: int,
    payload: bytes,
) -> str:
    hex_s = payload.hex().upper()
    bit_len = len(payload) * 8
    lines = [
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
    ]
    for i in range(0, len(hex_s), 254):
        lines.extend(["310", hex_s[i : i + 254]])
    return "\n".join(lines)


def _inject_proxies_into_block(dxf_path: Path, block_name: str, proxy_blocks: list[str]) -> None:
    txt = dxf_path.read_text(encoding="utf-8")
    marker = f"AcDbBlockBegin\n  2\n{block_name}\n"
    idx = txt.index(marker)
    endblk_idx = txt.index("  0\nENDBLK\n", idx)
    injected = "\n".join(proxy_blocks) + "\n"
    dxf_path.write_text(txt[:endblk_idx] + injected + txt[endblk_idx:], encoding="utf-8")


def _polygon_area_abs(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    return 0.5 * abs(sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)))


# ==============================================================================
# 1. R7-P1-11: Tianzheng Oblique Coords, cx==width, [150°, 360°) & INSERT Matrix
# ==============================================================================


def test_r7_p1_11_tianzheng_oblique_irrational_coords_cx_eq_width_and_full_quadrant_angles() -> None:
    bounds = (100.0, 100.0, 20000.0, 20000.0)

    # 1a. Exact QA Round-7 Track-C reproduction: 45-deg grid irrational center 6000*cos(pi/4) = 4242.640687...
    c45 = 6000.0 * math.cos(math.pi / 4.0)
    raw_a = b"\x00" * 24 + struct.pack("<2d2dd", c45, c45, 600.0, 800.0, math.pi / 4.0) + b"\x00" * 24
    col_a = _decode_column_entity("HA", [_shift_bytes(raw_a, s) for s in range(8)], len(raw_a) * 8, bounds, [], None)
    assert col_a is not None
    assert (col_a.x, col_a.y) == pytest.approx((c45, c45), abs=1e-2)
    assert col_a.shape == "rect"
    assert (col_a.width_mm, col_a.height_mm) == pytest.approx((600.0, 800.0))
    assert col_a.rotation_deg == pytest.approx(45.0, abs=1e-2)
    assert _polygon_area_abs(list(col_a.vertices)) == pytest.approx(480_000.0, abs=5.0)

    # Also verify bit-shifted (3-bit offset) irrational column under wide CGCS2000 bounds!
    bits_a = "000" + "".join(f"{b:08b}" for b in raw_a) + "00000"
    raw_a_sh3 = bytes(int(bits_a[k : k + 8], 2) for k in range(0, len(bits_a) - 7, 8))
    col_a_sh3 = _decode_column_entity(
        "HA_SH3",
        [_shift_bytes(raw_a_sh3, s) for s in range(8)],
        len(raw_a_sh3) * 8,
        (-1e11, -1e11, 1e11, 1e11),
        [],
        None,
    )
    assert col_a_sh3 is not None
    assert (col_a_sh3.x, col_a_sh3.y) == pytest.approx((c45, c45), abs=1e-2)
    assert col_a_sh3.shape == "rect"
    assert (col_a_sh3.width_mm, col_a_sh3.height_mm) == pytest.approx((600.0, 800.0))

    # 1b. Exact QA Round-7 Track-C reproduction: cx == width (600.0) & cy == height (800.0) rectangular columns!
    raw_b = b"\x00" * 24 + struct.pack("<2d2dd", 600.0, 4000.0, 600.0, 800.0, math.pi / 4.0) + b"\x00" * 24
    col_b = _decode_column_entity("HB", [_shift_bytes(raw_b, s) for s in range(8)], len(raw_b) * 8, bounds, [], None)
    assert col_b is not None
    assert (col_b.x, col_b.y) == pytest.approx((600.0, 4000.0))
    assert col_b.shape == "rect"
    assert (col_b.width_mm, col_b.height_mm) == pytest.approx((600.0, 800.0))
    assert col_b.rotation_deg == pytest.approx(45.0, abs=1e-2)

    raw_b2 = b"\x00" * 24 + struct.pack("<2d2d", 600.0, 800.0, 600.0, 800.0) + b"\x00" * 24
    col_b2 = _decode_column_entity("HB2", [_shift_bytes(raw_b2, s) for s in range(8)], len(raw_b2) * 8, bounds, [], None)
    assert col_b2 is not None and col_b2.shape == "rect"
    assert (col_b2.width_mm, col_b2.height_mm) == pytest.approx((600.0, 800.0))

    # 1c. Full-quadrant rotation angles in [150°, 360°) degrees and (-pi, pi] / [0, 2*pi) oblique radians
    angle_cases = [
        (150.0, -30.0),
        (210.0, 30.0),
        (225.0, 45.0),
        (270.0, 90.0),
        (315.0, -45.0),
        (330.0, -30.0),
        (-150.0, 30.0),
        (-225.0, -45.0),
        (5.0 * math.pi / 6.0, -30.0),
        (7.0 * math.pi / 4.0, -45.0),
        (-3.0 * math.pi / 4.0, 45.0),
        (math.atan2(3.0, 4.0), math.degrees(math.atan2(3.0, 4.0))),
        (-math.atan2(1.0, 2.0), -math.degrees(math.atan2(1.0, 2.0))),
    ]
    for raw_ang, exp_norm_deg in angle_cases:
        raw_rot = b"\x00" * 24 + struct.pack("<2d2dd", 5000.0, 6000.0, 500.0, 900.0, raw_ang) + b"\x00" * 24
        c_rot = _decode_column_entity(
            f"HR_{raw_ang:.3f}",
            [_shift_bytes(raw_rot, s) for s in range(8)],
            len(raw_rot) * 8,
            bounds,
            [],
            None,
        )
        assert c_rot is not None
        assert c_rot.shape == "rect"
        assert c_rot.rotation_deg == pytest.approx(exp_norm_deg, abs=1e-2), f"Failed for raw_ang={raw_ang}"
        assert _polygon_area_abs(list(c_rot.vertices)) == pytest.approx(450_000.0, abs=5.0)


def test_r7_p1_11_tianzheng_insert_block_affine_transforms_and_multi_insert_reconstruction(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.classes.add_required_classes("AC1024")
    for dxf_name, cpp_name in (
        ("TCH_WALL", "TDbWall"),
        ("TCH_COLUMN", "TDbColumn"),
        ("TCH_ARCSTAIR", "TDbArcStair"),
        ("TCH_ROOM", "TDbRoom"),
    ):
        doc.classes.register(DXFClass.new(dxfattribs={"name": dxf_name, "cpp_class_name": cpp_name, "app_name": "TArch"}))
    for lyr in ("A-WALL", "A-COLS", "A-STAIR", "A-ROOM"):
        doc.layers.add(lyr)

    blk = doc.blocks.new(name="DUPLEX_UNIT_BLK", base_point=(100.0, 200.0, 0.0))
    blk_owner = str(blk.block_record.dxf.handle)

    msp = doc.modelspace()
    # INSERT #1: scaled 1.5x uniformly and rotated +90 deg at (10000, 5000)
    ins_rot = msp.add_blockref(
        "DUPLEX_UNIT_BLK",
        (10000.0, 5000.0),
        dxfattribs={"xscale": 1.5, "yscale": 1.5, "rotation": 90.0},
    )
    # INSERT #2: mirrored horizontally (xscale = -1.0, yscale = 1.0) at (40000, 2000)
    ins_mir = msp.add_blockref(
        "DUPLEX_UNIT_BLK",
        (40000.0, 2000.0),
        dxfattribs={"xscale": -1.0, "yscale": 1.0, "rotation": 0.0},
    )
    h_rot = str(ins_rot.dxf.handle)
    h_mir = str(ins_mir.dxf.handle)

    raw_dxf = tmp_path / "duplex_tianzheng_inserts.dxf"
    doc.saveas(raw_dxf)
    saved_names = [str(c.dxf.name) for c in ezdxf.readfile(raw_dxf).classes]
    cids = {k: 500 + saved_names.index(k) for k in ("TCH_WALL", "TCH_COLUMN", "TCH_ARCSTAIR", "TCH_ROOM")}

    # Local entities inside DUPLEX_UNIT_BLK (relative to block coords; note base_point=(100, 200)!):
    # Wall: (100, 200) -> (4100, 200), thickness 200 mm (half=100 mm)
    wall_p = b"\x00" * 52 + bytes(b ^ 0x5B for b in struct.pack("<6dd", 100.0, 200.0, 0.0, 4100.0, 200.0, 0.0, 200.0)) + b"\x00" * 24
    # Rect column: local center (2100, 1200) -> delta from base_point is (2000, 1000), 600 x 800 @ +30 deg
    col_rect_p = b"\x00" * 24 + struct.pack("<2d2dd", 2100.0, 1200.0, 600.0, 800.0, 30.0) + b"\x00" * 24
    # Circular column: local center (3100, 2200) -> delta from base_point is (3000, 2000), Ø600 mm
    col_circ_p = b"CIRC_COL" + b"\x00" * 16 + struct.pack("<2dd", 3100.0, 2200.0, 600.0) + b"\x00" * 24
    # Room label: local (1600, 1200) -> delta from base_point is (1500, 1000), "卧室"
    room_p = b"\x00" * 24 + struct.pack("<2d", 1600.0, 1200.0) + "卧室".encode("utf-16le") + b"\x00\x00" + b"\x00" * 16

    _inject_proxies_into_block(
        raw_dxf,
        "DUPLEX_UNIT_BLK",
        [
            _make_proxy_dxf_entity("9FC1", blk_owner, "A-WALL", cids["TCH_WALL"], wall_p),
            _make_proxy_dxf_entity("9FC2", blk_owner, "A-COLS", cids["TCH_COLUMN"], col_rect_p),
            _make_proxy_dxf_entity("9FC3", blk_owner, "A-COLS", cids["TCH_COLUMN"], col_circ_p),
            _make_proxy_dxf_entity("9FC4", blk_owner, "A-ROOM", cids["TCH_ROOM"], room_p),
        ],
    )

    loaded = ezdxf.readfile(raw_dxf)
    diag = inspect_and_decode_tianzheng(loaded)

    # 2 INSERT instances => 2 world walls, 4 world columns (2 rect + 2 circle), 2 world room texts!
    assert len(diag["walls"]) == 2
    assert len(diag["columns"]) == 4
    assert len(diag["texts"]) == 2

    walls_by_h = {w.handle: w for w in diag["walls"]}
    # INSERT #1 (1.5x, +90 deg at (10000, 5000)): local (100,200)->(4100,200) => world (10000, 5000)->(10000, 11000), half_thk=150!
    w_rot = walls_by_h[f"{h_rot}:9FC1"]
    assert (w_rot.x1, w_rot.y1, w_rot.x2, w_rot.y2) == pytest.approx((10000.0, 5000.0, 10000.0, 11000.0), abs=0.1)
    assert w_rot.half_thickness_mm == pytest.approx(150.0, abs=0.1)
    # INSERT #2 (mirror xscale=-1 at (40000, 2000)): local (100,200)->(4100,200) => world (40000, 2000)->(36000, 2000), half_thk=100!
    w_mir = walls_by_h[f"{h_mir}:9FC1"]
    assert (w_mir.x1, w_mir.y1, w_mir.x2, w_mir.y2) == pytest.approx((40000.0, 2000.0, 36000.0, 2000.0), abs=0.1)
    assert w_mir.half_thickness_mm == pytest.approx(100.0, abs=0.1)

    cols_by_h = {c.handle: c for c in diag["columns"]}
    # INSERT #1 rect col: delta (2000, 1000) * 1.5 rotated +90 deg => (-1500, +3000) + (10000, 5000) = (8500, 8000), 900x1200 @ -60 deg!
    c_rot_rect = cols_by_h[f"{h_rot}:9FC2"]
    assert (c_rot_rect.x, c_rot_rect.y) == pytest.approx((8500.0, 8000.0), abs=0.2)
    assert (c_rot_rect.width_mm, c_rot_rect.height_mm) == pytest.approx((900.0, 1200.0), abs=0.2)
    assert c_rot_rect.rotation_deg == pytest.approx(-60.0, abs=0.2)
    assert _polygon_area_abs(list(c_rot_rect.vertices)) == pytest.approx(1_080_000.0, abs=10.0)

    # INSERT #2 mirrored rect col: delta (2000, 1000) mirrored => (-2000, +1000) + (40000, 2000) = (38000, 3000), 600x800 @ -30 deg!
    c_mir_rect = cols_by_h[f"{h_mir}:9FC2"]
    assert (c_mir_rect.x, c_mir_rect.y) == pytest.approx((38000.0, 3000.0), abs=0.2)
    assert (c_mir_rect.width_mm, c_mir_rect.height_mm) == pytest.approx((600.0, 800.0), abs=0.2)
    assert c_mir_rect.rotation_deg == pytest.approx(-30.0, abs=0.2)

    # INSERT #1 scaled circle col: Ø900 at (7000, 9500); INSERT #2 mirrored circle col: Ø600 at (37000, 4000)
    c_rot_circ = cols_by_h[f"{h_rot}:9FC3"]
    c_mir_circ = cols_by_h[f"{h_mir}:9FC3"]
    assert c_rot_circ.shape == "circle" and c_rot_circ.size_mm == pytest.approx(900.0, abs=0.2)
    assert (c_rot_circ.x, c_rot_circ.y) == pytest.approx((7000.0, 9500.0), abs=0.2)
    assert c_mir_circ.shape == "circle" and c_mir_circ.size_mm == pytest.approx(600.0, abs=0.2)
    assert (c_mir_circ.x, c_mir_circ.y) == pytest.approx((37000.0, 4000.0), abs=0.2)

    texts_by_h = {t.handle: t for t in diag["texts"]}
    assert (texts_by_h[f"{h_rot}:9FC4"].x, texts_by_h[f"{h_rot}:9FC4"].y) == pytest.approx((8500.0, 7250.0), abs=0.2)
    assert (texts_by_h[f"{h_mir}:9FC4"].x, texts_by_h[f"{h_mir}:9FC4"].y) == pytest.approx((38500.0, 3000.0), abs=0.2)

    # Reconstruct in-place: block gets 1 local set of entities, while 2 INSERTs render exact world coordinates (no double transform!)
    rec_stats = reconstruct_tianzheng_proxies(loaded, remove_proxies=True)
    assert rec_stats["walls_reconstructed"] == 1
    assert rec_stats["columns_reconstructed"] == 2
    assert rec_stats["texts_reconstructed"] == 1
    assert rec_stats["world_walls_reconstructed"] == 2
    assert rec_stats["world_columns_reconstructed"] == 4
    assert rec_stats["world_texts_reconstructed"] == 2
    assert loaded.audit().has_errors is False

    # Verify WCS geometry evaluated from the two INSERTs in modelspace matches decoded world coordinates!
    msp_inserts = list(loaded.modelspace().query("INSERT"))
    assert len(msp_inserts) == 2
    ext_rot = ez_bbox.extents([msp_inserts[0]])
    ext_mir = ez_bbox.extents([msp_inserts[1]])
    assert 6500.0 <= float(ext_rot.extmin.x) <= 7000.0 and 10000.0 <= float(ext_rot.extmax.x) <= 10200.0
    assert 35800.0 <= float(ext_mir.extmin.x) <= 36100.0 and 40000.0 <= float(ext_mir.extmax.x) <= 40200.0


# ==============================================================================
# 2. R7-P1-12: HVAC Direct-Return Mains, Riser Segment Hydraulics & Radiator Count
# ==============================================================================


def test_r7_p1_12_hvac_direct_return_axonometric_and_riser_hydraulics_and_invalid_dn(tmp_path: Path) -> None:
    # Exact QA Round-7 Track-C reproduction (3b):
    # - Direct-return axonometric (`h1`, `h2` must NOT shift one bay East!)
    # - `RiserGroupNode.diameters_by_segment` (`DN15` @ 1500 kg/h) + invalid `"Φ25"` MUST fail validation!
    bad_model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="异程式测试",
        organization="院",
        advisors="",
        design_standard="GB 50736",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "total_radiator_sections": 32,
            "total_radiator_groups": 2,
            "return_arrangement": "direct",
        },
        building_grid={"building_length_mm": 18000.0, "building_width_mm": 16000.0, "floors": {}},
        risers=[
            RiserGroupNode(
                "L1", "1跨", "101", "north", 0, 6000.0, 15000.0, -150, 150, (1, 2),
                40000, 1500, 16, {"1F": 8, "2F": 8}, {"2F_to_1F": "DN15", "1F_to_main": "DN15"}, 15.0, 0,
            ),
            RiserGroupNode(
                "L2", "2跨", "102", "south", 1, 13200.0, 600.0, -150, 150, (1,),
                1400, 96, 16, {"1F": 16}, {"1F_to_main": "DN20"}, 16.0, 0,
            ),
        ],
        radiators=[
            RadiatorGroupNode("R1", 1, "101", "室", "L1", "TZ", 16, (16,), 7200.0, 15000.0, 0.0),
            RadiatorGroupNode("R2", 1, "102", "室", "L2", "TZ", 16, (16,), 14400.0, 600.0, 0.0),
        ],
        pipe_segments=[
            PipeSegmentEdge("g1", "supply_main", "DN50", (0, 8000, 3000), (6000, 8000, 3000), 6.0, 1596, from_node="THERMAL_ENTRANCE", to_node="MS0"),
            PipeSegmentEdge("g2", "supply_main", "DN25", (6000, 8000, 3000), (13200, 8000, 3000), 7.2, 96, from_node="MS0", to_node="MS1"),
            PipeSegmentEdge("h1", "return_main", "DN50", (6000, 8000, -500), (0, 8000, -500), 6.0, 1596, from_node="MR0", to_node="THERMAL_ENTRANCE"),
            PipeSegmentEdge("h2", "return_main", "DN25", (13200, 8000, -500), (6000, 8000, -500), 7.2, 96, from_node="MR1", to_node="MR0"),
            PipeSegmentEdge("L1-S", "riser_supply", "Φ25", (5850, 15000, 3000), (5850, 15000, 200), 2.8, 1500, from_node="MS0", to_node="L1_S"),
            PipeSegmentEdge("L1-R", "riser_return", "DN50", (6150, 15000, 2000), (6150, 15000, -500), 2.5, 1500, from_node="L1_R", to_node="MR0"),
            PipeSegmentEdge("L2-S", "riser_supply", "DN20", (13050, 600, 3000), (13050, 600, 200), 2.8, 96, from_node="MS1", to_node="L2_S"),
            PipeSegmentEdge("L2-R", "riser_return", "DN20", (13350, 600, 2000), (13350, 600, -500), 2.5, 96, from_node="L2_R", to_node="MR1"),
            PipeSegmentEdge("BS1", "branch_supply", "DN15", (0, 0, 0), (1, 0, 0), 1.0, 96, from_node="L1_S", to_node="R1"),
            PipeSegmentEdge("BR1", "branch_return", "DN15", (1, 0, 0), (0, 0, 0), 1.0, 96, from_node="R1", to_node="L1_R"),
            PipeSegmentEdge("BS2", "branch_supply", "DN15", (0, 0, 0), (1, 0, 0), 1.0, 96, from_node="L2_S", to_node="R2"),
            PipeSegmentEdge("BR2", "branch_return", "DN15", (1, 0, 0), (0, 0, 0), 1.0, 96, from_node="R2", to_node="L2_R"),
        ],
    )
    val_res = validate_heating_network_model(bad_model)
    assert val_res["valid"] is False
    issue_codes = {i["code"] for i in val_res["issues"]}
    assert "INVALID_PIPE_DIAMETER_FORMAT" in issue_codes
    assert "HVAC_HYDRAULIC_LIMIT_EXCEEDED" in issue_codes

    # Even if L1-S uses valid "DN50", `L1.diameters_by_segment` ("DN15" @ 750/1500 kg/h) alone MUST still fail!
    bad_riser_only = HeatingNetworkModel.from_dict(bad_model.to_dict())
    bad_riser_only.pipe_segments[4] = PipeSegmentEdge(
        "L1-S", "riser_supply", "DN50", (5850, 15000, 3000), (5850, 15000, 200), 2.8, 1500, from_node="MS0", to_node="L1_S"
    )
    val_riser_only = validate_heating_network_model(bad_riser_only)
    assert val_riser_only["valid"] is False
    hyd_issue = next(i for i in val_riser_only["issues"] if i["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED")
    exceeded_ids = {s["segment_id"] for s in hyd_issue["exceeded_segments"]}
    assert "L1:2F_to_1F" in exceeded_ids and "L1:1F_to_main" in exceeded_ids

    # Even if flows are small (96 kg/h), a malformed DN string like "abc" in `diameters_by_segment` MUST fail!
    bad_dn_riser = HeatingNetworkModel.from_dict(bad_riser_only.to_dict())
    bad_dn_riser.risers[0] = RiserGroupNode(
        "L1", "1跨", "101", "north", 0, 6000.0, 15000.0, -150, 150, (1, 2),
        1400, 96, 16, {"1F": 8, "2F": 8}, {"2F_to_1F": "abc", "1F_to_main": "DN20"}, 15.0, 0,
    )
    val_bad_dn = validate_heating_network_model(bad_dn_riser)
    assert val_bad_dn["valid"] is False
    assert any(i["code"] == "INVALID_PIPE_DIAMETER_FORMAT" for i in val_bad_dn["issues"])

    # Verify direct-return axonometric coordinates: h1 aligns with g1, h2 aligns with g2, zero East overhang!
    out_ax = tmp_path / "axon_direct.dxf"
    generate_hvac_axonometric_sheet(bad_model, out_ax)
    doc_ax = ezdxf.readfile(out_ax)
    lbls = {
        str(e.dxf.text): float(e.dxf.align_point.x)
        for e in doc_ax.modelspace().query("TEXT")
        if str(e.dxf.text).startswith(("g1", "g2", "h1", "h2"))
    }
    g1_x = next(v for k, v in lbls.items() if k.startswith("g1"))
    g2_x = next(v for k, v in lbls.items() if k.startswith("g2"))
    h1_x = next(v for k, v in lbls.items() if k.startswith("h1"))
    h2_x = next(v for k, v in lbls.items() if k.startswith("h2"))
    assert abs(h1_x - g1_x) < 1.0
    assert abs(h2_x - g2_x) < 1.0


def test_r7_p1_12_plan_radiator_exact_contour_count_and_plan_2_4f_audit(tmp_path: Path) -> None:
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
    risers = [
        RiserGroupNode(
            "L1", "北侧", "101～301", "north", 0, 5000.0, 13000.0, -150.0, 150.0,
            (1, 2, 3), 4200, 145, 48, {"1F": 16, "2F": 16, "3F": 16}, {"3F_to_2F": "DN20", "2F_to_1F": "DN20", "1F_to_main": "DN25"}, 15.0, 0,
        ),
        RiserGroupNode(
            "L2", "南侧", "102～302", "south", 1, 11000.0, 800.0, -150.0, 150.0,
            (1, 2, 3), 6300, 218, 72, {"1F": 24, "2F": 24, "3F": 24}, {"3F_to_2F": "DN20", "2F_to_1F": "DN25", "1F_to_main": "DN25"}, 15.5, 200,
        ),
    ]
    radiators: list[RadiatorGroupNode] = []
    segs: list[PipeSegmentEdge] = [
        PipeSegmentEdge("g1", "supply_main", "DN32", (0, 7000, 10200), (5000, 7000, 10200), 5.0, 363, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN25", (5000, 7000, 10200), (11000, 7000, 10200), 6.0, 218, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h1", "return_main", "DN25", (5000, 6500, -500), (11000, 6500, -500), 6.0, 145, from_node="MR0", to_node="MR1"),
        PipeSegmentEdge("h2", "return_main", "DN32", (11000, 6500, -500), (14000, 6500, -500), 3.0, 363, from_node="MR1", to_node="TURN"),
        PipeSegmentEdge("Z1", "total_return_main", "DN32", (14000, 6000, -700), (0, 6000, -700), 14.0, 363, from_node="TURN", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN25", (4850, 13000, 10200), (4850, 13000, 200), 10.0, 145, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN25", (5150, 13000, 8000), (5150, 13000, -500), 8.5, 145, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN25", (10850, 800, 10200), (10850, 800, 200), 10.0, 218, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN25", (11150, 800, 8000), (11150, 800, -500), 8.5, 218, from_node="L2_R", to_node="MR1"),
    ]
    # Per floor: L1 has 1 single-group radiator (16 sections = 1 group), L2 has 1 paired radiator (12+12 = 2 groups) => 3 groups/floor!
    for fl in (1, 2, 3):
        z_m = (fl - 1) * 3.3
        r_a = RadiatorGroupNode(f"RAD-{fl}01", fl, f"{fl}01", "办公室", "L1", "TZ4-6-5", 16, (16,), 6400.0, 13000.0, z_m)
        r_b = RadiatorGroupNode(f"RAD-{fl}02", fl, f"{fl}02", "会议室", "L2", "TZ4-6-5", 24, (12, 12), 9400.0, 800.0, z_m)
        for r_node in (r_a, r_b):
            radiators.append(r_node)
            segs.append(PipeSegmentEdge(f"BS-{r_node.node_id}", "branch_supply", "DN15", (0, 0, 0), (1, 0, 0), 1.2, 50, from_node=f"{r_node.riser_id}_S", to_node=r_node.node_id))
            segs.append(PipeSegmentEdge(f"BR-{r_node.node_id}", "branch_return", "DN15", (1, 0, 0), (0, 0, 0), 1.2, 50, from_node=r_node.node_id, to_node=f"{r_node.riser_id}_R"))

    model = HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="散热器精确计数楼",
        organization="测试院",
        advisors="",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "total_radiator_sections": 120,
            "total_radiator_groups": 9,
            "total_heat_load_kw": 10.5,
            "design_flow_kg_h": 363,
        },
        building_grid={"building_length_mm": 16000.0, "building_width_mm": 14000.0, "floors": {"1F": floor_cfg, "2F": floor_cfg, "3F": floor_cfg}},
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[SpecialtyDeviceNode("ET1", "expansion_tank", "膨胀水箱", "0.2m³", 1, 3, (-2000.0, 8000.0, 11500.0))],
        schedule_entries=[ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "120", "明装")],
    )

    base_dxf = tmp_path / "base_arch.dxf"
    bdoc = ezdxf.new("R2010")
    bdoc.layers.add("WALL")
    bmsp = bdoc.modelspace()
    bmsp.add_lwpolyline([(0, 0), (16000, 0), (16000, 14000), (0, 14000)], close=True, dxfattribs={"layer": "WALL"})
    for k in range(22):
        bmsp.add_line((k * 700.0, 0.0), (k * 700.0, 14000.0), dxfattribs={"layer": "WALL"})
    bdoc.saveas(base_dxf)

    plan_2_4 = tmp_path / "暖施-02_二至四层供暖平面图.dxf"
    generate_hvac_floor_plan_sheet(model, base_dxf, plan_2_4, plan_mode="standard_2_4f", drawing_no="暖施-02", sheet_title="二至四层供暖平面图")

    doc_std = ezdxf.readfile(plan_2_4)
    # Exact radiator count MUST be 3 (1 + 2 outer closed LWPOLYLINEs), NOT 3 + ~17 decorative fin LINEs = 20!
    counts = _count_hvac_geometry_by_category(doc_std)
    assert counts["radiators"] == 3

    rep_ok = audit_single_hvac_dxf(plan_2_4, model=model)
    assert rep_ok["passed"] is True, rep_ok["issues"]
    assert rep_ok["geometry_counts"]["radiators"] == 3

    # Delete 1 outer radiator LWPOLYLINE on `plan_2_4f` (leaving 2 boxes + all decorative fin LINEs intact!):
    # BOTH `audit_single_hvac_dxf(..., model=model)` AND standalone `audit_single_hvac_dxf(...)` MUST catch the missing radiator!
    rad_outers = [
        e for e in doc_std.modelspace()
        if e.dxftype() == "LWPOLYLINE" and str(e.dxf.get("layer", "")) == "HVAC-RADIATOR" and bool(e.closed)
    ]
    assert len(rad_outers) == 3
    doc_std.modelspace().delete_entity(rad_outers[0])
    tampered_std = tmp_path / "暖施-02_tampered.dxf"
    doc_std.saveas(tampered_std)

    rep_bad_model = audit_single_hvac_dxf(tampered_std, model=model)
    assert rep_bad_model["passed"] is False
    assert rep_bad_model["geometry_counts"]["radiators"] == 2
    assert any(i["code"] == "MISSING_HVAC_GEOMETRY_ENTITIES" for i in rep_bad_model["issues"])

    rep_bad_standalone = audit_single_hvac_dxf(tampered_std)
    assert rep_bad_standalone["passed"] is False
    assert any(i["code"] == "MISSING_HVAC_GEOMETRY_ENTITIES" for i in rep_bad_standalone["issues"])


# ==============================================================================
# 3. R7-P2-6: Bulged Polyline Wire Jumper Crossings & Inclined/mm Retaining Wall
# ==============================================================================


def test_r7_p2_6_process_checks_bulge_jumper_arcs_and_true_arc_intersections(tmp_path: Path) -> None:
    # 3a. Exact QA Round-7 Track-C reproduction (3c): semicircular LWPOLYLINE wire jumper (`bulge = -1.0` and `+1.0`)
    for sign_b in (-1.0, 1.0):
        p_jmp = tmp_path / f"jumper_{'neg' if sign_b < 0 else 'pos'}.dxf"
        doc_j = ezdxf.new("R2010")
        msp_j = doc_j.modelspace()
        msp_j.add_line((30.0, 10.0), (30.0, 50.0), dxfattribs={"layer": "WIRE"})
        msp_j.add_lwpolyline(
            [(10.0, 30.0, 0.0), (28.0, 30.0, sign_b), (32.0, 30.0, 0.0), (50.0, 30.0, 0.0)],
            format="xyb",
            dxfattribs={"layer": "WIRE"},
        )
        doc_j.saveas(p_jmp)
        res_j = build_check_markers(p_jmp, {"domain": "electrical"})
        assert not any(m["kind"] == "crossing_without_junction" for m in res_j["markers"]), res_j["markers"]

    # 3b. Classical 2D `POLYLINE` jumper arc (`v.dxf.bulge = -1.0`) also passes with 0 false crossings
    p_poly2d = tmp_path / "jumper_poly2d.dxf"
    doc_p2 = ezdxf.new("R2010")
    msp_p2 = doc_p2.modelspace()
    msp_p2.add_line((30.0, 10.0), (30.0, 50.0), dxfattribs={"layer": "WIRE"})
    pl2 = msp_p2.add_polyline2d([(10.0, 30.0), (28.0, 30.0), (32.0, 30.0), (50.0, 30.0)], dxfattribs={"layer": "WIRE"})
    list(pl2.vertices)[1].dxf.bulge = -1.0
    doc_p2.saveas(p_poly2d)
    res_p2 = build_check_markers(p_poly2d, {"domain": "electrical"})
    assert not any(m["kind"] == "crossing_without_junction" for m in res_p2["markers"])

    # 3c. Curved `LWPOLYLINE` routing cleanly around the end of a stub wire (chord crosses stub, true arc clears it!)
    p_bypass = tmp_path / "arc_bypass_stub.dxf"
    doc_byp = ezdxf.new("R2010")
    msp_byp = doc_byp.modelspace()
    msp_byp.add_line((30.0, 10.0), (30.0, 38.0), dxfattribs={"layer": "WIRE"})
    # Semicircle from (10, 30) to (50, 30) with bulge=-1.0 has center (30, 30), radius 20 -> passes through (30, 50) > 38!
    msp_byp.add_lwpolyline([(10.0, 30.0, -1.0), (50.0, 30.0, 0.0)], format="xyb", dxfattribs={"layer": "WIRE"})
    doc_byp.saveas(p_bypass)
    res_byp = build_check_markers(p_bypass, {"domain": "electrical"})
    assert not any(m["kind"] == "crossing_without_junction" for m in res_byp["markers"])

    # 3d. Large curved `LWPOLYLINE` genuinely intersecting a straight wire (chord misses y=45..60, true arc hits (30, 50)!)
    p_real_arc_hit = tmp_path / "arc_real_crossing.dxf"
    doc_hit = ezdxf.new("R2010")
    msp_hit = doc_hit.modelspace()
    msp_hit.add_line((30.0, 44.0), (30.0, 60.0), dxfattribs={"layer": "WIRE"})
    msp_hit.add_lwpolyline([(10.0, 30.0, -1.0), (50.0, 30.0, 0.0)], format="xyb", dxfattribs={"layer": "WIRE"})
    doc_hit.saveas(p_real_arc_hit)
    res_hit = build_check_markers(p_real_arc_hit, {"domain": "electrical"})
    cross_markers = [m for m in res_hit["markers"] if m["kind"] == "crossing_without_junction"]
    assert len(cross_markers) == 1
    assert cross_markers[0]["point"] == pytest.approx([30.0, 50.0], abs=0.05)


def test_r7_p2_6_cantilever_retaining_wall_inclined_base_and_mm_unit_parity(tmp_path: Path) -> None:
    base_cant = {
        "wall_height_m": 6.0,
        "top_width_m": 0.50,
        "base_width_m": 4.20,
        "toe_projection_m": 0.90,
        "heel_projection_m": 2.70,
        "base_slab_thick_m": 0.60,
        "backfill_slope_beta_deg": 10.0,
        "base_friction_mu": 0.50,
    }
    rw_rev_tilt = check_retaining_wall_stability({**base_cant, "base_tilt_tan_alpha0": 0.15})
    rw_flat = check_retaining_wall_stability({**base_cant, "base_tilt_tan_alpha0": 0.0})
    rw_fwd_tilt = check_retaining_wall_stability({**base_cant, "base_tilt_tan_alpha0": -0.08})

    assert rw_rev_tilt["wall_type"] == "cantilever"
    # Base segment P0 -> P1 on tilted cantilever wall MUST match (b_base * cos(a0), -b_base * sin(a0))
    a0 = math.atan(0.15)
    p0_m, p1_m = rw_rev_tilt["section_geometry"]["vertices_m"][0], rw_rev_tilt["section_geometry"]["vertices_m"][1]
    assert p0_m == pytest.approx((0.0, 0.0), abs=1e-4)
    assert p1_m == pytest.approx((4.20 * math.cos(a0), -4.20 * math.sin(a0)), abs=1e-3)

    # Both Kc (sliding) AND K0 (overturning) must improve monotonically on reverse-tilted anti-sliding bases!
    assert (
        rw_rev_tilt["sliding_check"]["kc_factor"]
        > rw_flat["sliding_check"]["kc_factor"]
        > rw_fwd_tilt["sliding_check"]["kc_factor"]
    )
    assert (
        rw_rev_tilt["overturning_check"]["k0_factor"]
        > rw_flat["overturning_check"]["k0_factor"]
        > rw_fwd_tilt["overturning_check"]["k0_factor"]
    )

    dxf_tilt = draft_retaining_wall_section_dxf(
        {**base_cant, "base_tilt_tan_alpha0": 0.15},
        tmp_path / "cantilever_tilted.dxf",
    )
    assert dxf_tilt["status"] == "passed"
    assert dxf_tilt["dxf_audit_passed"] is True
    assert dxf_tilt["has_inverted_filter"] is True
    assert dxf_tilt["weep_hole_count"] >= 2
    assert dxf_tilt["dimension_count"] >= 5

    # Exact `length_unit="mm"` parity against `length_unit="m"` across stability AND DXF drafting
    params_m = {
        "length_unit": "m",
        "wall_height_m": 6.0,
        "top_width_m": 0.50,
        "base_width_m": 4.20,
        "toe_projection_m": 0.90,
        "heel_projection_m": 2.70,
        "base_slab_thick_m": 0.60,
        "base_tilt_tan_alpha0": 0.10,
        "base_friction_mu": 0.52,
        "passive_earth_pressure_coeff": 3.0,
        "embedment_depth_m": 0.80,
        "filter_thick_m": 0.30,
        "cushion_thick_m": 0.15,
    }
    params_mm = {
        "length_unit": "mm",
        "wall_height_m": 6000.0,
        "top_width_m": 500.0,
        "base_width_m": 4200.0,
        "toe_projection_m": 900.0,
        "heel_projection_m": 2700.0,
        "base_slab_thick_m": 600.0,
        "base_tilt_tan_alpha0": 0.10,
        "base_friction_mu": 0.52,
        "passive_earth_pressure_coeff": 3.0,
        "embedment_depth_m": 800.0,
        "filter_thick_m": 300.0,
        "cushion_thick_m": 150.0,
    }
    stab_m = check_retaining_wall_stability(**params_m)
    stab_mm = check_retaining_wall_stability(**params_mm)
    assert stab_mm == stab_m

    dxf_m = draft_retaining_wall_section_dxf(params_m, tmp_path / "cant_m.dxf")
    dxf_mm = draft_retaining_wall_section_dxf(params_mm, tmp_path / "cant_mm.dxf")
    assert dxf_mm["status"] == "passed" and dxf_m["status"] == "passed"
    assert dxf_mm["scale"] == dxf_m["scale"]
    assert dxf_mm["weep_hole_count"] == dxf_m["weep_hole_count"]
    assert dxf_mm["has_inverted_filter"] is True

    txts_mm = "\n".join(str(e.dxf.text) for e in ezdxf.readfile(dxf_mm["dxf_path"]).modelspace().query("TEXT"))
    assert "300厚级配碎石反滤层" in txts_mm
    assert "150厚C15素混凝土垫层" in txts_mm
