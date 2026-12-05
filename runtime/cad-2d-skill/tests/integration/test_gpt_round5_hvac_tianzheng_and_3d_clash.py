"""GPT-6.2 Round-5 Integration Regression Suite (Track 3: Tianzheng, HVAC Hydraulics/Topology & 3D Narrow-Rib Clash).

Covers:
1. `hvac/tianzheng_proxy.py`: Preserves exact vertices, side lengths (`600 x 800 mm`), `45 deg` orientation, and
   `480,000 mm^2` area (never inflating to `989.95 x 989.95 mm` / `980,000 mm^2` AABB!) for rotated rectangular and
   polygonal `TDbColumn` / `TCH_COLUMN` proxy entities in both `modelspace` and `INSERT`-referenced `BLOCK` definitions.
2. `hvac/drafter.py`, `hvac/models.py`, `hvac/auditor.py`, & `mcp/http_app.py`:
   - `select_hvac_pipe_diameter` returns `max_velocity_m_s`, `max_specific_friction_pa_m`, and `within_limits` on every call;
   - High-flow over-table inputs (`12F x 24 risers @ 75/72.5 C`, `DN150 @ 1.923 m/s > 1.5 m/s`, `Rm = 247.16 Pa/m > 70 Pa/m`)
     never emit false `"1.923 m/s <= 1.5 m/s"` notes and strictly fail `validate_heating_network_model`,
     `audit_single_hvac_dxf`, `audit_hvac_drawing_set`, and `/api/v1/hvac/generate` with `HVAC_HYDRAULIC_LIMIT_EXCEEDED`;
   - Legacy `cases/hvac-comprehensive-building` passes cleanly without false positives.
3. `hvac/models.py`: Direct-return (`异程式` / `direct` / `direct_return`) models pass `validate_heating_network_model`
   without `total_return_main`, reject contradictory `total_return_main` (`DIRECT_RETURN_HAS_TOTAL_RETURN_MAIN`), and
   reverse-return (`同程式`) multi-riser models still require `total_return_main`.
4. `modeling3d/assembly_mates.py`: Detects `5.0 mm` Z-interpenetration between `1.0 mm` and `0.4 mm` wide orthogonal
   (axis-aligned and `45 deg`-rotated) narrow ribs on large base plates across BOTH exported `GLB` and `STEP` solids,
   while preserving `0.0 mm` interpenetration on valid touching/bolted assemblies.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct

import ezdxf
from ezdxf.entities import DXFClass
from fastapi.testclient import TestClient
import numpy as np
import pytest

from cad_skill_core.hvac import (
    DecodedColumn,
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
    audit_hvac_drawing_set,
    audit_single_hvac_dxf,
    generate_hvac_notes_and_schedule_sheet,
    validate_heating_network_model,
)
from cad_skill_core.hvac.drafter import select_hvac_pipe_diameter
from cad_skill_core.hvac.tianzheng_proxy import (
    inspect_and_decode_tianzheng,
    reconstruct_tianzheng_proxies,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.modeling3d.assembly_mates import (
    BEARING_CAP_MATE_SPEC,
    FLANGE_JOINT_MATE_SPEC,
    BearingCapAssemblyConfig,
    FlangeBoltedJointConfig,
    MateConstraintSpec,
    _audit_part_mesh_topology,
    _build_bearing_cap_3d_parts,
    _build_flange_joint_3d_parts,
    solve_fastener_stack,
    verify_mates_from_exported_3d,
)
from cad_skill_core.modeling3d.exporters import (
    combine_solid_meshes,
    export_assembly_glb,
    export_assembly_step,
    transform_solid_mesh,
)
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D

REPO_ROOT = Path(__file__).resolve().parents[4]


# ==============================================================================
# Helpers for AcGi ProxyGraphic DXF injection & watertight 3D box/rib meshes
# ==============================================================================


def _acgi_polygon_chunk(pts_xy: list[tuple[float, float]], *, filled: bool = False) -> bytes:
    chunks = bytearray()
    if filled:
        # ProxyGraphicTypes.ATTRIBUTE_FILL = 20 (int32 flag = 1)
        fill_data = struct.pack("<l", 1)
        chunks.extend(struct.pack("<2L", 8 + len(fill_data), 20) + fill_data)
    # ProxyGraphicTypes.POLYGON = 7
    poly_data = struct.pack("<l", len(pts_xy)) + b"".join(struct.pack("<3d", x, y, 0.0) for x, y in pts_xy)
    chunks.extend(struct.pack("<2L", 8 + len(poly_data), 7) + poly_data)
    return bytes(chunks)


def _acgi_segments_stream(segs: list[tuple[float, float, float, float]]) -> bytes:
    out = bytearray(b"\x08\x00\x00\x00\x00\x00\x00\x00")
    for x1, y1, x2, y2 in segs:
        # ProxyGraphicTypes.POLYLINE = 6 with 2 vertices -> segment
        seg_data = struct.pack("<l3d3d", 2, x1, y1, 0.0, x2, y2, 0.0)
        out.extend(struct.pack("<2L", 8 + len(seg_data), 6) + seg_data)
    return bytes(out)


def _make_proxy_dxf_with_pg(
    handle_hex: str,
    owner_handle: str | None,
    layer: str,
    cid: int,
    pg_bytes: bytes,
    raw_bytes: bytes,
) -> str:
    lines = ["0", "ACAD_PROXY_ENTITY", "5", handle_hex]
    if owner_handle is not None:
        lines.extend(["330", owner_handle])
    lines.extend(
        [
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
            str(len(pg_bytes)),
        ]
    )
    pg_hex = pg_bytes.hex().upper()
    for i in range(0, len(pg_hex), 254):
        lines.extend(["310", pg_hex[i : i + 254]])
    lines.extend(["93", str(len(raw_bytes) * 8)])
    raw_hex = raw_bytes.hex().upper()
    for i in range(0, max(2, len(raw_hex)), 254):
        if raw_hex[i : i + 254]:
            lines.extend(["310", raw_hex[i : i + 254]])
    return "\n".join(lines)


def _polygon_shoelace_area(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    return 0.5 * abs(sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)))


def _make_oriented_box_mesh(
    cx: float,
    cy: float,
    z0: float,
    z1: float,
    lx: float,
    ly: float,
    *,
    angle_deg: float = 0.0,
) -> SolidMesh3D:
    """Build a watertight outward-oriented 12-triangle rectangular prism rotated by `angle_deg` in XY."""
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    hx, hy = 0.5 * lx, 0.5 * ly
    xy4 = [
        (cx + sx * hx * ca - sy * hy * sa, cy + sx * hx * sa + sy * hy * ca)
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    ]
    verts = [(x, y, z0) for x, y in xy4] + [(x, y, z1) for x, y in xy4]
    faces = [
        # Bottom (-Z)
        (0, 2, 1),
        (0, 3, 2),
        # Top (+Z)
        (4, 5, 6),
        (4, 6, 7),
        # 4 outward side quads
        (0, 1, 5),
        (0, 5, 4),
        (1, 2, 6),
        (1, 6, 5),
        (2, 3, 7),
        (2, 7, 6),
        (3, 0, 4),
        (3, 4, 7),
    ]
    v_arr = np.asarray(verts, dtype=np.float64)
    f_arr = np.asarray(faces, dtype=np.int32)
    bbox = (
        float(v_arr[:, 0].min()),
        float(v_arr[:, 1].min()),
        float(v_arr[:, 2].min()),
        float(v_arr[:, 0].max()),
        float(v_arr[:, 1].max()),
        float(v_arr[:, 2].max()),
    )
    return SolidMesh3D(
        vertices=v_arr,
        faces=f_arr,
        expected_volume_mm3=float(lx * ly * (z1 - z0)),
        expected_bbox_mm=bbox,
    )


# ==============================================================================
# 1. Tianzheng Rotated Rectangular (600x800 @ 45°) & Polygonal Columns
# ==============================================================================


def test_tianzheng_rotated_600x800_and_polygonal_columns_preserve_exact_area_and_orientation(
    tmp_path: Path,
) -> None:
    """Verify rotated 600x800 columns (45 deg, modelspace & block, contour & hatched segments) never inflate to 989.95x989.95."""
    doc = ezdxf.new("R2010")
    doc.classes.add_required_classes("AC1024")
    cls_col = DXFClass.new(dxfattribs={"name": "TCH_COLUMN", "cpp_class_name": "TDbColumn", "app_name": "TArch"})
    doc.classes.register(cls_col)
    doc.layers.add("A-COLS")

    blk = doc.blocks.new(name="STD_ROT_COL_BLK")
    blk.add_line((0.0, 0.0), (16000.0, 12000.0), dxfattribs={"layer": "0"})
    blk_owner = str(blk.block_record.dxf.handle)

    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (20000.0, 15000.0), dxfattribs={"layer": "0"})
    msp.add_blockref("STD_ROT_COL_BLK", (0.0, 0.0))

    dxf_p = tmp_path / "rotated_cols.dxf"
    doc.saveas(dxf_p)
    saved_classes = [str(c.dxf.name) for c in ezdxf.readfile(dxf_p).classes]
    col_cid = 500 + saved_classes.index("TCH_COLUMN")

    # Column A (inside block STD_ROT_COL_BLK): 600 x 800 mm rotated +45 deg around (4000, 5000) via filled AcGi POLYGON (-> HATCH)
    ca, sa = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
    rect_45_pts = [
        (4000.0 + sx * 300.0 * ca - sy * 400.0 * sa, 5000.0 + sx * 300.0 * sa + sy * 400.0 * ca)
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    ]
    pg_col_a = b"\x08\x00\x00\x00\x00\x00\x00\x00" + _acgi_polygon_chunk(rect_45_pts, filled=True)

    # Column B (in modelspace): 600 x 800 mm rotated +45 deg around (9000, 5000) built from 4 outline segments + internal hatch segments!
    c2_pts = [
        (9000.0 + sx * 300.0 * ca - sy * 400.0 * sa, 5000.0 + sx * 300.0 * sa + sy * 400.0 * ca)
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    ]
    segs_b = [(c2_pts[i][0], c2_pts[i][1], c2_pts[(i + 1) % 4][0], c2_pts[(i + 1) % 4][1]) for i in range(4)]
    # Add internal cross/hatch lines inside the rotated rectangle (degree > 2 at corners + interior segments)
    segs_b.append((c2_pts[0][0], c2_pts[0][1], c2_pts[2][0], c2_pts[2][1]))
    for frac in (-0.5, 0.0, 0.5):
        hx0 = 9000.0 - 300.0 * ca - (frac * 400.0) * sa
        hy0 = 5000.0 - 300.0 * sa + (frac * 400.0) * ca
        hx1 = 9000.0 + 300.0 * ca - (frac * 400.0) * sa
        hy1 = 5000.0 + 300.0 * sa + (frac * 400.0) * ca
        segs_b.append((hx0, hy0, hx1, hy1))
    pg_col_b = _acgi_segments_stream(segs_b)

    # Column C (in modelspace): L-shaped 6-vertex polygonal column rotated 30 deg around (13500, 5000)
    c30, s30 = math.cos(math.radians(30.0)), math.sin(math.radians(30.0))
    l_local = [(-300.0, -300.0), (300.0, -300.0), (300.0, 0.0), (0.0, 0.0), (0.0, 300.0), (-300.0, 300.0)]
    l_pts = [(13500.0 + lx * c30 - ly * s30, 5000.0 + lx * s30 + ly * c30) for lx, ly in l_local]
    pg_col_c = b"\x08\x00\x00\x00\x00\x00\x00\x00" + _acgi_polygon_chunk(l_pts, filled=False)

    # Column D (in modelspace): PROXYGRAPHICS=0 binary <2d2dd column (600 x 800 rotated 45 deg in radians)
    pg_empty = b"\x08\x00\x00\x00\x00\x00\x00\x00"
    raw_col_d = b"\x00" * 24 + struct.pack("<2d2dd", 13500.0, 9500.0, 600.0, 800.0, math.pi / 4.0) + b"\x00" * 24

    txt = dxf_p.read_text(encoding="utf-8")
    blk_marker = "AcDbBlockBegin\n  2\nSTD_ROT_COL_BLK\n"
    b_idx = txt.index(blk_marker)
    endblk_idx = txt.index("  0\nENDBLK\n", b_idx)
    blk_proxy_str = _make_proxy_dxf_with_pg("9FD1", blk_owner, "A-COLS", col_cid, pg_col_a, b"\x00" * 16) + "\n"
    txt = txt[:endblk_idx] + blk_proxy_str + txt[endblk_idx:]

    ent_hdr = "  2\nENTITIES\n"
    msp_proxies_str = (
        "\n".join(
            [
                _make_proxy_dxf_with_pg("9FD2", None, "A-COLS", col_cid, pg_col_b, b"\x00" * 16),
                _make_proxy_dxf_with_pg("9FD3", None, "A-COLS", col_cid, pg_col_c, b"\x00" * 16),
                _make_proxy_dxf_with_pg("9FD4", None, "A-COLS", col_cid, pg_empty, raw_col_d),
            ]
        )
        + "\n"
    )
    txt = txt.replace(ent_hdr, ent_hdr + msp_proxies_str, 1)
    dxf_p.write_text(txt, encoding="utf-8")

    # Backwards compatibility check on DecodedColumn defaults
    legacy_col = DecodedColumn(handle="LEG1", x=1000.0, y=2000.0, size_mm=600.0, width_mm=600.0, height_mm=600.0)
    assert legacy_col.rotation_deg == 0.0
    assert legacy_col.vertices == ()

    loaded = ezdxf.readfile(dxf_p)
    diag = inspect_and_decode_tianzheng(loaded)
    cols_by_h = {c.handle.upper(): c for c in diag["columns"]}
    assert set(cols_by_h.keys()) == {"9FD1", "9FD2", "9FD3", "9FD4"}

    for h_rect, exp_cx, exp_cy in (("9FD1", 4000.0, 5000.0), ("9FD2", 9000.0, 5000.0), ("9FD4", 13500.0, 9500.0)):
        c_dec = cols_by_h[h_rect]
        assert sorted([float(c_dec.width_mm or 0.0), float(c_dec.height_mm or 0.0)]) == pytest.approx([600.0, 800.0], abs=0.1)
        assert c_dec.size_mm == pytest.approx(800.0, abs=0.1)
        assert (c_dec.x, c_dec.y) == pytest.approx((exp_cx, exp_cy), abs=0.2)
        assert abs(c_dec.rotation_deg) == pytest.approx(45.0, abs=0.1)
        assert len(c_dec.vertices) == 4

    assert len(cols_by_h["9FD3"].vertices) == 6

    stats = reconstruct_tianzheng_proxies(loaded, remove_proxies=True)
    assert stats["columns_reconstructed"] == 4
    assert stats["removed_proxy_count"] == 4
    assert len(list(loaded.modelspace().query("ACAD_PROXY_ENTITY"))) == 0
    assert len(list(loaded.blocks.get("STD_ROT_COL_BLK").query("ACAD_PROXY_ENTITY"))) == 0

    # Verify block-internal reconstructed column (9FD1): 4 vertices, 600x800 edges, 45 deg, exact 480,000 mm^2 area!
    blk_polys = [e for e in loaded.blocks.get("STD_ROT_COL_BLK") if e.dxftype() == "LWPOLYLINE" and e.dxf.layer == "ARCH-COLUMN"]
    assert len(blk_polys) == 1 and bool(blk_polys[0].closed)
    bp_pts = [(float(p[0]), float(p[1])) for p in blk_polys[0].get_points("xy")]
    assert len(bp_pts) == 4
    bp_edges = sorted(math.hypot(bp_pts[(i + 1) % 4][0] - bp_pts[i][0], bp_pts[(i + 1) % 4][1] - bp_pts[i][1]) for i in range(4))
    assert bp_edges == pytest.approx([600.0, 600.0, 800.0, 800.0], abs=0.05)
    assert _polygon_shoelace_area(bp_pts) == pytest.approx(480_000.0, abs=5.0)
    e0_ang = math.degrees(math.atan2(bp_pts[1][1] - bp_pts[0][1], bp_pts[1][0] - bp_pts[0][0])) % 90.0
    assert e0_ang == pytest.approx(45.0, abs=0.05)

    # Verify modelspace reconstructed columns (9FD2: 480,000 mm^2, 9FD3: L-shape 270,000 mm^2, 9FD4: 480,000 mm^2)
    msp_polys = [e for e in loaded.modelspace() if e.dxftype() == "LWPOLYLINE" and e.dxf.layer == "ARCH-COLUMN"]
    assert len(msp_polys) == 3
    msp_areas = sorted(_polygon_shoelace_area([(float(p[0]), float(p[1])) for p in pl.get_points("xy")]) for pl in msp_polys)
    assert msp_areas == pytest.approx([270_000.0, 480_000.0, 480_000.0], abs=5.0)


# ==============================================================================
# 2. HVAC Hydraulic Velocity/Friction Limits & Direct-Return (`异程式`) Topology
# ==============================================================================


def test_hvac_hydraulic_table_exceedance_truthful_notes_and_auditor_enforcement(tmp_path: Path) -> None:
    """Verify 12F x 24 risers @ 75/72.5 C (v=1.923 m/s > 1.5 m/s, Rm=247.16 Pa/m > 70 Pa/m) fails cleanly & never lies."""
    # 1. `select_hvac_pipe_diameter` returns `within_limits`, `max_velocity_m_s`, `max_specific_friction_pa_m` on all calls
    zero_hyd = select_hvac_pipe_diameter(0.0, is_main=True)
    assert zero_hyd["within_limits"] is True
    assert zero_hyd["max_velocity_m_s"] == pytest.approx(0.8)
    assert zero_hyd["max_specific_friction_pa_m"] == pytest.approx(70.0)

    ok_hyd = select_hvac_pipe_diameter(6500.0, is_main=True)
    assert ok_hyd["dn"] == "DN65"
    assert ok_hyd["within_limits"] is True
    assert ok_hyd["velocity_m_s"] <= ok_hyd["max_velocity_m_s"]
    assert ok_hyd["specific_friction_pa_m"] <= ok_hyd["max_specific_friction_pa_m"]

    exceed_hyd = select_hvac_pipe_diameter(129954.0, is_main=True)
    assert exceed_hyd["dn"] == "DN150"
    assert exceed_hyd["velocity_m_s"] == pytest.approx(1.923, abs=0.01)
    assert exceed_hyd["specific_friction_pa_m"] == pytest.approx(247.16, abs=0.5)
    assert exceed_hyd["max_velocity_m_s"] == pytest.approx(1.5)
    assert exceed_hyd["max_specific_friction_pa_m"] == pytest.approx(70.0)
    assert exceed_hyd["within_limits"] is False

    # 2. HTTP `/api/v1/hvac/generate` reproducer: 12F, 24 risers, 75 / 72.5 C (`delta_t = 2.5 C`)
    app = create_mcp_http_app(workspace_root=tmp_path)
    try:
        client = TestClient(app)
        for sheet_mode in ("schedule", "axonometric"):
            resp = client.post(
                "/api/v1/hvac/generate",
                json={
                    "mode": sheet_mode,
                    "project_name": "超限大流量测试楼",
                    "floors": 12,
                    "riser_count": 24,
                    "supply_temp_c": 75.0,
                    "return_temp_c": 72.5,
                },
            )
            assert resp.status_code == 422, resp.text
            body = resp.json()
            assert body["status"] == "failed"
            assert body["audit_passed"] is False
            assert body["overall_passed"] is False
            assert body["parameters"]["hydraulic_sizing_exceeded"] is True
            assert len(body["parameters"]["hydraulic_exceedances"]) >= 1
            assert body["topology_validation"]["valid"] is False
            assert body["hvac_audit"]["passed"] is False
            assert body["drawing_set_audit"]["overall_passed"] is False
            assert any(i["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED" for i in body["topology_validation"]["issues"])
            assert any(i["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED" for i in body["hvac_audit"]["issues"])

            # Verify zero false `1.923m/s≤1.5m/s` strings in model JSON or DXF entities!
            out_dxf = Path(body["dxf_path"])
            model_json = out_dxf.parent / "hvac-network-model.json"
            raw_model_txt = model_json.read_text(encoding="utf-8")
            assert "1.923m/s≤1.5m/s" not in raw_model_txt
            assert "1.923 m/s ≤ 1.5 m/s" not in raw_model_txt
            assert "[超限]" in raw_model_txt

            dxf_doc = ezdxf.readfile(out_dxf)
            dxf_joined = " ".join(str(e.dxf.get("text", "")) for e in dxf_doc.modelspace() if e.dxftype() == "TEXT")
            assert "1.923m/s≤1.5m/s" not in dxf_joined

        # 3. Standalone DXF tamper check: false inequality `1.923m/s≤1.5m/s` caught even without `model`!
        ok_resp = client.post("/api/v1/hvac/generate", json={"mode": "schedule", "floors": 4, "riser_count": 4})
        assert ok_resp.status_code == 200, ok_resp.text
        ok_body = ok_resp.json()
        assert ok_body["status"] == "generated"
        assert ok_body["overall_passed"] is True

        tampered_dxf = tmp_path / "tampered_false_ineq.dxf"
        tdoc = ezdxf.readfile(Path(ok_body["dxf_path"]))
        tdoc.modelspace().add_text("总干管设计流速 1.923m/s≤1.5m/s", dxfattribs={"layer": "HVAC-TEXT", "height": 2.5}).set_placement((40.0, 20.0))
        tdoc.saveas(tampered_dxf)
        tampered_rep = audit_single_hvac_dxf(tampered_dxf)
        assert tampered_rep["passed"] is False
        assert any(i["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED" for i in tampered_rep["issues"])
    finally:
        app.state.job_manager.shutdown()

    # 4. Existing comprehensive case (`cases/hvac-comprehensive-building`) passes with zero regressions
    case_model_p = REPO_ROOT / "cases" / "hvac-comprehensive-building" / "intermediate" / "network_model" / "heating_network_model.json"
    case_dxf_dir = REPO_ROOT / "cases" / "hvac-comprehensive-building" / "output" / "dxf"
    if case_model_p.is_file() and case_dxf_dir.is_dir():
        case_model = HeatingNetworkModel.load_json(case_model_p)
        case_topo = validate_heating_network_model(case_model)
        assert case_topo["valid"] is True, case_topo["issues"]
        case_audit = audit_hvac_drawing_set(
            case_model,
            {
                "plan_1f": case_dxf_dir / "暖施-01_首层供暖平面图.dxf",
                "plan_2_4f": case_dxf_dir / "暖施-02_二至四层供暖平面图.dxf",
                "plan_5f": case_dxf_dir / "暖施-03_五层供暖平面图.dxf",
                "axonometric": case_dxf_dir / "暖施-04_供暖系统轴测图.dxf",
                "notes_schedule": case_dxf_dir / "暖施-05_设计说明及设备材料表.dxf",
            },
        )
        assert case_audit["overall_passed"] is True, case_audit["issues"]


def test_hvac_direct_return_topology_validation_and_contradiction_guard(tmp_path: Path) -> None:
    """Verify `异程式` / `direct` / `direct_return` passes without `total_return_main` and rejects contradictory `Z1`."""
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="北侧1跨",
            room_range="101～201",
            side="north",
            bay_index=0,
            x_mm=6000.0,
            y_mm=15000.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=2800,
            flow_kg_h=96,
            total_room_sections=32,
            sections_by_floor={"1F": 16, "2F": 16},
            diameters_by_segment={"2F_to_1F": "DN15", "1F_to_main": "DN20"},
            loop_dp_kpa=16.0,
            balancing_dp_pa=350,
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧2跨",
            room_range="102～202",
            side="south",
            bay_index=1,
            x_mm=13200.0,
            y_mm=600.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=2800,
            flow_kg_h=96,
            total_room_sections=32,
            sections_by_floor={"1F": 16, "2F": 16},
            diameters_by_segment={"2F_to_1F": "DN15", "1F_to_main": "DN20"},
            loop_dp_kpa=17.2,
            balancing_dp_pa=0,
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-101", 1, "101", "办公室", "L1", "TZ4-6-5", 16, (16,), 7200.0, 15000.0, 0.0),
        RadiatorGroupNode("RAD-201", 2, "201", "办公室", "L1", "TZ4-6-5", 16, (16,), 7200.0, 15000.0, 3.3),
        RadiatorGroupNode("RAD-102", 1, "102", "办公室", "L2", "TZ4-6-5", 16, (16,), 14400.0, 600.0, 0.0),
        RadiatorGroupNode("RAD-202", 2, "202", "办公室", "L2", "TZ4-6-5", 16, (16,), 14400.0, 600.0, 3.3),
    ]
    direct_segs = [
        PipeSegmentEdge("g1", "supply_main", "DN32", (0.0, 8000.0, 6100.0), (6000.0, 8000.0, 6100.0), 6.0, 192, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN25", (6000.0, 8000.0, 6100.0), (13200.0, 8000.0, 6100.0), 7.2, 96, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h2", "return_main", "DN25", (13200.0, 8000.0, -500.0), (6000.0, 8000.0, -500.0), 7.2, 96, from_node="MR1", to_node="MR0"),
        PipeSegmentEdge("h1", "return_main", "DN32", (6000.0, 8000.0, -500.0), (0.0, 8000.0, -500.0), 6.0, 192, from_node="MR0", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN20", (5850.0, 15000.0, 6100.0), (5850.0, 15000.0, 200.0), 5.9, 96, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN20", (6150.0, 15000.0, 4000.0), (6150.0, 15000.0, -500.0), 4.5, 96, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN20", (13050.0, 600.0, 6100.0), (13050.0, 600.0, 200.0), 5.9, 96, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN20", (13350.0, 600.0, 4000.0), (13350.0, 600.0, -500.0), 4.5, 96, from_node="L2_R", to_node="MR1"),
    ]
    for rad in radiators:
        direct_segs.append(PipeSegmentEdge(f"BS-{rad.node_id}", "branch_supply", "DN15", (0.0, 0.0, 0.0), (1.0, 1.0, 0.0), 1.4, 48, from_node=f"{rad.riser_id}_S", to_node=rad.node_id))
        direct_segs.append(PipeSegmentEdge(f"BR-{rad.node_id}", "branch_return", "DN15", (1.0, 1.0, 0.0), (0.0, 0.0, 0.0), 1.4, 48, from_node=rad.node_id, to_node=f"{rad.riser_id}_R"))

    for arr_token in ("异程式", "direct", "direct_return"):
        direct_model = HeatingNetworkModel(
            schema="hvac-network-model/v1",
            project_name="异程式验证楼",
            organization="测试院",
            advisors="",
            design_standard="GB 50736-2012",
            parameters={
                "supply_temp_c": 75.0,
                "return_temp_c": 50.0,
                "total_heat_load_kw": 5.6,
                "design_flow_kg_h": 192,
                "total_radiator_sections": 64,
                "total_radiator_groups": 4,
                "return_arrangement": arr_token,
            },
            building_grid={"building_length_mm": 18000.0, "building_width_mm": 16000.0, "floors": {}},
            risers=risers,
            radiators=radiators,
            pipe_segments=list(direct_segs),
            devices=[SpecialtyDeviceNode("D1", "expansion_tank", "膨胀水箱", "0.15m³", 1, 2, (-1000.0, 8000.0, 8000.0))],
            schedule_entries=[ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "64", "窗下明装")],
            design_notes=["1. 本工程采用上供下回异程式双管热水供暖系统。"],
        )
        res_ok = validate_heating_network_model(direct_model)
        assert res_ok["valid"] is True, res_ok["issues"]

        # Contradiction: direct-return model carrying `total_return_main` MUST fail with DIRECT_RETURN_HAS_TOTAL_RETURN_MAIN
        contradict_model = HeatingNetworkModel.from_dict(direct_model.to_dict())
        contradict_model.pipe_segments.append(
            PipeSegmentEdge("Z1", "total_return_main", "DN32", (13200.0, 7500.0, -650.0), (0.0, 7500.0, -650.0), 13.2, 192, from_node="MR1", to_node="THERMAL_ENTRANCE")
        )
        res_bad = validate_heating_network_model(contradict_model)
        assert res_bad["valid"] is False
        assert any(i["code"] == "DIRECT_RETURN_HAS_TOTAL_RETURN_MAIN" for i in res_bad["issues"])

    # Reverse-return ("同程式") without `total_return_main` still fails with MISSING_PIPE_ROLE
    rev_missing_z1 = HeatingNetworkModel.from_dict(direct_model.to_dict())
    rev_missing_z1.parameters["return_arrangement"] = "同程式"
    res_rev_missing = validate_heating_network_model(rev_missing_z1)
    assert res_rev_missing["valid"] is False
    assert any(i["code"] == "MISSING_PIPE_ROLE" and "total_return_main" in i["message"] for i in res_rev_missing["issues"])

    sched_dxf = tmp_path / "direct_sched.dxf"
    generate_hvac_notes_and_schedule_sheet(direct_model, sched_dxf)
    set_rep = audit_hvac_drawing_set(direct_model, {"notes_schedule": sched_dxf}, expected_sheet_keys=("notes_schedule",))
    assert set_rep["overall_passed"] is True, set_rep["issues"]


# ==============================================================================
# 3. 3D Narrow-Rib / Thin-Feature (1.0 mm & 0.4 mm, Axis-Aligned & 45° Rotated) Clash
# ==============================================================================


@pytest.mark.parametrize(
    ("rib_width_mm", "rib_angle_a_deg", "rib_angle_b_deg"),
    [
        (1.0, 0.0, 90.0),
        (0.4, 0.0, 90.0),
        (0.4, 45.0, 135.0),
    ],
)
def test_3d_narrow_rib_interpenetration_detected_on_both_glb_and_step(
    tmp_path: Path,
    rib_width_mm: float,
    rib_angle_a_deg: float,
    rib_angle_b_deg: float,
) -> None:
    """Verify 1.0 mm and 0.4 mm wide crossing ribs with 5.0 mm Z-overlap fail BOTH GLB and STEP mate verification."""
    # Off-center rib crossing at (13.37, -8.63) inside [-50..50] x [-50..50] plates so 19x19 grid & long centroids miss it!
    cross_x, cross_y = 13.37, -8.63

    # Part A: 100x100 base plate z=[0, 10] + corner contact post z=[10, 25] + narrow rib z=[10, 20]
    base_a = _make_oriented_box_mesh(0.0, 0.0, 0.0, 10.0, 100.0, 100.0)
    post_a = _make_oriented_box_mesh(-38.0, -38.0, 10.0, 25.0, 14.0, 14.0)
    rib_a = _make_oriented_box_mesh(cross_x, cross_y, 10.0, 20.0, 80.0, rib_width_mm, angle_deg=rib_angle_a_deg)
    part_a = combine_solid_meshes([base_a, post_a, rib_a])

    # Part B: 100x100 upper plate z=[25, 35] (touching post_a top at z=25.0!) + orthogonal narrow rib z=[15, 25]
    # -> Exact Z-overlap of the two ribs is z in [15.0, 20.0] => 5.0 mm!
    plate_b = _make_oriented_box_mesh(0.0, 0.0, 25.0, 35.0, 100.0, 100.0)
    rib_b = _make_oriented_box_mesh(cross_x, cross_y, 15.0, 25.0, 80.0, rib_width_mm, angle_deg=rib_angle_b_deg)
    part_b = combine_solid_meshes([plate_b, rib_b])

    assert _audit_part_mesh_topology(part_a)["watertight"] is True
    assert _audit_part_mesh_topology(part_b)["watertight"] is True

    mates = [
        MateConstraintSpec(
            mate_id="mate_plate_contact",
            kind="face_contact",
            parent="part_a.top_face",
            child="part_b.flange_seat",
        )
    ]

    tag = f"w{rib_width_mm:g}_a{rib_angle_a_deg:g}"
    clash_glb = export_assembly_glb(
        [("part_a", part_a, (0.7, 0.7, 0.8, 1.0)), ("part_b", part_b, (0.8, 0.6, 0.5, 1.0))],
        tmp_path / f"rib_clash_{tag}.glb",
    )
    clash_step = export_assembly_step(
        [("part_a", part_a), ("part_b", part_b)],
        tmp_path / f"rib_clash_{tag}.step",
    )

    ver_clash = verify_mates_from_exported_3d(clash_glb, mates, step_path=clash_step)
    assert ver_clash["passed"] is False
    assert ver_clash["interpenetration_free"] is False
    assert ver_clash["max_interpenetration_mm"] == pytest.approx(5.0, abs=0.1)

    for fmt in ("glb", "step"):
        fv = ver_clash["format_verifications"][fmt]
        assert fv["passed"] is False, f"{fmt} missed {rib_width_mm} mm rib clash"
        assert fv["interpenetration_free"] is False
        assert fv["max_interpenetration_mm"] == pytest.approx(5.0, abs=0.1)

    # Shift both post_a top and part_b up by +5.0 mm so ribs merely kiss at z=20.0 (0.0 mm interpenetration) -> MUST PASS!
    post_a_clear = _make_oriented_box_mesh(-38.0, -38.0, 10.0, 30.0, 14.0, 14.0)
    part_a_clear = combine_solid_meshes([base_a, post_a_clear, rib_a])
    part_b_clear = transform_solid_mesh(part_b, translate=(0.0, 0.0, 5.0))
    clear_glb = export_assembly_glb(
        [("part_a", part_a_clear, (0.7, 0.7, 0.8, 1.0)), ("part_b", part_b_clear, (0.8, 0.6, 0.5, 1.0))],
        tmp_path / f"rib_clear_{tag}.glb",
    )
    clear_step = export_assembly_step(
        [("part_a", part_a_clear), ("part_b", part_b_clear)],
        tmp_path / f"rib_clear_{tag}.step",
    )
    ver_clear = verify_mates_from_exported_3d(clear_glb, mates, step_path=clear_step)
    assert ver_clear["passed"] is True, ver_clear
    assert ver_clear["interpenetration_free"] is True
    assert ver_clear["max_interpenetration_mm"] == pytest.approx(0.0, abs=1e-4)


def test_valid_bolted_flange_and_bearing_cap_assemblies_still_pass_zero_interpenetration(tmp_path: Path) -> None:
    """Confirm valid `FlangeBoltedJointConfig` and `BearingCapAssemblyConfig` assemblies report 0.0 mm interpenetration."""
    fl_cfg = FlangeBoltedJointConfig()
    fl_fstack = solve_fastener_stack(FLANGE_JOINT_MATE_SPEC.fastener_rule, fl_cfg.fastener_size, grip_thickness_mm=39.0)
    fl_parts = _build_flange_joint_3d_parts(fl_cfg, fl_fstack)
    fl_glb = export_assembly_glb(fl_parts, tmp_path / "flange_valid.glb")
    fl_step = export_assembly_step([(n, m) for n, m, _ in fl_parts], tmp_path / "flange_valid.step")
    fl_ver = verify_mates_from_exported_3d(fl_glb, FLANGE_JOINT_MATE_SPEC.mates, step_path=fl_step)
    assert fl_ver["passed"] is True, fl_ver
    assert fl_ver["interpenetration_free"] is True
    assert fl_ver["max_interpenetration_mm"] == pytest.approx(0.0, abs=1e-4)

    bc_cfg = BearingCapAssemblyConfig()
    bc_fstack = solve_fastener_stack(BEARING_CAP_MATE_SPEC.fastener_rule, bc_cfg.fastener_size, grip_thickness_mm=10.5)
    bc_parts = _build_bearing_cap_3d_parts(bc_cfg, bc_fstack)
    bc_glb = export_assembly_glb(bc_parts, tmp_path / "bearing_cap_valid.glb")
    bc_step = export_assembly_step([(n, m) for n, m, _ in bc_parts], tmp_path / "bearing_cap_valid.step")
    bc_ver = verify_mates_from_exported_3d(bc_glb, BEARING_CAP_MATE_SPEC.mates, step_path=bc_step)
    assert bc_ver["passed"] is True, bc_ver
    assert bc_ver["interpenetration_free"] is True
    assert bc_ver["max_interpenetration_mm"] == pytest.approx(0.0, abs=1e-4)
