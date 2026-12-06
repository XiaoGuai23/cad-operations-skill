"""Wave 11 (WP-11C) Integration & Performance Regression Suite.

Covers all Round 11 red-team fixes and plant-scale P&ID performance targets:
1. `[P0] R11-TZ-ADJACENT-SHARED-WALL-ROOM-VANISHES`:
   - Deterministic `_strict_interior_witness_point` & `_point_strictly_inside_polygon` (with fast bbox guard +
     strict edge clearance `> min_edge_clearance_mm`);
   - Unlabeled 2-room (`48 + 24 m²` -> `2` rooms, internal partition `x=8000` excluded from `exterior_wall_length_m`),
     unlabeled 3-room (`60 + 24 + 12 m²` -> `3` rooms), and L-shaped / C-shaped concave rooms sharing walls with
     an adjacent pocket room (even when outer concave room's AABB fully encloses the pocket room's AABB!).
2. `[P1] R11-TZ-VERTICAL-WALL-ANGLE-BUCKET-SEAM`:
   - Seamless `2θ` (`theta in [0, pi)`) cyclic angle bucketing and aligned normal projection across both `±pi/2`
     (`89.7°` vs `90.3°` near-vertical double-line walls) and `0 / pi` (`0.3°` vs `179.7°` near-horizontal walls)
     extracting `4` paired double-line walls (`thickness_mm ≈ 240 mm`) and `1` enclosed room.
3. `[P1] R11-PID-DDA-HALO-BLOWUP-AND-GC-TEST-FLAKE`:
   - Halo-aware DDA step budget (`(steps + 1) * (2 * halo + 1)^2 <= _MAX_DDA_STEPS`) keeping `insert_segment(..., pad=30.0)`
     bucket count `<= 25,000` in `< 10 * ci_mult ms` with exact off-diagonal rejection;
   - Zero-GC flat 64-bit integer key + Single-Int Inline storage (`0` GC-tracked container objects allocated across
     `15,001` cells on a `50 m` diagonal) while maintaining full `build_check_markers` compatibility.
4. `[W11-Perf-2]` Plant-Scale P&ID Spatial Index Acceleration:
   - `1,500` pipe segments + `80` check valves + `60` splines extracted via `extract_pid_netlist` in `< 60.0 * ci_mult ms`
     (`20x+` speedup over `1,270 ms` baseline), preserving `xscale=-1.0` mirrored check-valve flow vectors and
     45° oblique `r=1.5 mm` jumper-arc anti-short-circuit semantics.
"""

from __future__ import annotations

import gc
import math
import os
from pathlib import Path
import time

import ezdxf
import pytest

from cad_skill_core.hvac import tianzheng_graph as tg
from cad_skill_core.process import netlist as pn
from cad_skill_core.process.checks import build_check_markers


def _ci_multiplier() -> float:
    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        or os.environ.get("CI") == "true"
        or bool(os.environ.get("PYTEST_XDIST_WORKER"))
    ):
        return 2.5
    return 1.0


