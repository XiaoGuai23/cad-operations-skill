"""Wave 12 (WP-12C) Integration, Differential Parity & Performance Regression Suite.

Covers all Round 12 WP-12C engineering fixes and large-scale performance gates:
1. `[P0-5] R12-TZ-2THETA-BUCKET-1DEG-NORMAL-DRIFT-ROOM-VANISHES`:
   - Zero-aligned cyclic `2θ` angle bucketing (`0°` -> bucket `0` center, `90°` -> bucket `45` center, `0.000°` drift)
     plus 2D spatial endpoint/segment indexing and exact local-normal distance evaluation;
   - `16m × 6m` (`96 m²`) & `26m × 6m` (`156 m²`) halls with `900 mm` doorway and `120 m` double-line facades at
     `0°`, `90°`, `31.0°` oblique (with large global coordinate offset), and `89.7°`/`90.3°` near-vertical angles.
2. `[P1-11] R12-TZ-RING-CORRIDOR-MULTI-INNER-ROOMS-DROPPED`:
   - Odd-depth (`depth % 2 == 1`) topological indoor-core vs outdoor-courtyard disambiguation:
     explicit courtyard/atrium labels (`中庭`/`天井`/`采光井`/`内院`/`室外`/`COURTYARD`/`ATRIUM`), explicit indoor labels,
     unlabeled partitioned multi-room cores (`rooms=3`: `108 + 18 + 18 m²`, core walls marked indoor), single core room
     connected via `DOOR` / healed doorway, and backward-compatible single isolated courtyard + `depth=2` pavilion.
3. `[W12-Perf-4]` TianZheng Commercial Complex Spatial Index Acceleration:
   - `256` rooms (`16×16`) in `< 35.0 * ci_mult ms` and `500` rooms (`25×20`, `>3,000` wall lines) in `< 80.0 * ci_mult ms`.
4. `[P0-6] R12-PID-FAST-LOADER-NONUNIFORM-CIRCLE-CORRUPTS-NETLIST`:
   - `_try_fast_load_ascii_pid_dxf` full `INSERT` `ATTRIB..SEQEND` + `ATTDEF` + UTF-8 BOM support;
   - Exact 2D affine matrix ellipse expansion of non-uniformly scaled `CIRCLE`/`ARC` blocks without `.virtual_entities()`,
     never swallowing `AttributeError`, 100% parity with `ezdxf`, and `W11-Perf-2` plant P&ID `< 30.0 * ci_mult ms`.
5. `[W12-Perf-3]` 50-View Multi-Scale A0 Auto-Packing (`pack_sheet_views`):
   - Inlined 4-tuple open-interval intersection, incremental dominance pruning, and per-margin incremental free-space
     maintenance solving 50 views on A0 (`0` overflow, `0` collision, utilization `>= 88%`) in `< 20.0 * ci_mult ms`.
"""

from __future__ import annotations

from collections.abc import Callable
import gc
import math
import os
from pathlib import Path
import statistics
import time
from typing import TypeVar

import ezdxf
import pytest

from cad_skill_core.civil import sheet_packer as sp
from cad_skill_core.hvac import tianzheng_graph as tg
from cad_skill_core.process import netlist as pn

_T = TypeVar("_T")


def _ci_mult() -> float:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return 6.0 if os.name == "nt" else 4.0
    return 1.0


def _measure_median_ms(fn: Callable[[], _T], *, limit_ms: float | None = None, runs: int = 3) -> tuple[_T, float]:
    """Run warm-up + `runs` GC-stabilized samples and return `(last_result, median_ms)` (with 1 retry on OS spike)."""
    last_res = fn()
    for attempt in range(2):
        samples: list[float] = []
        for _ in range(runs):
            gc.collect()
            t0 = time.perf_counter()
            last_res = fn()
            samples.append((time.perf_counter() - t0) * 1000.0)
        med_ms = float(statistics.median(samples))
        if limit_ms is None or med_ms < limit_ms or attempt == 1:
            return last_res, med_ms
    return last_res, med_ms


