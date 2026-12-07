"""Wave 13 (WP-13C) Integration, Semantic Decoupling & Plant-Scale Performance Suite.

Covers all Wave 13 WP-13C hardening targets and quantitative performance gates:
1. `[R13-P1-11]` Tianzheng Doorway vs Daylight-Window Semantic Decoupling (`tianzheng_graph.py`):
   - Daylight windows (`WINDOW`/`WIN`/`A-WINDOW`/`窗` layers, `LWPOLYLINE` window frames, `WINDOW`/`C1515` blocks,
     decoded `TDbOpening` window proxies, and multi-line parallel glazing symbols on `WINDOW_DOOR`/`门窗`/`0`)
     heal wall centerlines to close room polygons without ever injecting false walk-through doorway anchors;
   - Outdoor daylight courtyards (`36 m²` inside `144 m²` ring = `108 m²` net corridor) are accurately excluded
     (`areas_m2 == [108.0]`, courtyard walls marked `is_exterior == True`), while unlabeled partitioned multi-room
     cores (`[18.0, 18.0, 108.0]`) and single core rooms with genuine walk-through doors (`[36.0, 108.0]`) remain
     100% preserved.
2. `[W13-Perf-3a]` 1,000-Room / 6,050-Wall-Segment Commercial Complex (`tianzheng_graph.py`):
   - `build_tianzheng_bim_graph` completes in `< 75.0 * _ci_mult() ms` (`room_count == 1000`).
3. `[W13-Perf-3b]` NumPy Vectorized `(R, 4)` Free-Rectangle Splitting & Dominance Pruning (`sheet_packer.py`):
   - Exact `(R, 4)` `np.float64` obstacle subtraction, 4-direction sub-rectangle generation, min-size guard, and
     tie-safe vectorized containment pruning (`rx0 >= ox0 - eps & ry0 >= oy0 - eps & rx1 <= ox1 + eps & ry1 <= oy1 + eps`);
   - 40 / 50 / 150-view A0 `pack_sheet_views` zero overlap, zero overflow, zero utilization regression, and 150-view
     A0 `pack_sheet_views` `< 30.0 * _ci_mult() ms`.
4. `[W13-Perf-5]` 1,000-Component / 800-Net P&ID Extraction & Verification (`process/netlist.py`):
   - `__slots__` records, `(block_name, sx, sy, rot)` `_ScaledBlockVariant` caching, exact `d_box` + `explicit_ports`
     distance evaluation, and $O(N)$ `line_group_id` pre-grouping in `verify_pid_netlist`;
   - 100% parity with `ezdxf` across non-uniform `CIRCLE`/`ARC` affine ellipses, mirrored/tilted check valves,
     `ATTRIB..SEQEND`, and UTF-8 BOM; cold `< 65.0 * _ci_mult() ms`, warm `< 35.0 * _ci_mult() ms`.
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
import numpy as np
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
    med_ms = 0.0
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


def _add_ring_with_west_courtyard_gap(
    msp: ezdxf.layouts.BaseLayout,
    *,
    gap_y0: float = 5500.0,
    gap_y1: float = 6500.0,
) -> None:
    """Add `12m × 12m` outer building walls + `6m × 6m` inner courtyard walls with an opening gap on `x = 3000`."""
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
        ((3000.0, 9000.0), (3000.0, gap_y1)),
        ((3000.0, gap_y0), (3000.0, 3000.0)),
    ):
        msp.add_line(p0, p1, dxfattribs={"layer": "WALL"})


def test_wp13c_r13_p1_11_window_courtyard_excluded_across_all_cad_window_representations(tmp_path: Path) -> None:
    # 1. Single-line / frame windows on explicit window layers (`WINDOW`, `WIN`, `A-WINDOW`, `窗`, `A-GLAZ`)
    for idx_l, win_layer in enumerate(("WINDOW", "WIN", "A-WINDOW", "窗", "A-GLAZ")):
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 4
        msp = doc.modelspace()
        _add_ring_with_west_courtyard_gap(msp, gap_y0=5400.0, gap_y1=6600.0)
        if idx_l % 2 == 0:
            msp.add_line((3000.0, 6600.0), (3000.0, 5400.0), dxfattribs={"layer": win_layer})
        else:
            msp.add_lwpolyline(
                [(2900.0, 5400.0), (3100.0, 5400.0), (3100.0, 6600.0), (2900.0, 6600.0)],
                close=True,
                dxfattribs={"layer": win_layer},
            )
        p_dxf = tmp_path / f"courtyard_win_layer_{idx_l}.dxf"
        doc.saveas(p_dxf)
        g = tg.build_tianzheng_bim_graph(p_dxf, wall_gap_heal_mm=1400.0)
        areas = sorted(round(r["area_m2"], 2) for r in g["rooms"])
        assert areas == [108.0], f"Courtyard with {win_layer!r} window misclassified as indoor: {areas}"
        # Both outer 48m perimeter + inner 24m courtyard perimeter are exterior walls (72m total)!
        assert g["rooms"][0]["exterior_wall_length_m"] == pytest.approx(72.0, abs=0.25)

    # 2. Multi-line parallel glazing symbols (`4` lines) on mixed `WINDOW_DOOR` / `门窗` / `0` layers
    for idx_m, glaz_layer in enumerate(("WINDOW_DOOR", "DOOR_WINDOW", "门窗", "0")):
        doc_g = ezdxf.new("R2010")
        doc_g.header["$INSUNITS"] = 4
        msp_g = doc_g.modelspace()
        _add_ring_with_west_courtyard_gap(msp_g, gap_y0=5400.0, gap_y1=6600.0)
        for dx in (-100.0, -30.0, 30.0, 100.0):
            msp_g.add_line((3000.0 + dx, 6600.0), (3000.0 + dx, 5400.0), dxfattribs={"layer": glaz_layer})
        g_glaz = tg.build_tianzheng_bim_graph(doc_g, wall_gap_heal_mm=400.0)
        areas_g = sorted(round(r["area_m2"], 2) for r in g_glaz["rooms"])
        assert areas_g == [108.0], f"4-line glazing on {glaz_layer!r} misclassified as indoor: {areas_g}"

    # 3. `INSERT` window blocks (`WINDOW_1200`, Tianzheng `C1518` code) even when placed on mixed `WINDOW_DOOR` layer
    for blk_name in ("WINDOW_1200", "C1518", "BYC1215"):
        doc_b = ezdxf.new("R2010")
        doc_b.header["$INSUNITS"] = 4
        blk = doc_b.blocks.new(blk_name)
        blk.add_line((-600.0, -80.0), (600.0, -80.0), dxfattribs={"layer": "0"})
        blk.add_line((-600.0, 0.0), (600.0, 0.0), dxfattribs={"layer": "0"})
        blk.add_line((-600.0, 80.0), (600.0, 80.0), dxfattribs={"layer": "0"})
        msp_b = doc_b.modelspace()
        _add_ring_with_west_courtyard_gap(msp_b, gap_y0=5400.0, gap_y1=6600.0)
        msp_b.add_blockref(
            blk_name,
            (3000.0, 6000.0),
            dxfattribs={"layer": "WINDOW_DOOR", "rotation": 90.0},
        )
        g_blk = tg.build_tianzheng_bim_graph(doc_b, wall_gap_heal_mm=400.0)
        assert sorted(round(r["area_m2"], 2) for r in g_blk["rooms"]) == [108.0]

    # 4. Double-line native walls (`200 mm` thick) around courtyard with 4-line glazing symbol
    doc_dbl = ezdxf.new("R2010")
    doc_dbl.header["$INSUNITS"] = 4
    md = doc_dbl.modelspace()
    ht = 100.0
    for y_c in (0.0, 12000.0):
        md.add_line((0.0, y_c - ht), (12000.0, y_c - ht), dxfattribs={"layer": "WALL"})
        md.add_line((0.0, y_c + ht), (12000.0, y_c + ht), dxfattribs={"layer": "WALL"})
    for x_c in (0.0, 12000.0):
        md.add_line((x_c - ht, 0.0), (x_c - ht, 12000.0), dxfattribs={"layer": "WALL"})
        md.add_line((x_c + ht, 0.0), (x_c + ht, 12000.0), dxfattribs={"layer": "WALL"})
    for y_c in (3000.0, 9000.0):
        md.add_line((3000.0, y_c - ht), (9000.0, y_c - ht), dxfattribs={"layer": "WALL"})
        md.add_line((3000.0, y_c + ht), (9000.0, y_c + ht), dxfattribs={"layer": "WALL"})
    md.add_line((9000.0 - ht, 3000.0), (9000.0 - ht, 9000.0), dxfattribs={"layer": "WALL"})
    md.add_line((9000.0 + ht, 3000.0), (9000.0 + ht, 9000.0), dxfattribs={"layer": "WALL"})
    for y0_s, y1_s in ((3000.0, 5400.0), (6600.0, 9000.0)):
        md.add_line((3000.0 - ht, y0_s), (3000.0 - ht, y1_s), dxfattribs={"layer": "WALL"})
        md.add_line((3000.0 + ht, y0_s), (3000.0 + ht, y1_s), dxfattribs={"layer": "WALL"})
    for dx in (-90.0, -30.0, 30.0, 90.0):
        md.add_line((3000.0 + dx, 5400.0), (3000.0 + dx, 6600.0), dxfattribs={"layer": "WINDOW_DOOR"})
    g_dbl = tg.build_tianzheng_bim_graph(doc_dbl, wall_gap_heal_mm=400.0)
    assert len(g_dbl["rooms"]) == 1
    assert g_dbl["rooms"][0]["area_m2"] == pytest.approx(108.0, abs=0.6)

    # 5. Decoded proxy dict input (`TDbOpening` with window vs door semantics)
    proxy_walls = [
        {"handle": "W1", "x1": 0.0, "y1": 0.0, "x2": 12000.0, "y2": 0.0},
        {"handle": "W2", "x1": 12000.0, "y1": 0.0, "x2": 12000.0, "y2": 12000.0},
        {"handle": "W3", "x1": 12000.0, "y1": 12000.0, "x2": 0.0, "y2": 12000.0},
        {"handle": "W4", "x1": 0.0, "y1": 12000.0, "x2": 0.0, "y2": 0.0},
        {"handle": "W5", "x1": 3000.0, "y1": 3000.0, "x2": 9000.0, "y2": 3000.0},
        {"handle": "W6", "x1": 9000.0, "y1": 3000.0, "x2": 9000.0, "y2": 9000.0},
        {"handle": "W7", "x1": 9000.0, "y1": 9000.0, "x2": 3000.0, "y2": 9000.0},
        {"handle": "W8", "x1": 3000.0, "y1": 9000.0, "x2": 3000.0, "y2": 6600.0},
        {"handle": "W9", "x1": 3000.0, "y1": 5400.0, "x2": 3000.0, "y2": 3000.0},
    ]
    g_pwin = tg.build_tianzheng_bim_graph(
        {
            "walls": proxy_walls,
            "openings": [{"x": 3000.0, "y": 6000.0, "width_mm": 1200.0, "opening_type": "window", "layer": "WINDOW"}],
        }
    )
    assert sorted(round(r["area_m2"], 2) for r in g_pwin["rooms"]) == [108.0]

    g_pdoor = tg.build_tianzheng_bim_graph(
        {
            "walls": proxy_walls,
            "openings": [{"x": 3000.0, "y": 6000.0, "width_mm": 1200.0, "opening_type": "door", "layer": "DOOR"}],
        }
    )
    assert sorted(round(r["area_m2"], 2) for r in g_pdoor["rooms"]) == [36.0, 108.0]


def test_wp13c_r13_p1_11_indoor_core_rooms_and_narrow_corridor_outer_door_isolation() -> None:
    # 1. Core room having BOTH a daylight window on its west wall AND a real `DOOR` on its south wall -> indoor!
    doc_mix = ezdxf.new("R2010")
    doc_mix.header["$INSUNITS"] = 4
    mm = doc_mix.modelspace()
    mm.add_lwpolyline([(0, 0), (12000, 0), (12000, 12000), (0, 12000)], close=True, dxfattribs={"layer": "WALL"})
    mm.add_line((3000, 3000), (5550, 3000), dxfattribs={"layer": "WALL"})
    mm.add_line((6450, 3000), (9000, 3000), dxfattribs={"layer": "WALL"})
    mm.add_arc((5550, 3000), 900.0, 0.0, 90.0, dxfattribs={"layer": "DOOR"})
    mm.add_line((9000, 3000), (9000, 9000), dxfattribs={"layer": "WALL"})
    mm.add_line((9000, 9000), (3000, 9000), dxfattribs={"layer": "WALL"})
    mm.add_line((3000, 9000), (3000, 6600), dxfattribs={"layer": "WALL"})
    mm.add_line((3000, 5400), (3000, 3000), dxfattribs={"layer": "WALL"})
    mm.add_line((3000, 6600), (3000, 5400), dxfattribs={"layer": "WINDOW"})
    g_mix = tg.build_tianzheng_bim_graph(doc_mix, wall_gap_heal_mm=1200.0)
    assert sorted(round(r["area_m2"], 2) for r in g_mix["rooms"]) == [36.0, 108.0]

    # 2. Pure unobstructed walk-through gap (`900 mm`, no glazing lines, no window layer) -> indoor core room preserved!
    doc_open = ezdxf.new("R2010")
    doc_open.header["$INSUNITS"] = 4
    mo = doc_open.modelspace()
    _add_ring_with_west_courtyard_gap(mo, gap_y0=5550.0, gap_y1=6450.0)
    g_open = tg.build_tianzheng_bim_graph(doc_open, wall_gap_heal_mm=1100.0)
    assert sorted(round(r["area_m2"], 2) for r in g_open["rooms"]) == [36.0, 108.0]

    # 3. Wide double door (`1800 mm`) on OUTER wall of narrow `1000 mm` corridor must NOT bleed across corridor onto courtyard
    doc_narrow = ezdxf.new("R2010")
    doc_narrow.header["$INSUNITS"] = 4
    mn = doc_narrow.modelspace()
    mn.add_line((0.0, 0.0), (10000.0, 0.0), dxfattribs={"layer": "WALL"})
    mn.add_line((10000.0, 0.0), (10000.0, 10000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((10000.0, 10000.0), (0.0, 10000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((0.0, 10000.0), (0.0, 5900.0), dxfattribs={"layer": "WALL"})
    mn.add_line((0.0, 4100.0), (0.0, 0.0), dxfattribs={"layer": "WALL"})
    mn.add_line((0.0, 5900.0), (0.0, 4100.0), dxfattribs={"layer": "DOOR"})
    # Courtyard at x=1000..9000, y=1000..9000 (corridor width = 1000 mm!) with only a daylight window
    mn.add_line((1000.0, 1000.0), (9000.0, 1000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((9000.0, 1000.0), (9000.0, 9000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((9000.0, 9000.0), (1000.0, 9000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((1000.0, 9000.0), (1000.0, 5500.0), dxfattribs={"layer": "WALL"})
    mn.add_line((1000.0, 4500.0), (1000.0, 1000.0), dxfattribs={"layer": "WALL"})
    mn.add_line((1000.0, 5500.0), (1000.0, 4500.0), dxfattribs={"layer": "WINDOW"})
    g_narrow = tg.build_tianzheng_bim_graph(doc_narrow, wall_gap_heal_mm=400.0)
    assert sorted(round(r["area_m2"], 2) for r in g_narrow["rooms"]) == [36.0]


def test_wp13c_w13_perf_3a_1000_room_6050_wall_commercial_complex_under_75ms() -> None:
    ci_mult = _ci_mult()
    nx, ny = 40, 25
    room_w, room_h, half_t, door_w = 4000.0, 3500.0, 100.0, 900.0
    doc_6k = ezdxf.new("R2010")
    doc_6k.header["$INSUNITS"] = 4
    m6 = doc_6k.modelspace()
    seg_cnt = 0
    for j in range(ny + 1):
        y = j * room_h
        for i in range(nx):
            x0, x1 = i * room_w, (i + 1) * room_w
            if j == 0 or j == ny:
                m6.add_line((x0, y - half_t), (x1, y - half_t), dxfattribs={"layer": "WALL"})
                m6.add_line((x0, y + half_t), (x1, y + half_t), dxfattribs={"layer": "WALL"})
                seg_cnt += 2
            else:
                dx0 = x0 + 0.5 * (room_w - door_w)
                dx1 = dx0 + door_w
                for s0, s1 in ((x0, dx0), (dx1, x1)):
                    m6.add_line((s0, y - half_t), (s1, y - half_t), dxfattribs={"layer": "WALL"})
                    m6.add_line((s0, y + half_t), (s1, y + half_t), dxfattribs={"layer": "WALL"})
                    seg_cnt += 2
                m6.add_arc((dx0, y), radius=door_w, start_angle=0.0, end_angle=90.0, dxfattribs={"layer": "WINDOW_DOOR"})
    for i in range(nx + 1):
        x = i * room_w
        for j in range(ny):
            y0, y1 = j * room_h, (j + 1) * room_h
            m6.add_line((x - half_t, y0), (x - half_t, y1), dxfattribs={"layer": "WALL"})
            m6.add_line((x + half_t, y0), (x + half_t, y1), dxfattribs={"layer": "WALL"})
            seg_cnt += 2
    for j in range(ny):
        for i in range(nx):
            m6.add_text(
                f"商铺{j + 1:02d}-{i + 1:02d}",
                dxfattribs={"layer": "PUB_TEXT", "height": 300.0, "insert": ((i + 0.5) * room_w, (j + 0.5) * room_h)},
            )

    assert seg_cnt == 6050
    limit_ms = 75.0 * ci_mult
    graph_6k, dt_ms = _measure_median_ms(lambda: tg.build_tianzheng_bim_graph(doc_6k), limit_ms=limit_ms)
    assert graph_6k["summary"]["room_count"] == 1000
    assert graph_6k["summary"]["total_room_area_m2"] == pytest.approx(14000.0, abs=2.0)
    assert dt_ms < limit_ms, f"W13-Perf-3a 1,000-room / {seg_cnt}-seg took {dt_ms:.2f} ms >= {limit_ms:.1f} ms"


def test_wp13c_w13_perf_3b_numpy_free_rect_splitting_dominance_and_150_view_a0_under_30ms() -> None:
    ci_mult = _ci_mult()

    # 1. Direct NumPy `_subtract_obstacle_np` & `_prune_splits_np` exact coverage + tie-safety + non-domination checks
    dup_splits = np.array(
        [
            [10.0, 10.0, 110.0, 110.0],
            [10.0, 10.0, 110.0, 110.0],
            [10.0, 10.0, 110.0 - 5e-7, 110.0],
            [20.0, 20.0, 90.0, 90.0],
        ],
        dtype=np.float64,
    )
    pruned_dup = sp._prune_splits_np(dup_splits, np.empty((0, 4), dtype=np.float64), eps=1e-6)
    assert pruned_dup.shape == (1, 4)
    assert pruned_dup[0].tolist() == [10.0, 10.0, 110.0, 110.0]

    rng = np.random.default_rng(202613)
    rects_np = np.array([[0.0, 0.0, 1000.0, 800.0]], dtype=np.float64)
    obs_seq: list[tuple[float, float, float, float]] = []
    for _ in range(35):
        ox = float(rng.uniform(0.0, 900.0))
        oy = float(rng.uniform(0.0, 700.0))
        ow = float(rng.uniform(25.0, 120.0))
        oh = float(rng.uniform(20.0, 100.0))
        obs = (ox, oy, min(1000.0, ox + ow), min(800.0, oy + oh))
        obs_seq.append(obs)
        rects_np = sp._subtract_obstacle_np(rects_np, obs[0], obs[1], obs[2], obs[3], eps=1e-6)

    # Verify zero mutual containment among `rects_np` and exact point-wise free-space equivalence on 2,500 sample points
    for i in range(rects_np.shape[0]):
        ax0, ay0, ax1, ay1 = rects_np[i]
        assert ax1 - ax0 > 1e-6 and ay1 - ay0 > 1e-6
        for j in range(rects_np.shape[0]):
            if i != j:
                bx0, by0, bx1, by1 = rects_np[j]
                assert not (bx0 <= ax0 + 1e-6 and by0 <= ay0 + 1e-6 and bx1 >= ax1 - 1e-6 and by1 >= ay1 - 1e-6)

    gx = np.linspace(5.0, 995.0, 50)
    gy = np.linspace(5.0, 795.0, 50)
    px_g, py_g = np.meshgrid(gx, gy)
    pts_x = px_g.ravel()
    pts_y = py_g.ravel()
    in_obs = np.zeros_like(pts_x, dtype=bool)
    for ox0, oy0, ox1, oy1 in obs_seq:
        in_obs |= (pts_x > ox0 + 1e-4) & (pts_x < ox1 - 1e-4) & (pts_y > oy0 + 1e-4) & (pts_y < oy1 - 1e-4)
    strictly_out_obs = np.ones_like(pts_x, dtype=bool)
    for ox0, oy0, ox1, oy1 in obs_seq:
        strictly_out_obs &= (pts_x < ox0 - 1e-4) | (pts_x > ox1 + 1e-4) | (pts_y < oy0 - 1e-4) | (pts_y > oy1 + 1e-4)

    in_free = (
        (pts_x[:, None] >= rects_np[None, :, 0] - 1e-5)
        & (pts_x[:, None] <= rects_np[None, :, 2] + 1e-5)
        & (pts_y[:, None] >= rects_np[None, :, 1] - 1e-5)
        & (pts_y[:, None] <= rects_np[None, :, 3] + 1e-5)
    ).any(axis=1)
    assert not bool((in_obs & in_free).any())
    assert bool(in_free[strictly_out_obs].all())

    # 2. 40 / 50 / 150-view A0 packing utilization non-regression + 150-view `< 30.0 * _ci_mult() ms`
    def _make_views(n_v: int) -> list[sp.ViewBox]:
        return [
            sp.ViewBox(
                name=f"V{i:03d}",
                world_width=float(3000 + (i * 733) % 9000),
                world_height=float(2200 + (i * 571) % 6500),
                preferred_scales=(50, 75, 100, 150, 200, 250, 300, 400, 500),
                margin_mm=float(4 + (i % 8)),
                annotation_pad_mm=(4.0, 6.0, 4.0, 6.0),
            )
            for i in range(n_v)
        ]

    for n_chk, min_util in ((40, 0.648), (50, 0.774)):
        pl_sub = sp.pack_sheet_views("A0", views=_make_views(n_chk))
        ver_sub = sp.verify_packed_sheet_plan(pl_sub)
        assert ver_sub["passed"] is True, ver_sub
        assert pl_sub.utilization_ratio >= min_util

    views_150 = _make_views(150)
    limit_150_ms = 30.0 * ci_mult
    plan_150, dt_150_ms = _measure_median_ms(
        lambda: sp.pack_sheet_views("A0", views=views_150),
        limit_ms=limit_150_ms,
    )
    ver_150 = sp.verify_packed_sheet_plan(plan_150)
    assert ver_150["passed"] is True, ver_150
    assert len(plan_150.views) == 150
    assert plan_150.overflow_count == 0
    assert plan_150.collision_count == 0
    assert plan_150.utilization_ratio >= 0.712
    assert dt_150_ms < limit_150_ms, f"W13-Perf-3b 150-view A0 pack took {dt_150_ms:.2f} ms >= {limit_150_ms:.1f} ms"


def test_wp13c_w13_perf_5_1000_comp_800_net_pid_cold_under_65ms_warm_under_35ms_and_parity(tmp_path: Path) -> None:
    ci_mult = _ci_mult()

    # 1. Exact parity on mirrored (`xscale=-1.0`), non-uniformly scaled (`1.4 × 0.9`), and tilted single-triangle check valves
    doc_par = ezdxf.new("R2010")
    b_eq = doc_par.blocks.new("PUMP_ELLIP")
    b_eq.add_circle((0.0, 0.0), 10.0)
    b_eq.add_attdef("TAG", (0.0, 12.0), dxfattribs={"height": 2.5})
    b_eq.add_attdef("ROLE", (0.0, -12.0), dxfattribs={"height": 2.0})

    b_cv_bar = doc_par.blocks.new("CV_MIRROR")
    b_cv_bar.add_lwpolyline([(-6.0, -4.0), (6.0, 0.0), (-6.0, 4.0), (-6.0, -4.0)], close=True)
    b_cv_bar.add_line((6.0, -5.0), (6.0, 5.0))

    b_cv_tri = doc_par.blocks.new("CHECK_VALVE_TRI")
    h_eq = 6.0 * math.sqrt(3.0)
    b_cv_tri.add_lwpolyline([(-0.5 * h_eq, -6.0), (-0.5 * h_eq, 6.0), (0.5 * h_eq, 0.0)], close=True)

    mp = doc_par.modelspace()
    p1 = mp.add_blockref("PUMP_ELLIP", (0.0, 0.0), dxfattribs={"layer": "EQUIP", "xscale": 1.4, "yscale": 0.9})
    p1.add_auto_attribs({"TAG": "P-201"})
    # Mirrored check valve (`xscale=-1.0` -> points LEFT `-X`, opposing pump flow `+X` -> must trigger conflict!)
    mp.add_blockref("CV_MIRROR", (50.0, 0.0), dxfattribs={"layer": "VALVE", "xscale": -1.0, "yscale": 1.0})
    mp.add_text("CV-201", dxfattribs={"layer": "VALVE", "height": 2.5, "insert": (50.0, 8.0)})
    tk = mp.add_blockref("PUMP_ELLIP", (110.0, 0.0), dxfattribs={"layer": "EQUIP", "xscale": 1.0, "yscale": 1.2})
    tk.add_auto_attribs({"TAG": "TK-201", "ROLE": "SINK"})
    mp.add_line((14.0, 0.0), (44.0, 0.0), dxfattribs={"layer": "PIPE"})
    mp.add_line((56.0, 0.0), (100.0, 0.0), dxfattribs={"layer": "PIPE"})
    mp.add_text("PL-201-DN100", dxfattribs={"layer": "PIPE", "height": 2.5, "insert": (25.0, 3.0)})

    # Tilted 30° equilateral-triangle check valve aligned with pipe
    ang30 = math.radians(30.0)
    ux30, uy30 = math.cos(ang30), math.sin(ang30)
    cx_t, cy_t = 50.0, 80.0
    mp.add_blockref("CHECK_VALVE_TRI", (cx_t, cy_t), dxfattribs={"layer": "VALVE", "rotation": 30.0})
    mp.add_line(
        (cx_t - 40.0 * ux30, cy_t - 40.0 * uy30),
        (cx_t - 0.5 * h_eq * ux30, cy_t - 0.5 * h_eq * uy30),
        dxfattribs={"layer": "PIPE"},
    )
    mp.add_line(
        (cx_t + 0.5 * h_eq * ux30, cy_t + 0.5 * h_eq * uy30),
        (cx_t + 40.0 * ux30, cy_t + 40.0 * uy30),
        dxfattribs={"layer": "PIPE"},
    )

    p_par = tmp_path / "pid_parity_mirror_tilt.dxf"
    doc_par.saveas(p_par)
    p_par_bom = tmp_path / "pid_parity_mirror_tilt_bom.dxf"
    p_par_bom.write_bytes(b"\xef\xbb\xbf" + p_par.read_bytes())

    nl_fast = pn.extract_pid_netlist(p_par)
    nl_bom = pn.extract_pid_netlist(p_par_bom)
    nl_ez = pn.extract_pid_netlist(ezdxf.readfile(p_par))
    assert nl_fast == nl_bom == nl_ez
    vr_fast = pn.verify_pid_netlist(nl_fast)
    vr_ez = pn.verify_pid_netlist(nl_ez)
    assert vr_fast == vr_ez
    assert vr_fast["counts_by_code"]["CHECK_VALVE_DIRECTION_CONFLICT"] == 1

    # 2. 1,000-Component / 800-Net Plant P&ID Benchmark (`cold < 65.0 * ci_mult ms`, `warm < 35.0 * ci_mult ms`)
    doc_1k = ezdxf.new("R2010")
    msp = doc_1k.modelspace()
    b_pump = doc_1k.blocks.new("PUMP_CENTRIFUGAL")
    b_pump.add_circle((0.0, 0.0), 10.0)
    b_pump.add_line((-10.0, -10.0), (10.0, -10.0))

    b_cv = doc_1k.blocks.new("CHECK_VALVE_INLINE")
    b_cv.add_lwpolyline([(-6.0, -4.0), (6.0, 0.0), (-6.0, 4.0), (-6.0, -4.0)], close=True)
    b_cv.add_line((6.0, -5.0), (6.0, 5.0))

    b_gv = doc_1k.blocks.new("GATE_VALVE")
    b_gv.add_lwpolyline([(-6.0, -4.0), (6.0, 4.0), (6.0, -4.0), (-6.0, 4.0), (-6.0, -4.0)], close=True)

    b_tk = doc_1k.blocks.new("STORAGE_TANK")
    b_tk.add_lwpolyline([(-10.0, -12.0), (10.0, -12.0), (10.0, 12.0), (-10.0, 12.0), (-10.0, -12.0)], close=True)

    for row in range(250):
        y = row * 40.0
        ins_p = msp.add_blockref(
            "PUMP_CENTRIFUGAL", (0.0, y), dxfattribs={"layer": "EQUIP", "xscale": 1.2, "yscale": 1.0}
        )
        ins_p.add_attrib("TAG", f"P-{1000 + row}", (0.0, y + 14.0))

        ins_cv = msp.add_blockref("CHECK_VALVE_INLINE", (60.0, y), dxfattribs={"layer": "VALVE"})
        ins_cv.add_attrib("TAG", f"CV-{1000 + row}", (60.0, y + 10.0))

        ins_gv = msp.add_blockref("GATE_VALVE", (120.0, y), dxfattribs={"layer": "VALVE"})
        ins_gv.add_attrib("TAG", f"XV-{1000 + row}", (120.0, y + 10.0))

        ins_tk = msp.add_blockref("STORAGE_TANK", (190.0, y), dxfattribs={"layer": "EQUIP"})
        ins_tk.add_attrib("TAG", f"TK-{1000 + row}", (190.0, y + 16.0))

        msp.add_line((12.0, y), (54.0, y), dxfattribs={"layer": "PIPE"})
        msp.add_line((66.0, y), (114.0, y), dxfattribs={"layer": "PIPE"})
        msp.add_line((126.0, y), (180.0, y), dxfattribs={"layer": "PIPE"})
        if row < 50:
            # Add 50 instrument signal taps so total nets == 800 (750 process + 50 signal)!
            msp.add_line((90.0, y), (90.0, y + 12.0), dxfattribs={"layer": "INST_SIG", "linetype": "DASHED"})
        if row % 5 != 0:
            msp.add_text(f"PL-{1000 + row}-DN80", dxfattribs={"layer": "PIPE", "height": 2.5, "insert": (25.0, y + 2.0)})

    p_1k = tmp_path / "w13_pid_1000_800.dxf"
    doc_1k.saveas(p_1k)

    cold_limit = 65.0 * ci_mult
    warm_limit = 35.0 * ci_mult

    def _run_cold() -> tuple[dict, dict]:
        pn._FAST_DXF_FILE_CACHE.clear()
        nl = pn.extract_pid_netlist(p_1k)
        return nl, pn.verify_pid_netlist(nl)

    (nl_cold, vr_cold), dt_cold_ms = _measure_median_ms(_run_cold, limit_ms=cold_limit)
    (nl_warm, vr_warm), dt_warm_ms = _measure_median_ms(
        lambda: (nl := pn.extract_pid_netlist(p_1k), pn.verify_pid_netlist(nl)),
        limit_ms=warm_limit,
    )
    (nl_doc_warm, vr_doc_warm), dt_doc_warm_ms = _measure_median_ms(
        lambda: (nl := pn.extract_pid_netlist(doc_1k), pn.verify_pid_netlist(nl)),
        limit_ms=warm_limit,
    )

    assert nl_cold["component_count"] == nl_warm["component_count"] == nl_doc_warm["component_count"] == 1000
    assert nl_cold["net_count"] == nl_warm["net_count"] == nl_doc_warm["net_count"] == 800
    assert vr_cold["counts_by_code"] == vr_warm["counts_by_code"] == vr_doc_warm["counts_by_code"]
    assert vr_cold["counts_by_code"]["UNLABELLED_STREAM"] == 50
    assert vr_cold["counts_by_code"]["CHECK_VALVE_DIRECTION_CONFLICT"] == 0
    assert dt_cold_ms < cold_limit, f"W13-Perf-5 COLD took {dt_cold_ms:.2f} ms >= {cold_limit:.1f} ms"
    assert dt_warm_ms < warm_limit, f"W13-Perf-5 WARM(Path) took {dt_warm_ms:.2f} ms >= {warm_limit:.1f} ms"
    assert dt_doc_warm_ms < warm_limit, f"W13-Perf-5 WARM(Drawing) took {dt_doc_warm_ms:.2f} ms >= {warm_limit:.1f} ms"

    # 3. 50×20 T-Junction Instrument-Tap 1,000-Component / 800-Net Plant Train (`cold < 65 ms`, `warm < 35 ms`)
    doc_tj = ezdxf.new("R2010")
    doc_tj.header["$INSUNITS"] = 4
    for ln in ("PIPING", "EQUIP", "VALVE", "INSTR", "TAG"):
        doc_tj.layers.add(ln)
    bp_tj = doc_tj.blocks.new("PUMP_CENTRIFUGAL")
    bp_tj.add_circle((0.0, 0.0), 8.0)
    bp_tj.add_line((-8.0, 0.0), (8.0, 0.0))
    bv_tj = doc_tj.blocks.new("GATE_VALVE")
    bv_tj.add_lwpolyline([(-5.0, -3.0), (5.0, 3.0), (5.0, -3.0), (-5.0, 3.0)], close=True)
    bi_tj = doc_tj.blocks.new("INST_PT")
    bi_tj.add_circle((0.0, 0.0), 5.0)
    msp_tj = doc_tj.modelspace()
    for row in range(50):
        y = row * 40.0
        prev_x = 0.0
        for col in range(20):
            cx = 30.0 + col * 45.0
            if col % 4 == 0:
                ins = msp_tj.add_blockref(
                    "PUMP_CENTRIFUGAL", (cx, y), dxfattribs={"layer": "EQUIP", "xscale": 1.2, "yscale": 1.0}
                )
                ins.add_attrib("TAG", f"P-{row + 1:02d}{col + 1:02d}", insert=(cx, y + 12.0))
                half_w = 9.6
            elif col % 4 == 3:
                ins = msp_tj.add_blockref("INST_PT", (cx, y + 14.0), dxfattribs={"layer": "INSTR"})
                ins.add_attrib("TAG", f"PT-{row + 1:02d}{col + 1:02d}", insert=(cx, y + 22.0))
                msp_tj.add_line((cx, y), (cx, y + 9.0), dxfattribs={"layer": "PIPING"})
                msp_tj.add_line((prev_x, y), (cx + 15.0, y), dxfattribs={"layer": "PIPING"})
                prev_x = cx + 15.0
                continue
            else:
                ins = msp_tj.add_blockref("GATE_VALVE", (cx, y), dxfattribs={"layer": "VALVE"})
                ins.add_attrib("TAG", f"V-{row + 1:02d}{col + 1:02d}", insert=(cx, y + 8.0))
                half_w = 5.0
            msp_tj.add_line((prev_x, y), (cx - half_w, y), dxfattribs={"layer": "PIPING"})
            prev_x = cx + half_w
        msp_tj.add_line((prev_x, y), (prev_x + 20.0, y), dxfattribs={"layer": "PIPING"})

    p_tj = tmp_path / "w13_pid_tj_1000.dxf"
    doc_tj.saveas(p_tj)

    def _run_tj_cold() -> tuple[dict, dict]:
        pn._FAST_DXF_FILE_CACHE.clear()
        nl_t = pn.extract_pid_netlist(p_tj)
        return nl_t, pn.verify_pid_netlist(nl_t)

    (nl_tj_c, _), dt_tj_cold = _measure_median_ms(_run_tj_cold, limit_ms=cold_limit)
    (nl_tj_w, _), dt_tj_warm = _measure_median_ms(
        lambda: (nl_t := pn.extract_pid_netlist(p_tj), pn.verify_pid_netlist(nl_t)),
        limit_ms=warm_limit,
    )
    assert nl_tj_c["component_count"] == nl_tj_w["component_count"] == 1000
    assert nl_tj_c["net_count"] == nl_tj_w["net_count"] == 800
    assert dt_tj_cold < cold_limit, f"W13-Perf-5 T-junction COLD took {dt_tj_cold:.2f} ms >= {cold_limit:.1f} ms"
    assert dt_tj_warm < warm_limit, f"W13-Perf-5 T-junction WARM took {dt_tj_warm:.2f} ms >= {warm_limit:.1f} ms"