def test_wp11c_tianzheng_strict_interior_witness_adjacent_unlabeled_and_concave_rooms(tmp_path: Path) -> None:
    # 1. Direct unit checks on `_strict_interior_witness_point` & `_point_strictly_inside_polygon`
    l_poly = [(0.0, 0.0), (8000.0, 0.0), (8000.0, 2500.0), (2500.0, 2500.0), (2500.0, 8000.0), (0.0, 8000.0)]
    wit_l = tg._strict_interior_witness_point(l_poly)
    assert tg._point_strictly_inside_polygon(wit_l, l_poly, 500.0) is True
    # Boundary / shared-wall points must ALWAYS be rejected by strict interior check
    assert tg._point_strictly_inside_polygon((0.0, 4000.0), l_poly, 5.0) is False
    assert tg._point_strictly_inside_polygon((2500.0, 2500.0), l_poly, 5.0) is False
    assert tg._point_strictly_inside_polygon((4000.0, 4000.0), l_poly, 5.0) is False  # in concave exterior pocket!

    # 2. Unlabeled 2-room plan (`48 m² + 24 m²` sharing partition at `x = 8000`) -> 2 rooms, partition NOT exterior!
    dxf_adj2 = tmp_path / "tz_adjacent_2room_unlabeled.dxf"
    doc2 = ezdxf.new("R2010")
    doc2.header["$INSUNITS"] = 4
    m2 = doc2.modelspace()
    doc2.layers.add("WALL", color=7)
    t = 240.0
    for y in (0.0, t, 6000.0 - t, 6000.0):
        m2.add_line((0.0, y), (12000.0, y), dxfattribs={"layer": "WALL"})
    for x in (0.0, t, 8000.0 - 0.5 * t, 8000.0 + 0.5 * t, 12000.0 - t, 12000.0):
        m2.add_line((x, 0.0), (x, 6000.0), dxfattribs={"layer": "WALL"})
    doc2.saveas(dxf_adj2)

    g2 = tg.build_tianzheng_bim_graph(dxf_adj2)
    rooms2 = sorted(g2["rooms"], key=lambda r: -r["area_m2"])
    assert len(rooms2) == 2
    r_big, r_small = rooms2[0], rooms2[1]
    # Centerline room dimensions: [120..8000] x [120..5880] (7.88 x 5.76 = 45.39 m²) & [8000..11880] x [120..5880] (3.88 x 5.76 = 22.35 m²)
    assert r_big["area_m2"] == pytest.approx(45.39, abs=0.5)
    assert r_small["area_m2"] == pytest.approx(22.35, abs=0.5)
    # Partition at x=8000 (5.76 m) must NOT be counted as exterior wall for either room!
    assert r_big["exterior_wall_length_m"] == pytest.approx(7.88 * 2 + 5.76, abs=0.25)
    assert r_small["exterior_wall_length_m"] == pytest.approx(3.88 * 2 + 5.76, abs=0.25)
    assert r_small["room_id"] in r_big["adjacent_rooms"]
    assert r_big["room_id"] in r_small["adjacent_rooms"]
    part_walls = [w for w in g2["walls"] if abs(w["x1"] - 8000.0) < 20.0 and abs(w["x2"] - 8000.0) < 20.0]
    assert len(part_walls) == 1 and part_walls[0]["is_exterior"] is False

    # 3. Unlabeled 3-room unequal layout (`60 m² + 24 m² + 12 m²`) -> all 3 rooms preserved!
    dxf_adj3 = tmp_path / "tz_adjacent_3room_unlabeled.dxf"
    doc3 = ezdxf.new("R2010")
    doc3.header["$INSUNITS"] = 4
    m3 = doc3.modelspace()
    doc3.layers.add("WALL", color=7)
    for y in (0.0, t, 6000.0 - t, 6000.0):
        m3.add_line((0.0, y), (16000.0, y), dxfattribs={"layer": "WALL"})
    for x in (0.0, t, 10000.0 - 0.5 * t, 10000.0 + 0.5 * t, 14000.0 - 0.5 * t, 14000.0 + 0.5 * t, 16000.0 - t, 16000.0):
        m3.add_line((x, 0.0), (x, 6000.0), dxfattribs={"layer": "WALL"})
    doc3.saveas(dxf_adj3)

    g3 = tg.build_tianzheng_bim_graph(dxf_adj3)
    rooms3 = sorted(g3["rooms"], key=lambda r: -r["area_m2"])
    assert len(rooms3) == 3
    assert rooms3[0]["area_m2"] == pytest.approx(56.91, abs=0.6)
    assert rooms3[1]["area_m2"] == pytest.approx(23.04, abs=0.6)
    assert rooms3[2]["area_m2"] == pytest.approx(10.83, abs=0.6)
    # Middle room only touches North & South exterior walls (4.0m + 4.0m = 8.0m)
    assert rooms3[1]["exterior_wall_length_m"] == pytest.approx(8.0, abs=0.25)

    # 4. L-shaped & C-shaped concave room wrapping around a smaller corner/pocket room sharing 2-3 internal walls
    #    (Here the large C-shaped room's AABB `[0..10000, 0..10000]` completely encloses the pocket room's AABB `[6000..10000, 3000..7000]`!)
    dxf_concave = tmp_path / "tz_concave_c_and_l_shared.dxf"
    doc_c = ezdxf.new("R2010")
    doc_c.header["$INSUNITS"] = 4
    mc = doc_c.modelspace()
    doc_c.layers.add("WALL", color=7)
    # Outer 10m x 10m perimeter (single-line centerline walls on WALL layer for crisp topological test)
    mc.add_lwpolyline([(0.0, 0.0), (10000.0, 0.0), (10000.0, 10000.0), (0.0, 10000.0)], close=True, dxfattribs={"layer": "WALL"})
    # Internal pocket room `[6000..10000] x [3000..7000]` (`16 m²`) sharing 3 internal walls with the `84 m²` C-shaped outer room!
    mc.add_lwpolyline([(10000.0, 3000.0), (6000.0, 3000.0), (6000.0, 7000.0), (10000.0, 7000.0)], close=False, dxfattribs={"layer": "WALL"})
    doc_c.saveas(dxf_concave)

    gc_res = tg.build_tianzheng_bim_graph(dxf_concave)
    c_rooms = sorted(gc_res["rooms"], key=lambda r: -r["area_m2"])
    assert len(c_rooms) == 2
    assert c_rooms[0]["area_m2"] == pytest.approx(84.0, abs=0.2)
    assert c_rooms[1]["area_m2"] == pytest.approx(16.0, abs=0.2)
    # Pocket room only has East wall (`4.0 m`) on exterior; its 3 internal walls (`12.0 m`) are indoor partitions!
    assert c_rooms[1]["exterior_wall_length_m"] == pytest.approx(4.0, abs=0.1)