def _build_commercial_complex_dxf(path: Path, nx: int, ny: int) -> dict[str, int]:
    """Build `nx × ny` commercial complex with double-line walls, interior doorways, room texts, and grid axes."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    doc.layers.add("WALL", color=7)
    doc.layers.add("WINDOW_DOOR", color=3)
    doc.layers.add("PUB_TEXT", color=2)
    doc.layers.add("AXIS", color=1)

    room_w = 4800.0
    room_h = 4200.0
    half_t = 100.0
    door_w = 900.0
    wall_lines = 0

    for j in range(ny + 1):
        y = j * room_h
        is_ext = j == 0 or j == ny
        for i in range(nx):
            x0 = i * room_w
            x1 = (i + 1) * room_w
            if is_ext:
                msp.add_line((x0, y - half_t), (x1, y - half_t), dxfattribs={"layer": "WALL"})
                msp.add_line((x0, y + half_t), (x1, y + half_t), dxfattribs={"layer": "WALL"})
                wall_lines += 2
            else:
                dx0 = x0 + 1800.0
                dx1 = dx0 + door_w
                for s0, s1 in ((x0, dx0), (dx1, x1)):
                    msp.add_line((s0, y - half_t), (s1, y - half_t), dxfattribs={"layer": "WALL"})
                    msp.add_line((s0, y + half_t), (s1, y + half_t), dxfattribs={"layer": "WALL"})
                    wall_lines += 2
                msp.add_arc((dx0, y), radius=door_w, start_angle=0.0, end_angle=90.0, dxfattribs={"layer": "WINDOW_DOOR"})

    for i in range(nx + 1):
        x = i * room_w
        for j in range(ny):
            y0 = j * room_h
            y1 = (j + 1) * room_h
            msp.add_line((x - half_t, y0), (x - half_t, y1), dxfattribs={"layer": "WALL"})
            msp.add_line((x + half_t, y0), (x + half_t, y1), dxfattribs={"layer": "WALL"})
            wall_lines += 2

    for j in range(ny):
        for i in range(nx):
            cx = (i + 0.5) * room_w
            cy = (j + 0.5) * room_h
            msp.add_text(
                f"商铺{j + 1:02d}-{i + 1:02d}",
                dxfattribs={"layer": "PUB_TEXT", "height": 300.0, "insert": (cx, cy)},
            )

    for i in range(nx + 1):
        x = i * room_w
        msp.add_line((x, -2000.0), (x, ny * room_h + 2000.0), dxfattribs={"layer": "AXIS"})
    for j in range(ny + 1):
        y = j * room_h
        msp.add_line((-2000.0, y), (nx * room_w + 2000.0, y), dxfattribs={"layer": "AXIS"})

    doc.saveas(path)
    return {"rooms_expected": nx * ny, "wall_lines": wall_lines}


def test_wp12c_tianzheng_zero_aligned_2theta_exact_normal_hall_and_120m_facade(tmp_path: Path) -> None:
    # 1. Exact orthogonal alignment of cyclic angle buckets 0 (0°) and 45 (90°)
    assert tg._WALL_ANG_NORMALS[0] == pytest.approx((0.0, 1.0), abs=1e-12)
    assert tg._WALL_ANG_NORMALS[45] == pytest.approx((-1.0, 0.0), abs=1e-12)
    assert tg._undirected_wall_dir_and_bucket(1000.0, 0.0)[2] == 0
    assert tg._undirected_wall_dir_and_bucket(-1000.0, 0.0)[2] == 0
    assert tg._undirected_wall_dir_and_bucket(math.cos(math.radians(179.7)), math.sin(math.radians(179.7)))[2] == 0
    assert tg._undirected_wall_dir_and_bucket(0.0, 1000.0)[2] == 45
    assert tg._undirected_wall_dir_and_bucket(math.cos(math.radians(89.7)), math.sin(math.radians(89.7)))[2] == 45
    assert tg._undirected_wall_dir_and_bucket(math.cos(math.radians(90.3)), math.sin(math.radians(90.3)))[2] == 45

    # 2. 16m × 6m (96 m²) & 26m × 6m (156 m²) halls with 900mm door gap across 0°, 90°, 31.0° (bucket boundary + far shift), 89.7°
    for span_x, expected_area in ((16000.0, 96.0), (26000.0, 156.0)):
        for ang_deg, shift_xy in (
            (0.0, (0.0, 0.0)),
            (90.0, (0.0, 0.0)),
            (31.0, (250_000.0, 180_000.0)),
            (89.7, (-120_000.0, 90_000.0)),
        ):
            rad = math.radians(ang_deg)
            ca, sa = math.cos(rad), math.sin(rad)
            ox, oy = shift_xy

            def _xf(px: float, py: float) -> tuple[float, float]:
                return (ox + px * ca - py * sa, oy + px * sa + py * ca)

            doc = ezdxf.new("R2010")
            doc.header["$INSUNITS"] = 4
            doc.layers.add("WALL")
            doc.layers.add("DOOR")
            msp = doc.modelspace()
            d_x0 = 3000.0
            d_x1 = 3900.0
            msp.add_line(_xf(0.0, 0.0), _xf(d_x0, 0.0), dxfattribs={"layer": "WALL"})
            msp.add_line(_xf(d_x1, 0.0), _xf(span_x, 0.0), dxfattribs={"layer": "WALL"})
            msp.add_arc(_xf(d_x0, 0.0), 900.0, ang_deg, ang_deg + 90.0, dxfattribs={"layer": "DOOR"})
            msp.add_line(_xf(d_x0, 0.0), _xf(d_x0, 900.0), dxfattribs={"layer": "DOOR"})
            msp.add_line(_xf(span_x, 0.0), _xf(span_x, 6000.0), dxfattribs={"layer": "WALL"})
            msp.add_line(_xf(span_x, 6000.0), _xf(0.0, 6000.0), dxfattribs={"layer": "WALL"})
            msp.add_line(_xf(0.0, 6000.0), _xf(0.0, 0.0), dxfattribs={"layer": "WALL"})
            msp.add_text("报告厅", dxfattribs={"insert": _xf(0.5 * span_x, 3000.0), "height": 300.0})
            p_hall = tmp_path / f"hall_{int(span_x)}_{ang_deg:.1f}.dxf"
            doc.saveas(p_hall)

            res = tg.build_tianzheng_bim_graph(p_hall, wall_gap_heal_mm=1200.0)
            assert len(res["rooms"]) == 1, f"Failed for span={span_x}, ang={ang_deg}"
            assert res["rooms"][0]["area_m2"] == pytest.approx(expected_area, abs=0.25)
            assert res["rooms"][0]["room_name"] == "报告厅"

    # 3. 120m double-line exterior facade paired with segmented inner faces -> collapses to 1 centerline wall at any angle
    for ang_deg in (0.0, 90.0, 31.0, 89.7, 90.3):
        rad = math.radians(ang_deg)
        ca, sa = math.cos(rad), math.sin(rad)

        def _xf_f(px: float, py: float) -> tuple[float, float]:
            return (100_000.0 + px * ca - py * sa, -80_000.0 + px * sa + py * ca)

        doc_f = ezdxf.new("R2010")
        doc_f.header["$INSUNITS"] = 4
        doc_f.layers.add("WALL")
        mspf = doc_f.modelspace()
        mspf.add_line(_xf_f(0.0, 0.0), _xf_f(120_000.0, 0.0), dxfattribs={"layer": "WALL"})
        mspf.add_line(_xf_f(200.0, 200.0), _xf_f(5_000.0, 200.0), dxfattribs={"layer": "WALL"})
        mspf.add_line(_xf_f(5_200.0, 200.0), _xf_f(119_800.0, 200.0), dxfattribs={"layer": "WALL"})
        p_fac = tmp_path / f"facade_120m_{ang_deg:.1f}.dxf"
        doc_f.saveas(p_fac)

        rf = tg.build_tianzheng_bim_graph(p_fac)
        assert len(rf["walls"]) == 1, f"120m facade failed pairing at ang={ang_deg}: {rf['walls']}"
        assert rf["walls"][0]["thickness_mm"] == pytest.approx(200.0, abs=1.0)
        assert rf["walls"][0]["length_mm"] == pytest.approx(120_000.0, abs=5.0)


def test_wp12c_tianzheng_ring_corridor_multi_inner_core_rooms_doorway_and_courtyard_semantics(tmp_path: Path) -> None:
    # 1. Unlabeled ring corridor (108 m²) enclosing 2 partitioned core rooms (18 m² + 18 m²) -> rooms = 3!
    doc_ring = ezdxf.new("R2010")
    doc_ring.header["$INSUNITS"] = 4
    doc_ring.layers.add("WALL")
    msp = doc_ring.modelspace()
    for p0, p1 in (
        ((0.0, 0.0), (12000.0, 0.0)),
        ((12000.0, 0.0), (12000.0, 12000.0)),
        ((12000.0, 12000.0), (0.0, 12000.0)),
        ((0.0, 12000.0), (0.0, 0.0)),
    ):
        msp.add_line(p0, p1, dxfattribs={"layer": "WALL"})
    for p0, p1 in (
        ((3000.0, 3000.0), (9000.0, 3000.0)),
        ((9000.0, 3000.0), (9000.0, 9000.0)),
        ((9000.0, 9000.0), (3000.0, 9000.0)),
        ((3000.0, 9000.0), (3000.0, 3000.0)),
        ((6000.0, 3000.0), (6000.0, 9000.0)),
    ):
        msp.add_line(p0, p1, dxfattribs={"layer": "WALL"})

    p_unlbl = tmp_path / "ring_2inner_unlabeled.dxf"
    doc_ring.saveas(p_unlbl)
    res_u = tg.build_tianzheng_bim_graph(p_unlbl)
    rooms_u = sorted(res_u["rooms"], key=lambda r: -r["area_m2"])
    assert len(rooms_u) == 3
    assert [round(r["area_m2"], 2) for r in rooms_u] == [108.0, 18.0, 18.0]
    # Outer ring has 48m outer exterior walls ONLY; inner core rooms have 0m exterior walls!
    assert rooms_u[0]["exterior_wall_length_m"] == pytest.approx(48.0, abs=0.1)
    assert rooms_u[1]["exterior_wall_length_m"] == pytest.approx(0.0, abs=0.05)
    assert rooms_u[2]["exterior_wall_length_m"] == pytest.approx(0.0, abs=0.05)
    assert set(rooms_u[0]["adjacent_rooms"]) == {rooms_u[1]["room_id"], rooms_u[2]["room_id"]}
    assert rooms_u[2]["room_id"] in rooms_u[1]["adjacent_rooms"]
    core_walls = [
        w
        for w in res_u["walls"]
        if 2900.0 <= min(w["x1"], w["x2"]) and max(w["x1"], w["x2"]) <= 9100.0
        and 2900.0 <= min(w["y1"], w["y2"]) and max(w["y1"], w["y2"]) <= 9100.0
    ]
    assert core_walls and all(w["is_exterior"] is False for w in core_walls)

    # 2. Labeled core rooms ("电梯厅", "楼梯间") -> rooms = 3 with exact names
    msp.add_text("电梯厅", dxfattribs={"insert": (4500.0, 6000.0), "height": 300.0})
    msp.add_text("楼梯间", dxfattribs={"insert": (7500.0, 6000.0), "height": 300.0})
    p_lbl = tmp_path / "ring_2inner_labeled.dxf"
    doc_ring.saveas(p_lbl)
    res_l = tg.build_tianzheng_bim_graph(p_lbl)
    assert len(res_l["rooms"]) == 3
    assert {"电梯厅", "楼梯间"}.issubset({r["room_name"] for r in res_l["rooms"]})

    # 3. Single unlabeled core room connected via a 900mm doorway -> recognized as indoor room (rooms = 2: 108 + 36 m²)!
    doc_door_core = ezdxf.new("R2010")
    doc_door_core.header["$INSUNITS"] = 4
    doc_door_core.layers.add("WALL")
    doc_door_core.layers.add("DOOR")
    md = doc_door_core.modelspace()
    md.add_lwpolyline([(0, 0), (12000, 0), (12000, 12000), (0, 12000)], close=True, dxfattribs={"layer": "WALL"})
    md.add_line((3000, 3000), (5550, 3000), dxfattribs={"layer": "WALL"})
    md.add_line((6450, 3000), (9000, 3000), dxfattribs={"layer": "WALL"})
    md.add_arc((5550, 3000), 900, 0, 90, dxfattribs={"layer": "DOOR"})
    md.add_lwpolyline([(9000, 3000), (9000, 9000), (3000, 9000), (3000, 3000)], close=False, dxfattribs={"layer": "WALL"})
    p_dcore = tmp_path / "ring_1core_with_door.dxf"
    doc_door_core.saveas(p_dcore)
    res_dc = tg.build_tianzheng_bim_graph(p_dcore, wall_gap_heal_mm=1200.0)
    rooms_dc = sorted(res_dc["rooms"], key=lambda r: -r["area_m2"])
    assert len(rooms_dc) == 2
    assert [round(r["area_m2"], 2) for r in rooms_dc] == [108.0, 36.0]
    assert rooms_dc[1]["exterior_wall_length_m"] == pytest.approx(0.0, abs=0.05)

    # 4. Explicit outdoor courtyard/atrium labels ("中庭", "ATRIUM") excluded from indoor rooms and mark inner walls exterior
    for lbl in ("中庭", "ATRIUM"):
        doc_at = ezdxf.new("R2010")
        doc_at.header["$INSUNITS"] = 4
        doc_at.layers.add("WALL")
        mat = doc_at.modelspace()
        mat.add_lwpolyline([(0, 0), (12000, 0), (12000, 12000), (0, 12000)], close=True, dxfattribs={"layer": "WALL"})
        mat.add_lwpolyline([(3000, 3000), (9000, 3000), (9000, 9000), (3000, 9000)], close=True, dxfattribs={"layer": "WALL"})
        mat.add_text(lbl, dxfattribs={"insert": (6000.0, 6000.0), "height": 300.0})
        p_at = tmp_path / f"ring_atrium_{lbl}.dxf"
        doc_at.saveas(p_at)
        res_at = tg.build_tianzheng_bim_graph(p_at)
        assert len(res_at["rooms"]) == 1
        assert res_at["rooms"][0]["area_m2"] == pytest.approx(108.0, abs=0.2)
        assert res_at["rooms"][0]["exterior_wall_length_m"] == pytest.approx(72.0, abs=0.2)


def test_wp12c_tianzheng_commercial_complex_256_and_500_rooms_spatial_index_perf(tmp_path: Path) -> None:
    ci_mult = _ci_mult()

    p_256 = tmp_path / "tz_256_rooms.dxf"
    meta_256 = _build_commercial_complex_dxf(p_256, nx=16, ny=16)
    doc_256 = ezdxf.readfile(p_256)
    g_256, dt_256_ms = _measure_median_ms(lambda: tg.build_tianzheng_bim_graph(doc_256), limit_ms=35.0 * ci_mult)

    assert len(g_256["rooms"]) == meta_256["rooms_expected"] == 256
    assert dt_256_ms < 35.0 * ci_mult, f"W12-Perf-4a 256 rooms took {dt_256_ms:.2f} ms >= {35.0 * ci_mult:.1f} ms"

    p_500 = tmp_path / "tz_500_rooms.dxf"
    meta_500 = _build_commercial_complex_dxf(p_500, nx=25, ny=20)
    assert meta_500["wall_lines"] >= 3040
    doc_500 = ezdxf.readfile(p_500)
    g_500, dt_500_ms = _measure_median_ms(lambda: tg.build_tianzheng_bim_graph(doc_500), limit_ms=80.0 * ci_mult)

    assert len(g_500["rooms"]) == meta_500["rooms_expected"] == 500
    assert dt_500_ms < 80.0 * ci_mult, f"W12-Perf-4b 500 rooms took {dt_500_ms:.2f} ms >= {80.0 * ci_mult:.1f} ms"


def test_wp12c_pid_fast_loader_nonuniform_circle_arc_attribs_bom_and_plant_perf(tmp_path: Path) -> None:
    ci_mult = _ci_mult()

    # 1. Exact Round 12 exploit + ATTRIB..SEQEND + ATTDEF parity on non-uniformly scaled PUMP_CENTRIFUGAL (xscale=1.5, yscale=1.0)
    for use_attrib in (False, True):
        doc = ezdxf.new("R2010")
        doc.layers.add("PIPING")
        doc.layers.add("EQUIP")
        blk = doc.blocks.new("PUMP_CENTRIFUGAL")
        blk.add_circle((0.0, 0.0), 10.0)
        blk.add_line((-10.0, 0.0), (10.0, 0.0))
        if use_attrib:
            blk.add_attdef("TAG", (0.0, 12.0), dxfattribs={"height": 3.0})
            blk.add_attdef("SERVICE", (0.0, -12.0), dxfattribs={"height": 2.5})
        msp = doc.modelspace()
        ins = msp.add_blockref(
            "PUMP_CENTRIFUGAL",
            (100.0, 50.0),
            dxfattribs={"layer": "EQUIP", "xscale": 1.5, "yscale": 1.0},
        )
        if use_attrib:
            ins.add_auto_attribs({"TAG": "P-101", "SERVICE": "FEED_WATER"})
        else:
            msp.add_text("P-101", dxfattribs={"insert": (100.0, 68.0), "height": 3.0})
        msp.add_line((0.0, 50.0), (85.0, 50.0), dxfattribs={"layer": "PIPING"})
        msp.add_line((115.0, 50.0), (200.0, 50.0), dxfattribs={"layer": "PIPING"})
        p_dxf = tmp_path / f"pid_nonuniform_pump_att_{use_attrib}.dxf"
        doc.saveas(p_dxf)

        assert pn._try_fast_load_ascii_pid_dxf(p_dxf) is not None
        nl_fast = pn.extract_pid_netlist(p_dxf)
        nl_ref = pn.extract_pid_netlist(ezdxf.readfile(p_dxf))
        assert nl_fast == nl_ref
        assert pn.verify_pid_netlist(nl_fast) == pn.verify_pid_netlist(nl_ref)

        comp = nl_fast["components"][0]
        assert comp["tag"] == "P-101"
        assert comp["bbox"] == [85.0, 40.0, 115.0, 60.0]
        assert len(comp["ports"]) == 2
        assert {p["net_id"] for p in comp["ports"]} == {"net_1", "net_2"}
        if use_attrib:
            assert comp["attribs"] == {"TAG": "P-101", "SERVICE": "FEED_WATER"}

    # 2. Rotated (30°) non-uniformly scaled block containing BOTH CIRCLE and ARC + ATTRIBs in a complete passing P&ID
    doc_rot = ezdxf.new("R2010")
    for lyr in ("PROCESS", "EQUIP"):
        doc_rot.layers.add(lyr)
    b_tk = doc_rot.blocks.new("TANK_BOX")
    b_tk.add_lwpolyline([(-8.0, -8.0), (8.0, -8.0), (8.0, 8.0), (-8.0, 8.0)], close=True)
    b_tk.add_attdef("TAG", (0.0, 10.0), dxfattribs={"height": 3.0})

    b_comp = doc_rot.blocks.new("COMPRESSOR_ELLIP")
    b_comp.add_circle((0.0, 0.0), 10.0)
    b_comp.add_arc((0.0, 0.0), 8.0, 30.0, 150.0)
    b_comp.add_point((-10.0, 0.0), dxfattribs={"layer": "PORT"})
    b_comp.add_point((10.0, 0.0), dxfattribs={"layer": "PORT"})
    b_comp.add_attdef("TAG", (0.0, 12.0), dxfattribs={"height": 3.0})

    mr = doc_rot.modelspace()
    ca30, sa30 = math.cos(math.radians(30.0)), math.sin(math.radians(30.0))
    p_in = (100.0 - 15.0 * ca30, 60.0 - 15.0 * sa30)
    p_out = (100.0 + 15.0 * ca30, 60.0 + 15.0 * sa30)
    t1 = mr.add_blockref("TANK_BOX", (20.0, p_in[1]), dxfattribs={"layer": "EQUIP"})
    t1.add_auto_attribs({"TAG": "TK-101"})
    c1 = mr.add_blockref(
        "COMPRESSOR_ELLIP",
        (100.0, 60.0),
        dxfattribs={"layer": "EQUIP", "xscale": 1.5, "yscale": 1.0, "rotation": 30.0},
    )
    c1.add_auto_attribs({"TAG": "C-101"})
    t2 = mr.add_blockref("TANK_BOX", (180.0, p_out[1]), dxfattribs={"layer": "EQUIP"})
    t2.add_auto_attribs({"TAG": "TK-102"})
    mr.add_line((28.0, p_in[1]), p_in, dxfattribs={"layer": "PROCESS"})
    mr.add_line(p_out, (172.0, p_out[1]), dxfattribs={"layer": "PROCESS"})
    mr.add_text("PG-101-DN100", dxfattribs={"insert": (50.0, p_in[1] + 4.0), "height": 3.0})
    mr.add_text("PG-102-DN100", dxfattribs={"insert": (135.0, p_out[1] + 4.0), "height": 3.0})
    p_rot = tmp_path / "pid_rot_nonuniform_arc_circle.dxf"
    doc_rot.saveas(p_rot)

    assert pn._try_fast_load_ascii_pid_dxf(p_rot) is not None
    nl_rot_fast = pn.extract_pid_netlist(p_rot)
    nl_rot_ref = pn.extract_pid_netlist(ezdxf.readfile(p_rot))
    assert nl_rot_fast == nl_rot_ref
    ver_rot = pn.verify_pid_netlist(nl_rot_fast)
    assert ver_rot["passed"] is True, ver_rot["defects"]

    # 3. UTF-8 BOM ASCII DXF parity
    p_bom = tmp_path / "pid_utf8_bom.dxf"
    p_bom.write_bytes(b"\xef\xbb\xbf" + p_rot.read_bytes())
    assert pn._try_fast_load_ascii_pid_dxf(p_bom) is not None
    assert pn.extract_pid_netlist(p_bom) == nl_rot_fast

    # 4. Guard that `AttributeError` is NEVER swallowed if an invalid INSERT without `.virtual_entities()` hits fallback
    bad_ins = pn._FastEnt("INSERT", "BAD1", "EQUIP", "BYLAYER")
    bad_ins.insert = pn._FastVec3(10.0, 10.0)
    bad_ins._name = "MISSING_UNCOMPILED_BLOCK"
    bad_doc = pn._FastDxfDoc([bad_ins], {}, {"0": "CONTINUOUS", "EQUIP": "CONTINUOUS"})
    with pytest.raises(AttributeError):
        pn.extract_pid_netlist(bad_doc)  # type: ignore[arg-type]

    # 5. W11-Perf-2 plant-scale P&ID (`1,500` pipe segments + `80` check valves + `60` splines) < 30.0 * ci_mult ms
    dxf_plant = tmp_path / "pid_plant_1500_80_60.dxf"
    dp = ezdxf.new("R2010")
    mp = dp.modelspace()
    dp.layers.add("PROCESS", color=7)
    dp.layers.add("VALVE", color=3)
    bcv = dp.blocks.new("CHECK_VALVE")
    bcv.add_lwpolyline([(-3.0, -2.0), (-3.0, 2.0), (4.0, 0.0)], close=True)
    for r in range(30):
        y = r * 20.0
        for c in range(50):
            x = c * 15.0
            mp.add_line((x, y), (x + 15.0, y), dxfattribs={"layer": "PROCESS"})
    for k in range(80):
        mp.add_blockref("CHECK_VALVE", ((k % 16) * 45.0 + 7.5, (k // 16) * 80.0), dxfattribs={"layer": "VALVE"})
    for k in range(60):
        y = 650.0 + k * 8.0
        mp.add_spline([(0.0, y), (100.0, y + 3.0), (200.0, y - 3.0), (300.0, y)], dxfattribs={"layer": "PROCESS"})
    dp.saveas(dxf_plant)

    nl_plant, dt_plant_ms = _measure_median_ms(lambda: pn.extract_pid_netlist(dxf_plant), limit_ms=30.0 * ci_mult)
    assert nl_plant["component_count"] == 80
    assert nl_plant["net_count"] == 170
    assert dt_plant_ms < 30.0 * ci_mult, f"W11-Perf-2 took {dt_plant_ms:.2f} ms >= {30.0 * ci_mult:.1f} ms"


def test_wp12c_sheet_packer_50_views_a0_perf_and_dominance_invariants() -> None:
    ci_mult = _ci_mult()

    # 1. Exact Maximal-Rectangles incremental dominance equivalence check against brute-force containment
    free_rects: list[tuple[float, float, float, float]] = [(25.0, 10.0, 1179.0, 815.0)]
    obstacles = [
        (999.0, 10.0, 1179.0, 46.0),
        (25.0, 690.0, 490.0, 815.0),
        (500.0, 690.0, 960.0, 815.0),
        (25.0, 520.0, 310.0, 680.0),
        (320.0, 540.0, 620.0, 680.0),
        (630.0, 500.0, 920.0, 680.0),
    ]
    for obs in obstacles:
        free_rects = sp._subtract_obstacle_from_free_rects(free_rects, obs)
        for i, a in enumerate(free_rects):
            assert a[2] - a[0] > 1e-6 and a[3] - a[1] > 1e-6
            for j, b in enumerate(free_rects):
                if i != j:
                    assert not (
                        b[0] <= a[0] + 1e-6 and b[1] <= a[1] + 1e-6 and b[2] >= a[2] - 1e-6 and b[3] >= a[3] - 1e-6
                    )

    # 2. W12-Perf-3: 50 heterogeneous multi-scale views on A0 sheet (< 20.0 * ci_mult ms, util >= 0.88, 0 collisions)
    views: list[sp.ViewBox] = []
    for i in range(50):
        if i < 5:
            w, h = 45.0 + i * 5.0, 12.0 + (i % 3) * 3.0
            views.append(
                sp.ViewBox(
                    name=f"BRIDGE_MAIN_{i + 1}",
                    world_width=w,
                    world_height=h,
                    real_unit="m",
                    preferred_scales=(100, 150, 200, 250, 500),
                    margin_mm=6.0,
                    annotation_pad_mm=(6.0, 6.0, 6.0, 8.0),
                )
            )
        elif i < 20:
            w, h = 1200.0 + (i % 5) * 180.0, 450.0 + (i % 4) * 90.0
            views.append(
                sp.ViewBox(
                    name=f"SEC_GIRDER_{i + 1}",
                    world_width=w,
                    world_height=h,
                    real_unit="cm",
                    preferred_scales=(50, 75, 100, 150, 200),
                    margin_mm=5.0,
                    annotation_pad_mm=(4.0, 4.0, 4.0, 6.0),
                )
            )
        else:
            w, h = 1200.0 + (i % 7) * 250.0, 800.0 + (i % 5) * 180.0
            views.append(
                sp.ViewBox(
                    name=f"DETAIL_REBAR_{i + 1}",
                    world_width=w,
                    world_height=h,
                    real_unit="mm",
                    preferred_scales=(10, 20, 25, 30, 50),
                    margin_mm=4.0,
                    annotation_pad_mm=(3.0, 3.0, 3.0, 5.0),
                )
            )

    plan, dt_pack_ms = _measure_median_ms(lambda: sp.pack_sheet_views("A0", views=views), limit_ms=20.0 * ci_mult)

    ver = sp.verify_packed_sheet_plan(plan)
    assert ver["passed"] is True, ver
    assert len(plan.views) == 50
    assert plan.overflow_count == 0
    assert plan.collision_count == 0
    assert plan.utilization_ratio >= 0.88
    assert dt_pack_ms < 20.0 * ci_mult, f"W12-Perf-3 50-view pack took {dt_pack_ms:.2f} ms >= {20.0 * ci_mult:.1f} ms"