def test_wp11c_tianzheng_2theta_seamless_near_vertical_and_near_horizontal_wall_pairing(tmp_path: Path) -> None:
    # 1. Near-vertical double-line walls straddling theta = pi/2 (`89.7°` vs `90.3°`, `|cross| = 0.01 <= 0.025`)
    dxf_v = tmp_path / "tz_vertical_seam.dxf"
    dv = ezdxf.new("R2010")
    dv.header["$INSUNITS"] = 4
    mv = dv.modelspace()
    dv.layers.add("WALL", color=7)
    for y in (0.0, 240.0, 5760.0, 6000.0):
        mv.add_line((0.0, y), (6000.0, y), dxfattribs={"layer": "WALL"})
    mv.add_line((0.0, 0.0), (30.0, 6000.0), dxfattribs={"layer": "WALL"})
    mv.add_line((270.0, 0.0), (240.0, 6000.0), dxfattribs={"layer": "WALL"})
    mv.add_line((6000.0, 0.0), (5970.0, 6000.0), dxfattribs={"layer": "WALL"})
    mv.add_line((5730.0, 0.0), (5760.0, 6000.0), dxfattribs={"layer": "WALL"})
    dv.saveas(dxf_v)

    gv = tg.build_tianzheng_bim_graph(dxf_v)
    assert len(gv["walls"]) == 4
    assert all(w["thickness_mm"] == pytest.approx(240.0, abs=1.0) for w in gv["walls"])
    assert len(gv["rooms"]) == 1
    assert gv["rooms"][0]["area_m2"] == pytest.approx(33.0, abs=0.3)
    assert gv["rooms"][0]["exterior_wall_length_m"] == pytest.approx(22.98, abs=0.2)

    # 2. Near-horizontal double-line walls straddling theta = 0 / pi (`0.3°` vs `179.7°`) -> also 0 seam!
    dxf_h = tmp_path / "tz_horizontal_seam.dxf"
    dh = ezdxf.new("R2010")
    dh.header["$INSUNITS"] = 4
    mh = dh.modelspace()
    dh.layers.add("WALL", color=7)
    for x in (0.0, 240.0, 5760.0, 6000.0):
        mh.add_line((x, 0.0), (x, 6000.0), dxfattribs={"layer": "WALL"})
    mh.add_line((0.0, 0.0), (6000.0, 30.0), dxfattribs={"layer": "WALL"})
    mh.add_line((0.0, 270.0), (6000.0, 240.0), dxfattribs={"layer": "WALL"})
    mh.add_line((0.0, 6000.0), (6000.0, 5970.0), dxfattribs={"layer": "WALL"})
    mh.add_line((0.0, 5730.0), (6000.0, 5760.0), dxfattribs={"layer": "WALL"})
    dh.saveas(dxf_h)

    gh = tg.build_tianzheng_bim_graph(dxf_h)
    assert len(gh["walls"]) == 4
    assert all(w["thickness_mm"] == pytest.approx(240.0, abs=1.0) for w in gh["walls"])
    assert len(gh["rooms"]) == 1
    assert gh["rooms"][0]["area_m2"] == pytest.approx(33.0, abs=0.3)


def test_wp11c_pid_flat_grid_halo_guard_and_zero_gc_storm(tmp_path: Path) -> None:
    ci_mult = _ci_multiplier()

    # 1. Halo-aware DDA step guard on 50m diagonal with `pad=30.0` (`halo=3`, `49x` neighborhood factor)
    grid_pad = pn.UniformSpatialGrid2D(cell_size=10.0)
    gc.collect()
    t0 = time.perf_counter()
    grid_pad.insert_segment(1, 0.0, 0.0, 50000.0, 50000.0, pad=30.0)
    dt_pad_ms = (time.perf_counter() - t0) * 1000.0
    assert len(grid_pad._cells) <= 25000
    assert dt_pad_ms < 10.0 * ci_mult
    assert 1 in grid_pad.query_point(25000.0, 25020.0, 1.0)
    assert 1 not in grid_pad.query_point(50000.0, 0.0, 1.0)

    # 2. Zero-GC container storm verification on 50m supercover diagonal (`15,001` cells, `0` GC-tracked containers)
    grid_50m = pn.UniformSpatialGrid2D(cell_size=10.0)
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        tracked_before = len(gc.get_objects())
        t1 = time.perf_counter()
        grid_50m.insert_segment(2, 0.0, 0.0, 50000.0, 50000.0)
        dt_50m_ms = (time.perf_counter() - t1) * 1000.0
        tracked_after = len(gc.get_objects())
    finally:
        if gc_was_enabled:
            gc.enable()

    assert 10000 <= len(grid_50m._cells) <= 20000
    assert tracked_after - tracked_before == 0, f"Expected 0 GC-tracked containers, got {tracked_after - tracked_before}"
    assert all(type(v) is int for v in grid_50m._cells.values())
    assert dt_50m_ms < 8.0 * ci_mult
    assert 2 in grid_50m.query_point(25000.0, 25000.0, 1.0)
    assert 2 not in grid_50m.query_point(40000.0, 1000.0, 1.0)

    # Multi-item collision upgrades cleanly to list while `.get()` remains iterable for `process/checks.py`
    grid_50m.insert_segment(0, 24990.0, 25000.0, 25010.0, 25000.0)
    assert {0, 2}.issubset(grid_50m.query_point(25000.0, 25000.0, 1.0))

    # Verify `build_check_markers` crossing detector (>= 64 primitives using `prim_grid._cells.get`) works cleanly
    dxf_chk = tmp_path / "pid_checks_70_lines.dxf"
    dc = ezdxf.new("R2010")
    mc = dc.modelspace()
    dc.layers.add("PROCESS", color=7)
    for idx in range(70):
        y = idx * 10.0
        mc.add_line((0.0, y), (120.0, y), dxfattribs={"layer": "PROCESS"})
    dc.saveas(dxf_chk)
    chk = build_check_markers(dxf_chk, journal={"domain": "pid", "stages": []}, include_pid_netlist=True)
    assert chk["pid_netlist"]["net_count"] == 70


def test_wp11c_pid_plant_scale_1500_segs_80_valves_60_splines_perf_and_semantics(tmp_path: Path) -> None:
    ci_mult = _ci_multiplier()

    # 1. Plant-scale P&ID benchmark (`1,500` pipe segments + `80` check valves + `60` splines) < 60 ms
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

    # Warm up caches once, verify exact parity with `ezdxf.Drawing`, then enforce `< 60.0 * ci_mult ms`
    doc_ref = ezdxf.readfile(dxf_plant)
    nl_ref = pn.extract_pid_netlist(doc_ref)
    gc.collect()
    t0 = time.perf_counter()
    nl_plant = pn.extract_pid_netlist(dxf_plant)
    dt_plant_ms = (time.perf_counter() - t0) * 1000.0

    assert nl_plant == nl_ref
    assert nl_plant["component_count"] == 80
    assert nl_plant["net_count"] == 170
    assert dt_plant_ms < 60.0 * ci_mult, (
        f"Plant-scale P&ID extract took {dt_plant_ms:.2f} ms >= {60.0 * ci_mult:.1f} ms"
    )

    # 2. Regression guards: `xscale=-1.0` mirrored CHECK_VALVE & 45° oblique `r=1.5mm` jumper arc
    dxf_neg = tmp_path / "pid_xscale_neg1.dxf"
    dn = ezdxf.new("R2010")
    mn = dn.modelspace()
    dn.layers.add("PROCESS", color=7)
    dn.layers.add("VALVE", color=3)
    bcv_n = dn.blocks.new("CHECK_VALVE")
    bcv_n.add_lwpolyline([(-3.0, -2.0), (-3.0, 2.0), (4.0, 0.0)], close=True)
    mn.add_line((0.0, 50.0), (200.0, 50.0), dxfattribs={"layer": "PROCESS"})
    mn.add_blockref("CHECK_VALVE", (100.0, 50.0), dxfattribs={"layer": "VALVE", "xscale": -1.0, "yscale": 1.0})
    dn.saveas(dxf_neg)

    nl_neg = pn.extract_pid_netlist(dxf_neg)
    cv_neg = next(c for c in nl_neg["components"] if c["kind"] == "check_valve")
    assert cv_neg["center_mm"] == pytest.approx([100.0, 50.0], abs=0.5)
    assert cv_neg["flow_dir_uv"] == pytest.approx([-1.0, 0.0], abs=1e-3)

    dxf_oj = tmp_path / "pid_oblique_45_jumper.dxf"
    doj = ezdxf.new("R2010")
    moj = doj.modelspace()
    doj.layers.add("PROCESS", color=7)
    moj.add_line((0.0, 0.0), (100.0, 100.0), dxfattribs={"layer": "PROCESS"})
    d45 = 1.5 / math.sqrt(2.0)
    moj.add_line((0.0, 100.0), (50.0 - d45, 50.0 + d45), dxfattribs={"layer": "PROCESS"})
    moj.add_arc((50.0, 50.0), radius=1.5, start_angle=-45.0, end_angle=135.0, dxfattribs={"layer": "PROCESS"})
    moj.add_line((50.0 + d45, 50.0 - d45), (100.0, 0.0), dxfattribs={"layer": "PROCESS"})
    doj.saveas(dxf_oj)

    nl_oj = pn.extract_pid_netlist(dxf_oj, snap_tol_mm=2.0)
    assert len(nl_oj["nets"]) == 2
    assert nl_oj["jumper_bridge_count"] == 1
