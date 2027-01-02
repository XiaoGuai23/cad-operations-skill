"""Electrical substation main single-line diagram (SLD) generation & audit runtime."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import lru_cache
from heapq import heappop, heappush
import gc
import hashlib
from itertools import chain, count
import json
from math import atan2, cos, degrees, floor, hypot, isfinite, radians, sin
from operator import itemgetter, length_hint
from pathlib import Path
import re
import threading
from typing import Any, Sequence

import ezdxf
from ezdxf import path as ezpath

try:
    import numpy as _np  # type: ignore
except Exception:  # pragma: no cover
    _np = None  # type: ignore[assignment]

try:
    from . import _sld_graph
except ImportError:
    _sld_graph = None

from cad_skill_core.drawing_effort import drawing_plan
from cad_skill_core.dxf_safety import (
    BINARY_DXF_SENTINEL,
    DEFAULT_MAX_ABS_COORD,
    DEFAULT_MAX_DXF_ENTITIES,
    DEFAULT_MAX_INPUT_BYTES,
    _READONLY_DXF_CACHE,
    _READONLY_DXF_CACHE_LOCK,
    DXFContentKey,
    dxf_file_stat_key,
    read_dxf_readonly_cached,
)
from cad_skill_core.fonts.style_map import build_auto_style_font_map
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.preview import preview_file

from .diagram_engine import (
    SUPPORTED_BUS_TOPOLOGIES,
    BusTopology,
    Diagram,
    LevelLayoutSlot,
    SldLayoutPlan,
    as_list,
    default_output_name,
    draw_diagram,
    entity_primitive,
    export_dxf,
    export_pdf,
    export_svg,
    resolve_bundle_symbol_font,
    normalize_bus_topology,
    solve_sld_layout_plan,
    stage_records_with_handles,
    validate_electrical_sld_spec,
)

_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")


def _validate_safe_stem(stem: str) -> str:
    cleaned = str(stem or "").strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned or not _SAFE_STEM_RE.match(cleaned):
        raise ValueError(f"invalid SLD output stem: {stem!r}")
    return cleaned


def _safe_child(parent: Path, filename: str) -> Path:
    base = parent.resolve()
    cand = (base / filename).resolve()
    cand.relative_to(base)
    return cand


def _text_value(entity: Any) -> str:
    if entity.dxftype() in {"TEXT", "ATTRIB", "ATTDEF"}:
        return str(entity.dxf.text)
    if entity.dxftype() == "MTEXT":
        return str(entity.text)
    return ""


def _is_entity_invisible(entity: Any) -> bool:
    try:
        # Group 60 is optional and defaults to zero. Avoid resolving a
        # missing DXF attribute via the schema for every visible line.
        attrs = getattr(entity.dxf, "__dict__", None)
        invisible = attrs.get("invisible", 0) if attrs is not None else getattr(entity.dxf, "invisible", 0)
        if invisible and int(invisible) != 0:
            return True
        if entity.dxftype() in {"ATTRIB", "ATTDEF"} and bool(getattr(entity, "is_invisible", False)):
            return True
    except Exception:
        pass
    return False


def _has_nonstandard_ocs(entity: Any) -> bool:
    try:
        if entity.dxf.hasattr("extrusion"):
            ex, ey, ez = entity.dxf.extrusion
            return abs(float(ex)) > 1e-6 or abs(float(ey)) > 1e-6 or abs(float(ez) - 1.0) > 1e-6
    except Exception:
        pass
    return False


def _text_xy(entity: Any) -> tuple[float, float]:
    dtype = entity.dxftype()
    non_std_ocs = _has_nonstandard_ocs(entity)
    if dtype in {"TEXT", "ATTRIB", "ATTDEF"}:
        try:
            if (
                entity.dxf.hasattr("align_point")
                and (int(getattr(entity.dxf, "halign", 0) or 0) != 0 or int(getattr(entity.dxf, "valign", 0) or 0) != 0)
            ):
                ap = entity.dxf.align_point
                if non_std_ocs:
                    ap = entity.ocs().to_wcs(ap)
                return float(ap.x), float(ap.y)
        except Exception:
            pass
        ins = entity.dxf.insert
        if non_std_ocs:
            try:
                ins = entity.ocs().to_wcs(ins)
            except Exception:
                pass
        return float(ins.x), float(ins.y)
    if dtype == "MTEXT":
        ins = entity.dxf.insert
        return float(ins.x), float(ins.y)
    return 0.0, 0.0


def _expand_modelspace_entities(
    entities: Iterable[Any],
    *,
    parent_layer: str | None = None,
    depth: int = 0,
    max_depth: int = 16,
) -> Iterator[tuple[Any, str, str]]:
    """Expand visible block content, respecting DXF layer 0 inheritance."""
    for ent in entities:
        if _is_entity_invisible(ent):
            continue
        dtype = ent.dxftype()
        raw_layer = str(getattr(ent.dxf, "layer", "0") or "0")
        eff_layer = parent_layer if (parent_layer is not None and raw_layer.strip() == "0") else raw_layer
        if dtype == "INSERT" and depth < max_depth:
            for attrib in getattr(ent, "attribs", ()):
                if _is_entity_invisible(attrib):
                    continue
                raw_att = str(getattr(attrib.dxf, "layer", "0") or "0")
                att_layer = eff_layer if raw_att.strip() == "0" else raw_att
                yield attrib, att_layer, attrib.dxftype()
            try:
                virt = list(ent.virtual_entities())
            except Exception:
                virt = []
            yield from _expand_modelspace_entities(
                virt, parent_layer=eff_layer, depth=depth + 1, max_depth=max_depth,
            )
        else:
            yield ent, eff_layer, dtype


def _line_segment(entity: Any) -> tuple[float, float, float, float] | None:
    if entity.dxftype() != "LINE":
        return None
    start = entity.dxf.start
    end = entity.dxf.end
    return float(start.x), float(start.y), float(end.x), float(end.y)


def _flatten_entity_path_segments(entity: Any, *, max_sagitta: float = 0.30) -> list[tuple[str, tuple[float, ...]]]:
    try:
        p_obj = ezpath.make_path(entity)
        pts = [(float(v.x), float(v.y)) for v in p_obj.flattening(max_sagitta)]
    except Exception:
        return []
    return [
        ("seg", (a[0], a[1], b[0], b[1]))
        for a, b in zip(pts, pts[1:])
        if hypot(b[0] - a[0], b[1] - a[1]) > 1e-9
    ]


def _entity_primitives(entity: Any) -> list[tuple[str, tuple[float, ...]]]:
    """Extract 2D geometric primitives (`seg` or `circle`) for connectivity auditing."""
    dtype = entity.dxftype()
    if dtype == "LINE":
        seg = _line_segment(entity)
        return [("seg", seg)] if seg is not None else []
    if dtype == "CIRCLE":
        c = entity.ocs().to_wcs(entity.dxf.center) if _has_nonstandard_ocs(entity) else entity.dxf.center
        return [("circle", (float(c.x), float(c.y), max(0.0, float(entity.dxf.radius))))]
    if dtype == "ARC":
        c = entity.ocs().to_wcs(entity.dxf.center) if _has_nonstandard_ocs(entity) else entity.dxf.center
        return [("circle", (float(c.x), float(c.y), max(0.0, float(entity.dxf.radius))))]
    if dtype == "LWPOLYLINE":
        if _has_nonstandard_ocs(entity):
            flat_ocs = _flatten_entity_path_segments(entity)
            if flat_ocs:
                return flat_ocs
        raw_pts = list(entity.get_points("xyb"))
        if any(abs(float(p[2])) > 1e-9 for p in raw_pts):
            flat = _flatten_entity_path_segments(entity)
            if flat:
                return flat
        pts = [(float(p[0]), float(p[1])) for p in raw_pts]
        if entity.closed and len(pts) >= 2:
            pts.append(pts[0])
        return [("seg", (a[0], a[1], b[0], b[1])) for a, b in zip(pts, pts[1:])]
    if dtype == "POLYLINE":
        verts = list(getattr(entity, "vertices", ()))
        if not verts:
            return []
        has_bulge = any(abs(float(getattr(v.dxf, "bulge", 0.0) or 0.0)) > 1e-9 for v in verts)
        if has_bulge:
            flat = _flatten_entity_path_segments(entity)
            if flat:
                return flat
        pts_poly = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in verts]
        if getattr(entity, "is_closed", False) and len(pts_poly) >= 2:
            pts_poly.append(pts_poly[0])
        return [("seg", (a[0], a[1], b[0], b[1])) for a, b in zip(pts_poly, pts_poly[1:])]
    if dtype in {"SPLINE", "ELLIPSE"}:
        return _flatten_entity_path_segments(entity)
    if dtype == "INSERT":
        out: list[tuple[str, tuple[float, ...]]] = []
        for ve in entity.virtual_entities():
            out.extend(_entity_primitives(ve))
        return out
    return []


def _conductor_segments(entity: Any) -> list[tuple[float, float, float, float]]:
    """Extract 2D line segments from any `BUS` / `WIRE` conductor entity (including classical `POLYLINE`, `ARC`, `SPLINE`)."""
    if entity.dxftype() in {"ARC", "CIRCLE"}:
        return [seg for kind, seg in _flatten_entity_path_segments(entity) if kind == "seg"]  # type: ignore[misc]
    return [seg for kind, seg in _entity_primitives(entity) if kind == "seg"]  # type: ignore[misc]


def _extract_wire_segments_with_jumpers(
    wire_entities: Sequence[Any],
    *, line_segments: Sequence[tuple[float, float, float, float] | None] | None = None,
) -> tuple[list[tuple[float, float, float, float]], set[int]]:
    """Extract `WIRE` segments while preserving small semicircular crossover arcs as insulated jumper bridges."""
    wire_segs: list[tuple[float, float, float, float]] = []
    jumper_indices: set[int] = set()
    for index, ent in enumerate(wire_entities):
        if line_segments is not None and (line := line_segments[index]) is not None:
            wire_segs.append(line)
            continue
        dtype = ent.dxftype()
        if dtype == "ARC":
            c = ent.dxf.center
            cx, cy = float(c.x), float(c.y)
            r = max(0.0, float(ent.dxf.radius))
            a0 = float(ent.dxf.start_angle)
            a1 = float(ent.dxf.end_angle)
            sweep = (a1 - a0) % 360.0 or 360.0
            if 0.40 <= r <= 4.0 and 135.0 <= sweep <= 225.0:
                p0x, p0y = cx + r * cos(radians(a0)), cy + r * sin(radians(a0))
                p1x, p1y = cx + r * cos(radians(a1)), cy + r * sin(radians(a1))
                jumper_indices.add(len(wire_segs))
                wire_segs.append((p0x, p0y, p1x, p1y))
                continue
        elif dtype == "LWPOLYLINE":
            raw_pts = list(ent.get_points("xyb"))
            if any(0.65 <= abs(float(p[2])) <= 1.5 for p in raw_pts):
                pts_b = [(float(p[0]), float(p[1]), float(p[2])) for p in raw_pts]
                if ent.closed and len(pts_b) >= 2:
                    pts_b.append((pts_b[0][0], pts_b[0][1], 0.0))
                for (ax, ay, bulge), (bx, by, _) in zip(pts_b, pts_b[1:]):
                    chord = hypot(bx - ax, by - ay)
                    if chord <= 1e-9:
                        continue
                    if 0.65 <= abs(bulge) <= 1.5 and 0.80 <= chord <= 8.0:
                        jumper_indices.add(len(wire_segs))
                    wire_segs.append((ax, ay, bx, by))
                continue
        wire_segs.extend(_conductor_segments(ent))
    return wire_segs, jumper_indices


def _wire_pierces_bus_without_junction(
    wseg: tuple[float, float, float, float],
    bseg: tuple[float, float, float, float],
    junction_centers: Sequence[tuple[float, float, float]],
    *,
    min_overshoot_mm: float = 0.35,
    has_jdot_fn: Callable[[float, float], bool] | None = None,
) -> bool:
    """Return True if a straight WIRE segment pierces across a BUS segment without a junction dot."""
    wx1, wy1, wx2, wy2 = wseg
    bx1, by1, bx2, by2 = bseg
    dbx, dby = bx2 - bx1, by2 - by1
    lb = hypot(dbx, dby)
    dwx, dwy = wx2 - wx1, wy2 - wy1
    lw = hypot(dwx, dwy)
    if lb <= 1e-6 or lw <= 1e-6:
        return False
    denom = dwx * dby - dwy * dbx
    if abs(denom) <= 1e-6 * lw * lb:
        return False
    rx, ry = bx1 - wx1, by1 - wy1
    tw = (rx * dby - ry * dbx) / denom
    if not (0.0 < tw < 1.0):
        return False
    tb = (rx * dwy - ry * dwx) / denom
    eps_tb = 0.05 / lb
    if not (-eps_tb <= tb <= 1.0 + eps_tb):
        return False
    nx, ny = -dby / lb, dbx / lb
    sd1 = (wx1 - bx1) * nx + (wy1 - by1) * ny
    sd2 = (wx2 - bx1) * nx + (wy2 - by1) * ny
    if not (sd1 * sd2 < 0.0 and abs(sd1) > min_overshoot_mm and abs(sd2) > min_overshoot_mm):
        return False
    ix = wx1 + tw * dwx
    iy = wy1 + tw * dwy
    if has_jdot_fn is not None:
        return not has_jdot_fn(ix, iy)
    return not any(hypot(ix - jx, iy - jy) <= max(0.65, jr + 0.20) for jx, jy, jr in junction_centers)


def _seg_bbox(seg: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = seg
    return (x1 if x1 <= x2 else x2, y1 if y1 <= y2 else y2, x2 if x1 <= x2 else x1, y2 if y1 <= y2 else y1)


def _bboxes_within_tol(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float,
) -> bool:
    return not (a[2] + tol < b[0] or b[2] + tol < a[0] or a[3] + tol < b[1] or b[3] + tol < a[1])


_CELL_BIAS = 0x40000000
_CELL_MASK = 0x7FFFFFFF
_MAX_GRID_SPAN = 4096
_MAX_GRID_ENTRIES = 262_144


class _BBoxGrid(dict[int, int | list[int]]):
    """Spatial hash with inclusive cell rectangles for unusually large spans."""

    __slots__ = ("spans", "overflow")

    def __init__(self) -> None:
        super().__init__()
        self.spans: dict[int, tuple[int, int, int, int]] = {}
        self.overflow: list[int] = []

    def __bool__(self) -> bool:
        return bool(self.spans)


def _build_bbox_grid(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    pad: float = 0.0,
    cell_size: float = 10.0,
    indices: Sequence[int] | None = None,
) -> _BBoxGrid:
    inv = 1.0 / cell_size
    grid = _BBoxGrid()
    grid_get = grid.get
    remaining = _MAX_GRID_ENTRIES
    for pos, (x0, y0, x1, y1) in enumerate(bboxes):
        idx = pos if indices is None else indices[pos]
        gx0 = floor((x0 - pad) * inv)
        gy0 = floor((y0 - pad) * inv)
        gx1 = floor((x1 + pad) * inv)
        gy1 = floor((y1 + pad) * inv)
        if gx1 < gx0 or gy1 < gy0:
            continue
        grid.spans[idx] = (gx0, gy0, gx1, gy1)
        size = (gx1 - gx0 + 1) * (gy1 - gy0 + 1)
        if size > _MAX_GRID_SPAN or size > remaining or gy0 < -_CELL_BIAS or gy1 >= _CELL_BIAS:
            grid.overflow.append(idx)
            continue
        remaining -= size
        if gx0 == gx1 and gy0 == gy1:
            ck = ((gx0 + _CELL_BIAS) << 31) | ((gy0 + _CELL_BIAS) & _CELL_MASK)
            prev = grid_get(ck)
            if prev is None:
                grid[ck] = idx
            elif type(prev) is list:
                prev.append(idx)
            else:
                grid[ck] = [prev, idx]  # type: ignore[list-item]
        else:
            for gx in range(gx0, gx1 + 1):
                hi = (gx + _CELL_BIAS) << 31
                for gy in range(gy0, gy1 + 1):
                    ck = hi | ((gy + _CELL_BIAS) & _CELL_MASK)
                    prev = grid_get(ck)
                    if prev is None:
                        grid[ck] = idx
                    elif type(prev) is list:
                        prev.append(idx)
                    else:
                        grid[ck] = [prev, idx]  # type: ignore[list-item]
    return grid


def _query_bbox_grid_seq(
    grid: Mapping[int, int | list[int]],
    bbox: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
    cell_size: float = 10.0,
) -> Sequence[int] | set[int]:
    """Zero-copy fast query: returns existing cell list directly on single-cell hits (guaranteed unique)."""
    inv = 1.0 / cell_size
    x0, y0, x1, y1 = bbox
    gx0 = floor((x0 - pad) * inv)
    gy0 = floor((y0 - pad) * inv)
    gx1 = floor((x1 + pad) * inv)
    gy1 = floor((y1 + pad) * inv)
    if gx1 < gx0 or gy1 < gy0:
        return ()
    if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > _MAX_GRID_SPAN or gy0 < -_CELL_BIAS or gy1 >= _CELL_BIAS:
        # Never walk an unbounded area. Each object is first encountered at
        # the lower-left cell of the intersection, then in insertion order.
        if isinstance(grid, _BBoxGrid):
            matches = [
                (max(gx0, ax), max(gy0, ay), i)
                for i, (ax, ay, bx, by) in grid.spans.items()
                if ax <= gx1 and bx >= gx0 and ay <= gy1 and by >= gy0
            ]
            matches.sort()
            if gx0 == gx1 and gy0 == gy1:
                return [i for _, _, i in matches]
            return {i for _, _, i in matches}
        occupied: set[int] = set()
        for key, ids in grid.items():
            x = (key >> 31) - _CELL_BIAS
            y = (key & _CELL_MASK) - _CELL_BIAS
            if gx0 <= x <= gx1 and gy0 <= y <= gy1:
                occupied.update(ids if isinstance(ids, list) else (ids,))
        return occupied
    extra: list[int] = []
    if isinstance(grid, _BBoxGrid) and grid.overflow:
        for i in grid.overflow:
            ax, ay, bx, by = grid.spans[i]
            if ax <= gx1 and bx >= gx0 and ay <= gy1 and by >= gy0:
                extra.append(i)
    grid_get = grid.get
    if gx0 == gx1 and gy0 == gy1:
        cell = grid_get(((gx0 + _CELL_BIAS) << 31) | ((gy0 + _CELL_BIAS) & _CELL_MASK))
        if cell is None:
            return extra or ()
        if extra:
            extra.extend(cell if isinstance(cell, list) else (cell,))
            extra.sort()
            return extra
        return cell if type(cell) is list else (cell,)  # type: ignore[return-value]
    out: set[int] = set(extra)
    out_add = out.add
    out_update = out.update
    for gx in range(gx0, gx1 + 1):
        hi = (gx + _CELL_BIAS) << 31
        for gy in range(gy0, gy1 + 1):
            cell = grid_get(hi | ((gy + _CELL_BIAS) & _CELL_MASK))
            if cell is not None:
                if type(cell) is list:
                    out_update(cell)
                else:
                    out_add(cell)  # type: ignore[arg-type]
    return out


_query_bbox_grid = _query_bbox_grid_seq


def _seg_pt_dist2(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx = x2 - x1
    dy = y2 - y1
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        rx, ry = px - x1, py - y1
    else:
        t = ((px - x1) * dx + (py - y1) * dy) / len2
        if t <= 0.0:
            rx, ry = px - x1, py - y1
        elif t >= 1.0:
            rx, ry = px - x2, py - y2
        else:
            rx, ry = px - (x1 + t * dx), py - (y1 + t * dy)
    return rx * rx + ry * ry


def _segs_within_tol(
    s1: tuple[float, float, float, float],
    s2: tuple[float, float, float, float],
    tol2: float,
) -> bool:
    x1, y1, x2, y2 = s1
    x3, y3, x4, y4 = s2
    if (
        (x1 - x3) * (x1 - x3) + (y1 - y3) * (y1 - y3) <= tol2
        or (x1 - x4) * (x1 - x4) + (y1 - y4) * (y1 - y4) <= tol2
        or (x2 - x3) * (x2 - x3) + (y2 - y3) * (y2 - y3) <= tol2
        or (x2 - x4) * (x2 - x4) + (y2 - y4) * (y2 - y4) <= tol2
    ):
        return True
    d1 = (x4 - x3) * (y1 - y3) - (y4 - y3) * (x1 - x3)
    d2 = (x4 - x3) * (y2 - y3) - (y4 - y3) * (x2 - x3)
    if (d1 > 0.0 and d2 < 0.0) or (d1 < 0.0 and d2 > 0.0):
        d3 = (x2 - x1) * (y3 - y1) - (y2 - y1) * (x3 - x1)
        d4 = (x2 - x1) * (y4 - y1) - (y2 - y1) * (x4 - x1)
        if (d3 > 0.0 and d4 < 0.0) or (d3 < 0.0 and d4 > 0.0):
            return True
    return (
        _seg_pt_dist2(x1, y1, x3, y3, x4, y4) <= tol2
        or _seg_pt_dist2(x2, y2, x3, y3, x4, y4) <= tol2
        or _seg_pt_dist2(x3, y3, x1, y1, x2, y2) <= tol2
        or _seg_pt_dist2(x4, y4, x1, y1, x2, y2) <= tol2
    )


def _candidate_pairs_from_grid(
    bboxes: Sequence[tuple[float, float, float, float]],
    grid: Mapping[int, int | list[int]],
    *,
    tol: float,
) -> list[tuple[int, int]]:
    if len(bboxes) < 2:
        return []
    seen_pairs: set[int] = set()
    seen_add = seen_pairs.add
    pairs: list[tuple[int, int]] = []
    pairs_append = pairs.append
    for cell in grid.values():
        if type(cell) is not list:
            continue
        m = len(cell)
        if m < 2:
            continue
        for p_a in range(m - 1):
            i = cell[p_a]
            bb_i0, bb_i1, bb_i2, bb_i3 = bboxes[i]
            for p_b in range(p_a + 1, m):
                j = cell[p_b]
                if i < j:
                    lo_i, hi_i = i, j
                else:
                    lo_i, hi_i = j, i
                pk = (lo_i << 32) | hi_i
                if pk in seen_pairs:
                    continue
                seen_add(pk)
                bb_j = bboxes[j]
                if not (
                    bb_i2 + tol < bb_j[0]
                    or bb_j[2] + tol < bb_i0
                    or bb_i3 + tol < bb_j[1]
                    or bb_j[3] + tol < bb_i1
                ):
                    pairs_append((lo_i, hi_i))
    # Large rectangles are intentionally absent from the hash. Visit each
    # additional pair once, with the same inclusive cell and geometry tests.
    if isinstance(grid, _BBoxGrid) and grid.overflow:
        wide = set(grid.overflow)
        for i in grid.overflow:
            ax, ay, bx, by = grid.spans[i]
            for j, (cx, cy, dx, dy) in grid.spans.items():
                if (j <= i and j in wide) or cx > bx or dx < ax or cy > by or dy < ay:
                    continue
                if _bboxes_within_tol(bboxes[i], bboxes[j], tol):
                    pairs.append((i, j) if i < j else (j, i))

        # Reconstruct the first hash-cell visit without expanding a rectangle.
        # The earliest inserted box touching the intersection owns that cell.
        # Inside the cell the original nested loops followed insertion order.
        position = {idx: rank for rank, idx in enumerate(grid.spans)}

        def first_visit(pair: tuple[int, int]) -> tuple[int, int, int, int, int]:
            i, j = pair
            a, b = grid.spans[i], grid.spans[j]
            lx, ly = max(a[0], b[0]), max(a[1], b[1])
            hx, hy = min(a[2], b[2]), min(a[3], b[3])
            p, q = position[i], position[j]
            for owner, (x0, y0, x1, y1) in enumerate(grid.spans.values()):
                if x0 <= hx and x1 >= lx and y0 <= hy and y1 >= ly:
                    return owner, max(x0, lx), max(y0, ly), min(p, q), max(p, q)
            raise AssertionError("A grid pair must share a cell")

        pairs.sort(key=first_visit)
    return pairs


def _pt_seg_dist2_np(px: Any, py: Any, x1: Any, y1: Any, x2: Any, y2: Any) -> Any:
    assert _np is not None
    dx = x2 - x1
    dy = y2 - y1
    len2 = dx * dx + dy * dy
    valid = len2 > 1e-12
    safe_l2 = _np.where(valid, len2, 1.0)
    t = _np.clip(((px - x1) * dx + (py - y1) * dy) / safe_l2, 0.0, 1.0)
    t = _np.where(valid, t, 0.0)
    rx = px - (x1 + t * dx)
    ry = py - (y1 + t * dy)
    return rx * rx + ry * ry


_TERMINAL_BATCH = 32 * 1024


def _cluster_distance2_np(px: Any, py: Any, starts: Any, counts: Any, kinds: Any, geometry: Any) -> Any:
    """Minimum squared distance from each endpoint to its candidate cluster.

    The caller caps the full expansion at 3,500,000 primitives. Expand the
    owner index once, then project in bounded batches so large clusters do
    not require full-size copies of every coordinate and intermediate.
    A cluster spanning batches contributes to the same output minimum.
    """
    assert _np is not None
    result = _np.full(len(counts), _np.inf, dtype=_np.float64)
    owner = _np.repeat(_np.arange(len(counts), dtype=_np.int32), counts)
    offsets = starts - (_np.cumsum(counts, dtype=_np.int32) - counts)
    for first in range(0, len(owner), _TERMINAL_BATCH):
        batch = owner[first:first + _TERMINAL_BATCH]
        members = _np.arange(first, first + len(batch), dtype=_np.int32) + offsets[batch]
        segments = kinds[members] == 1
        if _np.any(segments):
            ids = batch[segments]
            x1, y1, x2, y2 = geometry.take(members[segments], axis=0).T
            d2 = _pt_seg_dist2_np(px[ids], py[ids], x1, y1, x2, y2)
            _np.minimum.at(result, ids, d2)
        circles = ~segments
        if _np.any(circles):
            ids = batch[circles]
            cx, cy, radius, _ = geometry.take(members[circles], axis=0).T
            distance = _np.maximum(0.0, _np.hypot(px[ids] - cx, py[ids] - cy) - radius)
            _np.minimum.at(result, ids, distance * distance)
    return result


def _segs_within_tol_np(s1_arr: Any, s2_arr: Any, tol2: float) -> Any:
    assert _np is not None
    x1, y1, x2, y2 = s1_arr[:, 0], s1_arr[:, 1], s1_arr[:, 2], s1_arr[:, 3]
    x3, y3, x4, y4 = s2_arr[:, 0], s2_arr[:, 1], s2_arr[:, 2], s2_arr[:, 3]
    hit = (
        ((x1 - x3) ** 2 + (y1 - y3) ** 2 <= tol2)
        | ((x1 - x4) ** 2 + (y1 - y4) ** 2 <= tol2)
        | ((x2 - x3) ** 2 + (y2 - y3) ** 2 <= tol2)
        | ((x2 - x4) ** 2 + (y2 - y4) ** 2 <= tol2)
    )
    rem = ~hit
    if not _np.any(rem):
        return hit
    rx1, ry1, rx2, ry2 = x1[rem], y1[rem], x2[rem], y2[rem]
    rx3, ry3, rx4, ry4 = x3[rem], y3[rem], x4[rem], y4[rem]
    d1 = (rx4 - rx3) * (ry1 - ry3) - (ry4 - ry3) * (rx1 - rx3)
    d2 = (rx4 - rx3) * (ry2 - ry3) - (ry4 - ry3) * (rx2 - rx3)
    d3 = (rx2 - rx1) * (ry3 - ry1) - (ry2 - ry1) * (rx3 - rx1)
    d4 = (rx2 - rx1) * (ry4 - ry1) - (ry2 - ry1) * (rx4 - rx1)
    cross_hit = (((d1 > 0.0) & (d2 < 0.0)) | ((d1 < 0.0) & (d2 > 0.0))) & (
        ((d3 > 0.0) & (d4 < 0.0)) | ((d3 < 0.0) & (d4 > 0.0))
    )
    proj_hit = (
        cross_hit
        | (_pt_seg_dist2_np(rx1, ry1, rx3, ry3, rx4, ry4) <= tol2)
        | (_pt_seg_dist2_np(rx2, ry2, rx3, ry3, rx4, ry4) <= tol2)
        | (_pt_seg_dist2_np(rx3, ry3, rx1, ry1, rx2, ry2) <= tol2)
        | (_pt_seg_dist2_np(rx4, ry4, rx1, ry1, rx2, ry2) <= tol2)
    )
    hit[rem] = proj_hit
    return hit


def _candidate_pairs_from_bboxes_arr(b_arr: Any, tol: float) -> tuple[Any, Any] | None:
    """Vectorized 1D sorted X-sweep + Y-overlap filter returning `(lo_idx, hi_idx)` int32 arrays."""
    assert _np is not None
    n = int(b_arr.shape[0])
    if n < 2:
        empty_i = _np.empty(0, dtype=_np.int32)
        return empty_i, empty_i
    bw = b_arr[:, 2] - b_arr[:, 0]
    wide_m = bw > 32.0
    if _np.any(wide_m):
        nar_ids = _np.flatnonzero(~wide_m).astype(_np.int32)
        wide_ids = _np.flatnonzero(wide_m).astype(_np.int32)
        if n * int(wide_ids.size) > 2_000_000:
            return None
        parts_i: list[Any] = []
        parts_j: list[Any] = []
        if nar_ids.size >= 2:
            sub_res = _candidate_pairs_from_bboxes_arr(b_arr[nar_ids], tol)
            if sub_res is None:
                return None
            si, sj = sub_res
            if si.size > 0:
                parts_i.append(nar_ids[si])
                parts_j.append(nar_ids[sj])
        for k_w, wid in enumerate(wide_ids.tolist()):
            wb0, wb1, wb2, wb3 = float(b_arr[wid, 0]), float(b_arr[wid, 1]), float(b_arr[wid, 2]), float(b_arr[wid, 3])
            if nar_ids.size > 0:
                bn_sub = b_arr[nar_ids]
                hit_n = nar_ids[
                    (bn_sub[:, 2] >= wb0 - tol)
                    & (bn_sub[:, 0] <= wb2 + tol)
                    & (bn_sub[:, 3] >= wb1 - tol)
                    & (bn_sub[:, 1] <= wb3 + tol)
                ]
                if hit_n.size > 0:
                    w_vec = _np.full(hit_n.size, wid, dtype=_np.int32)
                    parts_i.append(_np.minimum(w_vec, hit_n))
                    parts_j.append(_np.maximum(w_vec, hit_n))
            if k_w + 1 < wide_ids.size:
                rem_w = wide_ids[k_w + 1 :]
                bw_sub = b_arr[rem_w]
                hit_w = rem_w[
                    (bw_sub[:, 2] >= wb0 - tol)
                    & (bw_sub[:, 0] <= wb2 + tol)
                    & (bw_sub[:, 3] >= wb1 - tol)
                    & (bw_sub[:, 1] <= wb3 + tol)
                ]
                if hit_w.size > 0:
                    w_vec2 = _np.full(hit_w.size, wid, dtype=_np.int32)
                    parts_i.append(_np.minimum(w_vec2, hit_w))
                    parts_j.append(_np.maximum(w_vec2, hit_w))
        if not parts_i:
            empty_i = _np.empty(0, dtype=_np.int32)
            return empty_i, empty_i
        return (
            parts_i[0] if len(parts_i) == 1 else _np.concatenate(parts_i),
            parts_j[0] if len(parts_j) == 1 else _np.concatenate(parts_j),
        )
    # Rows from consecutive devices normally contain long ordered runs.
    # Stable sorting exploits these and keeps coincident starts in file order.
    order = _np.argsort(b_arr[:, 0], kind="stable").astype(_np.int32)
    bs = b_arr.take(order, axis=0)
    if _sld_graph is not None:
        raw = _sld_graph.pairs(bs, order, tol)
        if raw is not None:
            return tuple(_np.frombuffer(raw, dtype=_np.int32).reshape(2, -1))
    sx0, sy0, sx1, sy1 = _np.ascontiguousarray(bs.T)
    sx_hi = sx1 + tol
    hi = _np.searchsorted(sx0, sx_hi, side="right").astype(_np.int32)
    base_i = _np.arange(n, dtype=_np.int32)
    cnts = _np.maximum(0, hi - (base_i + 1))
    tot_x = int(_np.sum(cnts))
    if tot_x == 0:
        empty_i = _np.empty(0, dtype=_np.int32)
        return empty_i, empty_i
    if tot_x > 2_000_000:
        return None
    # For narrow drawings compare contiguous diagonals of the sorted sweep
    # instead of materializing two large arrays of candidate indices.
    max_span = int(cnts.max())
    if n >= 1024 and max_span <= 64:
        sy_hi, sy_lo = sy1 + tol, sy0 - tol
        left, right = [], []
        for offset in range(1, max_span + 1):
            mask = (
                (sx0[offset:] <= sx_hi[:-offset])
                & (sy0[offset:] <= sy_hi[:-offset])
                & (sy1[offset:] >= sy_lo[:-offset])
            )
            starts = _np.flatnonzero(mask).astype(_np.int32)
            if starts.size:
                left.append(starts)
                right.append(starts + offset)
        if not left:
            return order[:0], order[:0]
        pa, pb = _np.concatenate(left), _np.concatenate(right)
        pair_order = _np.argsort(pa, kind="stable")
        oi, oj = order[pa[pair_order]], order[pb[pair_order]]
        return _np.minimum(oi, oj), _np.maximum(oi, oj)
    pa = _np.repeat(base_i, cnts)
    cum = _np.cumsum(cnts, dtype=_np.int32)
    shift_i = (base_i + 1) - (cum - cnts)
    pb = _np.arange(tot_x, dtype=_np.int32) + shift_i[pa]
    keep = (sy0[pb] <= sy1[pa] + tol) & (sy1[pb] >= sy0[pa] - tol)
    oi = order[pa[keep]]
    oj = order[pb[keep]]
    return _np.minimum(oi, oj), _np.maximum(oi, oj)


def _bipartite_bbox_pairs_arr(a_arr: Any, b_arr: Any, tol: float) -> tuple[Any, Any] | None:
    """Vectorized bipartite AABB overlap between `a_arr` (`Na x 4`) and `b_arr` (`Nb x 4`) within `tol`."""
    assert _np is not None
    na = int(a_arr.shape[0])
    nb = int(b_arr.shape[0])
    if na == 0 or nb == 0:
        empty_i = _np.empty(0, dtype=_np.int32)
        return empty_i, empty_i

    bw = b_arr[:, 2] - b_arr[:, 0]
    nar_mask = bw <= 32.0
    nar_ids = _np.flatnonzero(nar_mask).astype(_np.int32)
    wide_ids = _np.flatnonzero(~nar_mask).astype(_np.int32)

    parts_a: list[Any] = []
    parts_b: list[Any] = []

    if nar_ids.size > 0:
        bn = b_arr if not wide_ids.size else b_arr[nar_ids]
        ord_n = _np.argsort(bn[:, 0], kind="stable").astype(_np.int32)
        bn_s = bn.take(ord_n, axis=0)
        sorted_b_ids = nar_ids[ord_n] if wide_ids.size else ord_n
        if _sld_graph is not None and not wide_ids.size:
            raw = _sld_graph.bipartite(a_arr, bn_s, sorted_b_ids, tol)
            if raw is not None:
                return tuple(_np.frombuffer(raw, dtype=_np.int32).reshape(2, -1))
        bx0, by0, bx1, by1 = _np.ascontiguousarray(bn_s.T)
        # A prefix whose rightmost edge is left of the query can be skipped,
        # even when a few wide devices inflate the global maximum width.
        lo = _np.searchsorted(_np.maximum.accumulate(bx1), a_arr[:, 0] - tol, side="left")
        hi = _np.searchsorted(bx0, a_arr[:, 2] + tol, side="right")
        cnts = _np.maximum(0, hi - lo)
        tot_n = int(_np.sum(cnts))
        if tot_n > 2_500_000:
            return None
        if tot_n > 0:
            ia = _np.repeat(_np.arange(na), cnts)
            shift_a = lo - (_np.cumsum(cnts) - cnts)
            ib_s = _np.arange(tot_n) + shift_a[ia]
            keep = ((bx1[ib_s] >= (a_arr[:, 0] - tol)[ia])
                    & (by0[ib_s] <= (a_arr[:, 3] + tol)[ia])
                    & (by1[ib_s] >= (a_arr[:, 1] - tol)[ia]))
            if _np.any(keep):
                parts_a.append(ia[keep].astype(_np.int32))
                parts_b.append(sorted_b_ids[ib_s[keep]])

    if wide_ids.size > 0:
        if na * int(wide_ids.size) > 2_500_000:
            return None
        for wid in wide_ids.tolist():
            wb0, wb1, wb2, wb3 = float(b_arr[wid, 0]), float(b_arr[wid, 1]), float(b_arr[wid, 2]), float(b_arr[wid, 3])
            hit_a = _np.flatnonzero(
                (a_arr[:, 2] >= wb0 - tol)
                & (a_arr[:, 0] <= wb2 + tol)
                & (a_arr[:, 3] >= wb1 - tol)
                & (a_arr[:, 1] <= wb3 + tol)
            ).astype(_np.int32)
            if hit_a.size > 0:
                parts_a.append(hit_a)
                parts_b.append(_np.full(hit_a.size, wid, dtype=_np.int32))

    if not parts_a:
        empty_i = _np.empty(0, dtype=_np.int32)
        return empty_i, empty_i
    if len(parts_a) == 1:
        return parts_a[0], parts_b[0]
    return _np.concatenate(parts_a), _np.concatenate(parts_b)


def _pairs_without_strip_expansion(
    bboxes: Sequence[tuple[float, float, float, float]],
    tol: float,
    half_pad: float,
    inv_band: float,
) -> list[tuple[int, int]]:
    """Sweep X directly, retaining the original strip traversal order."""
    records = sorted(
        (x0, x1 + tol, y0, y1, idx, floor((y0 - half_pad) * inv_band), floor((y1 + half_pad) * inv_band))
        for idx, (x0, y0, x1, y1) in enumerate(bboxes)
    )
    groups: dict[int, list[tuple[int, int]]] = {}
    for pos, (_, x1, y0, y1, i, lo, hi) in enumerate(records):
        for k in range(pos + 1, len(records)):
            x0b, _, y0b, y1b, j, lob, hib = records[k]
            if x0b > x1:
                break
            if y1b < y0 - tol or y0b > y1 + tol or lob > hi or hib < lo:
                continue
            groups.setdefault(max(lo, lob), []).append((i, j) if i < j else (j, i))

    # A strip was first inserted by the first input rectangle covering it.
    # Only strips with results need a rank, even for kilometre-wide spans.
    intervals = sorted((row[5], row[4], row[6]) for row in records)
    active: list[tuple[int, int]] = []
    order: list[tuple[int, int]] = []
    start = 0
    for strip in sorted(groups):
        while start < len(intervals) and intervals[start][0] <= strip:
            _, owner, last = intervals[start]
            heappush(active, (owner, last))
            start += 1
        while active and active[0][1] < strip:
            heappop(active)
        order.append((active[0][0], strip))
    return [pair for _, strip in sorted(order) for pair in groups[strip]]


def _candidate_pairs_from_bboxes(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    tol: float,
    cell_size: float = 10.0,
) -> list[tuple[int, int]]:
    """Exact Y-banded / vectorized X-sweep returning all `(i, j)` (`i < j`) whose AABBs overlap within `tol`."""
    n = len(bboxes)
    if n < 2:
        return []
    if _np is not None and n >= 96:
        b_arr = _np.asarray(bboxes, dtype=_np.float64)
        res_np = _candidate_pairs_from_bboxes_arr(b_arr, tol)
        if res_np is not None:
            lo_a, hi_a = res_np
            return list(zip(lo_a.tolist(), hi_a.tolist()))
    _ = cell_size
    half_pad = 0.51 * max(0.0, tol)
    inv_band = 1.0 / 8.0
    strips: dict[int, list[tuple[float, float, float, float, int, int]]] = {}
    strips_get = strips.get
    remaining = _MAX_GRID_ENTRIES
    for idx, (x0, y0, x1, y1) in enumerate(bboxes):
        s0 = floor((y0 - half_pad) * inv_band)
        s1 = floor((y1 + half_pad) * inv_band)
        span = s1 - s0 + 1
        if span > _MAX_GRID_SPAN or span > remaining:
            return _pairs_without_strip_expansion(bboxes, tol, half_pad, inv_band)
        remaining -= max(span, 0)
        rec = (x0, x1 + tol, y0, y1, idx, s0)
        if s0 == s1:
            lst = strips_get(s0)
            if lst is None:
                strips[s0] = [rec]
            else:
                lst.append(rec)
        else:
            for s in range(s0, s1 + 1):
                lst = strips_get(s)
                if lst is None:
                    strips[s] = [rec]
                else:
                    lst.append(rec)

    pairs: list[tuple[int, int]] = []
    pairs_append = pairs.append
    for s, items in strips.items():
        m = len(items)
        if m < 2:
            continue
        items.sort()
        for p_a in range(m - 1):
            _x0_a, x1_lim, y0_a, y1_a, i, s0_i = items[p_a]
            y0_lim = y0_a - tol
            y1_lim = y1_a + tol
            for p_b in range(p_a + 1, m):
                it_b = items[p_b]
                if it_b[0] > x1_lim:
                    break
                s0_j = it_b[5]
                if (s0_i if s0_i >= s0_j else s0_j) == s and it_b[3] >= y0_lim and it_b[2] <= y1_lim:
                    j = it_b[4]
                    pairs_append((i, j) if i < j else (j, i))
    return pairs


def _build_junction_dot_checker(
    junction_centers: Sequence[tuple[float, float, float]],
    *,
    cell_size: float = 4.0,
) -> Callable[[float, float], bool]:
    if not junction_centers:
        return lambda _px, _py: False
    circles = [(x, y, max(0.65, r + 0.20)) for x, y, r in junction_centers]
    grid = _build_bbox_grid(
        [(x - r, y - r, x + r, y + r) for x, y, r in circles], cell_size=cell_size,
    )

    def _has_jdot(px: float, py: float) -> bool:
        for i in _query_bbox_grid(grid, (px, py, px, py), cell_size=cell_size):
            jx, jy, r = circles[i]
            dx, dy = px - jx, py - jy
            if dx * dx + dy * dy <= r * r:
                return True
        return False

    return _has_jdot


_VIS_TXT_WIDTH_CACHE: dict[str, float] = {}


def _visual_text_width_units(line: str) -> float:
    cached_w = _VIS_TXT_WIDTH_CACHE.get(line)
    if cached_w is not None:
        return cached_w
    w = 0.0
    for ch in line:
        cp = ord(ch)
        if cp >= 0x2E80:
            w += 0.94
        elif ch in " .,;:|!il1'`-()[]/\\":
            w += 0.34
        elif ch.isupper() or ch.isdigit() or ch in "+=<>%~#@&*":
            w += 0.58
        else:
            w += 0.50
    if len(_VIS_TXT_WIDTH_CACHE) < 4096:
        _VIS_TXT_WIDTH_CACHE[line] = w
    return w


def _compute_text_bbox_from_fields(
    txt: str,
    ix: float,
    iy: float,
    ax2: float,
    ay2: float,
    has_ap: bool,
    h: float,
    w_fac: float,
    rot_deg: float,
    halign: int,
    valign: int,
) -> tuple[float, float, float, float] | None:
    if not txt.strip():
        return None
    if not (isfinite(h) and h > 1e-6 and isfinite(w_fac) and w_fac > 0.0):
        return None
    if halign in (3, 5) and has_ap:
        span = hypot(ax2 - ix, ay2 - iy)
        if span > 1e-4:
            rot_deg = degrees(atan2(ay2 - iy, ax2 - ix))
            tw = span
        else:
            tw = max(0.4 * h, _visual_text_width_units(txt) * h * w_fac)
        anchor_x, anchor_y = ix, iy
        u0, u1 = 0.0, tw
        v0, v1 = 0.0, h
    else:
        tw = max(0.4 * h, _visual_text_width_units(txt) * h * w_fac)
        if (halign != 0 or valign != 0) and has_ap:
            anchor_x, anchor_y = ax2, ay2
        else:
            anchor_x, anchor_y = ix, iy

        if halign == 1 or halign == 4:
            u0, u1 = -0.5 * tw, 0.5 * tw
        elif halign == 2:
            u0, u1 = -tw, 0.0
        else:
            u0, u1 = 0.0, tw

        if halign == 4 and valign == 0:
            v0, v1 = -0.5 * h, 0.5 * h
        elif valign == 2:
            v0, v1 = -0.5 * h, 0.5 * h
        elif valign == 3:
            v0, v1 = -h, 0.0
        else:
            v0, v1 = 0.0, h

    if abs(rot_deg) <= 1e-9:
        return (anchor_x + u0, anchor_y + v0, anchor_x + u1, anchor_y + v1)
    lx, ly, bx, by, rx, ry, tx, ty = _rotated_text_terms(u0, u1, v0, v1, rot_deg)
    return (
        anchor_x + lx - ly,
        anchor_y + bx + by,
        anchor_x + rx - ry,
        anchor_y + tx + ty,
    )


@lru_cache(maxsize=512)
def _rotated_text_terms(
    u0: float, u1: float, v0: float, v1: float, rot_deg: float,
) -> tuple[float, float, float, float, float, float, float, float]:
    """Reuse only rotation products, with every scalar input in the key.

    Repeated label widths are common in feeder bays. Never combine the two
    offsets before adding the anchor: that can change a border decision.
    """
    rad = radians(rot_deg)
    cs, sn = cos(rad), sin(rad)
    # The local rectangle has ordered bounds. Each projected extremum
    # selects one corner by the signs of its two coefficients. Keep the
    # original multiply/add order even for tiny non-zero cardinal cosines.
    left_u, right_u = (u0, u1) if cs >= 0 else (u1, u0)
    left_v, right_v = (v1, v0) if sn > 0 else (v0, v1)
    low_u, high_u = (u0, u1) if sn >= 0 else (u1, u0)
    low_v, high_v = (v0, v1) if cs >= 0 else (v1, v0)
    return (
        left_u * cs, left_v * sn,
        low_u * sn, low_v * cs,
        right_u * cs, right_v * sn,
        high_u * sn, high_v * cs,
    )


def _fast_entity_text_bbox(ent_obj: Any, dtype: str) -> tuple[float, float, float, float] | None:
    fast_bb = getattr(ent_obj, "_fast_text_bbox", False)
    if fast_bb is not False:
        return fast_bb  # type: ignore[return-value]
    if dtype in ("TEXT", "ATTRIB"):
        dxf_ns = ent_obj.dxf
        txt = str(dxf_ns.get("text", "") or "")
        if not txt.strip():
            return None
        ins = dxf_ns.insert
        ix, iy = float(ins.x), float(ins.y)
        has_ap = bool(dxf_ns.hasattr("align_point"))
        if has_ap:
            ap = dxf_ns.align_point
            ax2, ay2 = float(ap.x), float(ap.y)
        else:
            ax2, ay2 = ix, iy
        return _compute_text_bbox_from_fields(
            txt,
            ix,
            iy,
            ax2,
            ay2,
            has_ap,
            float(dxf_ns.get("height", 2.5) or 2.5),
            float(dxf_ns.get("width", 1.0) or 1.0),
            float(dxf_ns.get("rotation", 0.0) or 0.0),
            int(dxf_ns.get("halign", 0) or 0),
            int(dxf_ns.get("valign", 0) or 0),
        )
    from cad_skill_core.inspection.visual_gate import _compute_text_oriented_box

    t_info = _compute_text_oriented_box(ent_obj)
    return t_info["bbox"] if t_info is not None else None


def _segment_intersects_open_rect(
    seg: tuple[float, float, float, float],
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> bool:
    """Liang-Barsky clipping test against `[rx0, rx1] x [ry0, ry1]`."""
    if rx1 <= rx0 or ry1 <= ry0:
        return False
    x1, y1, x2, y2 = seg
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - rx0), (dx, rx1 - x1), (-dy, y1 - ry0), (dy, ry1 - y1)):
        if abs(p) <= 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def _segment_rows(rows: Sequence[tuple[float, float, float, float]]) -> Any:
    """Build the numeric view once without asking NumPy to infer each row's shape."""
    assert _np is not None
    return _np.fromiter(chain.from_iterable(rows), dtype=_np.float64, count=4 * len(rows)).reshape(-1, 4)


def _single_line_containment(
    segments: Sequence[tuple[float, float, float, float]],
    frame: tuple[float, float, float, float] | None,
    title: tuple[float, float, float, float] | None,
    *,
    rows: Any | None = None,
    not_single: Sequence[int] = (),
) -> tuple[int, int]:
    """Filter single LINE entities by bounds, then clip title candidates exactly."""
    assert _np is not None
    if rows is None:
        rows = _segment_rows(segments)
    left = _np.minimum(rows[:, 0], rows[:, 2])
    right = _np.maximum(rows[:, 0], rows[:, 2])
    bottom = _np.minimum(rows[:, 1], rows[:, 3])
    top = _np.maximum(rows[:, 1], rows[:, 3])
    oob = hits = 0
    # An index tuple would be interpreted by NumPy as one index per axis.
    # Keep only one integer index array for both clipping masks.
    excluded = _np.asarray(not_single, dtype=_np.intp) if len(not_single) else None
    if frame is not None:
        x0, y0, x1, y1 = frame
        outside = (left < x0) | (right > x1) | (bottom < y0) | (top > y1)
        if excluded is not None:
            outside[excluded] = False
        oob = int(_np.count_nonzero(outside))
    if title is not None:
        x0, y0, x1, y1 = title
        inside = (right >= x0) & (left <= x1) & (top >= y0) & (bottom <= y1)
        if excluded is not None:
            inside[excluded] = False
        candidates = _np.flatnonzero(inside)
        hits = sum(_segment_intersects_open_rect(segments[i], *title) for i in candidates.tolist())
    return oob, hits


def _audit_frame_and_title_block_containment(
    expanded_items: Sequence[tuple[Any, str]],
    prims_by_idx: Sequence[list[tuple[str, tuple[float, ...]]]],
    *,
    frame_tol_mm: float = 0.5,
    title_inset_mm: float = 0.5,
    line_segments: Sequence[tuple[float, float, float, float]] = (),
    line_rows: Any | None = None,
    not_single: Sequence[int] = (),
) -> dict[str, Any]:
    """Verify all BUS / WIRE / EQUIP primitives stay inside the inner frame and out of the title block."""
    frame_rects: list[tuple[float, float, float, float]] = []
    frame_segs: list[tuple[float, float, float, float]] = []
    title_segs: list[tuple[float, float, float, float]] = []
    has_any_tb_xdata = False

    for idx, (ent_chk, eff_layer) in enumerate(expanded_items):
        lu = eff_layer.strip().upper()
        if lu in ("BORDER", "FRAME"):
            prims = prims_by_idx[idx]
            segs = [d for k, d in prims if k == "seg"]  # type: ignore[misc]
            frame_segs.extend(segs)
            if len(segs) >= 4:
                xs = [x for x1, _y1, x2, _y2 in segs for x in (x1, x2)]
                ys = [y for _x1, y1, _x2, y2 in segs for y in (y1, y2)]
                rx0, ry0, rx1, ry1 = min(xs), min(ys), max(xs), max(ys)
                if (rx1 - rx0) >= 80.0 and (ry1 - ry0) >= 60.0:
                    frame_rects.append((rx0, ry0, rx1, ry1))
        elif lu in ("TITLE", "TITLE_BLOCK", "TITLEBLOCK"):
            title_segs.extend(d for k, d in prims_by_idx[idx] if k == "seg")  # type: ignore[misc]
        if not has_any_tb_xdata:
            fast_xd = getattr(ent_chk, "_has_tb_xdata", None)
            if fast_xd is not None:
                if fast_xd:
                    has_any_tb_xdata = True
            elif ent_chk.dxftype() in ("TEXT", "MTEXT", "ATTRIB"):
                try:
                    if ent_chk.has_xdata("CAD_TITLEBLOCK"):
                        has_any_tb_xdata = True
                except Exception:
                    pass

    inner_frame_bbox: tuple[float, float, float, float] | None = None
    if frame_rects:
        outer_w = max(r[2] - r[0] for r in frame_rects)
        outer_h = max(r[3] - r[1] for r in frame_rects)
        valid_frames = [
            r for r in frame_rects if (r[2] - r[0]) >= 0.65 * outer_w and (r[3] - r[1]) >= 0.65 * outer_h
        ]
        if valid_frames:
            inner_frame_bbox = min(valid_frames, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
    elif len(frame_segs) >= 4:
        # Reconstruct from standalone LINE border segments if exported as 4/8 separate LINEs
        h_ys = sorted({round(0.5 * (y1 + y2), 2) for x1, y1, x2, y2 in frame_segs if abs(y1 - y2) <= 0.2 and abs(x2 - x1) >= 80.0})
        v_xs = sorted({round(0.5 * (x1 + x2), 2) for x1, y1, x2, y2 in frame_segs if abs(x1 - x2) <= 0.2 and abs(y2 - y1) >= 60.0})
        if len(h_ys) >= 4 and len(v_xs) >= 4:
            inner_frame_bbox = (v_xs[1], h_ys[1], v_xs[-2], h_ys[-2])
        elif len(h_ys) >= 2 and len(v_xs) >= 2:
            inner_frame_bbox = (v_xs[0], h_ys[0], v_xs[-1], h_ys[-1])

    title_block_bbox: tuple[float, float, float, float] | None = None
    if title_segs:
        txs = [x for x1, _y1, x2, _y2 in title_segs for x in (x1, x2)]
        tys = [y for _x1, y1, _x2, y2 in title_segs for y in (y1, y2)]
        tx0, ty0, tx1, ty1 = min(txs), min(tys), max(txs), max(tys)
        if (tx1 - tx0) >= 20.0 and (ty1 - ty0) >= 10.0:
            title_block_bbox = (tx0, ty0, tx1, ty1)

    oob_count = 0
    tb_intrusion_count = 0

    if inner_frame_bbox is not None or title_block_bbox is not None:
        fx0 = fy0 = fx1 = fy1 = 0.0
        if inner_frame_bbox is not None:
            fx0 = inner_frame_bbox[0] - frame_tol_mm
            fy0 = inner_frame_bbox[1] - frame_tol_mm
            fx1 = inner_frame_bbox[2] + frame_tol_mm
            fy1 = inner_frame_bbox[3] + frame_tol_mm
        ix0 = iy0 = ix1 = iy1 = 0.0
        if title_block_bbox is not None:
            ix0 = title_block_bbox[0] + title_inset_mm
            iy0 = title_block_bbox[1] + title_inset_mm
            ix1 = title_block_bbox[2] - title_inset_mm
            iy1 = title_block_bbox[3] - title_inset_mm

        if line_segments:
            oob_count, tb_intrusion_count = _single_line_containment(
                line_segments,
                (fx0, fy0, fx1, fy1) if inner_frame_bbox is not None else None,
                (ix0, iy0, ix1, iy1) if title_block_bbox is not None else None,
                rows=line_rows, not_single=not_single,
            )
        for idx, (ent_obj, eff_layer) in enumerate(expanded_items):
            lu = eff_layer.strip().upper()
            dtype = getattr(ent_obj, "_dtype", None) or ent_obj.dxftype()
            if dtype in ("TEXT", "MTEXT", "ATTRIB") and lu not in ("BORDER", "FRAME", "TITLE", "TITLE_BLOCK", "TITLEBLOCK"):
                t_bbox = _fast_entity_text_bbox(ent_obj, dtype)
                if t_bbox is None:
                    continue
                bx0, by0, bx1, by1 = t_bbox
                if inner_frame_bbox is not None:
                    if bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1:
                        oob_count += 1
                if title_block_bbox is not None and has_any_tb_xdata:
                    fast_xd = getattr(ent_obj, "_has_tb_xdata", None)
                    if fast_xd is not None:
                        is_tb_xd = bool(fast_xd)
                    else:
                        try:
                            is_tb_xd = bool(ent_obj.has_xdata("CAD_TITLEBLOCK"))
                        except Exception:
                            is_tb_xd = False
                    if not is_tb_xd:
                        if not (bx1 <= ix0 or bx0 >= ix1 or by1 <= iy0 or by0 >= iy1):
                            tb_intrusion_count += 1
                continue

            if lu not in ("BUS", "WIRE", "EQUIP", "EL-FAULT-BADGE"):
                continue
            prims = prims_by_idx[idx]
            if not prims:
                continue
            bx0, by0, bx1, by1 = _prim_bounds(prims)
            if inner_frame_bbox is not None:
                if bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1:
                    oob_count += 1
            if title_block_bbox is not None:
                # Fast AABB reject against title block interior before exact primitive clipping
                if not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                    hit_tb = False
                    for kind, data in prims:
                        if kind == "seg":
                            if _segment_intersects_open_rect(data, ix0, iy0, ix1, iy1):  # type: ignore[arg-type]
                                hit_tb = True
                                break
                        else:
                            cx, cy, r = data
                            clx = min(max(cx, ix0), ix1)
                            cly = min(max(cy, iy0), iy1)
                            if hypot(cx - clx, cy - cly) < max(0.0, r - 0.10):
                                hit_tb = True
                                break
                    if hit_tb:
                        tb_intrusion_count += 1

    return {
        "frame_present": inner_frame_bbox is not None,
        "title_block_present": title_block_bbox is not None,
        "inner_frame_bbox_mm": [round(v, 2) for v in inner_frame_bbox] if inner_frame_bbox is not None else None,
        "title_block_bbox_mm": [round(v, 2) for v in title_block_bbox] if title_block_bbox is not None else None,
        "out_of_frame_entity_count": oob_count,
        "title_block_intrusion_count": tb_intrusion_count,
        "passed": oob_count == 0 and tb_intrusion_count == 0,
    }


def _count_wire_piercing_busbar_violations(
    wire_segs: Sequence[tuple[float, float, float, float]],
    bus_segs: Sequence[tuple[float, float, float, float]],
    junction_centers: Sequence[tuple[float, float, float]],
    *,
    jumper_wire_indices: set[int] | frozenset[int] = frozenset(),
    min_overshoot_mm: float = 0.35,
    wire_close_pairs: Sequence[tuple[int, int]] | None = None,
    precomputed_aw_ep_edges: tuple[list[int], list[int]] | None = None,
    precomputed_aw_ep_uv_np: tuple[Any, Any] | None = None,
    wire_bboxes_override: Sequence[tuple[float, float, float, float]] | None = None,
    wire_bboxes_arr_override: Any | None = None,
    wire_arr_override: Any | None = None,
    junction_arr_override: Any | None = None,
) -> int:
    """Count unbridged WIRE crossings across BUS bars, including multi-step LWPOLYLINEs walking along/across the bus."""
    if not wire_segs or not bus_segs:
        return 0
    tol_aw2 = 0.30 * 0.30
    orig_to_aw: list[int] | None = None
    aw_bboxes_arr: Any | None = None
    aw_arr: Any | None = None
    active_mask: Any | None = None

    if not jumper_wire_indices:
        active_wires: Sequence[tuple[float, float, float, float]] = wire_segs
        n_aw = len(active_wires)
        aw_arr = wire_arr_override
        if wire_bboxes_arr_override is not None:
            aw_bboxes_arr = wire_bboxes_arr_override
            aw_bboxes: Sequence[tuple[float, float, float, float]] = wire_bboxes_override or ()
        else:
            aw_bboxes = (
                wire_bboxes_override
                if wire_bboxes_override is not None
                else [_seg_bbox(wseg) for wseg in active_wires]
            )
            if _np is not None and n_aw >= 96:
                aw_bboxes_arr = _np.asarray(aw_bboxes, dtype=_np.float64)
        if aw_arr is None and _np is not None and n_aw >= 96:
            aw_arr = _np.asarray(active_wires, dtype=_np.float64)
    elif _np is not None and wire_arr_override is not None and wire_bboxes_arr_override is not None:
        n_tot_ws = len(wire_segs)
        keep_m_aw = _np.ones(n_tot_ws, dtype=bool)
        keep_m_aw[list(jumper_wire_indices)] = False
        if precomputed_aw_ep_uv_np is not None:
            # Keep original indices. Filter jumpers both when selecting near
            # wires and when traversing endpoint adjacency.
            n_aw = n_tot_ws
            active_mask = keep_m_aw
            aw_arr = wire_arr_override
            aw_bboxes_arr = wire_bboxes_arr_override
        else:
            keep_arr = _np.flatnonzero(keep_m_aw).astype(_np.int32)
            n_aw = int(keep_arr.size)
            if n_aw == 0:
                return 0
            orig_to_aw_arr = _np.full(n_tot_ws, -1, dtype=_np.int32)
            orig_to_aw_arr[keep_arr] = _np.arange(n_aw, dtype=_np.int32)
            orig_to_aw = orig_to_aw_arr.tolist()
            aw_arr = wire_arr_override[keep_arr]
            aw_bboxes_arr = wire_bboxes_arr_override[keep_arr]
        aw_bboxes = ()
        active_wires = _FastSegArrayView(aw_arr)
    else:
        orig_to_aw = [-1] * len(wire_segs)
        active_wires_l: list[tuple[float, float, float, float]] = []
        aw_bboxes_list: list[tuple[float, float, float, float]] = []
        keep_w_ids: list[int] = []
        for w_i, wseg in enumerate(wire_segs):
            if w_i not in jumper_wire_indices:
                orig_to_aw[w_i] = len(active_wires_l)
                active_wires_l.append(wseg)
                keep_w_ids.append(w_i)
                if wire_bboxes_arr_override is None:
                    aw_bboxes_list.append(
                        wire_bboxes_override[w_i] if wire_bboxes_override is not None else _seg_bbox(wseg)
                    )
        if not active_wires_l:
            return 0
        active_wires = active_wires_l
        n_aw = len(active_wires_l)
        if _np is not None:
            keep_arr = _np.asarray(keep_w_ids, dtype=_np.int32)
            if wire_bboxes_arr_override is not None:
                aw_bboxes_arr = wire_bboxes_arr_override[keep_arr]
                aw_bboxes = ()
            else:
                aw_bboxes = aw_bboxes_list
                if n_aw >= 96:
                    aw_bboxes_arr = _np.asarray(aw_bboxes, dtype=_np.float64)
            if wire_arr_override is not None:
                aw_arr = wire_arr_override[keep_arr]
            elif n_aw >= 96:
                aw_arr = _np.asarray(active_wires_l, dtype=_np.float64)
        else:
            aw_bboxes = aw_bboxes_list

    aw_adj_lazy: list[list[int]] | None = None
    aw_csr_lazy: tuple[Any, Any, Any] | None = None
    sparse_queries = 0

    def _aw_neighbors(w_node: int) -> Sequence[int]:
        nonlocal aw_csr_lazy, sparse_queries
        if precomputed_aw_ep_uv_np is not None and orig_to_aw is None and _np is not None:
            if aw_csr_lazy is None:
                ep_u_c, ep_v_c = precomputed_aw_ep_uv_np
                # A few isolated endpoint queries do not warrant sorting all
                # edges. For multiple neighbors preserve the original CSR order.
                if sparse_queries < 8 and ep_u_c.size > 512:
                    sparse_queries += 1
                    neighbors = ep_v_c[ep_u_c == w_node].tolist() + ep_u_c[ep_v_c == w_node].tolist()
                    if active_mask is not None:
                        neighbors = [i for i in neighbors if active_mask[i]]
                    if len(neighbors) <= 1:
                        return neighbors
                if active_mask is not None:
                    keep_edge = active_mask[ep_u_c] & active_mask[ep_v_c]
                    ep_u_c, ep_v_c = ep_u_c[keep_edge], ep_v_c[keep_edge]
                if ep_u_c.size == 0:
                    z_deg = _np.zeros(n_aw, dtype=_np.int32)
                    aw_csr_lazy = (z_deg, z_deg, _np.empty(0, dtype=_np.int32))
                else:
                    du_c = _np.concatenate((ep_u_c, ep_v_c))
                    dv_c = _np.concatenate((ep_v_c, ep_u_c))
                    ord_c = _np.argsort(du_c, kind="quicksort")
                    nbrs_c = dv_c[ord_c]
                    deg_c = _np.bincount(du_c, minlength=n_aw).astype(_np.int32)
                    st_c = _np.zeros(n_aw, dtype=_np.int32)
                    if n_aw > 1:
                        st_c[1:] = _np.cumsum(deg_c[:-1], dtype=_np.int32)
                    aw_csr_lazy = (deg_c, st_c, nbrs_c)
            deg_a, st_a, nbrs_a = aw_csr_lazy
            cnt_a = int(deg_a[w_node])
            if cnt_a == 0:
                return ()
            s_a = int(st_a[w_node])
            return nbrs_a[s_a : s_a + cnt_a].tolist()
        return _get_aw_adj()[w_node]

    def _get_aw_adj() -> list[list[int]]:
        nonlocal aw_adj_lazy
        if aw_adj_lazy is not None:
            return aw_adj_lazy
        adj_l: list[list[int]] = [[] for _ in range(n_aw)]
        if precomputed_aw_ep_uv_np is not None:
            ep_i_list = precomputed_aw_ep_uv_np[0].tolist()
            ep_j_list = precomputed_aw_ep_uv_np[1].tolist()
            if orig_to_aw is None:
                for i, j in zip(ep_i_list, ep_j_list):
                    adj_l[i].append(j)
                    adj_l[j].append(i)
            else:
                for wi, wj in zip(ep_i_list, ep_j_list):
                    ai = orig_to_aw[wi]
                    aj = orig_to_aw[wj]
                    if ai >= 0 and aj >= 0:
                        adj_l[ai].append(aj)
                        adj_l[aj].append(ai)
        elif precomputed_aw_ep_edges is not None:
            ep_i_list, ep_j_list = precomputed_aw_ep_edges
            if orig_to_aw is None:
                for i, j in zip(ep_i_list, ep_j_list):
                    adj_l[i].append(j)
                    adj_l[j].append(i)
            else:
                for wi, wj in zip(ep_i_list, ep_j_list):
                    ai = orig_to_aw[wi]
                    aj = orig_to_aw[wj]
                    if ai >= 0 and aj >= 0:
                        adj_l[ai].append(aj)
                        adj_l[aj].append(ai)
        elif wire_close_pairs is not None:
            if orig_to_aw is None:
                for i, j in wire_close_pairs:
                    ax1, ay1, ax2, ay2 = active_wires[i]
                    bx1_w, by1_w, bx2_w, by2_w = active_wires[j]
                    if (
                        (ax1 - bx1_w) * (ax1 - bx1_w) + (ay1 - by1_w) * (ay1 - by1_w) <= tol_aw2
                        or (ax1 - bx2_w) * (ax1 - bx2_w) + (ay1 - by2_w) * (ay1 - by2_w) <= tol_aw2
                        or (ax2 - bx1_w) * (ax2 - bx1_w) + (ay2 - by1_w) * (ay2 - by1_w) <= tol_aw2
                        or (ax2 - bx2_w) * (ax2 - bx2_w) + (ay2 - by2_w) * (ay2 - by2_w) <= tol_aw2
                    ):
                        adj_l[i].append(j)
                        adj_l[j].append(i)
            else:
                for wi, wj in wire_close_pairs:
                    ai = orig_to_aw[wi]
                    aj = orig_to_aw[wj]
                    if ai < 0 or aj < 0:
                        continue
                    ax1, ay1, ax2, ay2 = active_wires[ai]
                    bx1_w, by1_w, bx2_w, by2_w = active_wires[aj]
                    if (
                        (ax1 - bx1_w) * (ax1 - bx1_w) + (ay1 - by1_w) * (ay1 - by1_w) <= tol_aw2
                        or (ax1 - bx2_w) * (ax1 - bx2_w) + (ay1 - by2_w) * (ay1 - by2_w) <= tol_aw2
                        or (ax2 - bx1_w) * (ax2 - bx1_w) + (ay2 - by1_w) * (ay2 - by1_w) <= tol_aw2
                        or (ax2 - bx2_w) * (ax2 - bx2_w) + (ay2 - by2_w) * (ay2 - by2_w) <= tol_aw2
                    ):
                        adj_l[ai].append(aj)
                        adj_l[aj].append(ai)
        else:
            src_bbs = aw_bboxes if aw_bboxes else [_seg_bbox(wseg) for wseg in active_wires]
            for i, j in _candidate_pairs_from_bboxes(src_bbs, tol=0.32):
                ax1, ay1, ax2, ay2 = active_wires[i]
                bx1_w, by1_w, bx2_w, by2_w = active_wires[j]
                if (
                    (ax1 - bx1_w) * (ax1 - bx1_w) + (ay1 - by1_w) * (ay1 - by1_w) <= tol_aw2
                    or (ax1 - bx2_w) * (ax1 - bx2_w) + (ay1 - by2_w) * (ay1 - by2_w) <= tol_aw2
                    or (ax2 - bx1_w) * (ax2 - bx1_w) + (ay2 - by1_w) * (ay2 - by1_w) <= tol_aw2
                    or (ax2 - bx2_w) * (ax2 - bx2_w) + (ay2 - by2_w) * (ay2 - by2_w) <= tol_aw2
                ):
                    adj_l[i].append(j)
                    adj_l[j].append(i)
        aw_adj_lazy = adj_l
        return adj_l

    _has_jdot_lazy: Callable[[float, float], bool] | None = None

    def _has_jdot(px: float, py: float) -> bool:
        nonlocal _has_jdot_lazy
        if _has_jdot_lazy is None:
            _has_jdot_lazy = _build_junction_dot_checker(junction_centers, cell_size=4.0)
        return _has_jdot_lazy(px, py)

    jc_arr_p: Any | None = None
    if _np is not None and junction_centers:
        jc_raw_p = junction_arr_override if junction_arr_override is not None else _np.asarray(junction_centers, dtype=_np.float64)
        jc_ord_p = _np.argsort(jc_raw_p[:, 0], kind="stable")
        jc_arr_p = jc_raw_p[jc_ord_p]
        jc_reff_p = _np.maximum(0.65, jc_arr_p[:, 2] + 0.20)
        jc_r2_p = jc_reff_p * jc_reff_p
        jc_max_r_p = float(_np.max(jc_reff_p))
    else:
        jc_r2_p = None
        jc_max_r_p = 0.0

    def _pts_have_jdot_np(px_v: Any, py_v: Any) -> Any:
        assert _np is not None and jc_arr_p is not None and jc_r2_p is not None
        n_pt = int(px_v.shape[0])
        out_h = _np.zeros(n_pt, dtype=bool)
        if n_pt == 0 or jc_arr_p.shape[0] == 0:
            return out_h
        jx_s = jc_arr_p[:, 0]
        lo_j = _np.searchsorted(jx_s, px_v - jc_max_r_p, side="left").astype(_np.int32)
        hi_j = _np.searchsorted(jx_s, px_v + jc_max_r_p, side="right").astype(_np.int32)
        cnt_j = _np.maximum(0, hi_j - lo_j)
        tot_j = int(_np.sum(cnt_j))
        if tot_j == 0:
            return out_h
        ip_j = _np.repeat(_np.arange(n_pt, dtype=_np.int32), cnt_j)
        cum_j = _np.cumsum(cnt_j, dtype=_np.int32)
        ij_j = _np.repeat(lo_j, cnt_j) + (_np.arange(tot_j, dtype=_np.int32) - _np.repeat(cum_j - cnt_j, cnt_j))
        hit_j = (px_v[ip_j] - jx_s[ij_j]) ** 2 + (py_v[ip_j] - jc_arr_p[ij_j, 1]) ** 2 <= jc_r2_p[ij_j]
        if _np.any(hit_j):
            out_h[ip_j[hit_j]] = True
        return out_h

    b_pad = max(0.50, min_overshoot_mm + 0.15)
    aw_grid = (
        _build_bbox_grid(aw_bboxes, pad=0.20, cell_size=14.0)
        if (aw_bboxes_arr is None and len(bus_segs) > 16)
        else None
    )

    violations = 0
    for bseg in bus_segs:
        bx1, by1, bx2, by2 = bseg
        dbx, dby = bx2 - bx1, by2 - by1
        lb = hypot(dbx, dby)
        if lb <= 1e-6:
            continue
        ux, uy = dbx / lb, dby / lb
        nx, ny = -uy, ux

        bb0, bb1, bb2, bb3 = _seg_bbox(bseg)
        q0, q1, q2, q3 = bb0 - b_pad, bb1 - b_pad, bb2 + b_pad, bb3 + b_pad
        near_arr_ids: Any | None = None
        if aw_bboxes_arr is not None and _np is not None:
            near_mask = (
                (aw_bboxes_arr[:, 2] >= q0)
                & (aw_bboxes_arr[:, 0] <= q2)
                & (aw_bboxes_arr[:, 3] >= q1)
                & (aw_bboxes_arr[:, 1] <= q3)
            )
            if active_mask is not None:
                near_mask &= active_mask
            near_arr_ids = _np.flatnonzero(near_mask)
            if near_arr_ids.size == 0:
                continue
            near_wire_ids: list[int] = []
        elif aw_grid is not None:
            near_wire_ids = sorted(_query_bbox_grid(aw_grid, (bb0, bb1, bb2, bb3), pad=b_pad, cell_size=14.0))
            if not near_wire_ids:
                continue
        else:
            near_wire_ids = [
                w_idx
                for w_idx, (wx0, wy0, wx1_b, wy1_b) in enumerate(aw_bboxes)
                if wx1_b >= q0 and wx0 <= q2 and wy1_b >= q1 and wy0 <= q3
            ]
            if not near_wire_ids:
                continue

        recorded_pts: list[tuple[float, float]] = []

        def _already_recorded(px: float, py: float) -> bool:
            return any((px - rx) * (px - rx) + (py - ry) * (py - ry) <= 0.36 for rx, ry in recorded_pts)

        # 1. Single-segment interior crossings across bseg + micro-segment crossings
        if near_arr_ids is not None and aw_arr is not None and _np is not None:
            nw_sub = aw_arr[near_arr_ids]
            sd1_arr = (nw_sub[:, 0] - bx1) * nx + (nw_sub[:, 1] - by1) * ny
            sd2_arr = (nw_sub[:, 2] - bx1) * nx + (nw_sub[:, 3] - by1) * ny
            cross_cand_ids = near_arr_ids[sd1_arr * sd2_arr < 0.0].tolist()
        else:
            nw_sub = None
            sd1_arr = sd2_arr = None
            cross_cand_ids = near_wire_ids

        for w_idx in cross_cand_ids:
            wseg = active_wires[w_idx]
            if _wire_pierces_bus_without_junction(
                wseg, bseg, junction_centers, min_overshoot_mm=min_overshoot_mm, has_jdot_fn=_has_jdot
            ):
                wx1, wy1, wx2, wy2 = wseg
                dwx, dwy = wx2 - wx1, wy2 - wy1
                denom = dwx * dby - dwy * dbx
                tw = ((bx1 - wx1) * dby - (by1 - wy1) * dbx) / denom
                ix, iy = wx1 + tw * dwx, wy1 + tw * dwy
                if not _already_recorded(ix, iy):
                    recorded_pts.append((ix, iy))
                    violations += 1
                continue

            wx1, wy1, wx2, wy2 = wseg
            sd1 = (wx1 - bx1) * nx + (wy1 - by1) * ny
            sd2 = (wx2 - bx1) * nx + (wy2 - by1) * ny
            if sd1 * sd2 < 0.0:
                dwx, dwy = wx2 - wx1, wy2 - wy1
                denom = dwx * dby - dwy * dbx
                if abs(denom) > 1e-9:
                    tw = ((bx1 - wx1) * dby - (by1 - wy1) * dbx) / denom
                    tb = ((bx1 - wx1) * dwy - (by1 - wy1) * dwx) / denom
                    if 0.0 <= tw <= 1.0 and -0.05 / lb <= tb <= 1.0 + 0.05 / lb:
                        ix, iy = wx1 + tw * dwx, wy1 + tw * dwy
                        if not _has_jdot(ix, iy) and not _already_recorded(ix, iy):
                            nbrs = {w_idx, *_aw_neighbors(w_idx)}
                            for nb in list(nbrs):
                                nbrs.update(_aw_neighbors(nb))
                            sds = [
                                (px - bx1) * nx + (py - by1) * ny
                                for k in nbrs
                                for px, py in ((active_wires[k][0], active_wires[k][1]), (active_wires[k][2], active_wires[k][3]))
                            ]
                            if sds and min(sds) < -min_overshoot_mm and max(sds) > min_overshoot_mm:
                                recorded_pts.append((ix, iy))
                                violations += 1

        # 2. Split-at-bus & arbitrary-length stepped/on-bus LWPOLYLINE piercing without junction dot
        # Any isolated single segment (`len(aw_adj[w]) == 0`) was already handled in Step 1 (`sd1 * sd2 < 0`).
        if precomputed_aw_ep_uv_np is not None and precomputed_aw_ep_uv_np[0].size == 0:
            continue
        if precomputed_aw_ep_edges is not None and not precomputed_aw_ep_edges[0]:
            continue
        near_band_tol = max(0.30, min_overshoot_mm)
        undotted_touch_wires: dict[int, list[tuple[float, float]]] = {}
        if near_arr_ids is not None and nw_sub is not None and sd1_arr is not None and sd2_arr is not None and _np is not None:
            sa1_arr = (nw_sub[:, 0] - bx1) * ux + (nw_sub[:, 1] - by1) * uy
            sa2_arr = (nw_sub[:, 2] - bx1) * ux + (nw_sub[:, 3] - by1) * uy
            t1_m = (_np.abs(sd1_arr) <= near_band_tol) & (sa1_arr >= -0.15) & (sa1_arr <= lb + 0.15)
            t2_m = (_np.abs(sd2_arr) <= near_band_tol) & (sa2_arr >= -0.15) & (sa2_arr <= lb + 0.15)
            cand_loc_arr = _np.flatnonzero(t1_m | t2_m)
            if cand_loc_arr.size > 0:
                if jc_arr_p is not None and jc_r2_p is not None:
                    sub_t = nw_sub[cand_loc_arr]
                    t1_sub = t1_m[cand_loc_arr]
                    t2_sub = t2_m[cand_loc_arr]
                    undot1 = _np.zeros(cand_loc_arr.size, dtype=bool)
                    undot2 = _np.zeros(cand_loc_arr.size, dtype=bool)
                    if _np.any(t1_sub):
                        i1_sub = _np.flatnonzero(t1_sub)
                        undot1[i1_sub] = ~_pts_have_jdot_np(sub_t[i1_sub, 0], sub_t[i1_sub, 1])
                    if _np.any(t2_sub):
                        i2_sub = _np.flatnonzero(t2_sub)
                        undot2[i2_sub] = ~_pts_have_jdot_np(sub_t[i2_sub, 2], sub_t[i2_sub, 3])
                    any_undot = _np.flatnonzero(undot1 | undot2)
                    for idx_u in any_undot.tolist():
                        k_loc = int(cand_loc_arr[idx_u])
                        w_idx = int(near_arr_ids[k_loc])
                        rw_u = nw_sub[k_loc]
                        pts_u: list[tuple[float, float]] = []
                        if bool(undot1[idx_u]):
                            pts_u.append((float(rw_u[0]), float(rw_u[1])))
                        if bool(undot2[idx_u]):
                            pts_u.append((float(rw_u[2]), float(rw_u[3])))
                        undotted_touch_wires[w_idx] = pts_u
                else:
                    for k_loc in cand_loc_arr.tolist():
                        w_idx = int(near_arr_ids[k_loc])
                        wx1, wy1, wx2, wy2 = active_wires[w_idx]
                        touch_pts: list[tuple[float, float]] = []
                        if bool(t1_m[k_loc]) and not _has_jdot(wx1, wy1):
                            touch_pts.append((wx1, wy1))
                        if bool(t2_m[k_loc]) and not _has_jdot(wx2, wy2):
                            touch_pts.append((wx2, wy2))
                        if touch_pts:
                            undotted_touch_wires[w_idx] = touch_pts
        else:
            for w_idx in near_wire_ids:
                wx1, wy1, wx2, wy2 = active_wires[w_idx]
                touch_pts = []
                for epx, epy in ((wx1, wy1), (wx2, wy2)):
                    s_norm = (epx - bx1) * nx + (epy - by1) * ny
                    if abs(s_norm) <= near_band_tol:
                        s_along = (epx - bx1) * ux + (epy - by1) * uy
                        if -0.15 <= s_along <= lb + 0.15 and not _has_jdot(epx, epy):
                            touch_pts.append((epx, epy))
                if touch_pts:
                    undotted_touch_wires[w_idx] = touch_pts

        if not undotted_touch_wires:
            continue

        visited_uw: set[int] = set()
        for start_w, start_pts in undotted_touch_wires.items():
            if start_w in visited_uw:
                continue
            nb_start = _aw_neighbors(start_w)
            if not nb_start:
                visited_uw.add(start_w)
                continue
            visited_uw.add(start_w)
            comp_ws = [start_w]
            comp_onbus_pts = list(start_pts)
            q_idx = 0
            while q_idx < len(comp_ws):
                cur_w = comp_ws[q_idx]
                q_idx += 1
                cx1_w, cy1_w, cx2_w, cy2_w = active_wires[cur_w]
                for nb_w in (nb_start if cur_w == start_w else _aw_neighbors(cur_w)):
                    if nb_w in visited_uw or nb_w not in undotted_touch_wires:
                        continue
                    nx1_w, ny1_w, nx2_w, ny2_w = active_wires[nb_w]
                    shared_undotted = any(
                        (pa[0] - pb[0]) * (pa[0] - pb[0]) + (pa[1] - pb[1]) * (pa[1] - pb[1]) <= 0.1225
                        and not _has_jdot(0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
                        for pa in ((cx1_w, cy1_w), (cx2_w, cy2_w))
                        for pb in ((nx1_w, ny1_w), (nx2_w, ny2_w))
                    )
                    if shared_undotted:
                        visited_uw.add(nb_w)
                        comp_ws.append(nb_w)
                        comp_onbus_pts.extend(undotted_touch_wires[nb_w])

            extended_ws = set(comp_ws)
            for cw in comp_ws:
                cx1_w, cy1_w, cx2_w, cy2_w = active_wires[cw]
                for nb_w in _aw_neighbors(cw):
                    if nb_w in extended_ws:
                        continue
                    nx1_w, ny1_w, nx2_w, ny2_w = active_wires[nb_w]
                    if any(
                        (pa[0] - pb[0]) * (pa[0] - pb[0]) + (pa[1] - pb[1]) * (pa[1] - pb[1]) <= 0.1225
                        and not _has_jdot(0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
                        for pa in ((cx1_w, cy1_w), (cx2_w, cy2_w))
                        for pb in ((nx1_w, ny1_w), (nx2_w, ny2_w))
                    ):
                        extended_ws.add(nb_w)

            comp_sds = [
                (px - bx1) * nx + (py - by1) * ny
                for kw in extended_ws
                for px, py in ((active_wires[kw][0], active_wires[kw][1]), (active_wires[kw][2], active_wires[kw][3]))
            ]
            if (
                comp_sds
                and min(comp_sds) < -min_overshoot_mm
                and max(comp_sds) > min_overshoot_mm
                and not any(_already_recorded(opx, opy) for opx, opy in comp_onbus_pts)
            ):
                recorded_pts.append(comp_onbus_pts[0])
                violations += 1

    return violations


def _point_to_segment_distance(px: float, py: float, seg: tuple[float, float, float, float]) -> float:
    x1, y1, x2, y2 = seg
    dx = x2 - x1
    dy = y2 - y1
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / len2
    if t <= 0.0:
        return hypot(px - x1, py - y1)
    if t >= 1.0:
        return hypot(px - x2, py - y2)
    return hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _segments_distance(
    s1: tuple[float, float, float, float], s2: tuple[float, float, float, float]
) -> float:
    x1, y1, x2, y2 = s1
    x3, y3, x4, y4 = s2
    if (
        (x1 == x3 and y1 == y3)
        or (x1 == x4 and y1 == y4)
        or (x2 == x3 and y2 == y3)
        or (x2 == x4 and y2 == y4)
    ):
        return 0.0

    d1 = (x4 - x3) * (y1 - y3) - (y4 - y3) * (x1 - x3)
    d2 = (x4 - x3) * (y2 - y3) - (y4 - y3) * (x2 - x3)
    if (d1 > 0.0 and d2 < 0.0) or (d1 < 0.0 and d2 > 0.0):
        d3 = (x2 - x1) * (y3 - y1) - (y2 - y1) * (x3 - x1)
        d4 = (x2 - x1) * (y4 - y1) - (y2 - y1) * (x4 - x1)
        if (d3 > 0.0 and d4 < 0.0) or (d3 < 0.0 and d4 > 0.0):
            return 0.0
    m = _point_to_segment_distance(x1, y1, s2)
    if m <= 1e-9:
        return 0.0
    d = _point_to_segment_distance(x2, y2, s2)
    if d < m:
        if d <= 1e-9:
            return 0.0
        m = d
    d = _point_to_segment_distance(x3, y3, s1)
    if d < m:
        if d <= 1e-9:
            return 0.0
        m = d
    d = _point_to_segment_distance(x4, y4, s1)
    return d if d < m else m


def _primitive_distance(
    p1: tuple[str, tuple[float, ...]], p2: tuple[str, tuple[float, ...]]
) -> float:
    k1, d1 = p1
    k2, d2 = p2
    if k1 == "seg" and k2 == "seg":
        return _segments_distance(d1, d2)  # type: ignore[arg-type]
    if k1 == "circle" and k2 == "circle":
        cx1, cy1, r1 = d1
        cx2, cy2, r2 = d2
        return max(0.0, hypot(cx1 - cx2, cy1 - cy2) - (r1 + r2))
    if k1 == "circle" and k2 == "seg":
        cx, cy, r = d1
        return max(0.0, _point_to_segment_distance(cx, cy, d2) - r)  # type: ignore[arg-type]
    cx, cy, r = d2
    return max(0.0, _point_to_segment_distance(cx, cy, d1) - r)  # type: ignore[arg-type]


def _primitive_point_distance(p: tuple[str, tuple[float, ...]], px: float, py: float) -> float:
    kind, data = p
    if kind == "seg":
        return _point_to_segment_distance(px, py, data)  # type: ignore[arg-type]
    cx, cy, r = data
    d = hypot(px - cx, py - cy) - r
    return d if d > 0.0 else 0.0


def _min_prims_point_dist2(
    prims: Sequence[tuple[str, tuple[float, ...]]],
    px: float,
    py: float,
) -> float:
    best2 = float("inf")
    for kind, data in prims:
        if kind == "seg":
            x1, y1, x2, y2 = data
            if (px == x1 and py == y1) or (px == x2 and py == y2):
                return 0.0
            dx = x2 - x1
            dy = y2 - y1
            len2 = dx * dx + dy * dy
            if len2 <= 1e-12:
                rx, ry = px - x1, py - y1
            else:
                t = ((px - x1) * dx + (py - y1) * dy) / len2
                if t <= 0.0:
                    rx, ry = px - x1, py - y1
                elif t >= 1.0:
                    rx, ry = px - x2, py - y2
                else:
                    rx, ry = px - (x1 + t * dx), py - (y1 + t * dy)
            d2 = rx * rx + ry * ry
        else:
            cx, cy, r = data
            d = hypot(px - cx, py - cy) - r
            d2 = d * d if d > 0.0 else 0.0
        if d2 < best2:
            if d2 <= 1e-18:
                return 0.0
            best2 = d2
    return best2


def _has_three_ground_bars(segs: Sequence[tuple[float, float, float, float]]) -> bool:
    """Detect the 3 parallel decreasing-width horizontal bars of an earth/ground symbol."""
    if len(segs) < 3:
        return False
    # Fast scan before list allocation (rejects 4-edge QF boxes with only 2 horizontal edges immediately)
    h_cnt = 0
    for x1, y1, x2, y2 in segs:
        if abs(y1 - y2) <= 1e-3 and abs(x2 - x1) > 0.2:
            h_cnt += 1
    if h_cnt < 3:
        return False
    horiz_bars: list[tuple[float, float]] = [
        (abs(x2 - x1), 0.5 * (x1 + x2))
        for x1, y1, x2, y2 in segs
        if abs(y1 - y2) <= 1e-3 and abs(x2 - x1) > 0.2
    ]
    horiz_bars.sort(key=lambda item: -item[0])
    for i in range(len(horiz_bars) - 2):
        l1, mx1 = horiz_bars[i]
        l2, mx2 = horiz_bars[i + 1]
        l3, mx3 = horiz_bars[i + 2]
        if (
            l3 > 0.2
            and abs(mx1 - mx2) <= 0.35
            and abs(mx2 - mx3) <= 0.35
            and abs((l1 / l3) - 3.0) <= 0.45
            and abs((l2 / l3) - 2.0) <= 0.45
        ):
            return True
    return False


def _prim_bounds(prims: Sequence[tuple[str, tuple[float, ...]]]) -> tuple[float, float, float, float]:
    if not prims:
        return (0.0, 0.0, 0.0, 0.0)
    k0, d0 = prims[0]
    if k0 == "seg":
        x1, y1, x2, y2 = d0
        min_x = x1 if x1 <= x2 else x2
        max_x = x2 if x1 <= x2 else x1
        min_y = y1 if y1 <= y2 else y2
        max_y = y2 if y1 <= y2 else y1
    else:
        cx, cy, r = d0
        min_x, max_x = cx - r, cx + r
        min_y, max_y = cy - r, cy + r
    if len(prims) == 1:
        return (min_x, min_y, max_x, max_y)
    for kind, data in prims[1:]:
        if kind == "seg":
            x1, y1, x2, y2 = data
            lx = x1 if x1 <= x2 else x2
            hx = x2 if x1 <= x2 else x1
            ly = y1 if y1 <= y2 else y2
            hy = y2 if y1 <= y2 else y1
        else:
            cx, cy, r = data
            lx, hx = cx - r, cx + r
            ly, hy = cy - r, cy + r
        if lx < min_x:
            min_x = lx
        if hx > max_x:
            max_x = hx
        if ly < min_y:
            min_y = ly
        if hy > max_y:
            max_y = hy
    return (min_x, min_y, max_x, max_y)


def _cluster_is_circuit_breaker(
    non_ground_segs: Sequence[tuple[float, float, float, float]],
    c_circles: Sequence[tuple[float, ...]],
) -> bool:
    """Detect `QF` circuit-breaker symbols (`X`-cross `draw_breaker` or closed rectangular/square box)."""
    n_ng = len(non_ground_segs)
    if c_circles or n_ng < 2:
        return False

    # 1. Closed 4-edge axis-aligned rectangular/square `QF` box symbol (most frequent on large SLDs)
    if n_ng == 4:
        horiz: list[tuple[float, float, float]] = []
        vert: list[tuple[float, float, float]] = []
        for x1, y1, x2, y2 in non_ground_segs:
            if abs(y2 - y1) <= 0.08 and abs(x2 - x1) > 0.40:
                horiz.append((0.5 * (y1 + y2), min(x1, x2), max(x1, x2)))
            elif abs(x2 - x1) <= 0.08 and abs(y2 - y1) > 0.40:
                vert.append((0.5 * (x1 + x2), min(y1, y2), max(y1, y2)))
        if len(horiz) == 2 and len(vert) == 2:
            if horiz[0][0] > horiz[1][0]:
                horiz[0], horiz[1] = horiz[1], horiz[0]
            if vert[0][0] > vert[1][0]:
                vert[0], vert[1] = vert[1], vert[0]
            (yb, hx0_b, hx1_b), (yt, hx0_t, hx1_t) = horiz
            (xl, vy0_l, vy1_l), (xr, vy0_r, vy1_r) = vert
            w = xr - xl
            h = yt - yb
            if (
                w > 0.40
                and h > 0.40
                and 0.20 <= (w / h) <= 5.0
                and max(abs(hx0_b - xl), abs(hx1_b - xr), abs(hx0_t - xl), abs(hx1_t - xr)) <= 0.30
                and max(abs(vy0_l - yb), abs(vy1_l - yt), abs(vy0_r - yb), abs(vy1_r - yt)) <= 0.30
            ):
                return True

    # 2. Crossed-diagonal `X` breaker (`draw_breaker`, standalone or inside a rectangular frame)
    if n_ng == 2:
        x1, y1, x2, y2 = non_ground_segs[0]
        dx1, dy1 = x2 - x1, y2 - y1
        if abs(dx1) <= 0.25 or abs(dy1) <= 0.25:
            return False
        x3, y3, x4, y4 = non_ground_segs[1]
        dx2, dy2 = x4 - x3, y4 - y3
        if abs(dx2) <= 0.25 or abs(dy2) <= 0.25:
            return False
        if not (0.30 <= abs(dy1 / dx1) <= 3.30 and 0.30 <= abs(dy2 / dx2) <= 3.30):
            return False
        if (dx1 * dy1) * (dx2 * dy2) >= 0.0:
            return False
        l1 = hypot(dx1, dy1)
        l2 = hypot(dx2, dy2)
        return (
            hypot(0.5 * (x1 + x2 - x3 - x4), 0.5 * (y1 + y2 - y3 - y4)) <= 0.40
            and abs(l1 - l2) <= 0.30 * max(l1, l2)
        )

    diag_segs: list[tuple[float, float, float, float]] = []
    for x1, y1, x2, y2 in non_ground_segs:
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) > 0.25 and abs(dy) > 0.25 and 0.30 <= abs(dy / dx) <= 3.30:
            diag_segs.append((0.5 * (x1 + x2), 0.5 * (y1 + y2), hypot(dx, dy), dx * dy))
    for i in range(len(diag_segs)):
        mx1, my1, l1, sgn1 = diag_segs[i]
        for j in range(i + 1, len(diag_segs)):
            mx2, my2, l2, sgn2 = diag_segs[j]
            if (
                sgn1 * sgn2 < 0.0
                and hypot(mx1 - mx2, my1 - my2) <= 0.40
                and abs(l1 - l2) <= 0.30 * max(l1, l2)
            ):
                return True
    return False


def _cluster_is_shunt_device(
    non_ground_segs: Sequence[tuple[float, float, float, float]],
    c_circles: Sequence[tuple[float, ...]],
) -> bool:
    """Detect PT / shunt reactor / shunt capacitor clusters so they are not counted as line feeders."""
    if c_circles:
        if any(float(c[2]) > 1.15 for c in c_circles) or len(c_circles) >= 3:
            return True
        return False
    if len(non_ground_segs) == 2:
        (x1, y1, x2, y2), (x3, y3, x4, y4) = non_ground_segs[0], non_ground_segs[1]
        both_h = abs(y2 - y1) <= 0.08 and abs(y4 - y3) <= 0.08 and abs(x2 - x1) > 1.0 and abs(x4 - x3) > 1.0
        both_v = abs(x2 - x1) <= 0.08 and abs(x4 - x3) <= 0.08 and abs(y2 - y1) > 1.0 and abs(y4 - y3) > 1.0
        if both_h and 0.4 <= abs(0.5 * (y1 + y2) - 0.5 * (y3 + y4)) <= 8.0:
            return True
        if both_v and 0.4 <= abs(0.5 * (x1 + x2) - 0.5 * (x3 + x4)) <= 8.0:
            return True
    return False


def _parse_bridge_modes_in_text(raw_text: str) -> set[str]:
    s = str(raw_text or "").strip().lower()
    modes: set[str] = set()
    if "桥" not in s and "bridge" not in s:
        return modes
    if any(tok in s for tok in ("内桥", "inner_bridge", "inner-bridge", "inner bridge")):
        modes.add("inner_bridge")
    if any(tok in s for tok in ("外桥", "outer_bridge", "outer-bridge", "outer bridge")):
        modes.add("outer_bridge")
    return modes


def _normalize_topology_expectation_token(raw_val: Any) -> str | None:
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        topo = normalize_bus_topology(s, field_name="expected_topology")
        return topo.value
    except ValueError:
        modes = _parse_bridge_modes_in_text(s)
        return next(iter(modes)) if len(modes) == 1 else None


def _normalize_bridge_expectation_token(raw_val: Any) -> str | None:
    tok = _normalize_topology_expectation_token(raw_val)
    if tok in ("inner_bridge", "outer_bridge"):
        return tok
    return None


def _wire_pair_min_join_dist(
    wseg_i: tuple[float, float, float, float],
    wseg_j: tuple[float, float, float, float],
    bb_i: tuple[float, float, float, float],
    bb_j: tuple[float, float, float, float],
    wi_jmp: bool,
    wj_jmp: bool,
    max_tol: float,
) -> float:
    """Return min join distance if `<= max_tol`, else `float('inf')`, using fast endpoint squared-distance first."""
    wx1, wy1, wx2, wy2 = wseg_i
    ox1, oy1, ox2, oy2 = wseg_j
    d2_min = min(
        (wx1 - ox1) * (wx1 - ox1) + (wy1 - oy1) * (wy1 - oy1),
        (wx1 - ox2) * (wx1 - ox2) + (wy1 - oy2) * (wy1 - oy2),
        (wx2 - ox1) * (wx2 - ox1) + (wy2 - oy1) * (wy2 - oy1),
        (wx2 - ox2) * (wx2 - ox2) + (wy2 - oy2) * (wy2 - oy2),
    )
    if d2_min <= 1e-12:
        return 0.0
    best = d2_min**0.5
    if wi_jmp and wj_jmp:
        return best if best <= max_tol else float("inf")
    if best <= 0.45:
        # Already within both metallic_tol_mm (0.45) and wire_join_tol_mm (1.0)!
        return best
    if not wj_jmp:
        if bb_j[0] - max_tol <= wx1 <= bb_j[2] + max_tol and bb_j[1] - max_tol <= wy1 <= bb_j[3] + max_tol:
            d = _point_to_segment_distance(wx1, wy1, wseg_j)
            if d < best:
                best = d
        if bb_j[0] - max_tol <= wx2 <= bb_j[2] + max_tol and bb_j[1] - max_tol <= wy2 <= bb_j[3] + max_tol:
            d = _point_to_segment_distance(wx2, wy2, wseg_j)
            if d < best:
                best = d
    if not wi_jmp and best > 0.45:
        if bb_i[0] - max_tol <= ox1 <= bb_i[2] + max_tol and bb_i[1] - max_tol <= oy1 <= bb_i[3] + max_tol:
            d = _point_to_segment_distance(ox1, oy1, wseg_i)
            if d < best:
                best = d
        if bb_i[0] - max_tol <= ox2 <= bb_i[2] + max_tol and bb_i[1] - max_tol <= oy2 <= bb_i[3] + max_tol:
            d = _point_to_segment_distance(ox2, oy2, wseg_i)
            if d < best:
                best = d
    return best if best <= max_tol else float("inf")


def _count_same_voltage_direct_bus_shorts(
    bus_segs: Sequence[tuple[float, float, float, float]],
    wire_segs: Sequence[tuple[float, float, float, float]],
    junction_centers: Sequence[tuple[float, float, float]],
    transformer_ys: Sequence[float] = (),
    *,
    jumper_wire_indices: set[int] | frozenset[int] = frozenset(),
    metallic_tol_mm: float = 0.45,
    wire_close_pairs: Sequence[tuple[int, int]] | None = None,
    wire_grid: Mapping[int, int | list[int]] | None = None,
    wire_grid_cell_size: float = 6.0,
    wire_bboxes_override: Sequence[tuple[float, float, float, float]] | None = None,
    precomputed_metallic_wire_edges: Sequence[tuple[int, int]] | None = None,
    precomputed_bus_wire_edges: Sequence[tuple[int, int]] | None = None,
    junction_wire_candidates: Sequence[Sequence[int]] | None = None,
    precomputed_junction_wire_edges: Sequence[tuple[int, int]] | None = None,
    precomputed_metallic_wire_uv_np: tuple[Any, Any] | None = None,
    precomputed_junction_wire_uv_np: tuple[Any, Any] | None = None,
    precomputed_bus_wire_uv_np: tuple[Any, Any] | None = None,
    junction_arr_override: Any | None = None,
) -> int:
    """Count pairs of same-voltage parallel (`I母`/`II母`) or split (`I段`/`II段`) horizontal busbars
    that are directly shorted through pure metallic conductors (`BUS`/`WIRE`/junction dots) without
    passing through any circuit breaker or disconnector symbol.
    """
    n_b = len(bus_segs)
    if n_b < 2:
        return 0
    horiz_ids = [bi for bi, bseg in enumerate(bus_segs) if abs(bseg[1] - bseg[3]) <= 1.0]
    if len(horiz_ids) < 2:
        return 0
    cand_bus_pairs: list[tuple[int, int]] = []
    for pos_a, ba in enumerate(horiz_ids):
        ya = 0.5 * (bus_segs[ba][1] + bus_segs[ba][3])
        for bb in horiz_ids[pos_a + 1 :]:
            yb = 0.5 * (bus_segs[bb][1] + bus_segs[bb][3])
            dy = abs(ya - yb)
            y_lo, y_hi = min(ya, yb), max(ya, yb)
            if any(y_lo + 1.0 < xfy < y_hi - 1.0 for xfy in transformer_ys):
                continue
            if (3.5 <= dy <= 32.0) or (dy <= 1.0 and _segments_distance(bus_segs[ba], bus_segs[bb]) > 2.0):
                cand_bus_pairs.append((ba, bb))
    if not cand_bus_pairs:
        return 0

    n_w = len(wire_segs)
    n_j = len(junction_centers)
    tot = n_b + n_w + n_j

    if (
        _np is not None
        and precomputed_metallic_wire_uv_np is not None
        and (precomputed_bus_wire_edges is not None or precomputed_bus_wire_uv_np is not None)
        and (n_j == 0 or precomputed_junction_wire_uv_np is not None)
    ):
        u_parts_m: list[Any] = []
        v_parts_m: list[Any] = []
        bb_u: list[int] = []
        bb_v: list[int] = []
        for bi in range(n_b):
            bs_i = bus_segs[bi]
            for bj in range(bi + 1, n_b):
                if _segments_distance(bs_i, bus_segs[bj]) <= metallic_tol_mm:
                    bb_u.append(bi)
                    bb_v.append(bj)
        if precomputed_bus_wire_uv_np is not None:
            bu, wv = precomputed_bus_wire_uv_np
            if bu.size:
                u_parts_m.append(bu)
                v_parts_m.append(wv + n_b)
        elif precomputed_bus_wire_edges is not None:
            for bi, wi in precomputed_bus_wire_edges:
                bb_u.append(bi)
                bb_v.append(n_b + wi)
        if junction_arr_override is not None and n_j:
            jx_a, jy_a, jr_a = junction_arr_override.T
            j_tol_a = _np.maximum(metallic_tol_mm, jr_a + 0.15)
            for bi, bs in enumerate(bus_segs):
                x0, y0, x1, y1 = _seg_bbox(bs)
                cand = _np.flatnonzero(
                    (jx_a >= x0 - j_tol_a) & (jx_a <= x1 + j_tol_a)
                    & (jy_a >= y0 - j_tol_a) & (jy_a <= y1 + j_tol_a)
                )
                if not cand.size:
                    continue
                # For junctions on the bus axis, hypot(delta, 0) is abs(delta).
                # Preserve the scalar endpoint selection and projection order.
                if (y0 == y1) != (x0 == x1):
                    horizontal = y0 == y1
                    on_axis = (jy_a[cand] == y0) if horizontal else (jx_a[cand] == x0)
                    js = cand[on_axis].astype(_np.int32)
                    cand = cand[~on_axis]
                    start, end = (bs[0], bs[2]) if horizontal else (bs[1], bs[3])
                    pos = jx_a[js] if horizontal else jy_a[js]
                    delta = end - start
                    l2 = delta * delta
                    if l2 <= 1e-12:
                        projected = start
                    else:
                        t = (pos - start) * delta / l2
                        projected = _np.where(t <= 0, start, _np.where(t >= 1, end, start + t * delta))
                    js = js[_np.abs(pos - projected) <= j_tol_a[js]]
                    if js.size:
                        u_parts_m.append(js + (n_b + n_w))
                        v_parts_m.append(_np.full_like(js, bi))
                for ji in cand.tolist():
                    jx, jy, jr = junction_centers[ji]
                    if _point_to_segment_distance(jx, jy, bs) <= max(metallic_tol_mm, jr + 0.15):
                        bb_u.append(n_b + n_w + ji)
                        bb_v.append(bi)
        elif n_j > 0:
            bus_bbs_np = [_seg_bbox(bs) for bs in bus_segs]
            all_bs_y0_np = min(bb[1] for bb in bus_bbs_np)
            all_bs_y1_np = max(bb[3] for bb in bus_bbs_np)
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                j_tol = max(metallic_tol_mm, jr + 0.15)
                if all_bs_y0_np - j_tol <= jy <= all_bs_y1_np + j_tol:
                    jn = n_b + n_w + ji
                    for bi, (bb0, bb1, bb2, bb3) in enumerate(bus_bbs_np):
                        if bb0 - j_tol <= jx <= bb2 + j_tol and bb1 - j_tol <= jy <= bb3 + j_tol:
                            if _point_to_segment_distance(jx, jy, bus_segs[bi]) <= j_tol:
                                bb_u.append(jn)
                                bb_v.append(bi)
        if n_j > 0:
            assert precomputed_junction_wire_uv_np is not None
            jw_j_np, jw_w_np = precomputed_junction_wire_uv_np
            if jw_j_np.size > 0:
                u_parts_m.append(jw_j_np + (n_b + n_w))
                v_parts_m.append(jw_w_np + n_b)
        if bb_u:
            u_parts_m.append(_np.asarray(bb_u, dtype=_np.int32))
            v_parts_m.append(_np.asarray(bb_v, dtype=_np.int32))
        mw_u_np, mw_v_np = precomputed_metallic_wire_uv_np
        if mw_u_np.size > 0:
            u_parts_m.append(mw_u_np + n_b)
            v_parts_m.append(mw_v_np + n_b)
        if not u_parts_m:
            return 0
        m_roots = _uf_roots_np(
            tot,
            u_parts_m[0] if len(u_parts_m) == 1 else _np.concatenate(u_parts_m),
            v_parts_m[0] if len(v_parts_m) == 1 else _np.concatenate(v_parts_m),
        )
        return sum(1 for ba, bb in cand_bus_pairs if int(m_roots[ba]) == int(m_roots[bb]))

    m_parent = list(range(tot))

    def _m_edge(u: int, v: int) -> None:
        ru = u
        while m_parent[ru] != ru:
            m_parent[ru] = m_parent[m_parent[ru]]
            ru = m_parent[ru]
        rv = v
        while m_parent[rv] != rv:
            m_parent[rv] = m_parent[m_parent[rv]]
            rv = m_parent[rv]
        if ru != rv:
            m_parent[rv] = ru

    bus_bbs_s = [_seg_bbox(bs) for bs in bus_segs]
    all_bs_y0 = min(bb[1] for bb in bus_bbs_s)
    all_bs_y1 = max(bb[3] for bb in bus_bbs_s)

    for bi in range(n_b):
        bs_i = bus_segs[bi]
        for bj in range(bi + 1, n_b):
            if _segments_distance(bs_i, bus_segs[bj]) <= metallic_tol_mm:
                _m_edge(bi, bj)

    if precomputed_bus_wire_uv_np is not None:
        bu, wv = precomputed_bus_wire_uv_np
        precomputed_bus_wire_edges = list(zip(bu.tolist(), wv.tolist()))
    need_bus_scan = precomputed_bus_wire_edges is None
    need_j_scan = (
        bool(junction_centers)
        and junction_wire_candidates is None
        and precomputed_junction_wire_edges is None
    )
    w_bboxes: Sequence[tuple[float, float, float, float]] = (
        wire_bboxes_override
        if wire_bboxes_override is not None
        else (
            [_seg_bbox(ws) for ws in wire_segs]
            if (
                (precomputed_metallic_wire_edges is None and wire_close_pairs is None)
                or (wire_grid is None and (need_bus_scan or need_j_scan))
            )
            else ()
        )
    )
    eff_cell_sz = wire_grid_cell_size if wire_grid is not None else 6.0
    eff_w_grid = (
        wire_grid
        if wire_grid is not None
        else (_build_bbox_grid(w_bboxes, pad=0.55, cell_size=eff_cell_sz) if (need_bus_scan and n_b > 16) else None)
    )
    has_jmp_s = bool(jumper_wire_indices)

    if precomputed_bus_wire_edges is not None:
        for bi, wi in precomputed_bus_wire_edges:
            _m_edge(n_b + wi, bi)
    elif eff_w_grid is not None:
        for bi, bseg in enumerate(bus_segs):
            b_bb = bus_bbs_s[bi]
            for wi in _query_bbox_grid(eff_w_grid, b_bb, pad=metallic_tol_mm, cell_size=eff_cell_sz):
                if has_jmp_s and wi in jumper_wire_indices:
                    continue
                wx1, wy1, wx2, wy2 = wire_segs[wi]
                if (
                    _point_to_segment_distance(wx1, wy1, bseg) <= metallic_tol_mm
                    or _point_to_segment_distance(wx2, wy2, bseg) <= metallic_tol_mm
                ):
                    _m_edge(n_b + wi, bi)
    else:
        for bi, bseg in enumerate(bus_segs):
            bb0, bb1, bb2, bb3 = bus_bbs_s[bi]
            q0, q1, q2, q3 = (
                bb0 - metallic_tol_mm,
                bb1 - metallic_tol_mm,
                bb2 + metallic_tol_mm,
                bb3 + metallic_tol_mm,
            )
            for wi, (wx0, wy0, wx1_b, wy1_b) in enumerate(w_bboxes):
                if wx1_b < q0 or wx0 > q2 or wy1_b < q1 or wy0 > q3:
                    continue
                if has_jmp_s and wi in jumper_wire_indices:
                    continue
                wx1, wy1, wx2, wy2 = wire_segs[wi]
                if (
                    _point_to_segment_distance(wx1, wy1, bseg) <= metallic_tol_mm
                    or _point_to_segment_distance(wx2, wy2, bseg) <= metallic_tol_mm
                ):
                    _m_edge(n_b + wi, bi)

    if precomputed_metallic_wire_edges is not None:
        for wi, wj in precomputed_metallic_wire_edges:
            _m_edge(n_b + wi, n_b + wj)
    else:
        if not w_bboxes:
            w_bboxes = [_seg_bbox(ws) for ws in wire_segs]
        eff_w_pairs = (
            wire_close_pairs
            if wire_close_pairs is not None
            else _candidate_pairs_from_bboxes(w_bboxes, tol=metallic_tol_mm, cell_size=eff_cell_sz)
        )
        for wi, wj in eff_w_pairs:
            d_join = _wire_pair_min_join_dist(
                wire_segs[wi],
                wire_segs[wj],
                w_bboxes[wi],
                w_bboxes[wj],
                has_jmp_s and (wi in jumper_wire_indices),
                has_jmp_s and (wj in jumper_wire_indices),
                metallic_tol_mm,
            )
            if d_join <= metallic_tol_mm:
                _m_edge(n_b + wi, n_b + wj)

    if junction_centers:
        if precomputed_junction_wire_edges is not None:
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                j_tol = max(metallic_tol_mm, jr + 0.15)
                if all_bs_y0 - j_tol <= jy <= all_bs_y1 + j_tol:
                    jn = n_b + n_w + ji
                    for bi, (bb0, bb1, bb2, bb3) in enumerate(bus_bbs_s):
                        if bb0 - j_tol <= jx <= bb2 + j_tol and bb1 - j_tol <= jy <= bb3 + j_tol:
                            if _point_to_segment_distance(jx, jy, bus_segs[bi]) <= j_tol:
                                _m_edge(jn, bi)
            for ji, wi in precomputed_junction_wire_edges:
                _m_edge(n_b + n_w + ji, n_b + wi)
        elif junction_wire_candidates is not None:
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                jn = n_b + n_w + ji
                j_tol = max(metallic_tol_mm, jr + 0.15)
                j_tol2 = j_tol * j_tol
                if all_bs_y0 - j_tol <= jy <= all_bs_y1 + j_tol:
                    for bi, (bb0, bb1, bb2, bb3) in enumerate(bus_bbs_s):
                        if bb0 - j_tol <= jx <= bb2 + j_tol and bb1 - j_tol <= jy <= bb3 + j_tol:
                            if _point_to_segment_distance(jx, jy, bus_segs[bi]) <= j_tol:
                                _m_edge(jn, bi)
                for wi in junction_wire_candidates[ji]:
                    wx1, wy1, wx2, wy2 = wire_segs[wi]
                    if (
                        (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= j_tol2
                        or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= j_tol2
                    ):
                        _m_edge(jn, n_b + wi)
        elif eff_w_grid is not None:
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                jn = n_b + n_w + ji
                j_tol = max(metallic_tol_mm, jr + 0.15)
                j_tol2 = j_tol * j_tol
                if all_bs_y0 - j_tol <= jy <= all_bs_y1 + j_tol:
                    for bi, (bb0, bb1, bb2, bb3) in enumerate(bus_bbs_s):
                        if bb0 - j_tol <= jx <= bb2 + j_tol and bb1 - j_tol <= jy <= bb3 + j_tol:
                            if _point_to_segment_distance(jx, jy, bus_segs[bi]) <= j_tol:
                                _m_edge(jn, bi)
                for wi in _query_bbox_grid(eff_w_grid, (jx, jy, jx, jy), pad=j_tol, cell_size=eff_cell_sz):
                    wx1, wy1, wx2, wy2 = wire_segs[wi]
                    if (
                        (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= j_tol2
                        or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= j_tol2
                    ):
                        _m_edge(jn, n_b + wi)
        else:
            dot_boxes = []
            dot_tol2 = []
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                jn = n_b + n_w + ji
                j_tol = max(metallic_tol_mm, jr + 0.15)
                dot_tol2.append(j_tol * j_tol)
                dot_boxes.append((jx - j_tol, jy - j_tol, jx + j_tol, jy + j_tol))
                if all_bs_y0 - j_tol <= jy <= all_bs_y1 + j_tol:
                    for bi, (bb0, bb1, bb2, bb3) in enumerate(bus_bbs_s):
                        if bb0 - j_tol <= jx <= bb2 + j_tol and bb1 - j_tol <= jy <= bb3 + j_tol:
                            if _point_to_segment_distance(jx, jy, bus_segs[bi]) <= j_tol:
                                _m_edge(jn, bi)
            j_grid = _build_bbox_grid(dot_boxes, cell_size=4.0)
            for wi, (wx1, wy1, wx2, wy2) in enumerate(wire_segs):
                first = _query_bbox_grid(j_grid, (wx1, wy1, wx1, wy1), cell_size=4.0)
                second = _query_bbox_grid(j_grid, (wx2, wy2, wx2, wy2), cell_size=4.0)
                for ji in dict.fromkeys(chain(first, second)):
                    jx, jy, _ = junction_centers[ji]
                    if (
                        (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= dot_tol2[ji]
                        or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= dot_tol2[ji]
                    ):
                        _m_edge(n_b + n_w + ji, n_b + wi)

    def _m_find(u: int) -> int:
        while m_parent[u] != u:
            m_parent[u] = m_parent[m_parent[u]]
            u = m_parent[u]
        return u

    return sum(1 for ba, bb in cand_bus_pairs if _m_find(ba) == _m_find(bb))


def _uf_roots_np(n_nodes: int, u_arr: Any, v_arr: Any, *, init_p: Any | None = None) -> Any:
    """Exact Shiloach-Vishkin pointer-jumping connected-component minimum-index roots in NumPy."""
    assert _np is not None
    if _sld_graph is not None:
        raw = _sld_graph.roots(n_nodes, u_arr, v_arr, init_p)
        if raw is not None:
            return _np.frombuffer(raw, dtype=_np.int32)
    p = init_p.copy() if init_p is not None else _np.arange(n_nodes, dtype=_np.int32)
    if n_nodes <= 1 or u_arr.size == 0:
        return p
    u_e = u_arr
    v_e = v_arr
    while u_e.size > 0:
        pu = p[u_e]
        pv = p[v_e]
        diff = pu != pv
        if not _np.any(diff):
            break
        du = pu[diff]
        dv = pv[diff]
        lo = _np.minimum(du, dv)
        # Both endpoints are roots. The lower root already points to itself.
        _np.minimum.at(p, _np.maximum(du, dv), lo)
        while True:
            p_nxt = p[p]
            if _np.array_equal(p, p_nxt):
                break
            p = p_nxt
        u_e = u_e[diff]
        v_e = v_e[diff]
    return p


def _compact_root_ids_np(roots: Any, n_nodes: int) -> tuple[Any, int]:
    """Enumerate the distinct roots in ascending order, in linear time."""
    assert _np is not None
    if not roots.size:
        return _np.empty(0, dtype=_np.int32), 0
    present = _np.zeros(n_nodes, dtype=bool)
    present[roots] = True
    rank = _np.cumsum(present, dtype=_np.int32)
    return rank[roots] - 1, int(rank[-1])


def _audit_equipment_wire_bus_graph(
    equip_entities: Sequence[Any],
    wire_segs: Sequence[tuple[float, float, float, float]],
    bus_segs: Sequence[tuple[float, float, float, float]],
    *,
    equip_prims_override: Sequence[list[tuple[str, tuple[float, ...]]]] | None = None,
    equip_line_rows: list[tuple[float, float, float, float]] | None = None,
    equip_other: dict[int, list[tuple[str, tuple[float, ...]]]] | None = None,
    equip_np_pack: tuple[Any, Any, Any, list[tuple[float, float, float, float]], dict[int, list[tuple[str, tuple[float, ...]]]]] | None = None,
    wire_arr_override: Any | None = None,
    wire_bboxes_arr_override: Any | None = None,
    bus_taps_np: Any | None = None,
    jumper_wire_indices: set[int] | frozenset[int] = frozenset(),
    text_items: Sequence[tuple[str, float, float]] = (),
    expected_topology: str | Sequence[str] | None = None,
    cluster_tol_mm: float = 2.25,
    terminal_tol_mm: float = 2.15,
    wire_join_tol_mm: float = 1.0,
) -> dict[str, Any]:
    """Verify end-to-end electrical continuity across BUS bars, WIRE leads, and EQUIP symbol terminals."""
    if equip_np_pack is not None:
        eq_kind_arr, eq_geom_arr, eq_bbox_arr, eq_geom_rows, eq_multi_map = equip_np_pack
        n_equip = int(eq_kind_arr.shape[0])
        equip_prims_per_entity: list[list[tuple[str, tuple[float, ...]]]] = []
    else:
        if equip_line_rows is not None:
            assert equip_other is not None
            n_equip = len(equip_line_rows)
            equip_prims_per_entity = []
            if _np is None or (n_equip < 96 and len(wire_segs) < 96):
                equip_prims_per_entity = [
                    equip_other[i] if i in equip_other else [("seg", row)]
                    for i, row in enumerate(equip_line_rows)
                ]
        else:
            equip_prims_per_entity = (
                list(equip_prims_override)
                if equip_prims_override is not None
                else [_entity_primitives(ent) for ent in equip_entities]
            )
            n_equip = len(equip_prims_per_entity)
        eq_kind_arr = None
        eq_geom_arr = None
        eq_bbox_arr = None
        eq_geom_rows = []
        eq_multi_map = {}

    if n_equip == 0:
        same_v_shorts = _count_same_voltage_direct_bus_shorts(
            bus_segs,
            wire_segs,
            (),
            jumper_wire_indices=jumper_wire_indices,
        )
        unbridged_wb_xings = _count_wire_piercing_busbar_violations(
            wire_segs,
            bus_segs,
            (),
            jumper_wire_indices=jumper_wire_indices,
        )
        explicit_topo_reqs: list[str] = []
        if isinstance(expected_topology, str):
            tm = _normalize_topology_expectation_token(expected_topology)
            if tm:
                explicit_topo_reqs.append(tm)
        elif isinstance(expected_topology, Sequence):
            for item in expected_topology:
                tm = _normalize_topology_expectation_token(item)
                if tm:
                    explicit_topo_reqs.append(tm)
        bridge_failures: list[str] = []
        for req_t in explicit_topo_reqs:
            if req_t in ("inner_bridge", "outer_bridge"):
                bridge_failures.append(f"BRIDGE_BREAKER_PLACEMENT_INVERTED(expected={req_t},missing_equipment=true)")
            elif req_t != "single":
                bridge_failures.append(f"TOPOLOGY_MISMATCH(expected={req_t},actual=missing_equipment)")
        return {
            "equip_cluster_count": 0,
            "connected_equip_cluster_count": 0,
            "detached_equip_cluster_count": 0,
            "detached_equip_entity_count": 0,
            "two_port_missing_terminal_count": 0,
            "transformer_cluster_count": 0,
            "transformer_terminal_failures": [],
            "cross_voltage_short_count": 0,
            "same_voltage_bus_short_count": same_v_shorts,
            "wire_bus_crossing_count": unbridged_wb_xings,
            "section_balance_failures": [],
            "bus_unreachable_equip_entity_count": 0,
            "disconnected_wire_segment_count": len(wire_segs),
            "bridge_topology_checks": [],
            "bridge_topology_failures": bridge_failures,
        }

    tol_cl2 = cluster_tol_mm * cluster_tol_mm

    def _prims_within_tol(
        pi: Sequence[tuple[str, tuple[float, ...]]],
        pj: Sequence[tuple[str, tuple[float, ...]]],
        tol_v: float,
    ) -> bool:
        for k1, d1 in pi:
            for k2, d2 in pj:
                if k1 == "seg" and k2 == "seg":
                    if _segs_within_tol(d1, d2, tol_cl2):  # type: ignore[arg-type]
                        return True
                elif k1 == "circle" and k2 == "circle":
                    cx1, cy1, r1 = d1
                    cx2, cy2, r2 = d2
                    lim = r1 + r2 + tol_v
                    if (cx1 - cx2) * (cx1 - cx2) + (cy1 - cy2) * (cy1 - cy2) <= lim * lim:
                        return True
                elif k1 == "circle":
                    cx, cy, r = d1
                    lim = r + tol_v
                    if _seg_pt_dist2(cx, cy, d2[0], d2[1], d2[2], d2[3]) <= lim * lim:
                        return True
                else:
                    cx, cy, r = d2
                    lim = r + tol_v
                    if _seg_pt_dist2(cx, cy, d1[0], d1[1], d1[2], d1[3]) <= lim * lim:
                        return True
        return False

    use_vec_graph = _np is not None and (n_equip >= 96 or len(wire_segs) >= 96 or equip_np_pack is not None)
    parent = [] if use_vec_graph else list(range(n_equip))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    ground_entity_indices: set[int] = set()

    if use_vec_graph:
        assert _np is not None
        if equip_np_pack is None:
            if equip_line_rows is not None:
                # Lines already occupy their original entity slot. Fill only
                # the exceptions, including empty and multi-primitive symbols.
                assert equip_other is not None
                eq_kind_arr = _np.ones(n_equip, dtype=_np.int8)
                eq_geom_rows = equip_line_rows
                other_prims = equip_other.items()
            else:
                eq_kind_arr = _np.zeros(n_equip, dtype=_np.int8)
                eq_geom_rows = [(0.0, 0.0, 0.0, 0.0)] * n_equip
                other_prims = enumerate(equip_prims_per_entity)
            eq_multi_map = {}
            for idx_eq, prims in other_prims:
                n_pr = len(prims)
                if n_pr == 0:
                    eq_kind_arr[idx_eq] = 0
                elif n_pr == 1:
                    k0, d0 = prims[0]
                    if k0 == "seg":
                        eq_kind_arr[idx_eq] = 1
                        eq_geom_rows[idx_eq] = d0  # type: ignore[assignment]
                    else:
                        eq_kind_arr[idx_eq] = 2
                        eq_geom_rows[idx_eq] = (d0[0], d0[1], d0[2], 0.0)
                elif n_pr > 1:
                    eq_kind_arr[idx_eq] = 3
                    eq_multi_map[idx_eq] = prims
            eq_geom_arr = _segment_rows(eq_geom_rows)
            # Empty slots have zero rows. Circle and multi-primitive bounds
            # overwrite their slots after this contiguous pass.
            eq_bbox_arr = _np.empty_like(eq_geom_arr)
            eq_bbox_arr[:, 0] = _np.minimum(eq_geom_arr[:, 0], eq_geom_arr[:, 2])
            eq_bbox_arr[:, 1] = _np.minimum(eq_geom_arr[:, 1], eq_geom_arr[:, 3])
            eq_bbox_arr[:, 2] = _np.maximum(eq_geom_arr[:, 0], eq_geom_arr[:, 2])
            eq_bbox_arr[:, 3] = _np.maximum(eq_geom_arr[:, 1], eq_geom_arr[:, 3])
            c_m = _np.flatnonzero(eq_kind_arr == 2)
            if c_m.size:
                gc_a = eq_geom_arr[c_m]
                eq_bbox_arr[c_m, 0] = gc_a[:, 0] - gc_a[:, 2]
                eq_bbox_arr[c_m, 1] = gc_a[:, 1] - gc_a[:, 2]
                eq_bbox_arr[c_m, 2] = gc_a[:, 0] + gc_a[:, 2]
                eq_bbox_arr[c_m, 3] = gc_a[:, 1] + gc_a[:, 2]
            for idx_m, prims_m in eq_multi_map.items():
                eq_bbox_arr[idx_m] = _prim_bounds(prims_m)

        def _eq_row4(idx_r: int) -> tuple[float, float, float, float]:
            if eq_geom_rows:
                return eq_geom_rows[idx_r]
            assert eq_geom_arr is not None
            rr = eq_geom_arr[idx_r]
            return (float(rr[0]), float(rr[1]), float(rr[2]), float(rr[3]))

        def _ent_prims_v(idx_v: int) -> list[tuple[str, tuple[float, ...]]]:
            kv = int(eq_kind_arr[idx_v])  # type: ignore[index]
            if kv == 1:
                return [("seg", _eq_row4(idx_v))]
            if kv == 2:
                gx, gy, gr, _ = _eq_row4(idx_v)
                return [("circle", (gx, gy, gr))]
            if kv == 3:
                return eq_multi_map[idx_v]
            return []

        def _ent_has_circle_v(idx_v: int) -> bool:
            kv = int(eq_kind_arr[idx_v])  # type: ignore[index]
            if kv == 2:
                return True
            if kv == 3:
                return any(kp == "circle" for kp, _ in eq_multi_map[idx_v])
            return False

        eq_np_res = _candidate_pairs_from_bboxes_arr(eq_bbox_arr, cluster_tol_mm)
        if eq_np_res is not None:
            ei_a, ej_a = eq_np_res
            ki = eq_kind_arr[ei_a]
            kj = eq_kind_arr[ej_a]
            contact_kernel = getattr(_sld_graph, "contacts", None)
            eq_hits = (
                contact_kernel(eq_geom_arr, ei_a, ej_a, eq_kind_arr, cluster_tol_mm)
                if contact_kernel is not None else None
            )
            keep_eq = (_np.frombuffer(eq_hits, dtype=bool) if eq_hits is not None
                       else _np.zeros(ei_a.shape[0], dtype=bool))
            ss_m = (ki == 1) & (kj == 1)
            if eq_hits is None and _np.any(ss_m):
                keep_eq[ss_m] = _segs_within_tol_np(eq_geom_arr[ei_a[ss_m]], eq_geom_arr[ej_a[ss_m]], tol_cl2)

            cc_m = (ki == 2) & (kj == 2)
            if eq_hits is None and _np.any(cc_m):
                gi_c = eq_geom_arr[ei_a[cc_m]]
                gj_c = eq_geom_arr[ej_a[cc_m]]
                lim_c = gi_c[:, 2] + gj_c[:, 2] + cluster_tol_mm
                keep_eq[cc_m] = ((gi_c[:, 0] - gj_c[:, 0]) ** 2 + (gi_c[:, 1] - gj_c[:, 1]) ** 2) <= (lim_c * lim_c)

            cs_m = (ki == 2) & (kj == 1)
            if eq_hits is None and _np.any(cs_m):
                gi_cs = eq_geom_arr[ei_a[cs_m]]
                gj_cs = eq_geom_arr[ej_a[cs_m]]
                lim_cs = gi_cs[:, 2] + cluster_tol_mm
                keep_eq[cs_m] = (
                    _pt_seg_dist2_np(gi_cs[:, 0], gi_cs[:, 1], gj_cs[:, 0], gj_cs[:, 1], gj_cs[:, 2], gj_cs[:, 3])
                    <= lim_cs * lim_cs
                )

            sc_m = (ki == 1) & (kj == 2)
            if eq_hits is None and _np.any(sc_m):
                gi_sc = eq_geom_arr[ei_a[sc_m]]
                gj_sc = eq_geom_arr[ej_a[sc_m]]
                lim_sc = gj_sc[:, 2] + cluster_tol_mm
                keep_eq[sc_m] = (
                    _pt_seg_dist2_np(gj_sc[:, 0], gj_sc[:, 1], gi_sc[:, 0], gi_sc[:, 1], gi_sc[:, 2], gi_sc[:, 3])
                    <= lim_sc * lim_sc
                )

            # Single-pass Union-Find: union all pure-segment pairs first (`parent` == `seg_parent`)!
            ss_hit = keep_eq & ss_m
            p_eq_arr = _uf_roots_np(n_equip, ei_a[ss_hit], ej_a[ss_hit])
            non_ss_hit = keep_eq & ~ss_m
            multi_m = (ki == 3) | (kj == 3)

            if not _np.any(non_ss_hit) and not _np.any(multi_m):
                eq_roots_final: Any | None = p_eq_arr
            elif not _np.any(multi_m):
                other_i_np = ei_a[non_ss_hit]
                other_j_np = ej_a[non_ss_hit]
                ci_np = eq_kind_arr[other_i_np] == 2
                cj_np = eq_kind_arr[other_j_np] == 2
                cand_r1 = p_eq_arr[other_j_np[ci_np & (eq_kind_arr[other_j_np] == 1)]]
                cand_r2 = p_eq_arr[other_i_np[cj_np & (eq_kind_arr[other_i_np] == 1)]]
                if cand_r1.size > 0 or cand_r2.size > 0:
                    cand_r_all = _np.unique(_np.concatenate((cand_r1, cand_r2)))
                    hb_w_eq0 = _np.abs(eq_geom_arr[:, 2] - eq_geom_arr[:, 0])
                    is_hb_eq0 = (
                        (eq_kind_arr == 1)
                        & (_np.abs(eq_geom_arr[:, 3] - eq_geom_arr[:, 1]) <= 1e-3)
                        & (hb_w_eq0 > 0.2)
                    )
                    r_hb_cnt = _np.bincount(p_eq_arr[is_hb_eq0], minlength=n_equip)
                    cand_r_3 = cand_r_all[r_hb_cnt[cand_r_all] >= 3]
                    if cand_r_3.size > 0:
                        hb_ents0 = _np.flatnonzero(is_hb_eq0)
                        hb_roots0 = p_eq_arr[hb_ents0]
                        hb_min_w = _np.full(n_equip, _np.inf, dtype=_np.float64)
                        hb_max_w = _np.zeros(n_equip, dtype=_np.float64)
                        _np.minimum.at(hb_min_w, hb_roots0, hb_w_eq0[hb_ents0])
                        _np.maximum.at(hb_max_w, hb_roots0, hb_w_eq0[hb_ents0])
                        cand_r_3 = cand_r_3[hb_max_w[cand_r_3] >= 2.45 * hb_min_w[cand_r_3]]
                    if cand_r_3.size > 0:
                        in_cand_r = _np.zeros(n_equip, dtype=bool)
                        in_cand_r[cand_r_3] = True
                        seg_cand_ents = _np.flatnonzero((eq_kind_arr == 1) & in_cand_r[p_eq_arr])
                        cand_members_np: dict[int, list[int]] = {}
                        for m_ent, r_ent in zip(seg_cand_ents.tolist(), p_eq_arr[seg_cand_ents].tolist()):
                            cand_members_np.setdefault(r_ent, []).append(m_ent)
                        for grp_m in cand_members_np.values():
                            grp_segs = [_eq_row4(m) for m in grp_m]
                            if len(grp_segs) >= 3 and _has_three_ground_bars(grp_segs):
                                ground_entity_indices.update(grp_m)
                if ground_entity_indices:
                    gnd_m_arr = _np.zeros(n_equip, dtype=bool)
                    gnd_m_arr[list(ground_entity_indices)] = True
                    allow_oth = ~((ci_np & gnd_m_arr[other_j_np]) | (cj_np & gnd_m_arr[other_i_np]))
                    other_i_np = other_i_np[allow_oth]
                    other_j_np = other_j_np[allow_oth]
                eq_roots_final = _uf_roots_np(n_equip, other_i_np, other_j_np, init_p=p_eq_arr)
            else:
                eq_roots_final = None
                parent = p_eq_arr.tolist()
                other_pairs: list[tuple[int, int]] = []
                if _np.any(non_ss_hit):
                    other_pairs.extend(zip(ei_a[non_ss_hit].tolist(), ej_a[non_ss_hit].tolist()))
                for mi_v, mj_v in zip(ei_a[multi_m].tolist(), ej_a[multi_m].tolist()):
                    pi_m = _ent_prims_v(mi_v)
                    pj_m = _ent_prims_v(mj_v)
                    if pi_m and pj_m and _prims_within_tol(pi_m, pj_m, cluster_tol_mm):
                        if not _ent_has_circle_v(mi_v) and not _ent_has_circle_v(mj_v):
                            ra, rb = _find(mi_v), _find(mj_v)
                            if ra != rb:
                                parent[rb] = ra
                        else:
                            other_pairs.append((mi_v, mj_v))
                if other_pairs:
                    cand_gnd_roots: set[int] = set()
                    for oi, oj in other_pairs:
                        ci_f = _ent_has_circle_v(oi)
                        cj_f = _ent_has_circle_v(oj)
                        if ci_f and not cj_f and int(eq_kind_arr[oj]) > 0:
                            cand_gnd_roots.add(_find(oj))
                        elif cj_f and not ci_f and int(eq_kind_arr[oi]) > 0:
                            cand_gnd_roots.add(_find(oi))
                    if cand_gnd_roots:
                        cand_members: dict[int, list[int]] = {r_g: [] for r_g in cand_gnd_roots}
                        for idx_g in _np.flatnonzero((eq_kind_arr == 1) | (eq_kind_arr == 3)).tolist():
                            if eq_kind_arr[idx_g] == 3 and _ent_has_circle_v(idx_g):
                                continue
                            rg = _find(idx_g)
                            if rg in cand_members:
                                cand_members[rg].append(idx_g)
                        for grp_m in cand_members.values():
                            grp_segs = [
                                _eq_row4(m)
                                if eq_kind_arr[m] == 1
                                else d_gm  # type: ignore[misc]
                                for m in grp_m
                                for kp_gm, d_gm in ([("seg", _eq_row4(m))] if eq_kind_arr[m] == 1 else eq_multi_map[m])
                                if kp_gm == "seg"
                            ]
                            if len(grp_segs) >= 3 and _has_three_ground_bars(grp_segs):
                                ground_entity_indices.update(grp_m)
                    for oi, oj in other_pairs:
                        if (_ent_has_circle_v(oi) and oj in ground_entity_indices) or (
                            _ent_has_circle_v(oj) and oi in ground_entity_indices
                        ):
                            continue
                        ra, rb = _find(oi), _find(oj)
                        if ra != rb:
                            parent[rb] = ra
        else:
            eq_roots_final = None
            parent = list(range(n_equip))
            equip_bboxes_fb = [tuple(float(v) for v in row) for row in eq_bbox_arr.tolist()]  # type: ignore[misc]
            equip_cand_pairs = _candidate_pairs_from_bboxes(equip_bboxes_fb, tol=cluster_tol_mm, cell_size=8.0)  # type: ignore[arg-type]
            other_fb: list[tuple[int, int]] = []
            for i, j in equip_cand_pairs:
                pi = _ent_prims_v(i)
                pj = _ent_prims_v(j)
                if pi and pj and _prims_within_tol(pi, pj, cluster_tol_mm):
                    if not _ent_has_circle_v(i) and not _ent_has_circle_v(j):
                        ra, rb = _find(i), _find(j)
                        if ra != rb:
                            parent[rb] = ra
                    else:
                        other_fb.append((i, j))
            if other_fb:
                seg_groups_fb: dict[int, list[int]] = {}
                for idx_s in range(n_equip):
                    if int(eq_kind_arr[idx_s]) > 0 and not _ent_has_circle_v(idx_s):
                        seg_groups_fb.setdefault(_find(idx_s), []).append(idx_s)
                for grp in seg_groups_fb.values():
                    grp_segs = [d for m in grp for k, d in _ent_prims_v(m) if k == "seg"]  # type: ignore[misc]
                    if len(grp_segs) >= 3 and _has_three_ground_bars(grp_segs):
                        ground_entity_indices.update(grp)
                for i, j in other_fb:
                    if (_ent_has_circle_v(i) and j in ground_entity_indices) or (
                        _ent_has_circle_v(j) and i in ground_entity_indices
                    ):
                        continue
                    ra, rb = _find(i), _find(j)
                    if ra != rb:
                        parent[rb] = ra
        equip_bboxes: list[tuple[float, float, float, float]] = []
    else:
        eq_roots_final = None
        has_circle_entity = [False] * n_equip
        equip_bboxes = [(0.0, 0.0, 0.0, 0.0)] * n_equip
        for idx_eq, prims in enumerate(equip_prims_per_entity):
            if prims:
                has_circle_entity[idx_eq] = any(k == "circle" for k, _ in prims)
                equip_bboxes[idx_eq] = _prim_bounds(prims)
        equip_cand_pairs = _candidate_pairs_from_bboxes(equip_bboxes, tol=cluster_tol_mm, cell_size=8.0)
        other_sc: list[tuple[int, int]] = []
        for i, j in equip_cand_pairs:
            pi = equip_prims_per_entity[i]
            pj = equip_prims_per_entity[j]
            if not pi or not pj:
                continue
            if _prims_within_tol(pi, pj, cluster_tol_mm):
                if not has_circle_entity[i] and not has_circle_entity[j]:
                    ra, rb = _find(i), _find(j)
                    if ra != rb:
                        parent[rb] = ra
                else:
                    other_sc.append((i, j))
        if other_sc:
            seg_groups_sc: dict[int, list[int]] = {}
            for i in range(n_equip):
                if equip_prims_per_entity[i] and not has_circle_entity[i]:
                    seg_groups_sc.setdefault(_find(i), []).append(i)
            for grp in seg_groups_sc.values():
                if len(grp) == 1 and len(equip_prims_per_entity[grp[0]]) < 3:
                    continue
                grp_segs = [d for m in grp for k, d in equip_prims_per_entity[m] if k == "seg"]  # type: ignore[misc]
                if len(grp_segs) >= 3 and _has_three_ground_bars(grp_segs):
                    ground_entity_indices.update(grp)
            for i, j in other_sc:
                if (has_circle_entity[i] and j in ground_entity_indices) or (
                    has_circle_entity[j] and i in ground_entity_indices
                ):
                    continue
                ra, rb = _find(i), _find(j)
                if ra != rb:
                    parent[rb] = ra

    cid_arr: Any | None = None
    c_ent_cnt_arr: Any | None = None
    ent_order_by_cid: Any | None = None
    c_ent_starts: Any | None = None
    clusters: list[list[int]] = []
    if use_vec_graph:
        assert _np is not None
        if eq_roots_final is not None:
            cid_arr, n_clusters = _compact_root_ids_np(eq_roots_final, n_equip)
        else:
            root_to_cid_v = [-1] * n_equip
            cid_of_ent_v = [0] * n_equip
            n_clusters = 0
            for idx in range(n_equip):
                r_idx = idx
                while parent[r_idx] != r_idx:
                    parent[r_idx] = parent[parent[r_idx]]
                    r_idx = parent[r_idx]
                c_id = root_to_cid_v[r_idx]
                if c_id < 0:
                    c_id = n_clusters
                    root_to_cid_v[r_idx] = c_id
                    n_clusters += 1
                cid_of_ent_v[idx] = c_id
            cid_arr = _np.asarray(cid_of_ent_v, dtype=_np.int32)
        c_ent_cnt_arr = _np.bincount(cid_arr, minlength=n_clusters).astype(_np.int32)
        ent_order_by_cid = _np.argsort(cid_arr, kind="stable").astype(_np.int32)
        c_ent_starts = _np.zeros(n_clusters, dtype=_np.int32)
        if n_clusters > 1:
            c_ent_starts[1:] = _np.cumsum(c_ent_cnt_arr[:-1], dtype=_np.int32)
    else:
        root_to_cid: list[int] = [-1] * n_equip
        cl_append = clusters.append
        for idx in range(n_equip):
            r_idx = idx
            while parent[r_idx] != r_idx:
                parent[r_idx] = parent[parent[r_idx]]
                r_idx = parent[r_idx]
            c_id = root_to_cid[r_idx]
            if c_id < 0:
                c_id = len(clusters)
                root_to_cid[r_idx] = c_id
                cl_append([idx])
            else:
                clusters[c_id].append(idx)
        n_clusters = len(clusters)

    def _cluster_members(c_idx: int) -> list[int]:
        if clusters:
            return clusters[c_idx]
        assert ent_order_by_cid is not None and c_ent_starts is not None and c_ent_cnt_arr is not None
        st_m = int(c_ent_starts[c_idx])
        return ent_order_by_cid[st_m : st_m + int(c_ent_cnt_arr[c_idx])].tolist()

    def _cluster_ent_len(c_idx: int) -> int:
        if c_ent_cnt_arr is not None:
            return int(c_ent_cnt_arr[c_idx])
        return len(clusters[c_idx])

    n_wires = len(wire_segs)
    n_buses = len(bus_segs)

    wire_cell_sz = 16.0
    max_wire_pair_tol = max(wire_join_tol_mm, 0.45)
    has_jumpers = bool(jumper_wire_indices)
    wire_arr: Any | None = None
    wire_bboxes_arr: Any | None = None

    if use_vec_graph and n_wires > 0:
        assert _np is not None
        wire_arr = wire_arr_override if wire_arr_override is not None else _np.asarray(wire_segs, dtype=_np.float64)
        if wire_bboxes_arr_override is not None:
            wire_bboxes_arr = wire_bboxes_arr_override
        else:
            wire_bboxes_arr = _np.empty((n_wires, 4), dtype=_np.float64)
            wire_bboxes_arr[:, 0] = _np.minimum(wire_arr[:, 0], wire_arr[:, 2])
            wire_bboxes_arr[:, 1] = _np.minimum(wire_arr[:, 1], wire_arr[:, 3])
            wire_bboxes_arr[:, 2] = _np.maximum(wire_arr[:, 0], wire_arr[:, 2])
            wire_bboxes_arr[:, 3] = _np.maximum(wire_arr[:, 1], wire_arr[:, 3])
        wire_bboxes: list[tuple[float, float, float, float]] = []
        wire_grid = None
        w_pair_np = _candidate_pairs_from_bboxes_arr(wire_bboxes_arr, max_wire_pair_tol)
        if w_pair_np is not None:
            wi_np, wj_np = w_pair_np
            wire_close_pairs: list[tuple[int, int]] | None = None
        else:
            wire_bboxes = [_seg_bbox(ws) for ws in wire_segs]
            wire_close_pairs = _candidate_pairs_from_bboxes(wire_bboxes, tol=max_wire_pair_tol, cell_size=wire_cell_sz)
            wi_np = wj_np = None
    else:
        wire_bboxes = [_seg_bbox(ws) for ws in wire_segs]
        wire_grid = _build_bbox_grid(wire_bboxes, pad=0.0, cell_size=wire_cell_sz) if n_buses > 16 else None
        wire_close_pairs = _candidate_pairs_from_bboxes(
            wire_bboxes, tol=max_wire_pair_tol, cell_size=wire_cell_sz
        )
        wi_np = wj_np = None

    use_np_br = bool(use_vec_graph and (n_wires == 0 or (wire_arr is not None and wi_np is not None)))
    br_parent: list[int] = [] if use_np_br else list(range(n_wires + n_clusters))

    def _br_union(a: int, b: int) -> None:
        ra = a
        while br_parent[ra] != ra:
            br_parent[ra] = br_parent[br_parent[ra]]
            ra = br_parent[ra]
        rb = b
        while br_parent[rb] != rb:
            br_parent[rb] = br_parent[br_parent[rb]]
            rb = br_parent[rb]
        if ra != rb:
            br_parent[rb] = ra

    # 0. BUS <-> BUS direct contacts / overlaps
    bus_bus_edges: list[tuple[int, int]] = []
    for b_i in range(n_buses):
        bseg_i = bus_segs[b_i]
        for b_j in range(b_i + 1, n_buses):
            if _segments_distance(bseg_i, bus_segs[b_j]) <= wire_join_tol_mm:
                bus_bus_edges.append((b_i, b_j))

    # 1. WIRE <-> BUS taps (NumPy AABB filtered when available; insulated jumper arcs skip BUS taps)
    wire_bus_taps: list[tuple[int, int]] = []
    metallic_bus_wire_edges: list[tuple[int, int]] | None = [] if wire_join_tol_mm >= 0.45 else None
    bus_wire_uv_np = None
    metal_bus_wire_uv_np = None
    jmp_mask_wb = None
    if wire_bboxes_arr is not None and wire_arr is not None and _np is not None:
        if has_jumpers:
            jmp_mask_wb = _np.zeros(n_wires, dtype=bool)
            jmp_mask_wb[list(jumper_wire_indices)] = True
    if bus_taps_np is not None and wire_join_tol_mm == 1.0:
        bus_i, wire_i, edge_flags = bus_taps_np.T
        join = (edge_flags & 2) != 0
        metal = (edge_flags & 4) != 0
        bus_wire_uv_np = (bus_i[join], wire_i[join])
        metal_bus_wire_uv_np = (bus_i[metal], wire_i[metal])
    elif wire_bboxes_arr is not None and wire_arr is not None and _np is not None:
        tol_wb2 = wire_join_tol_mm * wire_join_tol_mm
        tol_mwb2 = 0.45 * 0.45
        for b_i, (bx1_b, by1_b, bx2_b, by2_b) in enumerate(bus_segs):
            bb0, bb1, bb2, bb3 = _seg_bbox((bx1_b, by1_b, bx2_b, by2_b))
            m_wb = (
                (wire_bboxes_arr[:, 2] >= bb0 - wire_join_tol_mm)
                & (wire_bboxes_arr[:, 0] <= bb2 + wire_join_tol_mm)
                & (wire_bboxes_arr[:, 3] >= bb1 - wire_join_tol_mm)
                & (wire_bboxes_arr[:, 1] <= bb3 + wire_join_tol_mm)
            )
            if jmp_mask_wb is not None:
                m_wb &= ~jmp_mask_wb
            cand_w_arr = _np.flatnonzero(m_wb)
            if cand_w_arr.size > 0:
                cw_sub = wire_arr[cand_w_arr]
                d2_wb = _np.minimum(
                    _pt_seg_dist2_np(cw_sub[:, 0], cw_sub[:, 1], bx1_b, by1_b, bx2_b, by2_b),
                    _pt_seg_dist2_np(cw_sub[:, 2], cw_sub[:, 3], bx1_b, by1_b, bx2_b, by2_b),
                )
                hit_wb = d2_wb <= tol_wb2
                if _np.any(hit_wb):
                    wire_bus_taps.extend((b_i, w_v) for w_v in cand_w_arr[hit_wb].tolist())
                    if metallic_bus_wire_edges is not None:
                        hit_mwb = d2_wb <= tol_mwb2
                        if _np.any(hit_mwb):
                            metallic_bus_wire_edges.extend((b_i, w_v) for w_v in cand_w_arr[hit_mwb].tolist())
    elif wire_grid is not None:
        for b_i, bseg in enumerate(bus_segs):
            b_bb = _seg_bbox(bseg)
            for w_i in _query_bbox_grid(wire_grid, b_bb, pad=wire_join_tol_mm, cell_size=wire_cell_sz):
                if has_jumpers and w_i in jumper_wire_indices:
                    continue
                wx1, wy1, wx2, wy2 = wire_segs[w_i]
                d_wb1 = _point_to_segment_distance(wx1, wy1, bseg)
                d_wb = d_wb1 if d_wb1 <= 0.45 else min(d_wb1, _point_to_segment_distance(wx2, wy2, bseg))
                if d_wb <= wire_join_tol_mm:
                    wire_bus_taps.append((b_i, w_i))
                    if metallic_bus_wire_edges is not None and d_wb <= 0.45:
                        metallic_bus_wire_edges.append((b_i, w_i))
    else:
        for b_i, bseg in enumerate(bus_segs):
            bb0, bb1, bb2, bb3 = _seg_bbox(bseg)
            q0, q1, q2, q3 = (
                bb0 - wire_join_tol_mm,
                bb1 - wire_join_tol_mm,
                bb2 + wire_join_tol_mm,
                bb3 + wire_join_tol_mm,
            )
            for w_i, (wx0, wy0, wx1_b, wy1_b) in enumerate(wire_bboxes):
                if wx1_b < q0 or wx0 > q2 or wy1_b < q1 or wy0 > q3:
                    continue
                if has_jumpers and w_i in jumper_wire_indices:
                    continue
                wx1, wy1, wx2, wy2 = wire_segs[w_i]
                d_wb1 = _point_to_segment_distance(wx1, wy1, bseg)
                d_wb = d_wb1 if d_wb1 <= 0.45 else min(d_wb1, _point_to_segment_distance(wx2, wy2, bseg))
                if d_wb <= wire_join_tol_mm:
                    wire_bus_taps.append((b_i, w_i))
                    if metallic_bus_wire_edges is not None and d_wb <= 0.45:
                        metallic_bus_wire_edges.append((b_i, w_i))

    # 2. WIRE <-> WIRE joins (vectorized endpoint + mid-segment T-junction distance)
    metallic_wire_edges: list[tuple[int, int]] | None = None if use_np_br else []
    precomputed_metallic_wire_uv_np: tuple[Any, Any] | None = None
    ww_join_u_parts: list[Any] = []
    ww_join_v_parts: list[Any] = []
    precomputed_aw_ep_edges: tuple[list[int], list[int]] | None = None
    precomputed_aw_ep_uv_np: tuple[Any, Any] | None = None
    if wire_arr is not None and wire_bboxes_arr is not None and wi_np is not None and wj_np is not None:
        assert _np is not None
        met_wu_parts: list[Any] = []
        met_wv_parts: list[Any] = []
        wire_kernel = getattr(_sld_graph, "wire_masks", None)
        wire_masks = (
            wire_kernel(
                wire_arr, wi_np, wj_np, jmp_mask_wb, 0.30 * 0.30,
                wire_join_tol_mm * wire_join_tol_mm, 0.45 * 0.45,
            )
            if wire_kernel is not None and wi_np.size else None
        )
        if wire_masks is not None:
            ep_m, join_m, metallic_m = _np.frombuffer(wire_masks, dtype=bool).reshape(3, -1)
            precomputed_aw_ep_uv_np = (wi_np[ep_m], wj_np[ep_m])
            ww_join_u_parts.append(wi_np[join_m])
            ww_join_v_parts.append(wj_np[join_m])
            met_wu_parts.append(wi_np[metallic_m])
            met_wv_parts.append(wj_np[metallic_m])
        elif wi_np.size > 0:
            wa = wire_arr[wi_np]
            wb = wire_arr[wj_np]
            d2_ep = _np.minimum(
                _np.minimum((wa[:, 0] - wb[:, 0]) ** 2 + (wa[:, 1] - wb[:, 1]) ** 2, (wa[:, 0] - wb[:, 2]) ** 2 + (wa[:, 1] - wb[:, 3]) ** 2),
                _np.minimum((wa[:, 2] - wb[:, 0]) ** 2 + (wa[:, 3] - wb[:, 1]) ** 2, (wa[:, 2] - wb[:, 2]) ** 2 + (wa[:, 3] - wb[:, 3]) ** 2),
            )
            aw_ep_m = d2_ep <= (0.30 * 0.30)
            precomputed_aw_ep_uv_np = (wi_np[aw_ep_m], wj_np[aw_ep_m])

            tol_join2 = wire_join_tol_mm * wire_join_tol_mm
            tol_met2 = 0.45 * 0.45
            fast_both = d2_ep <= min(tol_join2, tol_met2)
            if _np.any(fast_both):
                fb_u = wi_np[fast_both]
                fb_v = wj_np[fast_both]
                ww_join_u_parts.append(fb_u)
                ww_join_v_parts.append(fb_v)
                met_wu_parts.append(fb_u)
                met_wv_parts.append(fb_v)

            rem_mask = ~fast_both
            if _np.any(rem_mask):
                r_wi = wi_np[rem_mask]
                r_wj = wj_np[rem_mask]
                r_wa = wa[rem_mask]
                r_wb = wb[rem_mask]
                best_d2 = d2_ep[rem_mask].copy()
                d2_1 = _pt_seg_dist2_np(r_wa[:, 0], r_wa[:, 1], r_wb[:, 0], r_wb[:, 1], r_wb[:, 2], r_wb[:, 3])
                d2_2 = _pt_seg_dist2_np(r_wa[:, 2], r_wa[:, 3], r_wb[:, 0], r_wb[:, 1], r_wb[:, 2], r_wb[:, 3])
                d2_3 = _pt_seg_dist2_np(r_wb[:, 0], r_wb[:, 1], r_wa[:, 0], r_wa[:, 1], r_wa[:, 2], r_wa[:, 3])
                d2_4 = _pt_seg_dist2_np(r_wb[:, 2], r_wb[:, 3], r_wa[:, 0], r_wa[:, 1], r_wa[:, 2], r_wa[:, 3])
                if has_jumpers:
                    jmp_arr = _np.zeros(n_wires, dtype=bool)
                    jmp_arr[list(jumper_wire_indices)] = True
                    not_wj_j = ~jmp_arr[r_wj]
                    not_wi_j = ~jmp_arr[r_wi]
                    best_d2 = _np.where(not_wj_j, _np.minimum(best_d2, _np.minimum(d2_1, d2_2)), best_d2)
                    best_d2 = _np.where(not_wi_j, _np.minimum(best_d2, _np.minimum(d2_3, d2_4)), best_d2)
                else:
                    best_d2 = _np.minimum(best_d2, _np.minimum(_np.minimum(d2_1, d2_2), _np.minimum(d2_3, d2_4)))

                hit_join = best_d2 <= tol_join2
                if _np.any(hit_join):
                    ww_join_u_parts.append(r_wi[hit_join])
                    ww_join_v_parts.append(r_wj[hit_join])
                hit_met = best_d2 <= tol_met2
                if _np.any(hit_met):
                    met_wu_parts.append(r_wi[hit_met])
                    met_wv_parts.append(r_wj[hit_met])
        else:
            precomputed_aw_ep_edges = ([], [])
        precomputed_metallic_wire_uv_np = (
            met_wu_parts[0] if len(met_wu_parts) == 1 else (_np.concatenate(met_wu_parts) if met_wu_parts else _np.empty(0, dtype=_np.int32)),
            met_wv_parts[0] if len(met_wv_parts) == 1 else (_np.concatenate(met_wv_parts) if met_wv_parts else _np.empty(0, dtype=_np.int32)),
        )
    elif use_np_br and _np is not None:
        precomputed_metallic_wire_uv_np = (_np.empty(0, dtype=_np.int32), _np.empty(0, dtype=_np.int32))
    else:
        assert metallic_wire_edges is not None
        for w_i, w_j in wire_close_pairs or ():
            d_ww = _wire_pair_min_join_dist(
                wire_segs[w_i],
                wire_segs[w_j],
                wire_bboxes[w_i],
                wire_bboxes[w_j],
                has_jumpers and (w_i in jumper_wire_indices),
                has_jumpers and (w_j in jumper_wire_indices),
                max_wire_pair_tol,
            )
            if d_ww <= wire_join_tol_mm:
                _br_union(w_i, w_j)
            if d_ww <= 0.45:
                metallic_wire_edges.append((w_i, w_j))

    # 3. EQUIP cluster bboxes + WIRE terminal / tap matching + per-port checks
    detached_cluster_count = 0
    detached_entity_count = 0
    two_port_missing_terminal_count = 0
    transformer_clusters: list[tuple[int, float, list[int], list[int]]] = []
    junction_centers: list[tuple[float, float, float]] = []
    j_arr_all: Any | None = None
    junction_wire_cands: list[list[int]] | None = [] if terminal_tol_mm >= 0.45 else None
    precomputed_jw_uv_np: tuple[Any, Any] | None = None
    cluster_is_breaker = [False] * n_clusters
    cluster_is_shunt = [False] * n_clusters
    cluster_bboxes: list[tuple[float, float, float, float] | None] = [None] * n_clusters
    cb_arr: Any | None = None
    valid_c_mask: Any | None = None
    bus_bboxes = [_seg_bbox(bs) for bs in bus_segs]
    terminal_tol2 = terminal_tol_mm * terminal_tol_mm
    has_ground_ents = bool(ground_entity_indices)
    touching_wires_all: dict[int, list[tuple[int, float, float]]] = {}
    wc_edges_w: list[int] = []
    wc_edges_c: list[int] = []
    all_hit_w_np: Any | None = None
    all_hit_c_np: Any | None = None
    all_hit_px_np: Any | None = None
    all_hit_py_np: Any | None = None
    c_grid_pad = max(terminal_tol_mm, 0.35)

    def _cluster_prims_for(c_idx: int) -> list[tuple[str, tuple[float, ...]]]:
        if use_vec_graph and eq_kind_arr is not None:
            out_p: list[tuple[str, tuple[float, ...]]] = []
            for m_i in _cluster_members(c_idx):
                kv = int(eq_kind_arr[m_i])
                if kv == 1:
                    out_p.append(("seg", _eq_row4(m_i)))
                elif kv == 2:
                    gx, gy, gr, _ = _eq_row4(m_i)
                    out_p.append(("circle", (gx, gy, gr)))
                elif kv == 3:
                    out_p.extend(eq_multi_map[m_i])
            return out_p
        return [pr for m_i in _cluster_members(c_idx) for pr in equip_prims_per_entity[m_i]]

    handled_wc_vec = False
    if use_vec_graph and eq_kind_arr is not None and eq_geom_arr is not None and eq_bbox_arr is not None and cid_arr is not None:
        assert _np is not None and ent_order_by_cid is not None and c_ent_cnt_arr is not None
        v_ents = _np.flatnonzero(eq_kind_arr > 0)
        cb_arr = _np.empty((n_clusters, 4), dtype=_np.float64)
        cb_arr[:, 0] = _np.inf
        cb_arr[:, 1] = _np.inf
        cb_arr[:, 2] = -_np.inf
        cb_arr[:, 3] = -_np.inf
        if v_ents.size > 0:
            v_cids = cid_arr[v_ents]
            _np.minimum.at(cb_arr[:, 0], v_cids, eq_bbox_arr[v_ents, 0])
            _np.minimum.at(cb_arr[:, 1], v_cids, eq_bbox_arr[v_ents, 1])
            _np.maximum.at(cb_arr[:, 2], v_cids, eq_bbox_arr[v_ents, 2])
            _np.maximum.at(cb_arr[:, 3], v_cids, eq_bbox_arr[v_ents, 3])
        valid_c_mask = cb_arr[:, 0] <= cb_arr[:, 2]
        vc_arr = _np.flatnonzero(valid_c_mask).astype(_np.int32)
        if int(vc_arr.size) < n_clusters:
            inv_m = ~valid_c_mask
            detached_cluster_count += int(_np.sum(inv_m))
            detached_entity_count += int(_np.sum(c_ent_cnt_arr[inv_m]))

        if wire_arr is not None and wire_bboxes_arr is not None and vc_arr.size > 0:
            vc_bbox_arr = cb_arr if vc_arr.size == n_clusters else cb_arr[vc_arr]
            wc_res = _bipartite_bbox_pairs_arr(wire_bboxes_arr, vc_bbox_arr, c_grid_pad)
            if wc_res is not None:
                handled_wc_vec = True
                pair_w, pair_vc = wc_res
                n_pairs = int(pair_w.shape[0])
                if n_pairs > 0:
                    n_vc = int(vc_arr.size)
                    if not eq_multi_map:
                        if v_ents.size == n_equip and n_vc == n_clusters:
                            vc_prim_cnts = c_ent_cnt_arr
                            mem_arr = ent_order_by_cid
                        else:
                            ent_p_cnts = (eq_kind_arr > 0).astype(_np.int32)
                            c_prim_cnts_all = _np.bincount(cid_arr, weights=ent_p_cnts, minlength=n_clusters).astype(_np.int32)
                            vc_prim_cnts = c_prim_cnts_all[vc_arr]
                            ord_k_pos = eq_kind_arr[ent_order_by_cid] > 0
                            mem_arr = ent_order_by_cid[ord_k_pos & valid_c_mask[cid_arr[ent_order_by_cid]]]
                        pk_arr = eq_kind_arr[mem_arr]
                        mem_geom = eq_geom_arr.take(mem_arr, axis=0)
                    else:
                        vc_prim_cnts = _np.empty(n_vc, dtype=_np.int32)
                        flat_pk: list[int] = []
                        flat_p0: list[float] = []
                        flat_p1: list[float] = []
                        flat_p2: list[float] = []
                        flat_p3: list[float] = []
                        for idx_vc, cid_v in enumerate(vc_arr.tolist()):
                            prs_v = _cluster_prims_for(cid_v)
                            vc_prim_cnts[idx_vc] = len(prs_v)
                            for k_pv, d_pv in prs_v:
                                if k_pv == "seg":
                                    flat_pk.append(1)
                                    flat_p0.append(d_pv[0])
                                    flat_p1.append(d_pv[1])
                                    flat_p2.append(d_pv[2])
                                    flat_p3.append(d_pv[3])
                                else:
                                    flat_pk.append(2)
                                    flat_p0.append(d_pv[0])
                                    flat_p1.append(d_pv[1])
                                    flat_p2.append(d_pv[2])
                                    flat_p3.append(0.0)
                        pk_arr = _np.asarray(flat_pk, dtype=_np.int8)
                        mem_geom = _np.column_stack((flat_p0, flat_p1, flat_p2, flat_p3)).astype(_np.float64, copy=False)
                    vc_prim_starts = _np.zeros(n_vc, dtype=_np.int32)
                    if n_vc > 1:
                        vc_prim_starts[1:] = _np.cumsum(vc_prim_cnts[:-1], dtype=_np.int32)

                    endpoint_masks = None
                    terminal_kernel = getattr(_sld_graph, "terminal_masks", None)
                    if terminal_kernel is not None and not eq_multi_map:
                        endpoint_masks = terminal_kernel(
                            wire_arr, pair_w, pair_vc, vc_prim_starts, vc_prim_cnts,
                            pk_arr, mem_geom, vc_bbox_arr, terminal_tol_mm,
                        )
                    tot_exp = 0
                    if endpoint_masks is None:
                        pw_x1, pw_y1, pw_x2, pw_y2 = wire_arr[pair_w].T
                        cb_x0, cb_y0, cb_x1, cb_y1 = vc_bbox_arr[pair_vc].T
                        in1_p = (
                            (pw_x1 >= cb_x0 - terminal_tol_mm)
                            & (pw_x1 <= cb_x1 + terminal_tol_mm)
                            & (pw_y1 >= cb_y0 - terminal_tol_mm)
                            & (pw_y1 <= cb_y1 + terminal_tol_mm)
                        )
                        in2_p = (
                            (pw_x2 >= cb_x0 - terminal_tol_mm)
                            & (pw_x2 <= cb_x1 + terminal_tol_mm)
                            & (pw_y2 >= cb_y0 - terminal_tol_mm)
                            & (pw_y2 <= cb_y1 + terminal_tol_mm)
                        )
                        act_p_idx = _np.flatnonzero(in1_p | in2_p).astype(_np.int32)
                        cnts_act = vc_prim_cnts[pair_vc[act_p_idx]]
                        tot_exp = int(_np.sum(cnts_act))

                    if tot_exp <= 3_500_000:
                        if endpoint_masks is not None:
                            ep_hit_p, use_ep1_all = _np.frombuffer(endpoint_masks, dtype=bool).reshape(2, -1)
                        else:
                            ep_hit_p = _np.zeros(n_pairs, dtype=bool)
                            use_ep1_all = in1_p.copy()
                        if endpoint_masks is None and tot_exp > 0:
                            act_vc = pair_vc[act_p_idx]
                            starts_act = vc_prim_starts[act_vc]
                            in1_act = in1_p[act_p_idx]
                            in2_act = in2_p[act_p_idx]
                            qx_act = _np.where(in1_act, pw_x1[act_p_idx], pw_x2[act_p_idx])
                            qy_act = _np.where(in1_act, pw_y1[act_p_idx], pw_y2[act_p_idx])
                            dq_min_act = _cluster_distance2_np(
                                qx_act, qy_act, starts_act, cnts_act, pk_arr, mem_geom,
                            )

                            both_act = in1_act & in2_act
                            if _np.any(both_act):
                                b_sub = _np.flatnonzero(both_act).astype(_np.int32)
                                cnts_b = cnts_act[b_sub]
                                tot_b = int(_np.sum(cnts_b))
                                if tot_b > 0:
                                    q2_ids = act_p_idx[b_sub]
                                    d2_min_b = _cluster_distance2_np(
                                        pw_x2[q2_ids], pw_y2[q2_ids], starts_act[b_sub], cnts_b, pk_arr, mem_geom,
                                    )
                                    d1_cur = dq_min_act[b_sub]
                                    better_ep2 = d2_min_b < d1_cur
                                    dq_min_act[b_sub] = _np.minimum(d1_cur, d2_min_b)
                                    use_ep1_all[act_p_idx[b_sub[better_ep2]]] = False

                            hit_act_m = dq_min_act <= terminal_tol2
                            if _np.any(hit_act_m):
                                ep_hit_p[act_p_idx[hit_act_m]] = True

                        ep_idx = _np.flatnonzero(ep_hit_p)
                        if ep_idx.size > 0:
                            ep_w = pair_w[ep_idx]
                            ep_c = vc_arr[pair_vc[ep_idx]]
                            ep_col = (~use_ep1_all[ep_idx]).astype(_np.int32) * 2
                            ep_px = wire_arr[ep_w, ep_col]
                            ep_py = wire_arr[ep_w, ep_col + 1]
                        else:
                            ep_w = _np.empty(0, dtype=_np.int32)
                            ep_c = _np.empty(0, dtype=_np.int32)
                            ep_px = _np.empty(0, dtype=_np.float64)
                            ep_py = _np.empty(0, dtype=_np.float64)

                        # Only missed terminal pairs can become interior taps.
                        missed = _np.flatnonzero(~ep_hit_p)
                        tap_boxes = wire_bboxes_arr[pair_w[missed]]
                        miss_boxes = vc_bbox_arr[pair_vc[missed]]
                        tap_cand_m = (
                            (tap_boxes[:, 2] + 0.35 >= miss_boxes[:, 0])
                            & (miss_boxes[:, 2] + 0.35 >= tap_boxes[:, 0])
                            & (tap_boxes[:, 3] + 0.35 >= miss_boxes[:, 1])
                            & (miss_boxes[:, 3] + 0.35 >= tap_boxes[:, 1])
                        )
                        tap_w_l: list[int] = []
                        tap_c_l: list[int] = []
                        tap_px_l: list[float] = []
                        tap_py_l: list[float] = []
                        if _np.any(tap_cand_m):
                            for p_k in missed[tap_cand_m].tolist():
                                w_i = int(pair_w[p_k])
                                if has_jumpers and w_i in jumper_wire_indices:
                                    continue
                                c_i = int(vc_arr[pair_vc[p_k]])
                                wseg = wire_segs[w_i]
                                w_prim = ("seg", wseg)
                                c_prims = _cluster_prims_for(c_i)
                                if any(_primitive_distance(pr, w_prim) <= 0.35 for pr in c_prims):
                                    tap_w_l.append(w_i)
                                    tap_c_l.append(c_i)
                                    wx1_s, wy1_s, wx2_s, wy2_s = wseg
                                    if _min_prims_point_dist2(c_prims, wx1_s, wy1_s) <= _min_prims_point_dist2(c_prims, wx2_s, wy2_s):
                                        tap_px_l.append(wx1_s)
                                        tap_py_l.append(wy1_s)
                                    else:
                                        tap_px_l.append(wx2_s)
                                        tap_py_l.append(wy2_s)
                        if tap_w_l:
                            all_hit_w_np = _np.concatenate((ep_w, _np.asarray(tap_w_l, dtype=_np.int32)))
                            all_hit_c_np = _np.concatenate((ep_c, _np.asarray(tap_c_l, dtype=_np.int32)))
                            all_hit_px_np = _np.concatenate((ep_px, _np.asarray(tap_px_l, dtype=_np.float64)))
                            all_hit_py_np = _np.concatenate((ep_py, _np.asarray(tap_py_l, dtype=_np.float64)))
                        else:
                            all_hit_w_np = ep_w
                            all_hit_c_np = ep_c
                            all_hit_px_np = ep_px
                            all_hit_py_np = ep_py
                    else:
                        handled_wc_vec = False
                else:
                    all_hit_w_np = _np.empty(0, dtype=_np.int32)
                    all_hit_c_np = _np.empty(0, dtype=_np.int32)
                    all_hit_px_np = _np.empty(0, dtype=_np.float64)
                    all_hit_py_np = _np.empty(0, dtype=_np.float64)
        elif n_wires == 0 or vc_arr.size == 0:
            handled_wc_vec = True
            all_hit_w_np = _np.empty(0, dtype=_np.int32)
            all_hit_c_np = _np.empty(0, dtype=_np.int32)
            all_hit_px_np = _np.empty(0, dtype=_np.float64)
            all_hit_py_np = _np.empty(0, dtype=_np.float64)
        valid_cluster_ids = vc_arr.tolist() if not handled_wc_vec or bool(eq_multi_map) else []
    else:
        valid_cluster_ids = []
        for c_i, member_indices in enumerate(clusters):
            c_prims_chk = _cluster_prims_for(c_i)
            if not c_prims_chk:
                detached_cluster_count += 1
                detached_entity_count += len(member_indices)
                continue
            bx0 = min(equip_bboxes[m_i][0] for m_i in member_indices if equip_prims_per_entity[m_i])
            by0 = min(equip_bboxes[m_i][1] for m_i in member_indices if equip_prims_per_entity[m_i])
            bx1 = max(equip_bboxes[m_i][2] for m_i in member_indices if equip_prims_per_entity[m_i])
            by1 = max(equip_bboxes[m_i][3] for m_i in member_indices if equip_prims_per_entity[m_i])
            cluster_bboxes[c_i] = (bx0, by0, bx1, by1)
            valid_cluster_ids.append(c_i)

    if not handled_wc_vec:
        if cb_arr is not None:
            cb_list_fb = cb_arr.tolist()
            for c_v in valid_cluster_ids:
                r_cb = cb_list_fb[c_v]
                cluster_bboxes[c_v] = (r_cb[0], r_cb[1], r_cb[2], r_cb[3])
        if not wire_bboxes and n_wires > 0:
            wire_bboxes = [_seg_bbox(ws) for ws in wire_segs]
        c_prims_fb = {c_i: _cluster_prims_for(c_i) for c_i in valid_cluster_ids}
        c_ep_cell_sz = 8.0
        valid_boxes = []
        for c_i in valid_cluster_ids:
            cbb_g = cluster_bboxes[c_i]
            assert cbb_g is not None
            valid_boxes.append(cbb_g)
        cluster_ep_grid = _build_bbox_grid(
            valid_boxes, indices=valid_cluster_ids, pad=c_grid_pad, cell_size=c_ep_cell_sz,
        )
        for w_i, wseg in enumerate(wire_segs):
            wx0, wy0, wx1_b, wy1_b = wire_bboxes[w_i]
            cand_cs = _query_bbox_grid(cluster_ep_grid, wire_bboxes[w_i], cell_size=c_ep_cell_sz)
            if not cand_cs:
                continue

            wx1, wy1, wx2, wy2 = wseg
            is_jmp_w = has_jumpers and (w_i in jumper_wire_indices)
            for c_i in cand_cs:
                cbb = cluster_bboxes[c_i]
                assert cbb is not None
                bx0, by0, bx1, by1 = cbb
                in1 = bx0 - terminal_tol_mm <= wx1 <= bx1 + terminal_tol_mm and by0 - terminal_tol_mm <= wy1 <= by1 + terminal_tol_mm
                in2 = bx0 - terminal_tol_mm <= wx2 <= bx1 + terminal_tol_mm and by0 - terminal_tol_mm <= wy2 <= by1 + terminal_tol_mm
                c_prims = c_prims_fb[c_i]
                if in1 or in2:
                    d1_2 = _min_prims_point_dist2(c_prims, wx1, wy1) if in1 else float("inf")
                    d2_2 = _min_prims_point_dist2(c_prims, wx2, wy2) if in2 else float("inf")
                    ep_d2 = d1_2 if d1_2 <= d2_2 else d2_2
                    if ep_d2 <= terminal_tol2:
                        wc_edges_w.append(w_i)
                        wc_edges_c.append(c_i)
                        if d1_2 <= d2_2:
                            touching_wires_all.setdefault(c_i, []).append((w_i, wx1, wy1))
                        else:
                            touching_wires_all.setdefault(c_i, []).append((w_i, wx2, wy2))
                        continue

                if not is_jmp_w and wx1_b + 0.35 >= bx0 and bx1 + 0.35 >= wx0 and wy1_b + 0.35 >= by0 and by1 + 0.35 >= wy0:
                    w_prim = ("seg", wseg)
                    if any(_primitive_distance(pr, w_prim) <= 0.35 for pr in c_prims):
                        wc_edges_w.append(w_i)
                        wc_edges_c.append(c_i)
                        d1_2 = _min_prims_point_dist2(c_prims, wx1, wy1)
                        d2_2 = _min_prims_point_dist2(c_prims, wx2, wy2)
                        if d1_2 <= d2_2:
                            touching_wires_all.setdefault(c_i, []).append((w_i, wx1, wy1))
                        else:
                            touching_wires_all.setdefault(c_i, []).append((w_i, wx2, wy2))

    # 3b. BUS contacts + per-cluster classification (vectorized across interior symbols; scalar on special clusters)
    equip_bus_contacts: list[tuple[int, int]] = []
    has_bus_bbs = bool(bus_bboxes)
    all_bb_x0 = (min(bb[0] for bb in bus_bboxes) - wire_join_tol_mm) if has_bus_bbs else 0.0
    all_bb_y0 = (min(bb[1] for bb in bus_bboxes) - wire_join_tol_mm) if has_bus_bbs else 0.0
    all_bb_x1 = (max(bb[2] for bb in bus_bboxes) + wire_join_tol_mm) if has_bus_bbs else 0.0
    all_bb_y1 = (max(bb[3] for bb in bus_bboxes) + wire_join_tol_mm) if has_bus_bbs else 0.0
    use_vec_3b = bool(
        handled_wc_vec
        and use_vec_graph
        and not eq_multi_map
        and eq_kind_arr is not None
        and eq_geom_arr is not None
        and cb_arr is not None
        and valid_c_mask is not None
        and cid_arr is not None
        and all_hit_w_np is not None
        and all_hit_c_np is not None
        and all_hit_px_np is not None
        and all_hit_py_np is not None
    )
    cluster_is_breaker_arr: Any | None = None
    cluster_is_shunt_arr: Any | None = None
    cid_to_jidx: Any | None = None
    spec_jw_j: list[int] = []
    spec_jw_w: list[int] = []

    if use_vec_3b:
        assert (
            _np is not None
            and eq_kind_arr is not None
            and eq_geom_arr is not None
            and cb_arr is not None
            and valid_c_mask is not None
            and cid_arr is not None
            and ent_order_by_cid is not None
            and c_ent_cnt_arr is not None
            and all_hit_w_np is not None
            and all_hit_c_np is not None
            and all_hit_px_np is not None
            and all_hit_py_np is not None
        )
        junction_wire_cands = None
        cluster_is_breaker_arr = _np.zeros(n_clusters, dtype=bool)
        cluster_is_shunt_arr = _np.zeros(n_clusters, dtype=bool)
        c_seg_cnt = _np.bincount(cid_arr[eq_kind_arr == 1], minlength=n_clusters).astype(_np.int32)
        c_cir_cnt = _np.bincount(cid_arr[eq_kind_arr == 2], minlength=n_clusters).astype(_np.int32)
        dx_eq = _np.abs(eq_geom_arr[:, 2] - eq_geom_arr[:, 0])
        dy_eq = _np.abs(eq_geom_arr[:, 3] - eq_geom_arr[:, 1])
        is_diag_seg = (
            (eq_kind_arr == 1)
            & (dx_eq > 0.25)
            & (dy_eq > 0.25)
            & (dy_eq >= 0.30 * dx_eq)
            & (dy_eq <= 3.30 * dx_eq)
        )
        c_diag_cnt = _np.bincount(cid_arr[is_diag_seg], minlength=n_clusters).astype(_np.int32)
        is_hbar_seg = (eq_kind_arr == 1) & (dy_eq <= 1e-3) & (dx_eq > 0.2)
        c_hbar_cnt = _np.bincount(cid_arr[is_hbar_seg], minlength=n_clusters).astype(_np.int32)

        is_c01 = valid_c_mask & (c_seg_cnt == 0) & (c_cir_cnt == 1)
        any_bus_ov = _np.zeros(n_clusters, dtype=bool)
        for bb0_b, bb1_b, bb2_b, bb3_b in bus_bboxes:
            any_bus_ov |= (
                valid_c_mask
                & (cb_arr[:, 2] >= bb0_b - wire_join_tol_mm)
                & (cb_arr[:, 0] <= bb2_b + wire_join_tol_mm)
                & (cb_arr[:, 3] >= bb1_b - wire_join_tol_mm)
                & (cb_arr[:, 1] <= bb3_b + wire_join_tol_mm)
            )
        gnd_c_mask = _np.zeros(n_clusters, dtype=bool)
        if has_ground_ents:
            gnd_c_mask[cid_arr[list(ground_entity_indices)]] = True

        c01_bus_contacts = _np.zeros(n_clusters, dtype=_np.int32)
        is_jdot_bulk = _np.zeros(n_clusters, dtype=bool)
        cid_to_jidx = _np.full(n_clusters, -1, dtype=_np.int32)
        if _np.any(is_c01):
            # Test in entity order once, then select in stable cluster order.
            circle_only = is_c01[cid_arr] & (eq_kind_arr == 2)
            c01_ents = ent_order_by_cid[circle_only[ent_order_by_cid]]
            c01_cids = cid_arr[c01_ents]
            c01_g = eq_geom_arr[c01_ents]
            if has_bus_bbs:
                c01_bb = cb_arr[c01_cids]
                for b_i, (bx1_b, by1_b, bx2_b, by2_b) in enumerate(bus_segs):
                    bb0_b, bb1_b, bb2_b, bb3_b = bus_bboxes[b_i]
                    m_b01 = (
                        (c01_bb[:, 2] >= bb0_b - wire_join_tol_mm)
                        & (c01_bb[:, 0] <= bb2_b + wire_join_tol_mm)
                        & (c01_bb[:, 3] >= bb1_b - wire_join_tol_mm)
                        & (c01_bb[:, 1] <= bb3_b + wire_join_tol_mm)
                    )
                    if _np.any(m_b01):
                        sub_idx = _np.flatnonzero(m_b01)
                        g_sub = c01_g[sub_idx]
                        lim2_b = (g_sub[:, 2] + wire_join_tol_mm) ** 2
                        hit_b01 = _pt_seg_dist2_np(g_sub[:, 0], g_sub[:, 1], bx1_b, by1_b, bx2_b, by2_b) <= lim2_b
                        if _np.any(hit_b01):
                            hit_cids_b = c01_cids[sub_idx[hit_b01]]
                            c01_bus_contacts[hit_cids_b] += 1
                            equip_bus_contacts.extend((b_i, c_v) for c_v in hit_cids_b.tolist())
            r_le_11 = c01_g[:, 2] <= 1.1
            if _np.any(r_le_11):
                j_cids_b = c01_cids[r_le_11]
                is_jdot_bulk[j_cids_b] = True
                j_arr_all = c01_g[r_le_11, :3]
                cid_to_jidx[j_cids_b] = _np.arange(len(j_arr_all), dtype=_np.int32)
                junction_centers.extend(map(tuple, j_arr_all.tolist()))

        s4_cand_m = (
            valid_c_mask
            & ~any_bus_ov
            & ~gnd_c_mask
            & (c_cir_cnt == 0)
            & (c_seg_cnt == 4)
            & (c_hbar_cnt < 3)
            & (c_diag_cnt == 0)
        )
        s4_vec_m = s4_cand_m if int(_np.sum(s4_cand_m)) > 32 else _np.zeros(n_clusters, dtype=bool)
        special_c_mask = valid_c_mask & (
            (any_bus_ov & ~is_c01)
            | gnd_c_mask
            | (c_cir_cnt >= 2)
            | ((c_cir_cnt == 0) & (c_seg_cnt == 7))
            | ((c_cir_cnt == 0) & (c_seg_cnt == 4) & ~s4_vec_m)
            | (c_diag_cnt >= 3)
        )
        bulk_m = valid_c_mask & ~special_c_mask

        w_cnt_arr = _np.bincount(all_hit_c_np, minlength=n_clusters).astype(_np.int32)
        has_term_bulk = _np.where(is_jdot_bulk, (w_cnt_arr > 0) | (c01_bus_contacts > 0), w_cnt_arr > 0)
        det_bulk = bulk_m & ~has_term_bulk
        if _np.any(det_bulk):
            detached_cluster_count += int(_np.sum(det_bulk))
            detached_entity_count += int(_np.sum(c_ent_cnt_arr[det_bulk]))

        two_port_bulk = bulk_m & has_term_bulk & ~is_jdot_bulk
        if _np.any(two_port_bulk):
            min_top = _np.full(n_clusters, n_wires, dtype=_np.int32)
            max_top = _np.full(n_clusters, -1, dtype=_np.int32)
            min_bot = _np.full(n_clusters, n_wires, dtype=_np.int32)
            max_bot = _np.full(n_clusters, -1, dtype=_np.int32)
            min_lft = _np.full(n_clusters, n_wires, dtype=_np.int32)
            max_lft = _np.full(n_clusters, -1, dtype=_np.int32)
            min_rgt = _np.full(n_clusters, n_wires, dtype=_np.int32)
            max_rgt = _np.full(n_clusters, -1, dtype=_np.int32)

            if all_hit_c_np.size > 0:
                cx_mid_h = (0.5 * (cb_arr[:, 0] + cb_arr[:, 2]))[all_hit_c_np]
                cy_mid_h = (0.5 * (cb_arr[:, 1] + cb_arr[:, 3]))[all_hit_c_np]
                m_t = all_hit_py_np > cy_mid_h + 0.10
                if _np.any(m_t):
                    hc_t, hw_t = all_hit_c_np[m_t], all_hit_w_np[m_t]
                    _np.minimum.at(min_top, hc_t, hw_t)
                    _np.maximum.at(max_top, hc_t, hw_t)
                m_b = all_hit_py_np < cy_mid_h - 0.10
                if _np.any(m_b):
                    hc_b, hw_b = all_hit_c_np[m_b], all_hit_w_np[m_b]
                    _np.minimum.at(min_bot, hc_b, hw_b)
                    _np.maximum.at(max_bot, hc_b, hw_b)
                m_l = all_hit_px_np < cx_mid_h - 0.10
                if _np.any(m_l):
                    hc_l, hw_l = all_hit_c_np[m_l], all_hit_w_np[m_l]
                    _np.minimum.at(min_lft, hc_l, hw_l)
                    _np.maximum.at(max_lft, hc_l, hw_l)
                m_r = all_hit_px_np > cx_mid_h + 0.10
                if _np.any(m_r):
                    hc_r, hw_r = all_hit_c_np[m_r], all_hit_w_np[m_r]
                    _np.minimum.at(min_rgt, hc_r, hw_r)
                    _np.maximum.at(max_rgt, hc_r, hw_r)

            ok_v = (max_top >= 0) & (max_bot >= 0) & ((min_top != max_bot) | (max_top != min_bot))
            ok_h = (max_lft >= 0) & (max_rgt >= 0) & ((min_lft != max_rgt) | (max_lft != min_rgt))
            two_port_missing_terminal_count += int(_np.sum(two_port_bulk & ~(ok_v | ok_h)))

            tp_c1 = two_port_bulk & (c_cir_cnt == 1)
            if _np.any(tp_c1):
                c1_ents = _np.flatnonzero((eq_kind_arr == 2) & tp_c1[cid_arr] & (eq_geom_arr[:, 2] > 1.15))
                if c1_ents.size > 0:
                    cluster_is_shunt_arr[cid_arr[c1_ents]] = True

            tp_d2 = two_port_bulk & (c_cir_cnt == 0) & (c_diag_cnt == 2)
            if _np.any(tp_d2):
                d2_ents = ent_order_by_cid[tp_d2[cid_arr[ent_order_by_cid]] & is_diag_seg[ent_order_by_cid]]
                d2_pairs = d2_ents.reshape(-1, 2)
                g0_d = eq_geom_arr[d2_pairs[:, 0]]
                g1_d = eq_geom_arr[d2_pairs[:, 1]]
                dx0_d, dy0_d = g0_d[:, 2] - g0_d[:, 0], g0_d[:, 3] - g0_d[:, 1]
                dx1_d, dy1_d = g1_d[:, 2] - g1_d[:, 0], g1_d[:, 3] - g1_d[:, 1]
                l0_d = _np.hypot(dx0_d, dy0_d)
                l1_d = _np.hypot(dx1_d, dy1_d)
                mxd_d = 0.5 * (g0_d[:, 0] + g0_d[:, 2] - g1_d[:, 0] - g1_d[:, 2])
                myd_d = 0.5 * (g0_d[:, 1] + g0_d[:, 3] - g1_d[:, 1] - g1_d[:, 3])
                ok_xbrk = (
                    ((dx0_d * dy0_d) * (dx1_d * dy1_d) < 0.0)
                    & (_np.hypot(mxd_d, myd_d) <= 0.40)
                    & (_np.abs(l0_d - l1_d) <= 0.30 * _np.maximum(l0_d, l1_d))
                )
                if _np.any(ok_xbrk):
                    hit_brk_cids = cid_arr[d2_pairs[ok_xbrk, 0]]
                    cluster_is_breaker_arr[hit_brk_cids] = True
                    chk_gnd_b = hit_brk_cids[(c_seg_cnt[hit_brk_cids] >= 3) & (c_hbar_cnt[hit_brk_cids] >= 3)]
                    if chk_gnd_b.size > 0:
                        for c_gb in chk_gnd_b.tolist():
                            segs_gb = [_eq_row4(m_gb) for m_gb in _cluster_members(c_gb) if int(eq_kind_arr[m_gb]) == 1]
                            if _has_three_ground_bars(segs_gb):
                                cluster_is_breaker_arr[c_gb] = False

            tp_s2_sh = two_port_bulk & (c_cir_cnt == 0) & (c_seg_cnt == 2) & (c_diag_cnt == 0)
            if _np.any(tp_s2_sh):
                s2_ents = ent_order_by_cid[tp_s2_sh[cid_arr[ent_order_by_cid]] & (eq_kind_arr[ent_order_by_cid] == 1)].reshape(-1, 2)
                gs0 = eq_geom_arr[s2_ents[:, 0]]
                gs1 = eq_geom_arr[s2_ents[:, 1]]
                both_h_s = (
                    (_np.abs(gs0[:, 3] - gs0[:, 1]) <= 0.08)
                    & (_np.abs(gs1[:, 3] - gs1[:, 1]) <= 0.08)
                    & (_np.abs(gs0[:, 2] - gs0[:, 0]) > 1.0)
                    & (_np.abs(gs1[:, 2] - gs1[:, 0]) > 1.0)
                )
                both_v_s = (
                    (_np.abs(gs0[:, 2] - gs0[:, 0]) <= 0.08)
                    & (_np.abs(gs1[:, 2] - gs1[:, 0]) <= 0.08)
                    & (_np.abs(gs0[:, 3] - gs0[:, 1]) > 1.0)
                    & (_np.abs(gs1[:, 3] - gs1[:, 1]) > 1.0)
                )
                dy_m_s = _np.abs(0.5 * (gs0[:, 1] + gs0[:, 3]) - 0.5 * (gs1[:, 1] + gs1[:, 3]))
                dx_m_s = _np.abs(0.5 * (gs0[:, 0] + gs0[:, 2]) - 0.5 * (gs1[:, 0] + gs1[:, 2]))
                ok_s2_sh = (both_h_s & (dy_m_s >= 0.4) & (dy_m_s <= 8.0)) | (both_v_s & (dx_m_s >= 0.4) & (dx_m_s <= 8.0))
                if _np.any(ok_s2_sh):
                    cluster_is_shunt_arr[cid_arr[s2_ents[ok_s2_sh, 0]]] = True

            tp_s4 = two_port_bulk & s4_vec_m
            if _np.any(tp_s4):
                s4_ents = ent_order_by_cid[tp_s4[cid_arr[ent_order_by_cid]] & (eq_kind_arr[ent_order_by_cid] == 1)].reshape(-1, 4)
                g4 = eq_geom_arr[s4_ents]
                dx4 = _np.abs(g4[:, :, 2] - g4[:, :, 0])
                dy4 = _np.abs(g4[:, :, 3] - g4[:, :, 1])
                ish4 = (dy4 <= 0.08) & (dx4 > 0.40)
                isv4 = (dx4 <= 0.08) & (dy4 > 0.40)
                m_2h2v = (_np.sum(ish4, axis=1) == 2) & (_np.sum(isv4, axis=1) == 2)
                if _np.any(m_2h2v):
                    g4_v = g4[m_2h2v]
                    ish4_v = ish4[m_2h2v]
                    isv4_v = isv4[m_2h2v]
                    gh_v = g4_v[ish4_v].reshape(-1, 2, 4)
                    gv_v = g4_v[isv4_v].reshape(-1, 2, 4)
                    hy = 0.5 * (gh_v[:, :, 1] + gh_v[:, :, 3])
                    hx0 = _np.minimum(gh_v[:, :, 0], gh_v[:, :, 2])
                    hx1 = _np.maximum(gh_v[:, :, 0], gh_v[:, :, 2])
                    vx = 0.5 * (gv_v[:, :, 0] + gv_v[:, :, 2])
                    vy0 = _np.minimum(gv_v[:, :, 1], gv_v[:, :, 3])
                    vy1 = _np.maximum(gv_v[:, :, 1], gv_v[:, :, 3])
                    yb = _np.minimum(hy[:, 0], hy[:, 1])
                    yt = _np.maximum(hy[:, 0], hy[:, 1])
                    xl = _np.minimum(vx[:, 0], vx[:, 1])
                    xr = _np.maximum(vx[:, 0], vx[:, 1])
                    w4 = xr - xl
                    h4 = yt - yb
                    ok_qf4 = (
                        (w4 > 0.40)
                        & (h4 > 0.40)
                        & (w4 >= 0.20 * h4)
                        & (w4 <= 5.0 * h4)
                        & (_np.maximum(_np.max(_np.abs(hx0 - xl[:, None]), axis=1), _np.max(_np.abs(hx1 - xr[:, None]), axis=1)) <= 0.30)
                        & (_np.maximum(_np.max(_np.abs(vy0 - yb[:, None]), axis=1), _np.max(_np.abs(vy1 - yt[:, None]), axis=1)) <= 0.30)
                    )
                    if _np.any(ok_qf4):
                        cids_2h2v = cid_arr[s4_ents[m_2h2v, 0]]
                        cluster_is_breaker_arr[cids_2h2v[ok_qf4]] = True

        step3b_cluster_ids = _np.flatnonzero(special_c_mask).tolist()
        if step3b_cluster_ids:
            for c_sp in step3b_cluster_ids:
                cluster_bboxes[c_sp] = (
                    float(cb_arr[c_sp, 0]),
                    float(cb_arr[c_sp, 1]),
                    float(cb_arr[c_sp, 2]),
                    float(cb_arr[c_sp, 3]),
                )
            if all_hit_c_np.size > 0:
                sp_hit_m = special_c_mask[all_hit_c_np]
                if _np.any(sp_hit_m):
                    for w_sp, c_sp, px_sp, py_sp in zip(
                        all_hit_w_np[sp_hit_m].tolist(),
                        all_hit_c_np[sp_hit_m].tolist(),
                        all_hit_px_np[sp_hit_m].tolist(),
                        all_hit_py_np[sp_hit_m].tolist(),
                    ):
                        touching_wires_all.setdefault(c_sp, []).append((w_sp, px_sp, py_sp))
    else:
        if handled_wc_vec and all_hit_w_np is not None and all_hit_c_np is not None and all_hit_px_np is not None and all_hit_py_np is not None:
            if cb_arr is not None:
                cb_l_sp = cb_arr.tolist()
                for c_v in valid_cluster_ids:
                    r_cb = cb_l_sp[c_v]
                    cluster_bboxes[c_v] = (r_cb[0], r_cb[1], r_cb[2], r_cb[3])
            wc_edges_w = all_hit_w_np.tolist()
            wc_edges_c = all_hit_c_np.tolist()
            for w_sp, c_sp, px_sp, py_sp in zip(wc_edges_w, wc_edges_c, all_hit_px_np.tolist(), all_hit_py_np.tolist()):
                touching_wires_all.setdefault(c_sp, []).append((w_sp, px_sp, py_sp))
        step3b_cluster_ids = valid_cluster_ids

    use_fast_ek = use_vec_graph and eq_kind_arr is not None and not eq_multi_map

    for c_i in step3b_cluster_ids:
        member_indices = _cluster_members(c_i)
        c_bbox = cluster_bboxes[c_i]
        assert c_bbox is not None
        bx0, by0, bx1, by1 = c_bbox
        cx_mid = 0.5 * (bx0 + bx1)
        cy_mid = 0.5 * (by0 + by1)
        touching_wires = touching_wires_all.get(c_i, ())

        if use_fast_ek and eq_kind_arr is not None:
            if len(member_indices) == 1:
                m0 = member_indices[0]
                if int(eq_kind_arr[m0]) == 2:
                    gx, gy, gr, _ = _eq_row4(m0)
                    c_circles: list[tuple[float, ...]] = [(gx, gy, gr)]
                    c_segs: list[tuple[float, float, float, float]] = []
                    non_ground_segs: list[tuple[float, float, float, float]] = []
                else:
                    c_circles = []
                    c_segs = [_eq_row4(m0)]
                    non_ground_segs = [] if (has_ground_ents and m0 in ground_entity_indices) else c_segs
            else:
                c_circles = []
                c_segs = []
                for m_i in member_indices:
                    kv_m = int(eq_kind_arr[m_i])
                    if kv_m == 1:
                        c_segs.append(_eq_row4(m_i))
                    elif kv_m == 2:
                        gx, gy, gr, _ = _eq_row4(m_i)
                        c_circles.append((gx, gy, gr))
                if not has_ground_ents:
                    non_ground_segs = c_segs
                else:
                    non_ground_segs = [
                        _eq_row4(m_i)
                        for m_i in member_indices
                        if int(eq_kind_arr[m_i]) == 1 and m_i not in ground_entity_indices
                    ]
        else:
            c_prims_cur = _cluster_prims_for(c_i)
            c_circles = [d for k, d in c_prims_cur if k == "circle"]
            c_segs = [d for k, d in c_prims_cur if k == "seg"]  # type: ignore[misc]
            if not has_ground_ents:
                non_ground_segs = c_segs
            elif use_vec_graph and eq_kind_arr is not None:
                non_ground_segs = [
                    d
                    for m_i in member_indices
                    if m_i not in ground_entity_indices
                    for k, d in (
                        [("seg", _eq_row4(m_i))]
                        if eq_kind_arr[m_i] == 1
                        else (eq_multi_map.get(m_i, ()) if eq_kind_arr[m_i] == 3 else ())
                    )
                    if k == "seg"
                ]  # type: ignore[misc]
            else:
                non_ground_segs = [
                    d
                    for m_i in member_indices
                    if m_i not in ground_entity_indices
                    for k, d in equip_prims_per_entity[m_i]
                    if k == "seg"
                ]  # type: ignore[misc]

        bus_contacts = 0
        if has_bus_bbs and bx1 >= all_bb_x0 and bx0 <= all_bb_x1 and by1 >= all_bb_y0 and by0 <= all_bb_y1:
            c_prims_b: list[tuple[str, tuple[float, ...]]] | None = None
            for b_i, bseg in enumerate(bus_segs):
                if not _bboxes_within_tol(c_bbox, bus_bboxes[b_i], wire_join_tol_mm):
                    continue
                if c_prims_b is None:
                    c_prims_b = [("seg", s) for s in c_segs] + [("circle", c) for c in c_circles]
                b_prim = ("seg", bseg)
                for pr in c_prims_b:
                    if _primitive_distance(pr, b_prim) <= wire_join_tol_mm:
                        equip_bus_contacts.append((b_i, c_i))
                        bus_contacts += 1
                        break

        wire_contacts = len(touching_wires)
        is_single_junction_circle = (
            len(c_segs) == 0 and len(c_circles) >= 1 and all(float(c[2]) <= 1.1 for c in c_circles)
        )
        if is_single_junction_circle:
            jw_list = [w_i for w_i, _, _ in touching_wires] if junction_wire_cands is not None else None
            for jcx, jcy, jcr in c_circles:
                ji_sp = len(junction_centers)
                junction_centers.append((float(jcx), float(jcy), float(jcr)))
                if junction_wire_cands is not None and jw_list is not None:
                    junction_wire_cands.append(jw_list)
                elif use_vec_3b and terminal_tol_mm >= 0.45 and touching_wires:
                    j_tol_sp = max(0.45, float(jcr) + 0.15)
                    j_tol2_sp = j_tol_sp * j_tol_sp
                    for w_sp_j, _, _ in touching_wires:
                        wx1_j, wy1_j, wx2_j, wy2_j = wire_segs[w_sp_j]
                        if (
                            (wx1_j - jcx) * (wx1_j - jcx) + (wy1_j - jcy) * (wy1_j - jcy) <= j_tol2_sp
                            or (wx2_j - jcx) * (wx2_j - jcx) + (wy2_j - jcy) * (wy2_j - jcy) <= j_tol2_sp
                        ):
                            spec_jw_j.append(ji_sp)
                            spec_jw_w.append(w_sp_j)
        is_pure_earth = len(c_circles) == 0 and len(c_segs) in (4, 7) and _has_three_ground_bars(c_segs)
        has_valid_terminal = (wire_contacts > 0 or bus_contacts > 0) if is_single_junction_circle else (wire_contacts > 0)
        if not has_valid_terminal:
            detached_cluster_count += 1
            detached_entity_count += len(member_indices)
            continue

        if not is_single_junction_circle and not is_pure_earth:
            if wire_contacts == 2:
                w0_i, px0_w, py0_w = touching_wires[0]
                w1_i, px1_w, py1_w = touching_wires[1]
                ok_2p = w0_i != w1_i and (
                    (py0_w > cy_mid + 0.10 and py1_w < cy_mid - 0.10)
                    or (py1_w > cy_mid + 0.10 and py0_w < cy_mid - 0.10)
                    or (px0_w < cx_mid - 0.10 and px1_w > cx_mid + 0.10)
                    or (px1_w < cx_mid - 0.10 and px0_w > cx_mid + 0.10)
                )
                if not ok_2p:
                    two_port_missing_terminal_count += 1
            else:
                top_ws = {w_i for w_i, _, py in touching_wires if py > cy_mid + 0.10}
                bot_ws = {w_i for w_i, _, py in touching_wires if py < cy_mid - 0.10}
                left_ws = {w_i for w_i, px, _ in touching_wires if px < cx_mid - 0.10}
                right_ws = {w_i for w_i, px, _ in touching_wires if px > cx_mid + 0.10}
                has_opposite_vert = bool(top_ws and bot_ws and len(top_ws | bot_ws) >= 2)
                has_opposite_horiz = bool(left_ws and right_ws and len(left_ws | right_ws) >= 2)
                if not (has_opposite_vert or has_opposite_horiz):
                    two_port_missing_terminal_count += 1

        is_main_transformer = (
            len(c_circles) in (2, 3)
            and all(float(c[2]) >= 2.0 for c in c_circles)
            and len(c_segs) >= 2
            and not _has_three_ground_bars(c_segs)
        )
        if is_main_transformer:
            hv_wires = [w_i for w_i, _, py in touching_wires if py > cy_mid + 1.0]
            lv_wires = [w_i for w_i, _, py in touching_wires if py < cy_mid - 1.0]
            transformer_clusters.append((c_i, cy_mid, hv_wires, lv_wires))
        elif not is_single_junction_circle and not is_pure_earth:
            if not c_circles and len(non_ground_segs) >= 3 and len(non_ground_segs) not in (4, 7):
                if _has_three_ground_bars(non_ground_segs):
                    non_ground_segs = []
            if len(non_ground_segs) >= 2:
                is_brk = _cluster_is_circuit_breaker(non_ground_segs, c_circles)
                if cluster_is_breaker_arr is not None:
                    cluster_is_breaker_arr[c_i] = is_brk
                else:
                    cluster_is_breaker[c_i] = is_brk
                if not is_brk:
                    sh_f = _cluster_is_shunt_device(non_ground_segs, c_circles)
                    if cluster_is_shunt_arr is not None:
                        cluster_is_shunt_arr[c_i] = sh_f
                    else:
                        cluster_is_shunt[c_i] = sh_f
            elif c_circles:
                sh_f = _cluster_is_shunt_device(non_ground_segs, c_circles)
                if cluster_is_shunt_arr is not None:
                    cluster_is_shunt_arr[c_i] = sh_f
                else:
                    cluster_is_shunt[c_i] = sh_f

    if j_arr_all is not None and len(j_arr_all) < len(junction_centers):
        extra_dots = _np.asarray(junction_centers[len(j_arr_all):], dtype=_np.float64)
        j_arr_all = _np.concatenate((j_arr_all, extra_dots))
    if use_vec_3b and terminal_tol_mm >= 0.45 and junction_centers:
        assert _np is not None and cid_to_jidx is not None and all_hit_w_np is not None and all_hit_c_np is not None
        jw_u_parts: list[Any] = []
        jw_v_parts: list[Any] = []
        if all_hit_c_np.size > 0 and wire_arr is not None:
            jidx_hit = cid_to_jidx[all_hit_c_np]
            m_jh = jidx_hit >= 0
            if _np.any(m_jh):
                hj_i = jidx_hit[m_jh]
                hw_i = all_hit_w_np[m_jh]
                if j_arr_all is None:
                    j_arr_all = _np.asarray(junction_centers, dtype=_np.float64)
                jx_a, jy_a, jr_a = j_arr_all[hj_i, 0], j_arr_all[hj_i, 1], j_arr_all[hj_i, 2]
                j_tol2_a = _np.maximum(0.45, jr_a + 0.15) ** 2
                w_ja = wire_arr[hw_i]
                ok_jw = ((w_ja[:, 0] - jx_a) ** 2 + (w_ja[:, 1] - jy_a) ** 2 <= j_tol2_a) | (
                    (w_ja[:, 2] - jx_a) ** 2 + (w_ja[:, 3] - jy_a) ** 2 <= j_tol2_a
                )
                if _np.any(ok_jw):
                    jw_u_parts.append(hj_i[ok_jw])
                    jw_v_parts.append(hw_i[ok_jw])
        if spec_jw_j:
            jw_u_parts.append(_np.asarray(spec_jw_j, dtype=_np.int32))
            jw_v_parts.append(_np.asarray(spec_jw_w, dtype=_np.int32))
        precomputed_jw_uv_np = (
            jw_u_parts[0] if len(jw_u_parts) == 1 else (_np.concatenate(jw_u_parts) if jw_u_parts else _np.empty(0, dtype=_np.int32)),
            jw_v_parts[0] if len(jw_v_parts) == 1 else (_np.concatenate(jw_v_parts) if jw_v_parts else _np.empty(0, dtype=_np.int32)),
        )

    # 4, 5, 6 Unified via Exact Branch Contraction over `(WIRE + EQUIP) \ TRANSFORMERS`!
    transformer_cids = {tc[0] for tc in transformer_clusters}
    xf_all_wires: dict[int, list[int]] = {tc[0]: [] for tc in transformer_clusters} if transformer_cids else {}
    xf_direct_buses: dict[int, list[int]] = {tc[0]: [] for tc in transformer_clusters} if transformer_cids else {}
    n_br_nodes = n_wires + n_clusters

    if use_np_br and handled_wc_vec and all_hit_w_np is not None and all_hit_c_np is not None:
        assert _np is not None and c_ent_cnt_arr is not None
        if cluster_is_breaker_arr is None:
            cluster_is_breaker_arr = _np.asarray(cluster_is_breaker, dtype=bool)
        if cluster_is_shunt_arr is None:
            cluster_is_shunt_arr = _np.asarray(cluster_is_shunt, dtype=bool)
        if transformer_cids and all_hit_c_np.size > 0:
            is_xf_c_arr = _np.zeros(n_clusters, dtype=bool)
            is_xf_c_arr[list(transformer_cids)] = True
            xf_hit_m = is_xf_c_arr[all_hit_c_np]
            if _np.any(xf_hit_m):
                for w_x, c_x in zip(all_hit_w_np[xf_hit_m].tolist(), all_hit_c_np[xf_hit_m].tolist()):
                    xf_all_wires[c_x].append(w_x)
            wc_w_br = all_hit_w_np[~xf_hit_m]
            wc_c_br = all_hit_c_np[~xf_hit_m] + n_wires
        else:
            wc_w_br = all_hit_w_np
            wc_c_br = all_hit_c_np + n_wires

        br_u_parts = list(ww_join_u_parts)
        br_v_parts = list(ww_join_v_parts)
        if wc_w_br.size > 0:
            br_u_parts.append(wc_w_br)
            br_v_parts.append(wc_c_br)
        if br_u_parts:
            br_u_all = br_u_parts[0] if len(br_u_parts) == 1 else _np.concatenate(br_u_parts)
            br_v_all = br_v_parts[0] if len(br_v_parts) == 1 else _np.concatenate(br_v_parts)
            br_roots = _uf_roots_np(n_br_nodes, br_u_all, br_v_all)
        else:
            br_roots = _np.arange(n_br_nodes, dtype=_np.int32)

        if transformer_cids:
            act_br_m = _np.ones(n_br_nodes, dtype=bool)
            for c_xf in transformer_cids:
                act_br_m[n_wires + c_xf] = False
            inv_br, n_branch_comps = _compact_root_ids_np(br_roots[act_br_m], n_br_nodes)
            comp_arr = _np.full(n_br_nodes, -1, dtype=_np.int32)
            comp_arr[act_br_m] = inv_br
        else:
            comp_arr, n_branch_comps = _compact_root_ids_np(br_roots, n_br_nodes)

        comp_of_node = comp_arr.tolist()
        comp_wire_cnt = (
            _np.bincount(comp_arr[:n_wires], minlength=n_branch_comps).astype(_np.int32).tolist()
            if n_wires > 0
            else [0] * n_branch_comps
        )
        c_comp_slice = comp_arr[n_wires:]
        c_non_xf = c_comp_slice >= 0
        c_comp_v = c_comp_slice[c_non_xf]
        comp_eq_ent_cnt = _np.bincount(c_comp_v, weights=c_ent_cnt_arr[c_non_xf], minlength=n_branch_comps).astype(_np.int32).tolist()
        comp_brk_cnt = _np.bincount(c_comp_v, weights=cluster_is_breaker_arr[c_non_xf].astype(_np.int32), minlength=n_branch_comps).astype(_np.int32).tolist()
        comp_has_shunt = (_np.bincount(c_comp_v, weights=cluster_is_shunt_arr[c_non_xf].astype(_np.int32), minlength=n_branch_comps) > 0).tolist()
    else:
        if use_np_br:
            assert _np is not None
            br_parent = list(range(n_br_nodes))
            for u_p, v_p in zip(ww_join_u_parts, ww_join_v_parts):
                for w_i, w_j in zip(u_p.tolist(), v_p.tolist()):
                    _br_union(w_i, w_j)
        if not transformer_cids:
            for w_e, c_e in zip(wc_edges_w, wc_edges_c):
                _br_union(w_e, n_wires + c_e)
        else:
            for w_e, c_e in zip(wc_edges_w, wc_edges_c):
                if c_e in transformer_cids:
                    xf_all_wires[c_e].append(w_e)
                else:
                    _br_union(w_e, n_wires + c_e)

        br_root_to_comp = [-1] * n_br_nodes
        comp_of_node = [-1] * n_br_nodes
        n_branch_comps = 0
        for u_br in range(n_br_nodes):
            if u_br >= n_wires and (u_br - n_wires) in transformer_cids:
                continue
            r_br = u_br
            while br_parent[r_br] != r_br:
                br_parent[r_br] = br_parent[br_parent[r_br]]
                r_br = br_parent[r_br]
            cid_br = br_root_to_comp[r_br]
            if cid_br < 0:
                cid_br = n_branch_comps
                br_root_to_comp[r_br] = cid_br
                n_branch_comps += 1
            comp_of_node[u_br] = cid_br

        comp_wire_cnt = [0] * n_branch_comps
        for w_i in range(n_wires):
            comp_wire_cnt[comp_of_node[w_i]] += 1

        comp_eq_ent_cnt = [0] * n_branch_comps
        comp_brk_cnt = [0] * n_branch_comps
        comp_has_shunt = [False] * n_branch_comps
        for c_i in range(n_clusters):
            if c_i in transformer_cids:
                continue
            cid_c = comp_of_node[n_wires + c_i]
            comp_eq_ent_cnt[cid_c] += _cluster_ent_len(c_i)
            brk_f = bool(cluster_is_breaker_arr[c_i]) if cluster_is_breaker_arr is not None else cluster_is_breaker[c_i]
            sh_f2 = bool(cluster_is_shunt_arr[c_i]) if cluster_is_shunt_arr is not None else cluster_is_shunt[c_i]
            if brk_f:
                comp_brk_cnt[cid_c] += 1
            if sh_f2:
                comp_has_shunt[cid_c] = True

    comp_buses: list[list[int]] = [[] for _ in range(n_branch_comps)]
    tap_pairs: Iterable[tuple[int, int]] = wire_bus_taps
    if bus_wire_uv_np is not None:
        bus_ids, wire_ids = bus_wire_uv_np
        tap_pairs = zip(bus_ids.tolist(), wire_ids.tolist())
    for b_i, w_i in tap_pairs:
        tb_l = comp_buses[comp_of_node[w_i]]
        if b_i not in tb_l:
            tb_l.append(b_i)
    for b_i, c_i in equip_bus_contacts:
        if c_i in transformer_cids:
            if b_i not in xf_direct_buses[c_i]:
                xf_direct_buses[c_i].append(b_i)
        else:
            tb_l = comp_buses[comp_of_node[n_wires + c_i]]
            if b_i not in tb_l:
                tb_l.append(b_i)

    # 4a. Busbar quotient UF over `G \ transformer_node_ids` (`O(n_buses)`)
    bus_uf = list(range(n_buses))

    def _bus_uf_find(bx: int) -> int:
        while bus_uf[bx] != bx:
            bus_uf[bx] = bus_uf[bus_uf[bx]]
            bx = bus_uf[bx]
        return bx

    for ba_e, bb_e in bus_bus_edges:
        rba, rbb = _bus_uf_find(ba_e), _bus_uf_find(bb_e)
        if rba != rbb:
            bus_uf[rbb] = rba
    for tb_l in comp_buses:
        if len(tb_l) >= 2:
            rb0 = _bus_uf_find(tb_l[0])
            for bk in tb_l[1:]:
                rbk = _bus_uf_find(bk)
                if rbk != rb0:
                    bus_uf[rbk] = rb0

    bus_comp_members: dict[int, list[int]] = {}
    for b_i in range(n_buses):
        bus_comp_members.setdefault(_bus_uf_find(b_i), []).append(b_i)

    def _reachable_buses_without_transformers(seed_wire_indices: Sequence[int]) -> list[int]:
        if not seed_wire_indices:
            return []
        out_b: set[int] = set()
        for w_idx in seed_wire_indices:
            tb_w = comp_buses[comp_of_node[w_idx]]
            if tb_w:
                out_b.update(bus_comp_members[_bus_uf_find(tb_w[0])])
        return sorted(out_b)

    transformer_terminal_failures: list[str] = []
    horiz_bus_indices = [b_i for b_i, bseg in enumerate(bus_segs) if abs(bseg[1] - bseg[3]) <= 1.0]
    horiz_bus_ys = {b_i: 0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) for b_i in horiz_bus_indices}

    for xf_ord, (_, xf_cy, hv_ws, lv_ws) in enumerate(transformer_clusters, start=1):
        hv_buses = _reachable_buses_without_transformers(hv_ws)
        lv_buses = _reachable_buses_without_transformers(lv_ws)
        has_upper_bus = any(0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) > xf_cy for b_i in hv_buses)
        has_any_bus_below = any(horiz_bus_ys[b_i] < xf_cy - 2.0 for b_i in horiz_bus_indices)
        has_lower_bus = any(0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) < xf_cy for b_i in lv_buses)
        if not hv_ws or not has_upper_bus:
            transformer_terminal_failures.append(f"xfmr_{xf_ord}_hv_terminal_disconnected_from_upper_bus")
        if not lv_ws or (has_any_bus_below and not has_lower_bus):
            transformer_terminal_failures.append(f"xfmr_{xf_ord}_lv_terminal_disconnected_from_lower_bus")

    # 4b. Verify distinct voltage-level busbars are NEVER directly shorted via WIRE/BUS/non-transformer paths
    bus_band_id: dict[int, int] = {}
    band_anchor_ys: list[float] = []
    vc_cy_arr = (
        0.5 * (cb_arr[valid_c_mask, 1] + cb_arr[valid_c_mask, 3])
        if (_np is not None and cb_arr is not None and valid_c_mask is not None)
        else None
    )
    for b_i in sorted(horiz_bus_indices, key=lambda idx: horiz_bus_ys[idx]):
        by = horiz_bus_ys[b_i]
        assigned: int | None = None
        for bid, anchor_y in enumerate(band_anchor_ys):
            y_lo, y_hi = min(by, anchor_y), max(by, anchor_y)
            same_xf_side = not any(y_lo < xf_cy < y_hi for _, xf_cy, _, _ in transformer_clusters)
            if 22.0 <= (y_hi - y_lo) <= 26.0:
                if vc_cy_arr is not None and _np is not None:
                    mid_equip_cnt = int(_np.sum((vc_cy_arr > y_lo + 1.5) & (vc_cy_arr < y_hi - 1.5)))
                else:
                    mid_equip_cnt = sum(
                        1
                        for cbb in cluster_bboxes
                        if cbb is not None and y_lo + 1.5 < 0.5 * (cbb[1] + cbb[3]) < y_hi - 1.5
                    )
            else:
                mid_equip_cnt = 0
            is_3_2_pair = same_xf_side and (22.0 <= (y_hi - y_lo) <= 26.0) and mid_equip_cnt >= 3
            if abs(by - anchor_y) <= 7.5 or is_3_2_pair:
                assigned = bid
                break
        if assigned is None:
            assigned = len(band_anchor_ys)
            band_anchor_ys.append(by)
        bus_band_id[b_i] = assigned

    next_band_id = len(band_anchor_ys)
    vert_bus_indices = [
        b_i for b_i, bseg in enumerate(bus_segs)
        if b_i not in bus_band_id and abs(bseg[0] - bseg[2]) <= 1.0
    ]
    unattached_vert_indices: list[int] = []
    for b_i in vert_bus_indices:
        bseg = bus_segs[b_i]
        touched_h_bands = {
            bus_band_id[h_i]
            for h_i in horiz_bus_indices
            if _segments_distance(bseg, bus_segs[h_i]) <= wire_join_tol_mm
        }
        if len(touched_h_bands) == 1:
            bus_band_id[b_i] = next(iter(touched_h_bands))
        elif len(touched_h_bands) == 0:
            unattached_vert_indices.append(b_i)

    vert_band_anchors: list[tuple[int, float, float, float]] = []
    for b_i in sorted(
        unattached_vert_indices,
        key=lambda idx: (0.5 * (bus_segs[idx][0] + bus_segs[idx][2]), min(bus_segs[idx][1], bus_segs[idx][3])),
    ):
        bseg = bus_segs[b_i]
        bx = 0.5 * (bseg[0] + bseg[2])
        by0, by1 = min(bseg[1], bseg[3]), max(bseg[1], bseg[3])
        assigned_v: int | None = None
        for idx_a, (bid, ax, ay0, ay1) in enumerate(vert_band_anchors):
            if abs(bx - ax) <= 7.5 and not (by1 < ay0 - 7.5 or by0 > ay1 + 7.5):
                assigned_v = bid
                vert_band_anchors[idx_a] = (bid, ax, min(ay0, by0), max(ay1, by1))
                break
        if assigned_v is None:
            assigned_v = next_band_id
            next_band_id += 1
            vert_band_anchors.append((assigned_v, bx, by0, by1))
        bus_band_id[b_i] = assigned_v

    shorted_band_pairs: set[tuple[int, int]] = set()
    if len(set(bus_band_id.values())) >= 2:
        for b_list_c in bus_comp_members.values():
            if len(b_list_c) < 2:
                continue
            bands_in_c = sorted({bus_band_id[b_i] for b_i in b_list_c if b_i in bus_band_id})
            for idx_b1 in range(len(bands_in_c) - 1):
                for idx_b2 in range(idx_b1 + 1, len(bands_in_c)):
                    shorted_band_pairs.add((bands_in_c[idx_b1], bands_in_c[idx_b2]))

    # 5. Global BUS reachability across contracted branches & transformers (`O(n_branch_comps + |T|)`)
    comp_vis = [bool(tb_l) for tb_l in comp_buses]
    xf_vis = {c_xf: bool(xf_direct_buses.get(c_xf)) for c_xf in transformer_cids}
    if transformer_clusters:
        changed_xf = True
        while changed_xf:
            changed_xf = False
            for c_xf in transformer_cids:
                w_list_xf = xf_all_wires[c_xf]
                if not xf_vis[c_xf]:
                    if any(comp_vis[comp_of_node[w_x]] for w_x in w_list_xf):
                        xf_vis[c_xf] = True
                        changed_xf = True
                if xf_vis[c_xf]:
                    for w_x in w_list_xf:
                        cid_x = comp_of_node[w_x]
                        if not comp_vis[cid_x]:
                            comp_vis[cid_x] = True
                            changed_xf = True

    bus_unreachable_equip_entities = sum(
        comp_eq_ent_cnt[k] for k in range(n_branch_comps) if not comp_vis[k]
    ) + sum(_cluster_ent_len(c_xf) for c_xf in transformer_cids if not xf_vis[c_xf])
    disconnected_wire_segments = sum(comp_wire_cnt[k] for k in range(n_branch_comps) if not comp_vis[k])
    fully_connected_clusters = max(
        0,
        n_clusters - detached_cluster_count - two_port_missing_terminal_count,
    )

    same_voltage_bus_shorts = _count_same_voltage_direct_bus_shorts(
        bus_segs,
        wire_segs,
        junction_centers,
        transformer_ys=[xf_cy for _, xf_cy, _, _ in transformer_clusters],
        jumper_wire_indices=jumper_wire_indices,
        wire_close_pairs=wire_close_pairs,
        wire_grid=wire_grid,
        wire_grid_cell_size=wire_cell_sz,
        wire_bboxes_override=wire_bboxes,
        precomputed_metallic_wire_edges=metallic_wire_edges,
        precomputed_bus_wire_edges=metallic_bus_wire_edges,
        junction_wire_candidates=junction_wire_cands,
        precomputed_metallic_wire_uv_np=precomputed_metallic_wire_uv_np,
        precomputed_junction_wire_uv_np=precomputed_jw_uv_np,
        precomputed_bus_wire_uv_np=metal_bus_wire_uv_np,
        junction_arr_override=j_arr_all,
    )
    wire_bus_crossing_count = _count_wire_piercing_busbar_violations(
        wire_segs,
        bus_segs,
        junction_centers,
        jumper_wire_indices=jumper_wire_indices,
        wire_close_pairs=wire_close_pairs,
        precomputed_aw_ep_edges=precomputed_aw_ep_edges,
        precomputed_aw_ep_uv_np=precomputed_aw_ep_uv_np,
        wire_bboxes_override=wire_bboxes if wire_bboxes else None,
        wire_bboxes_arr_override=wire_bboxes_arr,
        wire_arr_override=wire_arr,
        junction_arr_override=j_arr_all,
    )

    # 6. Reconstruct feeder-bay <-> bus-section/bridge <-> transformer-HV graph per voltage band
    band_branches: dict[int, list[tuple[int, list[int], int, bool, bool]]] = {}
    for comp_idx, tb_l in enumerate(comp_buses):
        if not tb_l:
            continue
        if len(tb_l) == 1 or (len(tb_l) == 2 and bus_band_id.get(tb_l[0]) == bus_band_id.get(tb_l[1])):
            bid_0 = bus_band_id.get(tb_l[0])
            if bid_0 is not None:
                band_branches.setdefault(bid_0, []).append(
                    (comp_idx, tb_l, comp_brk_cnt[comp_idx], comp_has_shunt[comp_idx], comp_wire_cnt[comp_idx] > 0)
                )
        else:
            touched_by_band: dict[int, list[int]] = {}
            for b_u in tb_l:
                bid_u = bus_band_id.get(b_u)
                if bid_u is not None:
                    touched_by_band.setdefault(bid_u, []).append(b_u)
            for bid_u, tb_list in touched_by_band.items():
                band_branches.setdefault(bid_u, []).append(
                    (comp_idx, tb_list, comp_brk_cnt[comp_idx], comp_has_shunt[comp_idx], comp_wire_cnt[comp_idx] > 0)
                )

    branch_down_xfmrs: dict[int, list[float]] = {}
    branch_up_xfmrs: dict[int, list[float]] = {}
    for _, xf_cy, hv_ws, lv_ws in transformer_clusters:
        for cid_h in {comp_of_node[w_i] for w_i in hv_ws if comp_of_node[w_i] >= 0}:
            branch_down_xfmrs.setdefault(cid_h, []).append(xf_cy)
        for cid_l in {comp_of_node[w_i] for w_i in lv_ws if comp_of_node[w_i] >= 0}:
            branch_up_xfmrs.setdefault(cid_l, []).append(xf_cy)

    sorted_horiz_bands = sorted(range(len(band_anchor_ys)), key=lambda bid: -band_anchor_ys[bid])
    band_stats_map: dict[int, dict[str, Any]] = {}
    section_balance_failures: list[str] = []
    for bid in sorted_horiz_bands:
        b_horiz = [b_i for b_i in horiz_bus_indices if bus_band_id.get(b_i) == bid]
        if not b_horiz:
            continue
        b_mean_y = sum(horiz_bus_ys[b_i] for b_i in b_horiz) / float(len(b_horiz))
        distinct_y_bars: list[float] = []
        for b_i in sorted(b_horiz, key=lambda idx_b: horiz_bus_ys[idx_b]):
            yb_val = horiz_bus_ys[b_i]
            if not any(abs(yb_val - y_ref) <= 1.5 for y_ref in distinct_y_bars):
                distinct_y_bars.append(yb_val)

        sec_parent = {b_i: b_i for b_i in b_horiz}

        def _sec_find(x_b: int) -> int:
            while sec_parent[x_b] != x_b:
                sec_parent[x_b] = sec_parent[sec_parent[x_b]]
                x_b = sec_parent[x_b]
            return x_b

        for pos_bi, b_a in enumerate(b_horiz):
            for b_b in b_horiz[pos_bi + 1 :]:
                if _segments_distance(bus_segs[b_a], bus_segs[b_b]) <= wire_join_tol_mm:
                    ra_s, rb_s = _sec_find(b_a), _sec_find(b_b)
                    if ra_s != rb_s:
                        sec_parent[rb_s] = ra_s

        bus_to_sec: dict[int, int] = {b_i: _sec_find(b_i) for b_i in b_horiz}
        for v_i in vert_bus_indices:
            if bus_band_id.get(v_i) != bid:
                continue
            for h_i in b_horiz:
                if _segments_distance(bus_segs[v_i], bus_segs[h_i]) <= wire_join_tol_mm:
                    bus_to_sec[v_i] = bus_to_sec[h_i]
                    break
        unique_secs = sorted(
            set(bus_to_sec.values()),
            key=lambda s_id: min(min(bus_segs[b_i][0], bus_segs[b_i][2]) for b_i in b_horiz if bus_to_sec[b_i] == s_id),
        )

        tie_branches = 0
        tie_breakers = 0
        feeder_branches = 0
        feeder_breaker_branches = 0
        tx_hv_branches = 0
        tx_hv_breaker_branches = 0
        tx_lv_branches = 0

        sec_feeders = {s_id: 0 for s_id in unique_secs}
        sec_unbreakered_feeders = {s_id: 0 for s_id in unique_secs}
        sec_tx_hv = {s_id: 0 for s_id in unique_secs}
        sec_tx_lv = {s_id: 0 for s_id in unique_secs}
        sec_shunts = {s_id: 0 for s_id in unique_secs}
        single_bar_shunt_bars: list[int] = []

        for comp_idx, touched_b, comp_brk_cnt, comp_has_shunt, comp_has_wire in band_branches.get(bid, ()):
            touched_secs: Sequence[int] | set[int]
            if len(touched_b) == 1:
                section = bus_to_sec.get(touched_b[0])
                touched_secs = () if section is None else (section,)
            else:
                touched_secs = {bus_to_sec[b_i] for b_i in touched_b if b_i in bus_to_sec}
            down_cys = branch_down_xfmrs.get(comp_idx)
            down_cnt = sum(1 for xf_cy in down_cys if xf_cy < b_mean_y) if down_cys else 0
            up_cys = branch_up_xfmrs.get(comp_idx)
            up_cnt = sum(1 for xf_cy in up_cys if xf_cy > b_mean_y) if up_cys else 0

            if len(distinct_y_bars) == 2 and comp_has_shunt and down_cnt == 0 and up_cnt == 0:
                touched_bar_ids = {
                    min(range(len(distinct_y_bars)), key=lambda k: abs(horiz_bus_ys[b_i] - distinct_y_bars[k]))
                    for b_i in touched_b
                    if b_i in horiz_bus_ys
                }
                if len(touched_bar_ids) == 1:
                    single_bar_shunt_bars.append(next(iter(touched_bar_ids)))

            if len(touched_secs) >= 2 and down_cnt == 0 and up_cnt == 0:
                tie_branches += 1
                tie_breakers += comp_brk_cnt
            elif down_cnt > 0:
                tx_hv_branches += down_cnt
                if comp_brk_cnt >= 1:
                    tx_hv_breaker_branches += down_cnt
                for s_id in touched_secs:
                    sec_tx_hv[s_id] += down_cnt
            elif up_cnt > 0:
                tx_lv_branches += up_cnt
                for s_id in touched_secs:
                    sec_tx_lv[s_id] += up_cnt
            elif comp_has_shunt:
                for s_id in touched_secs:
                    sec_shunts[s_id] += 1
            elif comp_has_wire:
                feeder_branches += 1
                if comp_brk_cnt >= 1:
                    feeder_breaker_branches += 1
                for s_id in touched_secs:
                    sec_feeders[s_id] += 1
                    if comp_brk_cnt == 0:
                        sec_unbreakered_feeders[s_id] += 1

        if len(distinct_y_bars) == 1 and len(unique_secs) >= 2:
            if any(cnt >= 2 for cnt in sec_unbreakered_feeders.values()):
                section_balance_failures.append(
                    f"multiple_unbreakered_feeders_shorted_on_section(band={bid},counts={[sec_unbreakered_feeders[s] for s in unique_secs]})"
                )
            if feeder_branches >= len(unique_secs) and min(sec_feeders.values()) == 0:
                section_balance_failures.append(
                    f"split_bus_feeder_imbalance(band={bid},sections={[sec_feeders[s] for s in unique_secs]})"
                )
            if tx_hv_branches >= len(unique_secs) and min(sec_tx_hv.values()) == 0:
                section_balance_failures.append(
                    f"split_bus_transformer_hv_imbalance(band={bid},sections={[sec_tx_hv[s] for s in unique_secs]})"
                )
            if tx_lv_branches >= len(unique_secs) and min(sec_tx_lv.values()) == 0:
                section_balance_failures.append(
                    f"split_bus_transformer_lv_imbalance(band={bid},sections={[sec_tx_lv[s] for s in unique_secs]})"
                )
            if (feeder_branches + tx_hv_branches + tx_lv_branches) >= len(unique_secs) and any(
                (sec_feeders[s] + sec_tx_hv[s] + sec_tx_lv[s] + sec_shunts[s]) == 0 for s in unique_secs
            ):
                section_balance_failures.append(f"dangling_empty_bus_section(band={bid})")

        if len(distinct_y_bars) == 2 and len(single_bar_shunt_bars) >= 2 and len(set(single_bar_shunt_bars)) < 2:
            section_balance_failures.append(f"double_bus_pt_imbalance(band={bid})")

        bar_gap_mm = abs(distinct_y_bars[-1] - distinct_y_bars[0]) if len(distinct_y_bars) >= 2 else 0.0
        mid_breaker_cnt = 0
        if len(distinct_y_bars) >= 2:
            y_bar_lo, y_bar_hi = min(distinct_y_bars), max(distinct_y_bars)
            if cb_arr is not None and valid_c_mask is not None and cluster_is_breaker_arr is not None and _np is not None:
                brk_m = valid_c_mask & cluster_is_breaker_arr
                if _np.any(brk_m):
                    cy_b = 0.5 * (cb_arr[brk_m, 1] + cb_arr[brk_m, 3])
                    mid_breaker_cnt = int(_np.sum((cy_b > y_bar_lo + 1.0) & (cy_b < y_bar_hi - 1.0)))
            else:
                for c_idx_b, cbb_b in enumerate(cluster_bboxes):
                    if not cluster_is_breaker[c_idx_b] or cbb_b is None:
                        continue
                    if y_bar_lo + 1.0 < 0.5 * (cbb_b[1] + cbb_b[3]) < y_bar_hi - 1.0:
                        mid_breaker_cnt += 1

        band_stats_map[bid] = {
            "band_id": bid,
            "band_y_mm": round(b_mean_y, 2),
            "parallel_bar_count": len(distinct_y_bars),
            "bar_gap_mm": round(bar_gap_mm, 2),
            "mid_breaker_count": mid_breaker_cnt,
            "section_count": len(unique_secs),
            "bridge_tie_branch_count": tie_branches,
            "bridge_tie_breaker_count": tie_breakers,
            "feeder_branch_count": feeder_branches,
            "feeder_breaker_branch_count": feeder_breaker_branches,
            "transformer_hv_branch_count": tx_hv_branches,
            "transformer_hv_breaker_branch_count": tx_hv_breaker_branches,
            "section_feeder_counts": [sec_feeders[s] for s in unique_secs],
            "section_transformer_hv_counts": [sec_tx_hv[s] for s in unique_secs],
        }

    def _reconstruct_band_topology(st: Mapping[str, Any]) -> str:
        par_cnt = int(st["parallel_bar_count"])
        sec_cnt = int(st["section_count"])
        tie_brk = int(st["bridge_tie_breaker_count"])
        f_cnt = int(st["feeder_branch_count"])
        f_brk = int(st["feeder_breaker_branch_count"])
        t_cnt = int(st["transformer_hv_branch_count"])
        t_brk = int(st["transformer_hv_breaker_branch_count"])
        b_gap = float(st.get("bar_gap_mm", 0.0))
        m_brk = int(st.get("mid_breaker_count", 0))
        if par_cnt == 2:
            if b_gap >= 18.0 and m_brk >= 3:
                return "one_and_half"
            if b_gap < 15.0:
                return "double"
            return "double_non_matching"
        if par_cnt == 1:
            if sec_cnt == 1:
                return "single"
            if sec_cnt >= 2 and tie_brk >= 1:
                unbrk_f = f_cnt - f_brk
                if f_cnt >= 1 and t_cnt >= 1 and t_brk == 0 and f_brk == f_cnt:
                    return "inner_bridge"
                if f_cnt >= 1 and t_cnt >= 1 and t_brk == t_cnt and unbrk_f == min(f_cnt, sec_cnt):
                    return "outer_bridge"
                if (f_cnt == 0 or f_brk == f_cnt) and (t_cnt == 0 or t_brk == t_cnt):
                    return "sectionalized"
        return "non_matching"

    band_required_bridge: dict[int, str] = {}
    band_required_non_bridge: dict[int, str] = {}
    bridge_topology_failures: list[str] = []
    explicit_override = False

    if isinstance(expected_topology, str):
        tm = _normalize_topology_expectation_token(expected_topology)
        if tm in ("inner_bridge", "outer_bridge"):
            explicit_override = True
            cand_bids = [
                bid
                for bid in sorted_horiz_bands
                if bid in band_stats_map
                and band_stats_map[bid]["parallel_bar_count"] == 1
                and band_stats_map[bid]["section_count"] >= 2
            ]
            if cand_bids:
                band_required_bridge[cand_bids[0]] = tm
            elif sorted_horiz_bands:
                band_required_bridge[sorted_horiz_bands[0]] = tm
            else:
                bridge_topology_failures.append(
                    f"BRIDGE_BREAKER_PLACEMENT_INVERTED(expected={tm},no_horizontal_bus_sections=true)"
                )
        elif tm is not None:
            explicit_override = True
            if sorted_horiz_bands:
                band_required_non_bridge[sorted_horiz_bands[0]] = tm
            else:
                bridge_topology_failures.append(f"TOPOLOGY_MISMATCH(expected={tm},no_horizontal_bus_bands=true)")
    elif isinstance(expected_topology, Sequence):
        for lvl_i, raw_t in enumerate(expected_topology):
            tm = _normalize_topology_expectation_token(raw_t)
            if tm is None:
                continue
            explicit_override = True
            if lvl_i < len(sorted_horiz_bands):
                if tm in ("inner_bridge", "outer_bridge"):
                    band_required_bridge[sorted_horiz_bands[lvl_i]] = tm
                else:
                    band_required_non_bridge[sorted_horiz_bands[lvl_i]] = tm
            else:
                if tm in ("inner_bridge", "outer_bridge"):
                    bridge_topology_failures.append(
                        f"BRIDGE_BREAKER_PLACEMENT_INVERTED(expected={tm},missing_level_band={lvl_i})"
                    )
                else:
                    bridge_topology_failures.append(f"TOPOLOGY_MISMATCH(expected={tm},missing_level_band={lvl_i})")

    if not explicit_override and sorted_horiz_bands:
        local_band_modes: dict[int, set[str]] = {bid: set() for bid in sorted_horiz_bands}
        global_text_modes: set[str] = set()
        for t_str, _tx, ty in text_items:
            if "桥" not in t_str and "bridge" not in t_str.lower():
                continue
            modes = _parse_bridge_modes_in_text(t_str)
            if not modes:
                continue
            global_text_modes.update(modes)
            nearest_bid = min(
                sorted_horiz_bands,
                key=lambda bid: abs(ty - band_stats_map[bid]["band_y_mm"]) if bid in band_stats_map else float("inf"),
            )
            if nearest_bid in band_stats_map and abs(ty - band_stats_map[nearest_bid]["band_y_mm"]) <= 30.0:
                local_band_modes[nearest_bid].update(modes)

        for bid, lmodes in local_band_modes.items():
            if len(lmodes) > 1:
                bridge_topology_failures.append(
                    f"BRIDGE_BREAKER_PLACEMENT_INVERTED(conflicting_local_bridge_labels={sorted(lmodes)})"
                )
            elif len(lmodes) == 1:
                band_required_bridge[bid] = next(iter(lmodes))

        if len(global_text_modes) == 1:
            g_mode = next(iter(global_text_modes))
            if not band_required_bridge:
                cand_bids = [
                    bid
                    for bid in sorted_horiz_bands
                    if bid in band_stats_map
                    and band_stats_map[bid]["parallel_bar_count"] == 1
                    and band_stats_map[bid]["section_count"] >= 2
                ]
                target_bid = cand_bids[0] if cand_bids else sorted_horiz_bands[0]
                band_required_bridge[target_bid] = g_mode
        elif len(global_text_modes) > 1 and len(set(band_required_bridge.values())) <= 1:
            # Title block says one bridge mode (e.g. 内桥) while diagram bridge label says the opposite (e.g. 外桥QF)
            bridge_topology_failures.append(
                f"BRIDGE_BREAKER_PLACEMENT_INVERTED(conflicting_title_and_bridge_labels={sorted(global_text_modes)})"
            )

    bridge_topology_checks: list[dict[str, Any]] = []
    for bid, req_mode in band_required_bridge.items():
        st = band_stats_map.get(bid)
        if st is None:
            bridge_topology_failures.append(f"BRIDGE_BREAKER_PLACEMENT_INVERTED(expected={req_mode},missing_bus_band={bid})")
            continue
        f_cnt = int(st["feeder_branch_count"])
        f_brk = int(st["feeder_breaker_branch_count"])
        t_cnt = int(st["transformer_hv_branch_count"])
        t_brk = int(st["transformer_hv_breaker_branch_count"])
        tie_brk = int(st["bridge_tie_breaker_count"])
        sec_cnt = int(st["section_count"])
        par_cnt = int(st["parallel_bar_count"])
        unbrk_f = f_cnt - f_brk

        if req_mode == "inner_bridge":
            # 内桥: circuit breakers on incoming feeder bays, disconnector-only on main-transformer HV branches;
            # a valid bridge substation requires >= 1 incoming feeder branch AND >= 1 main-transformer HV branch!
            mode_ok = (
                par_cnt == 1
                and sec_cnt >= 2
                and tie_brk >= 1
                and f_cnt >= 1
                and t_cnt >= 1
                and t_brk == 0
                and f_brk == f_cnt
            )
        else:
            # 外桥: circuit breakers on main-transformer HV branches, 1 unbreakered main bridge incoming line
            # per bridge section (`unbrk_f == min(f_cnt, sec_cnt)`), and breakers on any 3rd+ expansion bays!
            mode_ok = (
                par_cnt == 1
                and sec_cnt >= 2
                and tie_brk >= 1
                and f_cnt >= 1
                and t_cnt >= 1
                and unbrk_f == min(f_cnt, sec_cnt)
                and t_brk == t_cnt
            )

        inferred_actual = (
            "inner_bridge"
            if (par_cnt == 1 and sec_cnt >= 2 and tie_brk >= 1 and f_cnt >= 1 and t_cnt >= 1 and f_brk == f_cnt and t_brk == 0)
            else (
                "outer_bridge"
                if (
                    par_cnt == 1
                    and sec_cnt >= 2
                    and tie_brk >= 1
                    and f_cnt >= 1
                    and t_cnt >= 1
                    and unbrk_f == min(f_cnt, sec_cnt)
                    and t_brk == t_cnt
                )
                else _reconstruct_band_topology(st)
            )
        )
        bridge_topology_checks.append(
            {
                **st,
                "expected_bridge_topology": req_mode,
                "reconstructed_bridge_topology": inferred_actual,
                "passed": mode_ok,
            }
        )
        if not mode_ok:
            bridge_topology_failures.append(
                f"BRIDGE_BREAKER_PLACEMENT_INVERTED("
                f"expected={req_mode},actual={inferred_actual},"
                f"feeder_breakers={f_brk}/{f_cnt},"
                f"transformer_hv_breakers={t_brk}/{t_cnt},"
                f"bridge_tie_breakers={tie_brk})"
            )

    for bid, req_nb in band_required_non_bridge.items():
        st = band_stats_map.get(bid)
        if st is None:
            bridge_topology_failures.append(f"TOPOLOGY_MISMATCH(expected={req_nb},missing_bus_band={bid})")
            continue
        actual_nb = _reconstruct_band_topology(st)
        # Reject sectionalized busbars that carry explicit 内桥/外桥 labels; NEVER silently forgive missing transformer HV breakers (`actual_nb == "inner_bridge"`)!
        if req_nb == "sectionalized" and actual_nb == "sectionalized":
            has_br_lbl = any(
                bool(_parse_bridge_modes_in_text(ts)) and abs(ty - float(st["band_y_mm"])) <= 30.0
                for ts, _tx, ty in text_items
            )
            if has_br_lbl:
                actual_nb = "bridge_labeled_sectionalized"
        if actual_nb != req_nb:
            bridge_topology_failures.append(
                f"TOPOLOGY_MISMATCH(band={bid},expected={req_nb},actual={actual_nb})"
            )

    return {
        "equip_cluster_count": n_clusters,
        "connected_equip_cluster_count": fully_connected_clusters,
        "detached_equip_cluster_count": detached_cluster_count,
        "detached_equip_entity_count": detached_entity_count,
        "two_port_missing_terminal_count": two_port_missing_terminal_count,
        "transformer_cluster_count": len(transformer_clusters),
        "transformer_terminal_failures": transformer_terminal_failures,
        "cross_voltage_short_count": len(shorted_band_pairs),
        "same_voltage_bus_short_count": same_voltage_bus_shorts,
        "wire_bus_crossing_count": wire_bus_crossing_count,
        "section_balance_failures": section_balance_failures,
        # Reuse the measured branches in top-to-bottom order. A balanced
        # section check alone cannot establish that every feeder was seen.
        "bus_band_counts": list(band_stats_map.values()),
        "bus_unreachable_equip_entity_count": bus_unreachable_equip_entities,
        "disconnected_wire_segment_count": disconnected_wire_segments,
        "bridge_topology_checks": bridge_topology_checks,
        "bridge_topology_failures": bridge_topology_failures,
    }


def find_axis_crossings(
    segments: list[tuple[float, float, float, float]],
    *,
    segments_arr: Any | None = None,
) -> list[tuple[float, float]]:
    if _np is not None and (segments_arr is not None or len(segments) >= 64):
        arr = segments_arr if segments_arr is not None else _segment_rows(segments)
        if arr.shape[0] == 0:
            return []
        if _sld_graph is not None and arr.shape[0] >= 512:
            raw = _sld_graph.crossings(arr)
            if raw is not None:
                return sorted(
                    (round(x, 3), round(y, 3))
                    for x, y in _np.frombuffer(raw, dtype=_np.float64).reshape(-1, 2).tolist()
                )
        is_h = _np.abs(arr[:, 1] - arr[:, 3]) < 1e-6
        is_v = _np.abs(arr[:, 0] - arr[:, 2]) < 1e-6
        only_h = is_h & ~is_v
        only_v = is_v & ~is_h
        if not _np.any(only_h) or not _np.any(only_v):
            return []
        h_arr = arr[only_h]
        v_arr = arr[only_v]
        hy_arr = h_arr[:, 1]
        hx1_arr = _np.minimum(h_arr[:, 0], h_arr[:, 2])
        hx2_arr = _np.maximum(h_arr[:, 0], h_arr[:, 2])

        vx_raw = v_arr[:, 0]
        vy1_raw = _np.minimum(v_arr[:, 1], v_arr[:, 3])
        vy2_raw = _np.maximum(v_arr[:, 1], v_arr[:, 3])
        v_ord = _np.argsort(vx_raw, kind="stable")
        vx_s = vx_raw[v_ord]
        vy1_s = vy1_raw[v_ord]
        vy2_s = vy2_raw[v_ord]

        lo_arr = _np.searchsorted(vx_s, hx1_arr, side="right")
        hi_arr = _np.searchsorted(vx_s, hx2_arr, side="left")
        span_h = _np.flatnonzero(hi_arr > lo_arr)
        if span_h.size == 0:
            return []
        cnts_xv = hi_arr[span_h] - lo_arr[span_h]
        tot_xv = int(_np.sum(cnts_xv))
        if tot_xv <= 2_500_000:
            # Long frame or bus spans can cross nearly every vertical's X.
            # Slice them directly instead of expanding every candidate pair.
            long_spans = cnts_xv > 1024
            crossings_vec = []
            for h_idx in span_h[long_spans]:
                lo_i, hi_i = lo_arr[h_idx], hi_arr[h_idx]
                hy_v = hy_arr[h_idx]
                hit = (vy1_s[lo_i:hi_i] < hy_v) & (hy_v < vy2_s[lo_i:hi_i])
                crossings_vec.extend(
                    (round(x, 3), round(float(hy_v), 3)) for x in vx_s[lo_i:hi_i][hit].tolist()
                )
            span_h = span_h[~long_spans]
            cnts_xv = cnts_xv[~long_spans]
            h_rep = _np.repeat(span_h, cnts_xv)
            v_idx = _np.arange(h_rep.size) + _np.repeat(hi_arr[span_h] - _np.cumsum(cnts_xv), cnts_xv)
            hy_rep = hy_arr[h_rep]
            hit_xv = (vy1_s[v_idx] < hy_rep) & (hy_rep < vy2_s[v_idx])
            crossings_vec.extend(
                (round(float(x_v), 3), round(float(y_v), 3))
                for x_v, y_v in zip(vx_s[v_idx[hit_xv]].tolist(), hy_rep[hit_xv].tolist())
            )
            crossings_vec.sort()
            return crossings_vec
        crossings_np: list[tuple[float, float]] = []
        for h_idx in span_h.tolist():
            lo_i = int(lo_arr[h_idx])
            hi_i = int(hi_arr[h_idx])
            hy_v = float(hy_arr[h_idx])
            hit_v = _np.flatnonzero((vy1_s[lo_i:hi_i] < hy_v) & (hy_v < vy2_s[lo_i:hi_i]))
            if hit_v.size > 0:
                hy_rnd = round(hy_v, 3)
                for off_v in hit_v.tolist():
                    crossings_np.append((round(float(vx_s[lo_i + off_v]), 3), hy_rnd))
        crossings_np.sort()
        return crossings_np

    horiz: list[tuple[float, float, float]] = []
    vert: list[tuple[float, float, float]] = []
    for x1, y1, x2, y2 in segments:
        h = abs(y1 - y2) < 1e-6
        v = abs(x1 - x2) < 1e-6
        if h == v:
            continue
        if h:
            hx1, hx2 = (x1, x2) if x1 <= x2 else (x2, x1)
            horiz.append((y1, hx1, hx2))
        else:
            vy1, vy2 = (y1, y2) if y1 <= y2 else (y2, y1)
            vert.append((x1, vy1, vy2))
    if not horiz or not vert:
        return []
    vert.sort(key=lambda item: item[0])
    v_xs = [item[0] for item in vert]
    crossings: list[tuple[float, float]] = []
    for hy, hx1, hx2 in horiz:
        lo_i = bisect_right(v_xs, hx1)
        hi_i = bisect_left(v_xs, hx2)
        for vi in range(lo_i, hi_i):
            vx, vy1, vy2 = vert[vi]
            if vy1 < hy < vy2:
                crossings.append((round(vx, 3), round(hy, 3)))
    crossings.sort()
    return crossings


def _infer_expected_transformers_from_expectations(expectations: Sequence[tuple[str, int]]) -> int:
    """Infer expected main-transformer count from label expectations without double-counting overlapping tokens."""
    dedup: dict[str, int] = {}
    for pat, exp_n in expectations:
        p_cf = str(pat).strip().casefold()
        n_val = int(exp_n)
        if n_val > 0 and ("主变" in p_cf or "transformer" in p_cf):
            dedup[p_cf] = max(dedup.get(p_cf, 0), n_val)
    if not dedup:
        return 0
    pats = list(dedup.keys())
    minimal_sum = sum(
        dedup[p] for p in pats if not any(other != p and other in p for other in pats)
    )
    maximal_sum = sum(
        dedup[p] for p in pats if not any(other != p and p in other for other in pats)
    )
    return max(minimal_sum, maximal_sum)


def parse_sld_expectation(raw: str) -> tuple[str, int]:
    if not isinstance(raw, str) or "=" not in raw:
        raise ValueError(f"expectation must be PATTERN=COUNT, got {raw!r}")
    pattern, count = raw.rsplit("=", 1)
    pattern = pattern.strip()
    if not pattern:
        raise ValueError("empty text pattern in expectation")
    try:
        expected = int(count)
    except ValueError as exc:
        raise ValueError(f"COUNT must be an integer in {raw!r}") from exc
    if expected < 0:
        raise ValueError(f"COUNT must be a non-negative integer in {raw!r}")
    return pattern, expected


class _FastSldEntity:
    """Lightweight flat-DXF entity record for zero-DOM SLD auditing."""

    __slots__ = ("_dtype", "_has_tb_xdata", "_fast_text_bbox")

    def __init__(
        self,
        dtype: str,
        has_tb_xdata: bool = False,
        fast_text_bbox: tuple[float, float, float, float] | None = None,
    ) -> None:
        self._dtype = dtype
        self._has_tb_xdata = has_tb_xdata
        self._fast_text_bbox = fast_text_bbox

    def dxftype(self) -> str:
        return self._dtype

    def has_xdata(self, appid: str) -> bool:
        return self._has_tb_xdata if appid == "CAD_TITLEBLOCK" else False


class _FloatBytesCache(dict):  # type: ignore[type-arg]
    """C-dispatched memoizing `bytes -> float` converter exploiting repeated SLD bay coordinates."""

    def __missing__(self, key: bytes) -> float:
        val = float(key)
        self[key] = val
        return val


_FAST_LINE_ENT = _FastSldEntity("LINE")
_FAST_CIRCLE_ENT = _FastSldEntity("CIRCLE")
_FAST_ARC_ENT = _FastSldEntity("ARC")
_FAST_LWPOLY_ENT = _FastSldEntity("LWPOLYLINE")
_ITEM0 = itemgetter(0)
_ITEM1 = itemgetter(1)
_IG1234 = itemgetter(1, 2, 3, 4)
_IG2345 = itemgetter(2, 3, 4, 5)


class _FastSegArrayView(Sequence[tuple[float, float, float, float]]):
    """Zero-copy `Sequence[(x1, y1, x2, y2)]` wrapper around a `(N, 4)` float64 NumPy array."""

    __slots__ = ("_arr", "_rows")

    def __init__(self, arr: Any) -> None:
        self._arr = arr
        self._rows: list[tuple[float, float, float, float]] | None = None

    def __len__(self) -> int:
        return int(self._arr.shape[0])

    def __bool__(self) -> bool:
        return int(self._arr.shape[0]) > 0

    def __getitem__(self, idx: int) -> tuple[float, float, float, float]:  # type: ignore[override]
        r = self._arr[idx]
        return (float(r[0]), float(r[1]), float(r[2]), float(r[3]))

    def __iter__(self):
        if self._rows is None:
            self._rows = [(r[0], r[1], r[2], r[3]) for r in self._arr.tolist()]
        return iter(self._rows)

_FAST_SLD_CACHE_MAX = 16
try:
    from ._sld_ascii import parse_entities as _decode_sld_lines
except ImportError:
    _decode_sld_lines = None


_FAST_SLD_CACHE_LOCK = threading.Lock()
_FAST_SLD_CACHE: OrderedDict[DXFContentKey, dict[str, Any]] = OrderedDict()
_SLD_OVERLAP_BYTES = 2 * 1024 * 1024
_SLD_DIGEST_SLOT = threading.Lock()
_FAST_ALLOWED_TYPES = frozenset({"LINE", "CIRCLE", "ARC", "TEXT", "LWPOLYLINE"})
_DXF_CODE_MAP: dict[str, int] = {}
for _c_num in (0, 1, 2, 3, 5, 6, 7, 8, 10, 11, 20, 21, 30, 31, 38, 39, 40, 41, 42, 43, 48, 50, 51, 60, 62, 67, 70, 71, 72, 73, 90, 100, 210, 220, 230, 330, 370, 410, 1000, 1001, 1002, 1070, 1071):
    _DXF_CODE_MAP[str(_c_num)] = _c_num
    _DXF_CODE_MAP[f"{_c_num:3d}"] = _c_num
    _DXF_CODE_MAP[f" {_c_num}"] = _c_num
    _DXF_CODE_MAP[f"  {_c_num}"] = _c_num

_FAST_LINE_RE = re.compile(
    r"  0\nLINE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbLine\n"
    r" 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+(?=\n  0\n|\Z)"
)
_FAST_CIRCLE_RE = re.compile(
    r"  0\nCIRCLE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n"
    r" 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)(?=\n  0\n|\Z)"
)
_FAST_ARC_RE = re.compile(
    r"  0\nARC\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n"
    r" 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n100\nAcDbArc\n 50\n([^\n]+)\n 51\n([^\n]+)(?=\n  0\n|\Z)"
)
_FAST_TEXT_RE = re.compile(
    r"  0\nTEXT\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbText\n"
    r" 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n  1\n([^\n]*)"
    r"(?:\n 50\n([^\n]+))?\n  7\n[^\n]+(?:\n 72\n([^\n]+))?\n"
    r" 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+\n100\nAcDbText\n 73\n([^\n]+)"
    r"(\n1001\nCAD_TITLEBLOCK\n1000\n[^\n]+)?(?=\n  0\n|\Z)"
)
_FAST_COMB_ENT_RE = re.compile(
    r"  0\n(?:"
    r"LINE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbLine\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+"
    r"|CIRCLE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)"
    r"|TEXT\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbText\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n  1\n([^\n]*)(?:\n 50\n([^\n]+))?\n  7\n[^\n]+(?:\n 72\n([^\n]+))?\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+\n100\nAcDbText\n 73\n([^\n]+)(\n1001\nCAD_TITLEBLOCK\n1000\n[^\n]+)?"
    r"|ARC\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n100\nAcDbArc\n 50\n([^\n]+)\n 51\n([^\n]+)"
    r")(?=\n  0\n|\Z)"
)
_FAST_LINE_BYTES_RE = re.compile(
    rb"  0\nLINE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbLine\n"
    rb" 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+(?=\n  0\n|\Z)"
)
_FAST_NONLINE_BYTES_RE = re.compile(
    rb"  0\n(?:"
    rb"CIRCLE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)"
    rb"|TEXT\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbText\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n  1\n([^\n]*)(?:\n 50\n([^\n]+))?\n  7\n[^\n]+(?:\n 72\n([^\n]+))?\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+\n100\nAcDbText\n 73\n([^\n]+)(\n1001\nCAD_TITLEBLOCK\n1000\n[^\n]+)?"
    rb"|ARC\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)\n100\nAcDbArc\n 50\n([^\n]+)\n 51\n([^\n]+)"
    rb")(?=\n  0\n|\Z)"
)


_SLD_HEADER_VERSION = re.compile(rb"\$ACADVER[ \t]*\r?\n[ \t]*1[ \t]*\r?\n[ \t]*AC(\d{4})[ \t]*\r?\n")


def _flat_curve_text_records(
    matches: Iterable[tuple[bytes, ...]], flt: Callable[[bytes], float]
) -> Iterator[tuple[Any, ...]]:
    """Map regex captures to the same CIRCLE, TEXT and ARC tuples as the optional decoder."""
    for row in matches:
        if row[0]:
            yield row[0], flt(row[1]), flt(row[2]), flt(row[3])
        elif row[4]:
            yield (
                row[4], flt(row[5]), flt(row[6]), flt(row[7]), row[8],
                flt(row[9]) if row[9] else 0.0, int(row[10]) if row[10] else 0,
                flt(row[11]), flt(row[12]), int(row[13]), row[14],
            )
        else:
            yield row[15], flt(row[16]), flt(row[17]), flt(row[18]), flt(row[19]), flt(row[20])


def _try_fast_parse_ascii_sld(
    raw_bytes: bytes,
    cache_key: DXFContentKey,
) -> dict[str, Any] | None:
    """Fast C-slice extractor for flat ASCII SLD DXFs; returns `None` to fall back to `ezdxf` on any complex/binary entity."""
    if cache_key[1] != len(raw_bytes):
        return None
    with _FAST_SLD_CACHE_LOCK:
        cached = _FAST_SLD_CACHE.get(cache_key)
        if cached is not None:
            _FAST_SLD_CACHE.move_to_end(cache_key)
            return cached

    snapshot = _parse_sld_snapshot(raw_bytes)
    if snapshot is not None:
        _remember_sld_snapshot(cache_key, snapshot)
    return snapshot


def _parse_sld_snapshot(raw_bytes: bytes) -> dict[str, Any] | None:
    if not 0 < len(raw_bytes) <= DEFAULT_MAX_INPUT_BYTES:
        return None
    if raw_bytes.startswith(BINARY_DXF_SENTINEL):
        return None

    has_cr = b"\r" in raw_bytes
    b_ent_idx = raw_bytes.find(b"\nENTITIES\n")
    if b_ent_idx < 0 and has_cr:
        b_ent_idx = raw_bytes.find(b"\nENTITIES\r\n")
    if b_ent_idx < 0:
        return None
    # UTF-8 is mandatory only from R2007 (AC1021). Earlier DXFs need the
    # declared code page and may contain escaped R12 labels. Leave headerless
    # entity streams on their existing path.
    version_pos = raw_bytes.find(b"$ACADVER", 0, b_ent_idx)
    if version_pos >= 0:
        version = _SLD_HEADER_VERSION.match(raw_bytes, version_pos, b_ent_idx)
        if version is None or version[1] < b"1021":
            return None
    elif raw_bytes.find(b"\nHEADER", 0, b_ent_idx) >= 0:
        return None
    b_body_start = raw_bytes.find(b"\n", b_ent_idx + 1) + 1
    parsed_lines = None
    if (
        not has_cr
        and _np is not None
        and _decode_sld_lines is not None
        and len(raw_bytes) - b_body_start >= 4096
        and raw_bytes.startswith(b"  0\n", b_body_start)
    ):
        parsed_lines = _decode_sld_lines(
            raw_bytes, b_body_start, len(raw_bytes), DEFAULT_MAX_DXF_ENTITIES, DEFAULT_MAX_ABS_COORD, True
        )
    # The native pass verifies ENDSEC at an entity boundary, avoiding a
    # separate search over the entire section. Keep the original offsets
    # for the generic reader if any non-LINE record requires fallback.
    b_endsec_idx = parsed_lines[5] + 4 if parsed_lines is not None else raw_bytes.find(b"\nENDSEC\n", b_body_start)
    if b_endsec_idx < 0 and has_cr:
        b_endsec_idx = raw_bytes.find(b"\nENDSEC\r\n", b_body_start)
    if b_endsec_idx < 0:
        return None
    b_prev_nl = raw_bytes.rfind(b"\n", b_body_start, b_endsec_idx)
    fast_b_ent_count = -1
    zero_copy_src = False
    body_start = 0
    ent_body = ""
    prev_nl = 0
    can_try_bytes_bulk = False
    if b_prev_nl >= b_body_start:
        if raw_bytes[b_prev_nl + 1 : b_endsec_idx].strip() != b"0":
            return None
        if not has_cr and raw_bytes[b_prev_nl : b_prev_nl + 5] == b"\n  0\n" and b_prev_nl > b_body_start and raw_bytes[b_body_start : b_body_start + 4] == b"  0\n":
            can_try_bytes_bulk = True
        else:
            ent_body = raw_bytes[b_body_start:b_prev_nl].decode("utf-8", errors="replace")
            if has_cr and "\r" in ent_body:
                ent_body = ent_body.replace("\r\n", "\n").replace("\r", "\n")
            prev_nl = len(ent_body)

    raw_entity_count = 0
    type_counts: Counter[str] = Counter()
    layer_counts: Counter[str] = Counter()
    text_items: list[tuple[str, float, float]] = []
    texts: list[str] = []
    fault_badge_entity_count = 0
    fault_badge_texts: list[str] = []
    segments: list[tuple[float, float, float, float]] = []
    other_line_segs: list[tuple[float, float, float, float]] = []
    use_np_fast = _np is not None
    equip_entities: list[_FastSldEntity] = []
    equip_prims_cached: list[list[tuple[str, tuple[float, ...]]]] = []
    eq_kinds_list: list[int] = []
    eq_geom_rows: list[tuple[float, float, float, float]] = []
    eq_multi_map: dict[int, list[tuple[str, tuple[float, ...]]]] = {}
    equip_circle_count = 0
    equip_line_count = 0
    bus_entity_count = 0
    bus_segs: list[tuple[float, float, float, float]] = []
    wire_entity_count = 0
    wire_segs: list[tuple[float, float, float, float]] = []
    jumper_wire_indices: set[int] = set()

    frame_rects: list[tuple[float, float, float, float]] = []
    frame_segs: list[tuple[float, float, float, float]] = []
    title_segs: list[tuple[float, float, float, float]] = []
    has_any_tb_xdata = False
    contain_text_items: list[tuple[tuple[float, float, float, float], bool]] = []
    contain_single_segs: list[tuple[float, float, float, float]] = []
    contain_single_circles: list[tuple[float, float, float]] = []
    contain_multi_prims: list[list[tuple[str, tuple[float, ...]]]] = []

    # role_code: 0=other, 1=EQUIP, 2=BUS, 3=WIRE, 4=EL-FAULT-BADGE, 5=BORDER/FRAME, 6=TITLE*, 7=QA-REDLINE-DIAG
    # Value is mutable `[clean_layer, role_code, entity_count]` to avoid per-entity Counter hashing.
    layer_meta_cache: dict[str, list[Any]] = {}
    lm_get = layer_meta_cache.get

    def _get_layer_meta(raw_l: str) -> list[Any]:
        m = lm_get(raw_l)
        if m is not None:
            return m
        clean_l = raw_l.strip() or "0"
        lu_strip = clean_l.upper()
        if lu_strip == "EQUIP":
            role = 1
        elif lu_strip == "BUS":
            role = 2
        elif lu_strip == "WIRE":
            role = 3
        elif lu_strip == "EL-FAULT-BADGE":
            role = 4
        elif lu_strip in ("BORDER", "FRAME"):
            role = 5
        elif lu_strip in ("TITLE", "TITLE_BLOCK", "TITLEBLOCK"):
            role = 6
        elif lu_strip == "QA-REDLINE-DIAG":
            role = 7
        else:
            role = 0
        # Share the same accumulator bucket if stripped layer name already exists
        for prev_m in layer_meta_cache.values():
            if prev_m[0] == clean_l:
                layer_meta_cache[raw_l] = prev_m
                return prev_m
        res_m: list[Any] = [clean_l, role, 0]
        layer_meta_cache[raw_l] = res_m
        return res_m

    code_get = _DXF_CODE_MAP.get
    segs_append = segments.append
    eq_ent_append = equip_entities.append
    eq_prims_append = equip_prims_cached.append
    eq_k_append = eq_kinds_list.append
    eq_g_append = eq_geom_rows.append
    w_segs_append = wire_segs.append
    b_segs_append = bus_segs.append
    cs_segs_append = contain_single_segs.append
    cs_circs_append = contain_single_circles.append
    ct_append = contain_text_items.append
    ti_append = text_items.append
    txts_append = texts.append
    fast_text_eq_ent = _FastSldEntity("TEXT")
    zero4 = (0.0, 0.0, 0.0, 0.0)

    max_coord = DEFAULT_MAX_ABS_COORD
    max_ents = DEFAULT_MAX_DXF_ENTITIES
    line_cnt_fast = 0
    circle_cnt_fast = 0
    arc_cnt_fast = 0
    text_cnt_fast = 0

    def _parse_lines_span(lines: list[str]) -> bool:
        nonlocal raw_entity_count, equip_circle_count, equip_line_count
        nonlocal bus_entity_count, wire_entity_count, fault_badge_entity_count, has_any_tb_xdata
        n_lines = len(lines)
        if n_lines & 1:
            return False
        idx = 0
        if idx < n_lines:
            if lines[0].strip() != "0":
                return False
            cur_type = lines[1].strip().upper()
            idx = 2
        else:
            cur_type = ""

        while cur_type:
            if raw_entity_count >= max_ents:
                return False
            if cur_type not in _FAST_ALLOWED_TYPES:
                is_ps_u = False
                is_inv_u = False
                nxt_type = ""
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 67:
                        if int(v_str) != 0:
                            is_ps_u = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv_u = True
                if is_ps_u or is_inv_u:
                    cur_type = nxt_type
                    continue
                return False

            raw_layer = "0"
            is_ps = False
            is_inv = False
            bad_ocs = False
            if cur_type == "LINE":
                x1 = y1 = x2 = y2 = 0.0
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 8:
                        raw_layer = v_str
                    elif code == 10:
                        x1 = float(v_str)
                    elif code == 20:
                        y1 = float(v_str)
                    elif code == 11:
                        x2 = float(v_str)
                    elif code == 21:
                        y2 = float(v_str)
                    elif code == 67:
                        if int(v_str) != 0:
                            is_ps = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv = True
                    elif code == 210 or code == 220:
                        if abs(float(v_str)) > 1e-6:
                            bad_ocs = True
                    elif code == 230:
                        if abs(float(v_str) - 1.0) > 1e-6:
                            bad_ocs = True
                else:
                    nxt_type = ""
                if is_ps or is_inv:
                    cur_type = nxt_type
                    continue
                if bad_ocs:
                    return False
                if not (
                    -max_coord <= x1 <= max_coord
                    and -max_coord <= y1 <= max_coord
                    and -max_coord <= x2 <= max_coord
                    and -max_coord <= y2 <= max_coord
                ):
                    return False
                lm = _get_layer_meta(raw_layer)
                role = lm[1]
                seg4 = (x1, y1, x2, y2)
                if role not in (4, 7):
                    segs_append(seg4)
                if role == 1:
                    if use_np_fast:
                        eq_k_append(1)
                        eq_g_append(seg4)
                    else:
                        eq_ent_append(_FAST_LINE_ENT)
                        eq_prims_append([("seg", seg4)])
                    equip_line_count += 1
                elif role == 3:
                    wire_entity_count += 1
                    w_segs_append(seg4)
                    cs_segs_append(seg4)
                elif role == 2:
                    bus_entity_count += 1
                    b_segs_append(seg4)
                    cs_segs_append(seg4)
                elif role == 4:
                    fault_badge_entity_count += 1
                    cs_segs_append(seg4)
                elif role == 5:
                    frame_segs.append(seg4)
                elif role == 6:
                    title_segs.append(seg4)

            elif cur_type == "CIRCLE":
                cx = cy = r = 0.0
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 8:
                        raw_layer = v_str
                    elif code == 10:
                        cx = float(v_str)
                    elif code == 20:
                        cy = float(v_str)
                    elif code == 40:
                        r = float(v_str)
                    elif code == 67:
                        if int(v_str) != 0:
                            is_ps = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv = True
                    elif code == 210 or code == 220:
                        if abs(float(v_str)) > 1e-6:
                            bad_ocs = True
                    elif code == 230:
                        if abs(float(v_str) - 1.0) > 1e-6:
                            bad_ocs = True
                else:
                    nxt_type = ""
                if is_ps or is_inv:
                    cur_type = nxt_type
                    continue
                if bad_ocs:
                    return False
                if not (isfinite(cx) and isfinite(cy) and isfinite(r) and abs(cx) <= max_coord and abs(cy) <= max_coord and abs(r) <= max_coord):
                    return False
                lm = _get_layer_meta(raw_layer)
                role = lm[1]
                if role in (2, 3):
                    return False
                rc = r if r > 0.0 else 0.0
                if role == 1:
                    if use_np_fast:
                        eq_k_append(2)
                        eq_g_append((cx, cy, rc, 0.0))
                    else:
                        eq_ent_append(_FAST_CIRCLE_ENT)
                        eq_prims_append([("circle", (cx, cy, rc))])
                    equip_circle_count += 1
                elif role == 4:
                    fault_badge_entity_count += 1
                    cs_circs_append((cx, cy, rc))

            elif cur_type == "ARC":
                cx = cy = r = a0 = a1 = 0.0
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 8:
                        raw_layer = v_str
                    elif code == 10:
                        cx = float(v_str)
                    elif code == 20:
                        cy = float(v_str)
                    elif code == 40:
                        r = float(v_str)
                    elif code == 50:
                        a0 = float(v_str)
                    elif code == 51:
                        a1 = float(v_str)
                    elif code == 67:
                        if int(v_str) != 0:
                            is_ps = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv = True
                    elif code == 210 or code == 220:
                        if abs(float(v_str)) > 1e-6:
                            bad_ocs = True
                    elif code == 230:
                        if abs(float(v_str) - 1.0) > 1e-6:
                            bad_ocs = True
                else:
                    nxt_type = ""
                if is_ps or is_inv:
                    cur_type = nxt_type
                    continue
                if bad_ocs:
                    return False
                if not (
                    isfinite(cx)
                    and isfinite(cy)
                    and isfinite(r)
                    and isfinite(a0)
                    and isfinite(a1)
                    and abs(cx) <= max_coord
                    and abs(cy) <= max_coord
                    and abs(r) <= max_coord
                ):
                    return False
                rc = r if r > 0.0 else 0.0
                lm = _get_layer_meta(raw_layer)
                role = lm[1]
                if role == 2:
                    return False
                if role == 3:
                    sweep = (a1 - a0) % 360.0 or 360.0
                    if not (0.40 <= rc <= 4.0 and 135.0 <= sweep <= 225.0):
                        return False
                    p0x, p0y = cx + rc * cos(radians(a0)), cy + rc * sin(radians(a0))
                    p1x, p1y = cx + rc * cos(radians(a1)), cy + rc * sin(radians(a1))
                    jumper_wire_indices.add(len(wire_segs))
                    w_segs_append((p0x, p0y, p1x, p1y))
                    wire_entity_count += 1
                    cs_circs_append((cx, cy, rc))
                elif role == 1:
                    if use_np_fast:
                        eq_k_append(2)
                        eq_g_append((cx, cy, rc, 0.0))
                    else:
                        eq_ent_append(_FAST_ARC_ENT)
                        eq_prims_append([("circle", (cx, cy, rc))])
                    equip_line_count += 1
                elif role == 4:
                    fault_badge_entity_count += 1
                    cs_circs_append((cx, cy, rc))

            elif cur_type == "TEXT":
                ix = iy = ax2 = ay2 = 0.0
                has_ap = False
                h_txt = 2.5
                w_fac = 1.0
                rot_deg = 0.0
                halign = 0
                valign = 0
                t_val = ""
                has_tb_xd = False
                in_xdata = False
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 1001:
                        in_xdata = True
                        if v_str.strip().upper() == "CAD_TITLEBLOCK":
                            has_tb_xd = True
                        continue
                    if in_xdata:
                        continue
                    if code == 8:
                        raw_layer = v_str
                    elif code == 1:
                        t_val = v_str.rstrip("\r\n")
                    elif code == 10:
                        ix = float(v_str)
                    elif code == 20:
                        iy = float(v_str)
                    elif code == 11:
                        ax2 = float(v_str)
                        has_ap = True
                    elif code == 21:
                        ay2 = float(v_str)
                        has_ap = True
                    elif code == 40:
                        h_txt = float(v_str)
                    elif code == 41:
                        w_fac = float(v_str)
                    elif code == 50:
                        rot_deg = float(v_str)
                    elif code == 72:
                        halign = int(v_str)
                    elif code == 73:
                        valign = int(v_str)
                    elif code == 67:
                        if int(v_str) != 0:
                            is_ps = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv = True
                    elif code == 210 or code == 220:
                        if abs(float(v_str)) > 1e-6:
                            bad_ocs = True
                    elif code == 230:
                        if abs(float(v_str) - 1.0) > 1e-6:
                            bad_ocs = True
                else:
                    nxt_type = ""
                if is_ps or is_inv:
                    cur_type = nxt_type
                    continue
                if bad_ocs:
                    return False
                if not (isfinite(ix) and isfinite(iy) and max(abs(ix), abs(iy), abs(ax2), abs(ay2)) <= max_coord):
                    return False
                lm = _get_layer_meta(raw_layer)
                role = lm[1]
                if has_tb_xd:
                    has_any_tb_xdata = True
                if role not in (5, 6):
                    t_bb = _compute_text_bbox_from_fields(
                        t_val, ix, iy, ax2, ay2, has_ap, h_txt, w_fac, rot_deg, halign, valign
                    )
                    if t_bb is not None:
                        ct_append((t_bb, has_tb_xd))
                tx_pt, ty_pt = (ax2, ay2) if (has_ap and (halign != 0 or valign != 0)) else (ix, iy)
                if t_val:
                    ti_append((t_val, tx_pt, ty_pt))
                    txts_append(t_val)
                if role == 4:
                    fault_badge_entity_count += 1
                    if t_val:
                        fault_badge_texts.append(t_val)
                elif role == 1:
                    if use_np_fast:
                        eq_k_append(0)
                        eq_g_append(zero4)
                    else:
                        eq_ent_append(fast_text_eq_ent)
                        eq_prims_append([])
                elif role == 2:
                    bus_entity_count += 1
                elif role == 3:
                    wire_entity_count += 1

            else:  # LWPOLYLINE
                pts_xy: list[tuple[float, float]] = []
                cur_vx: float | None = None
                cur_vy: float = 0.0
                flags = 0
                in_xdata = False
                while idx < n_lines:
                    c_str = lines[idx]
                    v_str = lines[idx + 1]
                    idx += 2
                    code = code_get(c_str)
                    if code is None:
                        try:
                            code = int(c_str)
                        except ValueError:
                            return False
                    if code == 0:
                        nxt_type = v_str if v_str in _FAST_ALLOWED_TYPES else v_str.strip().upper()
                        break
                    if code == 1001:
                        in_xdata = True
                        continue
                    if in_xdata:
                        continue
                    if code == 8:
                        raw_layer = v_str
                    elif code == 70:
                        flags = int(v_str)
                    elif code == 10:
                        if cur_vx is not None:
                            pts_xy.append((cur_vx, cur_vy))
                        cur_vx = float(v_str)
                        cur_vy = 0.0
                    elif code == 20:
                        cur_vy = float(v_str)
                    elif code == 42:
                        if abs(float(v_str)) > 1e-9:
                            return False
                    elif code == 67:
                        if int(v_str) != 0:
                            is_ps = True
                    elif code == 60:
                        if int(v_str) != 0:
                            is_inv = True
                    elif code == 210 or code == 220:
                        if abs(float(v_str)) > 1e-6:
                            bad_ocs = True
                    elif code == 230:
                        if abs(float(v_str) - 1.0) > 1e-6:
                            bad_ocs = True
                else:
                    nxt_type = ""
                if is_ps or is_inv:
                    cur_type = nxt_type
                    continue
                if bad_ocs:
                    return False
                if cur_vx is not None:
                    pts_xy.append((cur_vx, cur_vy))
                if any(not (isfinite(px) and isfinite(py) and max(abs(px), abs(py)) <= max_coord) for px, py in pts_xy):
                    return False
                if (flags & 1) and len(pts_xy) >= 2:
                    pts_xy.append(pts_xy[0])
                lm = _get_layer_meta(raw_layer)
                role = lm[1]
                poly_segs = [(a[0], a[1], b[0], b[1]) for a, b in zip(pts_xy, pts_xy[1:])]
                if role not in (4, 7):
                    segments.extend(poly_segs)
                if role == 1:
                    if use_np_fast:
                        if len(poly_segs) == 1:
                            eq_k_append(1)
                            eq_g_append(poly_segs[0])
                        elif poly_segs:
                            eq_multi_map[len(eq_kinds_list)] = [("seg", s) for s in poly_segs]
                            eq_k_append(3)
                            eq_g_append(zero4)
                        else:
                            eq_k_append(0)
                            eq_g_append(zero4)
                    else:
                        eq_ent_append(_FAST_LWPOLY_ENT)
                        eq_prims_append([("seg", s) for s in poly_segs])
                    equip_line_count += 1
                elif role == 2:
                    bus_entity_count += 1
                    bus_segs.extend(poly_segs)
                    if poly_segs:
                        contain_multi_prims.append([("seg", s) for s in poly_segs])
                elif role == 3:
                    wire_entity_count += 1
                    wire_segs.extend(s for s in poly_segs if hypot(s[2] - s[0], s[3] - s[1]) > 1e-9)
                    if poly_segs:
                        contain_multi_prims.append([("seg", s) for s in poly_segs])
                elif role == 4:
                    fault_badge_entity_count += 1
                    if poly_segs:
                        contain_multi_prims.append([("seg", s) for s in poly_segs])
                elif role == 5:
                    frame_segs.extend(poly_segs)
                    if len(poly_segs) >= 4:
                        xs_f = [x for x1_f, _y1_f, x2_f, _y2_f in poly_segs for x in (x1_f, x2_f)]
                        ys_f = [y for _x1_f, y1_f, _x2_f, y2_f in poly_segs for y in (y1_f, y2_f)]
                        rx0, ry0, rx1, ry1 = min(xs_f), min(ys_f), max(xs_f), max(ys_f)
                        if (rx1 - rx0) >= 80.0 and (ry1 - ry0) >= 60.0:
                            frame_rects.append((rx0, ry0, rx1, ry1))
                elif role == 6:
                    title_segs.extend(poly_segs)

            raw_entity_count += 1
            type_counts[cur_type] += 1
            lm[2] += 1
            cur_type = nxt_type
        return True

    # Zero-splitlines C-regex chunk stream in exact document order
    bulk_parsed_ok = False
    c_line_bulk_ok = False
    eq_line_segs_bulk: Any | None = None
    wire_line_segs_bulk: Any | None = None
    fast_segments_arr_bulk: Any | None = None
    if can_try_bytes_bulk and use_np_fast and _np is not None:
        # The optional extension accepts a strict subset of the byte
        # grammar below. Both decoders feed the same layer, geometry,
        # text, arc and XDATA checks in the original document order.
        if parsed_lines is not None:
            coords_b, ids_b, names_b, nonline_rows_b, other_count, _ = parsed_lines
            n_l_bulk = len(ids_b)
            expected_b_ents = n_l_bulk + other_count
            k_tot_b = n_l_bulk + len(nonline_rows_b)
            if k_tot_b != expected_b_ents or not (64 <= expected_b_ents <= max_ents):
                parsed_lines = None
        if parsed_lines is None:
            expected_b_ents = 1 + raw_bytes.count(b"\n  0\n", b_body_start, b_prev_nl)
        if parsed_lines is None and 64 <= expected_b_ents <= max_ents:
            line_rows_b = _FAST_LINE_BYTES_RE.findall(raw_bytes, b_body_start, b_prev_nl)
            nonline_rows_b = _FAST_NONLINE_BYTES_RE.findall(raw_bytes, b_body_start, b_prev_nl)
            n_l_bulk = len(line_rows_b)
            k_tot_b = n_l_bulk + len(nonline_rows_b)
        elif parsed_lines is None:
            line_rows_b = []
            nonline_rows_b = []
            n_l_bulk = 0
            k_tot_b = -1
        if k_tot_b == expected_b_ents:
            fast_b_ent_count = k_tot_b
            line_geom_valid = True
            flt_b = _FloatBytesCache().__getitem__
            if parsed_lines is not None:
                line_segs_all = _np.frombuffer(coords_b, dtype=_np.float64).reshape(n_l_bulk, 4)
            elif n_l_bulk > 0:
                try:
                    line_segs_all = _np.fromiter(
                        map(flt_b, chain.from_iterable(map(_IG1234, line_rows_b))),
                        dtype=_np.float64,
                        count=4 * n_l_bulk,
                    ).reshape(n_l_bulk, 4)
                except ValueError:
                    line_geom_valid = False
                    line_segs_all = None
                if line_geom_valid and line_segs_all is not None:
                    if not bool(_np.all(_np.isfinite(line_segs_all) & (_np.abs(line_segs_all) <= max_coord))):
                        return None
            else:
                line_segs_all = _np.empty((0, 4), dtype=_np.float64)

            if line_geom_valid and line_segs_all is not None:
                bulk_parsed_ok = True
                c_line_bulk_ok = True
                layer_bytes_cache: dict[bytes, list[Any]] = {}
                lb_get = layer_bytes_cache.get

                def _get_layer_meta_b(raw_lb: bytes) -> list[Any]:
                    mb = lb_get(raw_lb)
                    if mb is not None:
                        return mb
                    mb = _get_layer_meta(raw_lb.decode("utf-8", errors="replace"))
                    layer_bytes_cache[raw_lb] = mb
                    return mb

                if n_l_bulk > 0:
                    if parsed_lines is not None:
                        lid_map_b = {name: idx for idx, name in enumerate(names_b)}
                        lid_arr = _np.frombuffer(ids_b, dtype=_np.uint8)
                    else:
                        lid_gen = count()
                        lid_map_b = defaultdict(lid_gen.__next__)
                        lid_arr = _np.fromiter(map(lid_map_b.__getitem__, map(_ITEM0, line_rows_b)), dtype=_np.int32, count=n_l_bulk)
                    n_lids = len(lid_map_b)
                    lid_cnts = _np.bincount(lid_arr, minlength=n_lids)
                    lid_roles = _np.empty(n_lids, dtype=_np.int8)
                    for raw_lb_k, lid_k in lid_map_b.items():
                        lm_k = _get_layer_meta_b(raw_lb_k)
                        lm_k[2] += int(lid_cnts[lid_k])
                        lid_roles[lid_k] = lm_k[1]
                    l_roles_arr = lid_roles[lid_arr]
                    eq_line_segs_bulk = line_segs_all.take(_np.flatnonzero(l_roles_arr == 1), axis=0)
                    equip_line_count += int(eq_line_segs_bulk.shape[0])
                    wire_line_segs_bulk = line_segs_all.take(_np.flatnonzero(l_roles_arr == 3), axis=0)
                    wire_entity_count += int(wire_line_segs_bulk.shape[0])
                    m_r2 = l_roles_arr == 2
                    if _np.any(m_r2):
                        b_rows = line_segs_all[m_r2].tolist()
                        bus_entity_count += len(b_rows)
                        bus_segs.extend((rb[0], rb[1], rb[2], rb[3]) for rb in b_rows)
                    m_r4 = l_roles_arr == 4
                    if _np.any(m_r4):
                        fb_rows = line_segs_all[m_r4].tolist()
                        fault_badge_entity_count += len(fb_rows)
                        contain_single_segs.extend((rf[0], rf[1], rf[2], rf[3]) for rf in fb_rows)
                    m_r5 = l_roles_arr == 5
                    if _np.any(m_r5):
                        frame_segs.extend((rfr[0], rfr[1], rfr[2], rfr[3]) for rfr in line_segs_all[m_r5].tolist())
                    m_r6 = l_roles_arr == 6
                    if _np.any(m_r6):
                        title_segs.extend((rt[0], rt[1], rt[2], rt[3]) for rt in line_segs_all[m_r6].tolist())
                    if not (4 in lid_roles or 7 in lid_roles):
                        fast_segments_arr_bulk = line_segs_all
                    else:
                        fast_segments_arr_bulk = line_segs_all[(l_roles_arr != 4) & (l_roles_arr != 7)]
                    line_cnt_fast = n_l_bulk
                else:
                    eq_line_segs_bulk = _np.empty((0, 4), dtype=_np.float64)
                    wire_line_segs_bulk = _np.empty((0, 4), dtype=_np.float64)
                    fast_segments_arr_bulk = _np.empty((0, 4), dtype=_np.float64)

                n_wl_base = int(wire_line_segs_bulk.shape[0])
                records = nonline_rows_b if parsed_lines is not None else _flat_curve_text_records(nonline_rows_b, flt_b)
                for row_b in records:
                    if len(row_b) == 4:
                        raw_l_cb, cx, cy, r = row_b
                        if not (-max_coord <= cx <= max_coord and -max_coord <= cy <= max_coord and -max_coord <= r <= max_coord):
                            return None
                        lm = lb_get(raw_l_cb)
                        if lm is None:
                            lm = _get_layer_meta_b(raw_l_cb)
                        role = lm[1]
                        if role in (2, 3):
                            return None
                        rc = r if r > 0.0 else 0.0
                        if role == 1:
                            eq_k_append(2)
                            eq_g_append((cx, cy, rc, 0.0))
                            equip_circle_count += 1
                        elif role == 4:
                            fault_badge_entity_count += 1
                            cs_circs_append((cx, cy, rc))
                        circle_cnt_fast += 1
                        lm[2] += 1
                        continue

                    if len(row_b) == 11:
                        raw_l_tb, ix, iy, h_txt, raw_text, rot_deg, halign, ax2, ay2, valign, xdata = row_b
                        t_val = raw_text.decode("utf-8", errors="replace")
                        has_tb_xd = bool(xdata)
                        if not (
                            -max_coord <= ix <= max_coord
                            and -max_coord <= iy <= max_coord
                            and -max_coord <= ax2 <= max_coord
                            and -max_coord <= ay2 <= max_coord
                            and isfinite(h_txt)
                            and isfinite(rot_deg)
                        ):
                            return None
                        lm = lb_get(raw_l_tb)
                        if lm is None:
                            lm = _get_layer_meta_b(raw_l_tb)
                        role = lm[1]
                        if has_tb_xd:
                            has_any_tb_xdata = True
                        if role not in (5, 6):
                            t_bb = _compute_text_bbox_from_fields(
                                t_val, ix, iy, ax2, ay2, True, h_txt, 1.0, rot_deg, halign, valign
                            )
                            if t_bb is not None:
                                ct_append((t_bb, has_tb_xd))
                        tx_pt, ty_pt = (ax2, ay2) if (halign != 0 or valign != 0) else (ix, iy)
                        if t_val:
                            ti_append((t_val, tx_pt, ty_pt))
                            txts_append(t_val)
                        if role == 4:
                            fault_badge_entity_count += 1
                            if t_val:
                                fault_badge_texts.append(t_val)
                        elif role == 1:
                            eq_k_append(0)
                            eq_g_append(zero4)
                        elif role == 2:
                            bus_entity_count += 1
                        elif role == 3:
                            wire_entity_count += 1
                        text_cnt_fast += 1
                        lm[2] += 1
                        continue

                    raw_l_ab, cx, cy, r, a0, a1 = row_b
                    if not (
                        -max_coord <= cx <= max_coord
                        and -max_coord <= cy <= max_coord
                        and -max_coord <= r <= max_coord
                        and isfinite(a0)
                        and isfinite(a1)
                    ):
                        return None
                    rc = r if r > 0.0 else 0.0
                    lm = lb_get(raw_l_ab)
                    if lm is None:
                        lm = _get_layer_meta_b(raw_l_ab)
                    role = lm[1]
                    if role == 2:
                        return None
                    if role == 3:
                        sweep = (a1 - a0) % 360.0 or 360.0
                        if not (0.40 <= rc <= 4.0 and 135.0 <= sweep <= 225.0):
                            return None
                        p0x, p0y = cx + rc * cos(radians(a0)), cy + rc * sin(radians(a0))
                        p1x, p1y = cx + rc * cos(radians(a1)), cy + rc * sin(radians(a1))
                        jumper_wire_indices.add(n_wl_base + len(wire_segs))
                        w_segs_append((p0x, p0y, p1x, p1y))
                        wire_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    elif role == 1:
                        eq_k_append(2)
                        eq_g_append((cx, cy, rc, 0.0))
                        equip_line_count += 1
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    arc_cnt_fast += 1
                    lm[2] += 1

                raw_entity_count = fast_b_ent_count
                if line_cnt_fast:
                    type_counts["LINE"] += line_cnt_fast
                if circle_cnt_fast:
                    type_counts["CIRCLE"] += circle_cnt_fast
                if arc_cnt_fast:
                    type_counts["ARC"] += arc_cnt_fast
                if text_cnt_fast:
                    type_counts["TEXT"] += text_cnt_fast

    if not bulk_parsed_ok and can_try_bytes_bulk:
        ent_body = raw_bytes[b_body_start:b_prev_nl].decode("utf-8", errors="replace")
        prev_nl = len(ent_body)

    start_b = body_start if zero_copy_src else 0
    end_b = prev_nl if zero_copy_src else len(ent_body)
    if not bulk_parsed_ok and end_b > start_b and (fast_b_ent_count > 0 or ent_body.startswith("  0\n", start_b, start_b + 4)):
        k_expected_ents = fast_b_ent_count if fast_b_ent_count > 0 else (1 + ent_body.count("\n  0\n", start_b, end_b))
        if k_expected_ents <= max_ents and k_expected_ents >= 64:
            comb_rows = (
                _FAST_COMB_ENT_RE.findall(ent_body, start_b, end_b)
                if zero_copy_src
                else _FAST_COMB_ENT_RE.findall(ent_body)
            )
            if len(comb_rows) == k_expected_ents:
                # Pigeonhole guarantee: all `k_expected_ents` entities matched standard templates with zero leftover bytes!
                bulk_parsed_ok = True
                flt = _FloatBytesCache().__getitem__
                int_fn = int
                other_append = other_line_segs.append
                for row in comb_rows:
                    raw_l_s = row[0]
                    if raw_l_s:
                        x1 = flt(row[1])
                        y1 = flt(row[2])
                        x2 = flt(row[3])
                        y2 = flt(row[4])
                        if not (
                            -max_coord <= x1 <= max_coord and -max_coord <= y1 <= max_coord
                            and -max_coord <= x2 <= max_coord and -max_coord <= y2 <= max_coord
                        ):
                            return None
                        lm = lm_get(raw_l_s)
                        if lm is None:
                            lm = _get_layer_meta(raw_l_s)
                        role = lm[1]
                        seg4 = (x1, y1, x2, y2)
                        if not use_np_fast and role not in (4, 7):
                            segs_append(seg4)
                        if role == 3:
                            wire_entity_count += 1
                            w_segs_append(seg4)
                            if not use_np_fast:
                                cs_segs_append(seg4)
                        elif role == 1:
                            if use_np_fast:
                                eq_k_append(1)
                                eq_g_append(seg4)
                            else:
                                eq_ent_append(_FAST_LINE_ENT)
                                eq_prims_append([("seg", seg4)])
                            equip_line_count += 1
                        elif role == 2:
                            bus_entity_count += 1
                            b_segs_append(seg4)
                            if not use_np_fast:
                                cs_segs_append(seg4)
                        elif role == 4:
                            fault_badge_entity_count += 1
                            cs_segs_append(seg4)
                        elif role == 5:
                            frame_segs.append(seg4)
                        elif role == 6:
                            title_segs.append(seg4)
                        elif role == 0 and use_np_fast:
                            other_append(seg4)
                        line_cnt_fast += 1
                        lm[2] += 1
                        continue

                    raw_l_c = row[5]
                    if raw_l_c:
                        cx = flt(row[6])
                        cy = flt(row[7])
                        r = flt(row[8])
                        if not (-max_coord <= cx <= max_coord and -max_coord <= cy <= max_coord and -max_coord <= r <= max_coord):
                            return None
                        lm = lm_get(raw_l_c)
                        if lm is None:
                            lm = _get_layer_meta(raw_l_c)
                        role = lm[1]
                        if role in (2, 3):
                            return None
                        rc = r if r > 0.0 else 0.0
                        if role == 1:
                            if use_np_fast:
                                eq_k_append(2)
                                eq_g_append((cx, cy, rc, 0.0))
                            else:
                                eq_ent_append(_FAST_CIRCLE_ENT)
                                eq_prims_append([("circle", (cx, cy, rc))])
                            equip_circle_count += 1
                        elif role == 4:
                            fault_badge_entity_count += 1
                            cs_circs_append((cx, cy, rc))
                        circle_cnt_fast += 1
                        lm[2] += 1
                        continue

                    raw_l_t = row[9]
                    if raw_l_t:
                        ix = flt(row[10])
                        iy = flt(row[11])
                        h_txt = flt(row[12])
                        t_val = row[13]
                        rot_s = row[14]
                        halign_s = row[15]
                        ax2 = flt(row[16])
                        ay2 = flt(row[17])
                        valign = int_fn(row[18])
                        has_tb_xd = bool(row[19])
                        rot_deg = flt(rot_s) if rot_s else 0.0
                        if not (
                            -max_coord <= ix <= max_coord
                            and -max_coord <= iy <= max_coord
                            and -max_coord <= ax2 <= max_coord
                            and -max_coord <= ay2 <= max_coord
                            and isfinite(h_txt)
                            and isfinite(rot_deg)
                        ):
                            return None
                        halign = int_fn(halign_s) if halign_s else 0
                        lm = lm_get(raw_l_t)
                        if lm is None:
                            lm = _get_layer_meta(raw_l_t)
                        role = lm[1]
                        if has_tb_xd:
                            has_any_tb_xdata = True
                        if role not in (5, 6):
                            t_bb = _compute_text_bbox_from_fields(
                                t_val, ix, iy, ax2, ay2, True, h_txt, 1.0, rot_deg, halign, valign
                            )
                            if t_bb is not None:
                                ct_append((t_bb, has_tb_xd))
                        tx_pt, ty_pt = (ax2, ay2) if (halign != 0 or valign != 0) else (ix, iy)
                        if t_val:
                            ti_append((t_val, tx_pt, ty_pt))
                            txts_append(t_val)
                        if role == 4:
                            fault_badge_entity_count += 1
                            if t_val:
                                fault_badge_texts.append(t_val)
                        elif role == 1:
                            if use_np_fast:
                                eq_k_append(0)
                                eq_g_append(zero4)
                            else:
                                eq_ent_append(fast_text_eq_ent)
                                eq_prims_append([])
                        elif role == 2:
                            bus_entity_count += 1
                        elif role == 3:
                            wire_entity_count += 1
                        text_cnt_fast += 1
                        lm[2] += 1
                        continue

                    raw_l_a = row[20]
                    cx = float(row[21])
                    cy = float(row[22])
                    r = float(row[23])
                    a0 = float(row[24])
                    a1 = float(row[25])
                    if not (
                        -max_coord <= cx <= max_coord
                        and -max_coord <= cy <= max_coord
                        and -max_coord <= r <= max_coord
                        and isfinite(a0)
                        and isfinite(a1)
                    ):
                        return None
                    rc = r if r > 0.0 else 0.0
                    lm = lm_get(raw_l_a)
                    if lm is None:
                        lm = _get_layer_meta(raw_l_a)
                    role = lm[1]
                    if role == 2:
                        return None
                    if role == 3:
                        sweep = (a1 - a0) % 360.0 or 360.0
                        if not (0.40 <= rc <= 4.0 and 135.0 <= sweep <= 225.0):
                            return None
                        p0x, p0y = cx + rc * cos(radians(a0)), cy + rc * sin(radians(a0))
                        p1x, p1y = cx + rc * cos(radians(a1)), cy + rc * sin(radians(a1))
                        jumper_wire_indices.add(len(wire_segs))
                        w_segs_append((p0x, p0y, p1x, p1y))
                        wire_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    elif role == 1:
                        if use_np_fast:
                            eq_k_append(2)
                            eq_g_append((cx, cy, rc, 0.0))
                        else:
                            eq_ent_append(_FAST_ARC_ENT)
                            eq_prims_append([("circle", (cx, cy, rc))])
                        equip_line_count += 1
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    arc_cnt_fast += 1
                    lm[2] += 1

                raw_entity_count = k_expected_ents
                if line_cnt_fast:
                    type_counts["LINE"] += line_cnt_fast
                if circle_cnt_fast:
                    type_counts["CIRCLE"] += circle_cnt_fast
                if arc_cnt_fast:
                    type_counts["ARC"] += arc_cnt_fast
                if text_cnt_fast:
                    type_counts["TEXT"] += text_cnt_fast

    has_wire_lwpoly = False
    has_bus_lwpoly = False
    if not bulk_parsed_ok and end_b > start_b and ent_body.startswith("  0\n", start_b, start_b + 4):
        pos_b = start_b
        line_match = _FAST_LINE_RE.match
        circle_match = _FAST_CIRCLE_RE.match
        text_match = _FAST_TEXT_RE.match
        arc_match = _FAST_ARC_RE.match
        while pos_b < end_b:
            if raw_entity_count >= max_ents:
                return None
            ch0 = ent_body[pos_b + 4] if pos_b + 4 < end_b else ""
            if ch0 == "L":
                m_std = line_match(ent_body, pos_b, end_b) if zero_copy_src else line_match(ent_body, pos_b)
                if m_std is not None:
                    raw_l_s, x1_s, y1_s, x2_s, y2_s = m_std.groups()
                    x1 = float(x1_s)
                    y1 = float(y1_s)
                    x2 = float(x2_s)
                    y2 = float(y2_s)
                    if not (
                        -max_coord <= x1 <= max_coord
                        and -max_coord <= y1 <= max_coord
                        and -max_coord <= x2 <= max_coord
                        and -max_coord <= y2 <= max_coord
                    ):
                        return None
                    lm = lm_get(raw_l_s)
                    if lm is None:
                        lm = _get_layer_meta(raw_l_s)
                    role = lm[1]
                    seg4 = (x1, y1, x2, y2)
                    if role not in (4, 7):
                        segs_append(seg4)
                    if role == 1:
                        if use_np_fast:
                            eq_k_append(1)
                            eq_g_append(seg4)
                        else:
                            eq_ent_append(_FAST_LINE_ENT)
                            eq_prims_append([("seg", seg4)])
                        equip_line_count += 1
                    elif role == 3:
                        wire_entity_count += 1
                        w_segs_append(seg4)
                        cs_segs_append(seg4)
                    elif role == 2:
                        bus_entity_count += 1
                        b_segs_append(seg4)
                        cs_segs_append(seg4)
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_segs_append(seg4)
                    elif role == 5:
                        frame_segs.append(seg4)
                    elif role == 6:
                        title_segs.append(seg4)
                    line_cnt_fast += 1
                    raw_entity_count += 1
                    lm[2] += 1
                    end_p = m_std.end()
                    pos_b = end_p + 1 if end_p < end_b else end_b
                    continue
            elif ch0 == "C":
                m_std = circle_match(ent_body, pos_b, end_b) if zero_copy_src else circle_match(ent_body, pos_b)
                if m_std is not None:
                    raw_l_c, cx_s, cy_s, r_s = m_std.groups()
                    cx = float(cx_s)
                    cy = float(cy_s)
                    r = float(r_s)
                    if not (-max_coord <= cx <= max_coord and -max_coord <= cy <= max_coord and -max_coord <= r <= max_coord):
                        return None
                    lm = lm_get(raw_l_c)
                    if lm is None:
                        lm = _get_layer_meta(raw_l_c)
                    role = lm[1]
                    if role in (2, 3):
                        return None
                    rc = r if r > 0.0 else 0.0
                    if role == 1:
                        if use_np_fast:
                            eq_k_append(2)
                            eq_g_append((cx, cy, rc, 0.0))
                        else:
                            eq_ent_append(_FAST_CIRCLE_ENT)
                            eq_prims_append([("circle", (cx, cy, rc))])
                        equip_circle_count += 1
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    circle_cnt_fast += 1
                    raw_entity_count += 1
                    lm[2] += 1
                    end_p = m_std.end()
                    pos_b = end_p + 1 if end_p < end_b else end_b
                    continue
            elif ch0 == "T":
                m_std = text_match(ent_body, pos_b, end_b) if zero_copy_src else text_match(ent_body, pos_b)
                if m_std is not None:
                    raw_l_t, ix_s, iy_s, sz_s, t_val, rot_s, halign_s, ax2_s, ay2_s, valign_s, tb_xd_s = m_std.groups()
                    ix = float(ix_s)
                    iy = float(iy_s)
                    ax2 = float(ax2_s)
                    ay2 = float(ay2_s)
                    h_txt = float(sz_s)
                    rot_deg = float(rot_s) if rot_s is not None else 0.0
                    if not (
                        -max_coord <= ix <= max_coord
                        and -max_coord <= iy <= max_coord
                        and -max_coord <= ax2 <= max_coord
                        and -max_coord <= ay2 <= max_coord
                        and isfinite(h_txt)
                        and isfinite(rot_deg)
                    ):
                        return None
                    halign = int(halign_s) if halign_s is not None else 0
                    valign = int(valign_s)
                    has_tb_xd = tb_xd_s is not None
                    lm = lm_get(raw_l_t)
                    if lm is None:
                        lm = _get_layer_meta(raw_l_t)
                    role = lm[1]
                    if has_tb_xd:
                        has_any_tb_xdata = True
                    if role not in (5, 6):
                        t_bb = _compute_text_bbox_from_fields(
                            t_val, ix, iy, ax2, ay2, True, h_txt, 1.0, rot_deg, halign, valign
                        )
                        if t_bb is not None:
                            ct_append((t_bb, has_tb_xd))
                    tx_pt, ty_pt = (ax2, ay2) if (halign != 0 or valign != 0) else (ix, iy)
                    if t_val:
                        ti_append((t_val, tx_pt, ty_pt))
                        txts_append(t_val)
                    if role == 4:
                        fault_badge_entity_count += 1
                        if t_val:
                            fault_badge_texts.append(t_val)
                    elif role == 1:
                        if use_np_fast:
                            eq_k_append(0)
                            eq_g_append(zero4)
                        else:
                            eq_ent_append(fast_text_eq_ent)
                            eq_prims_append([])
                    elif role == 2:
                        bus_entity_count += 1
                    elif role == 3:
                        wire_entity_count += 1
                    text_cnt_fast += 1
                    raw_entity_count += 1
                    lm[2] += 1
                    end_p = m_std.end()
                    pos_b = end_p + 1 if end_p < end_b else end_b
                    continue
            elif ch0 == "A":
                m_std = arc_match(ent_body, pos_b, end_b) if zero_copy_src else arc_match(ent_body, pos_b)
                if m_std is not None:
                    raw_l_a, cx_s, cy_s, r_s, a0_s, a1_s = m_std.groups()
                    cx = float(cx_s)
                    cy = float(cy_s)
                    r = float(r_s)
                    a0 = float(a0_s)
                    a1 = float(a1_s)
                    if not (
                        -max_coord <= cx <= max_coord
                        and -max_coord <= cy <= max_coord
                        and -max_coord <= r <= max_coord
                        and isfinite(a0)
                        and isfinite(a1)
                    ):
                        return None
                    rc = r if r > 0.0 else 0.0
                    lm = lm_get(raw_l_a)
                    if lm is None:
                        lm = _get_layer_meta(raw_l_a)
                    role = lm[1]
                    if role == 2:
                        return None
                    if role == 3:
                        sweep = (a1 - a0) % 360.0 or 360.0
                        if not (0.40 <= rc <= 4.0 and 135.0 <= sweep <= 225.0):
                            return None
                        p0x, p0y = cx + rc * cos(radians(a0)), cy + rc * sin(radians(a0))
                        p1x, p1y = cx + rc * cos(radians(a1)), cy + rc * sin(radians(a1))
                        jumper_wire_indices.add(len(wire_segs))
                        w_segs_append((p0x, p0y, p1x, p1y))
                        wire_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    elif role == 1:
                        if use_np_fast:
                            eq_k_append(2)
                            eq_g_append((cx, cy, rc, 0.0))
                        else:
                            eq_ent_append(_FAST_ARC_ENT)
                            eq_prims_append([("circle", (cx, cy, rc))])
                        equip_line_count += 1
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    arc_cnt_fast += 1
                    raw_entity_count += 1
                    lm[2] += 1
                    end_p = m_std.end()
                    pos_b = end_p + 1 if end_p < end_b else end_b
                    continue

            nxt_z = ent_body.find("\n  0\n", pos_b + 4, end_b)
            while nxt_z >= 0:
                p_nx = nxt_z + 1
                ch_nx = ent_body[p_nx + 4] if p_nx + 4 < end_b else ""
                if (
                    (ch_nx == "L" and (line_match(ent_body, p_nx, end_b) if zero_copy_src else line_match(ent_body, p_nx)) is not None)
                    or (ch_nx == "C" and (circle_match(ent_body, p_nx, end_b) if zero_copy_src else circle_match(ent_body, p_nx)) is not None)
                    or (ch_nx == "T" and (text_match(ent_body, p_nx, end_b) if zero_copy_src else text_match(ent_body, p_nx)) is not None)
                    or (ch_nx == "A" and (arc_match(ent_body, p_nx, end_b) if zero_copy_src else arc_match(ent_body, p_nx)) is not None)
                ):
                    break
                nxt_z = ent_body.find("\n  0\n", nxt_z + 5, end_b)
            end_run = nxt_z if nxt_z >= 0 else end_b
            if not _parse_lines_span(ent_body[pos_b:end_run].splitlines()):
                return None
            pos_b = (nxt_z + 1) if nxt_z >= 0 else end_b
        if line_cnt_fast:
            type_counts["LINE"] += line_cnt_fast
        if circle_cnt_fast:
            type_counts["CIRCLE"] += circle_cnt_fast
        if arc_cnt_fast:
            type_counts["ARC"] += arc_cnt_fast
        if text_cnt_fast:
            type_counts["TEXT"] += text_cnt_fast
    elif not bulk_parsed_ok and end_b > start_b:
        if not _parse_lines_span(ent_body[start_b:end_b].splitlines()):
            return None

    seen_l_buckets: set[int] = set()
    for lm_bucket in layer_meta_cache.values():
        b_id = id(lm_bucket)
        if b_id not in seen_l_buckets:
            seen_l_buckets.add(b_id)
            if lm_bucket[2]:
                layer_counts[lm_bucket[0]] += lm_bucket[2]

    # Compute exact inner-frame & title-block containment checks without wrapper object overhead
    inner_frame_bbox: tuple[float, float, float, float] | None = None
    if frame_rects:
        outer_w = max(r[2] - r[0] for r in frame_rects)
        outer_h = max(r[3] - r[1] for r in frame_rects)
        valid_frames = [
            r for r in frame_rects if (r[2] - r[0]) >= 0.65 * outer_w and (r[3] - r[1]) >= 0.65 * outer_h
        ]
        if valid_frames:
            inner_frame_bbox = min(valid_frames, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
    elif len(frame_segs) >= 4:
        h_ys = sorted({round(0.5 * (y1 + y2), 2) for x1, y1, x2, y2 in frame_segs if abs(y1 - y2) <= 0.2 and abs(x2 - x1) >= 80.0})
        v_xs = sorted({round(0.5 * (x1 + x2), 2) for x1, y1, x2, y2 in frame_segs if abs(x1 - x2) <= 0.2 and abs(y2 - y1) >= 60.0})
        if len(h_ys) >= 4 and len(v_xs) >= 4:
            inner_frame_bbox = (v_xs[1], h_ys[1], v_xs[-2], h_ys[-2])
        elif len(h_ys) >= 2 and len(v_xs) >= 2:
            inner_frame_bbox = (v_xs[0], h_ys[0], v_xs[-1], h_ys[-1])

    title_block_bbox: tuple[float, float, float, float] | None = None
    if title_segs:
        txs = [x for x1, _y1, x2, _y2 in title_segs for x in (x1, x2)]
        tys = [y for _x1, y1, _x2, y2 in title_segs for y in (y1, y2)]
        tx0, ty0, tx1, ty1 = min(txs), min(tys), max(txs), max(tys)
        if (tx1 - tx0) >= 20.0 and (ty1 - ty0) >= 10.0:
            title_block_bbox = (tx0, ty0, tx1, ty1)

    n_eq_lines_bulk = int(eq_line_segs_bulk.shape[0]) if (c_line_bulk_ok and eq_line_segs_bulk is not None) else 0
    n_eq_fast = (n_eq_lines_bulk + len(eq_kinds_list)) if use_np_fast else len(equip_prims_cached)
    equip_np_pack: tuple[Any, Any, Any, list[tuple[float, float, float, float]], dict[int, list[tuple[str, tuple[float, ...]]]]] | None = None
    if use_np_fast and _np is not None and n_eq_fast > 0:
        if c_line_bulk_ok and eq_line_segs_bulk is not None:
            if n_eq_lines_bulk > 0 and eq_kinds_list:
                eq_kind_f = _np.concatenate((_np.ones(n_eq_lines_bulk, dtype=_np.int8), _np.asarray(eq_kinds_list, dtype=_np.int8)))
                extra = _np.fromiter(chain.from_iterable(eq_geom_rows), dtype=_np.float64,
                                     count=4 * len(eq_geom_rows)).reshape(-1, 4)
                eq_geom_f = _np.concatenate((eq_line_segs_bulk, extra))
            elif n_eq_lines_bulk > 0:
                eq_kind_f = _np.ones(n_eq_lines_bulk, dtype=_np.int8)
                eq_geom_f = eq_line_segs_bulk
            else:
                eq_kind_f = _np.asarray(eq_kinds_list, dtype=_np.int8)
                eq_geom_f = _np.asarray(eq_geom_rows, dtype=_np.float64)
            eq_geom_rows_pack: list[tuple[float, float, float, float]] = []
        else:
            eq_kind_f = _np.asarray(eq_kinds_list, dtype=_np.int8)
            eq_geom_f = _np.asarray(eq_geom_rows, dtype=_np.float64)
            if bulk_parsed_ok and not bool(_np.all(_np.isfinite(eq_geom_f) & (_np.abs(eq_geom_f) <= max_coord))):
                return None
            eq_geom_rows_pack = eq_geom_rows
        eq_bbox_f = _np.zeros((n_eq_fast, 4), dtype=_np.float64)
        # Bulk LINE records are already a contiguous prefix. Avoid repeatedly
        # gathering and scattering every coordinate with a full-array mask.
        seg_m_f = slice(n_eq_lines_bulk) if c_line_bulk_ok else _np.flatnonzero(eq_kind_f == 1)
        gs_f = eq_geom_f[seg_m_f]
        eq_bbox_f[seg_m_f, 0] = _np.minimum(gs_f[:, 0], gs_f[:, 2])
        eq_bbox_f[seg_m_f, 1] = _np.minimum(gs_f[:, 1], gs_f[:, 3])
        eq_bbox_f[seg_m_f, 2] = _np.maximum(gs_f[:, 0], gs_f[:, 2])
        eq_bbox_f[seg_m_f, 3] = _np.maximum(gs_f[:, 1], gs_f[:, 3])
        cir_m_f = _np.flatnonzero(eq_kind_f == 2)
        if cir_m_f.size:
            gc_f = eq_geom_f[cir_m_f]
            eq_bbox_f[cir_m_f, 0] = gc_f[:, 0] - gc_f[:, 2]
            eq_bbox_f[cir_m_f, 1] = gc_f[:, 1] - gc_f[:, 2]
            eq_bbox_f[cir_m_f, 2] = gc_f[:, 0] + gc_f[:, 2]
            eq_bbox_f[cir_m_f, 3] = gc_f[:, 1] + gc_f[:, 2]
        for idx_mf, prims_mf in eq_multi_map.items():
            eq_bbox_f[idx_mf] = _prim_bounds(prims_mf)
        equip_np_pack = (eq_kind_f, eq_geom_f, eq_bbox_f, eq_geom_rows_pack, eq_multi_map)

    fast_wire_arr: Any | None = None
    fast_wire_bboxes_arr: Any | None = None
    fast_segments_arr: Any | None = None
    wire_segs_out: Sequence[tuple[float, float, float, float]] = wire_segs
    if use_np_fast and _np is not None:
        if c_line_bulk_ok and wire_line_segs_bulk is not None:
            n_wl_b = int(wire_line_segs_bulk.shape[0])
            if n_wl_b > 0 and wire_segs:
                extra = _np.fromiter(chain.from_iterable(wire_segs), dtype=_np.float64,
                                     count=4 * len(wire_segs)).reshape(-1, 4)
                fast_wire_arr = _np.concatenate((wire_line_segs_bulk, extra))
            elif n_wl_b > 0:
                fast_wire_arr = wire_line_segs_bulk
            elif wire_segs:
                fast_wire_arr = _np.asarray(wire_segs, dtype=_np.float64)
            if fast_wire_arr is not None:
                n_tot_w = int(fast_wire_arr.shape[0])
                fast_wire_bboxes_arr = _np.empty((n_tot_w, 4), dtype=_np.float64)
                fast_wire_bboxes_arr[:, 0] = _np.minimum(fast_wire_arr[:, 0], fast_wire_arr[:, 2])
                fast_wire_bboxes_arr[:, 1] = _np.minimum(fast_wire_arr[:, 1], fast_wire_arr[:, 3])
                fast_wire_bboxes_arr[:, 2] = _np.maximum(fast_wire_arr[:, 0], fast_wire_arr[:, 2])
                fast_wire_bboxes_arr[:, 3] = _np.maximum(fast_wire_arr[:, 1], fast_wire_arr[:, 3])
                wire_segs_out = _FastSegArrayView(fast_wire_arr)
            fast_segments_arr = fast_segments_arr_bulk
        else:
            if wire_segs:
                fast_wire_arr = _np.asarray(wire_segs, dtype=_np.float64)
                if bulk_parsed_ok and not bool(_np.all(_np.isfinite(fast_wire_arr) & (_np.abs(fast_wire_arr) <= max_coord))):
                    return None
                fast_wire_bboxes_arr = _np.empty((len(wire_segs), 4), dtype=_np.float64)
                fast_wire_bboxes_arr[:, 0] = _np.minimum(fast_wire_arr[:, 0], fast_wire_arr[:, 2])
                fast_wire_bboxes_arr[:, 1] = _np.minimum(fast_wire_arr[:, 1], fast_wire_arr[:, 3])
                fast_wire_bboxes_arr[:, 2] = _np.maximum(fast_wire_arr[:, 0], fast_wire_arr[:, 2])
                fast_wire_bboxes_arr[:, 3] = _np.maximum(fast_wire_arr[:, 1], fast_wire_arr[:, 3])
            if bulk_parsed_ok:
                seg_parts: list[Any] = []
                if equip_np_pack is not None:
                    ek_p, eg_p, _, _, _ = equip_np_pack
                    gs_part = eg_p[ek_p == 1]
                    if gs_part.shape[0] > 0:
                        seg_parts.append(gs_part)
                if fast_wire_arr is not None:
                    if jumper_wire_indices:
                        wl_m = _np.ones(len(wire_segs), dtype=bool)
                        wl_m[list(jumper_wire_indices)] = False
                        gw_part = fast_wire_arr[wl_m]
                    else:
                        gw_part = fast_wire_arr
                    if gw_part.shape[0] > 0:
                        seg_parts.append(gw_part)
                tail_segs_l = (*bus_segs, *frame_segs, *title_segs, *other_line_segs)
                if tail_segs_l:
                    tail_arr = _np.asarray(tail_segs_l, dtype=_np.float64)
                    if not bool(_np.all(_np.isfinite(tail_arr) & (_np.abs(tail_arr) <= max_coord))):
                        return None
                    seg_parts.append(tail_arr)
                if seg_parts:
                    fast_segments_arr = seg_parts[0] if len(seg_parts) == 1 else _np.vstack(seg_parts)
                else:
                    fast_segments_arr = _np.empty((0, 4), dtype=_np.float64)
            elif segments:
                fast_segments_arr = _np.asarray(segments, dtype=_np.float64)
            if bulk_parsed_ok and contain_single_segs:
                cs_chk = _np.asarray(contain_single_segs, dtype=_np.float64)
                if not bool(_np.all(_np.isfinite(cs_chk) & (_np.abs(cs_chk) <= max_coord))):
                    return None

    oob_count = 0
    tb_intrusion_count = 0
    if inner_frame_bbox is not None or title_block_bbox is not None:
        has_fb = inner_frame_bbox is not None
        has_tb = title_block_bbox is not None
        fx0 = (inner_frame_bbox[0] - 0.5) if inner_frame_bbox is not None else 0.0
        fy0 = (inner_frame_bbox[1] - 0.5) if inner_frame_bbox is not None else 0.0
        fx1 = (inner_frame_bbox[2] + 0.5) if inner_frame_bbox is not None else 0.0
        fy1 = (inner_frame_bbox[3] + 0.5) if inner_frame_bbox is not None else 0.0
        ix0 = (title_block_bbox[0] + 0.5) if title_block_bbox is not None else 0.0
        iy0 = (title_block_bbox[1] + 0.5) if title_block_bbox is not None else 0.0
        ix1 = (title_block_bbox[2] - 0.5) if title_block_bbox is not None else 0.0
        iy1 = (title_block_bbox[3] - 0.5) if title_block_bbox is not None else 0.0

        check_tb_txt = has_tb and has_any_tb_xdata
        for (bx0, by0, bx1, by1), is_tb_xd in contain_text_items:
            if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                oob_count += 1
            if check_tb_txt and not is_tb_xd and not (bx1 <= ix0 or bx0 >= ix1 or by1 <= iy0 or by0 >= iy1):
                tb_intrusion_count += 1

        if bulk_parsed_ok and use_np_fast and _np is not None:
            # Check wire_segs (excluding ARC jumpers whose circle bboxes are in contain_single_circles), bus_segs, and badge contain_single_segs
            if fast_wire_bboxes_arr is not None and fast_wire_arr is not None:
                n_w_all = int(fast_wire_bboxes_arr.shape[0])
                if c_line_bulk_ok and wire_line_segs_bulk is not None:
                    # Flat decoding stores LINEs first and appends only arc
                    # jumpers. Their circles are checked separately below.
                    line_end = len(wire_line_segs_bulk)
                    wb_c = fast_wire_bboxes_arr[:line_end]
                    wa_c = fast_wire_arr[:line_end]
                elif jumper_wire_indices:
                    w_line_m = _np.ones(n_w_all, dtype=bool)
                    w_line_m[list(jumper_wire_indices)] = False
                    wb_c = fast_wire_bboxes_arr[w_line_m]
                    wa_c = fast_wire_arr[w_line_m]
                else:
                    wb_c = fast_wire_bboxes_arr
                    wa_c = fast_wire_arr
                if len(wb_c) > 0:
                    if has_fb:
                        oob_count += int(
                            _np.sum((wb_c[:, 0] < fx0) | (wb_c[:, 2] > fx1) | (wb_c[:, 1] < fy0) | (wb_c[:, 3] > fy1))
                        )
                    if has_tb:
                        tb_hit_w = _np.flatnonzero(
                            (wb_c[:, 2] >= ix0) & (wb_c[:, 0] <= ix1) & (wb_c[:, 3] >= iy0) & (wb_c[:, 1] <= iy1)
                        )
                        for idx_w_tb in tb_hit_w.tolist():
                            rw = wa_c[idx_w_tb]
                            if _segment_intersects_open_rect((float(rw[0]), float(rw[1]), float(rw[2]), float(rw[3])), ix0, iy0, ix1, iy1):
                                tb_intrusion_count += 1
            for x1_s, y1_s, x2_s, y2_s in (*bus_segs, *contain_single_segs):
                bx0 = x1_s if x1_s <= x2_s else x2_s
                bx1 = x2_s if x1_s <= x2_s else x1_s
                by0 = y1_s if y1_s <= y2_s else y2_s
                by1 = y2_s if y1_s <= y2_s else y1_s
                if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                    oob_count += 1
                if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                    if _segment_intersects_open_rect((x1_s, y1_s, x2_s, y2_s), ix0, iy0, ix1, iy1):
                        tb_intrusion_count += 1
        elif _np is not None and len(contain_single_segs) >= 256:
            n_outside, n_hits = _single_line_containment(
                contain_single_segs,
                (fx0, fy0, fx1, fy1) if has_fb else None,
                (ix0, iy0, ix1, iy1) if has_tb else None,
            )
            oob_count += n_outside
            tb_intrusion_count += n_hits
        else:
            for x1_s, y1_s, x2_s, y2_s in contain_single_segs:
                bx0 = x1_s if x1_s <= x2_s else x2_s
                bx1 = x2_s if x1_s <= x2_s else x1_s
                by0 = y1_s if y1_s <= y2_s else y2_s
                by1 = y2_s if y1_s <= y2_s else y1_s
                if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                    oob_count += 1
                if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                    if _segment_intersects_open_rect((x1_s, y1_s, x2_s, y2_s), ix0, iy0, ix1, iy1):
                        tb_intrusion_count += 1

        for cx_c, cy_c, rc_c in contain_single_circles:
            bx0, by0, bx1, by1 = cx_c - rc_c, cy_c - rc_c, cx_c + rc_c, cy_c + rc_c
            if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                oob_count += 1
            if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                clx = min(max(cx_c, ix0), ix1)
                cly = min(max(cy_c, iy0), iy1)
                if hypot(cx_c - clx, cy_c - cly) < max(0.0, rc_c - 0.10):
                    tb_intrusion_count += 1

        if equip_np_pack is not None and _np is not None:
            eq_kind_c, eq_geom_c, eq_bbox_c, _, _ = equip_np_pack
            valid_eq_m = eq_kind_c > 0
            if has_fb:
                oob_count += int(
                    _np.sum(
                        valid_eq_m
                        & (
                            (eq_bbox_c[:, 0] < fx0)
                            | (eq_bbox_c[:, 2] > fx1)
                            | (eq_bbox_c[:, 1] < fy0)
                            | (eq_bbox_c[:, 3] > fy1)
                        )
                    )
                )
            if has_tb:
                tb_eq_ids = _np.flatnonzero(
                    valid_eq_m
                    & (eq_bbox_c[:, 2] >= ix0)
                    & (eq_bbox_c[:, 0] <= ix1)
                    & (eq_bbox_c[:, 3] >= iy0)
                    & (eq_bbox_c[:, 1] <= iy1)
                )
                for idx_eq_tb in tb_eq_ids.tolist():
                    kv_tb = int(eq_kind_c[idx_eq_tb])
                    re_tb = eq_geom_c[idx_eq_tb]
                    if kv_tb == 1:
                        if _segment_intersects_open_rect((float(re_tb[0]), float(re_tb[1]), float(re_tb[2]), float(re_tb[3])), ix0, iy0, ix1, iy1):
                            tb_intrusion_count += 1
                    elif kv_tb == 2:
                        cx_tb, cy_tb, rc_tb = float(re_tb[0]), float(re_tb[1]), float(re_tb[2])
                        if hypot(cx_tb - min(max(cx_tb, ix0), ix1), cy_tb - min(max(cy_tb, iy0), iy1)) < max(0.0, rc_tb - 0.10):
                            tb_intrusion_count += 1
                    elif kv_tb == 3:
                        if any(
                            _segment_intersects_open_rect(d_p, ix0, iy0, ix1, iy1)  # type: ignore[arg-type]
                            if k_p == "seg"
                            else hypot(d_p[0] - min(max(d_p[0], ix0), ix1), d_p[1] - min(max(d_p[1], iy0), iy1))
                            < max(0.0, d_p[2] - 0.10)
                            for k_p, d_p in eq_multi_map[idx_eq_tb]
                        ):
                            tb_intrusion_count += 1
        else:
            for prims_eq in equip_prims_cached:
                if not prims_eq:
                    continue
                if len(prims_eq) == 1:
                    k0_e, d0_e = prims_eq[0]
                    if k0_e == "seg":
                        x1_s, y1_s, x2_s, y2_s = d0_e  # type: ignore[misc]
                        bx0 = x1_s if x1_s <= x2_s else x2_s
                        bx1 = x2_s if x1_s <= x2_s else x1_s
                        by0 = y1_s if y1_s <= y2_s else y2_s
                        by1 = y2_s if y1_s <= y2_s else y1_s
                        if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                            oob_count += 1
                        if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                            if _segment_intersects_open_rect(d0_e, ix0, iy0, ix1, iy1):  # type: ignore[arg-type]
                                tb_intrusion_count += 1
                    else:
                        cx_c, cy_c, rc_c = d0_e  # type: ignore[misc]
                        bx0, by0, bx1, by1 = cx_c - rc_c, cy_c - rc_c, cx_c + rc_c, cy_c + rc_c
                        if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                            oob_count += 1
                        if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                            clx = min(max(cx_c, ix0), ix1)
                            cly = min(max(cy_c, iy0), iy1)
                            if hypot(cx_c - clx, cy_c - cly) < max(0.0, rc_c - 0.10):
                                tb_intrusion_count += 1
                else:
                    bx0, by0, bx1, by1 = _prim_bounds(prims_eq)
                    if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                        oob_count += 1
                    if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                        if any(
                            _segment_intersects_open_rect(d_p, ix0, iy0, ix1, iy1)  # type: ignore[arg-type]
                            if k_p == "seg"
                            else hypot(d_p[0] - min(max(d_p[0], ix0), ix1), d_p[1] - min(max(d_p[1], iy0), iy1))
                            < max(0.0, d_p[2] - 0.10)
                            for k_p, d_p in prims_eq
                        ):
                            tb_intrusion_count += 1

        for prims_m in contain_multi_prims:
            bx0, by0, bx1, by1 = _prim_bounds(prims_m)
            if has_fb and (bx0 < fx0 or bx1 > fx1 or by0 < fy0 or by1 > fy1):
                oob_count += 1
            if has_tb and not (bx1 < ix0 or bx0 > ix1 or by1 < iy0 or by0 > iy1):
                if any(_segment_intersects_open_rect(d_m, ix0, iy0, ix1, iy1) for _, d_m in prims_m):  # type: ignore[arg-type]
                    tb_intrusion_count += 1

    containment_checks = {
        "frame_present": inner_frame_bbox is not None,
        "title_block_present": title_block_bbox is not None,
        "inner_frame_bbox_mm": [round(v, 2) for v in inner_frame_bbox] if inner_frame_bbox is not None else None,
        "title_block_bbox_mm": [round(v, 2) for v in title_block_bbox] if title_block_bbox is not None else None,
        "out_of_frame_entity_count": oob_count,
        "title_block_intrusion_count": tb_intrusion_count,
        "passed": oob_count == 0 and tb_intrusion_count == 0,
    }

    snapshot: dict[str, Any] = {
        "raw_entity_count": raw_entity_count,
        "type_counts": dict(sorted(type_counts.items())),
        "layer_counts": dict(sorted(layer_counts.items())),
        "text_items": text_items,
        "texts": texts,
        "fault_badge_entity_count": fault_badge_entity_count,
        "fault_badge_texts": fault_badge_texts,
        "segments": segments,
        "segments_arr": fast_segments_arr,
        "equip_entity_count": n_eq_fast,
        "equip_entities": equip_entities,
        "equip_prims_cached": equip_prims_cached,
        "equip_np_pack": equip_np_pack,
        "equip_circle_count": equip_circle_count,
        "equip_line_count": equip_line_count,
        "bus_entity_count": bus_entity_count,
        "bus_segs": bus_segs,
        "wire_entity_count": wire_entity_count,
        "wire_segs": wire_segs_out,
        "wire_arr": fast_wire_arr,
        "wire_bboxes_arr": fast_wire_bboxes_arr,
        "jumper_wire_indices": jumper_wire_indices,
        "containment_checks": containment_checks,
    }
    return snapshot


def _remember_sld_snapshot(cache_key: DXFContentKey, snapshot: dict[str, Any]) -> None:
    with _FAST_SLD_CACHE_LOCK:
        _FAST_SLD_CACHE[cache_key] = snapshot
        _FAST_SLD_CACHE.move_to_end(cache_key)
        while len(_FAST_SLD_CACHE) > _FAST_SLD_CACHE_MAX:
            _FAST_SLD_CACHE.popitem(last=False)


def _read_sld_bytes(
    raw: bytes, identity: tuple[str, int, int, int],
) -> tuple[Any, dict[str, Any] | None]:
    """On a cold large input, hash the immutable buffer while parsing it.

    Metadata can rule out a hit but never authorizes one. The worker only
    reads bytes, never a document or path. Concurrent audits use at most
    one additional worker, and always join it before returning.
    """
    if len(raw) != identity[1]:
        raise ValueError("DXF changed while reading the electrical drawing")
    if len(raw) >= _SLD_OVERLAP_BYTES and _SLD_DIGEST_SLOT.acquire(blocking=False):
        try:
            with _READONLY_DXF_CACHE_LOCK:
                possible_hit = any(k[:-1] == identity for k in _READONLY_DXF_CACHE)
            with _FAST_SLD_CACHE_LOCK:
                possible_hit = possible_hit or any(k[:-1] == identity for k in _FAST_SLD_CACHE)
            if not possible_hit:
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sld-digest") as worker:
                    try:
                        digest = worker.submit(hashlib.sha256, raw)
                    except RuntimeError:  # Threads unavailable. Use the serial path below.
                        pass
                    else:
                        snapshot = _parse_sld_snapshot(raw)
                        key: DXFContentKey = (*identity, digest.result().hexdigest())
                        if snapshot is not None:
                            _remember_sld_snapshot(key, snapshot)
                        return None, snapshot
        finally:
            _SLD_DIGEST_SLOT.release()

    key = (*identity, hashlib.sha256(raw).hexdigest())
    with _READONLY_DXF_CACHE_LOCK:
        doc = _READONLY_DXF_CACHE.get(key)
        if doc is not None:
            _READONLY_DXF_CACHE.move_to_end(key)
            return doc, None
    return None, _try_fast_parse_ascii_sld(raw, key)


def audit_electrical_sld(
    path: Path | str | Any,
    expectations: Sequence[tuple[str, int] | str] = (),
    crossing_limit: int = 40,
    *,
    expect_text: Sequence[tuple[str, int] | str] | None = None,
    dxf_doc: Any | None = None,
    labels_only: bool = False,
    expected_transformers: int | None = None,
    expected_transformer_count: int | None = None,
    expected_topology: str | Sequence[str] | None = None,
    visual_gate: bool = False,
    inner_border: Sequence[float] | None = None,
    titleblock_zone: Sequence[float] | None = None,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
) -> dict[str, Any]:
    """Audit an electrical SLD DXF, reporting label counts, equipment geometry, and bus connectivity separately."""
    if int(crossing_limit) < 0:
        raise ValueError(f"crossing_limit must be non-negative, got {crossing_limit}")
    if (
        expected_transformers is not None
        and expected_transformer_count is not None
        and int(expected_transformers) != int(expected_transformer_count)
    ):
        raise ValueError(
            f"conflicting expected_transformers={expected_transformers} and expected_transformer_count={expected_transformer_count}"
        )
    eff_expected_xfmrs = expected_transformers if expected_transformers is not None else expected_transformer_count
    if eff_expected_xfmrs is not None and int(eff_expected_xfmrs) < 0:
        raise ValueError(f"expected_transformers must be non-negative, got {eff_expected_xfmrs}")
    if isinstance(expected_topology, str) and expected_topology.strip():
        normalize_bus_topology(expected_topology, field_name="expected_topology")
    elif isinstance(expected_topology, Sequence) and not isinstance(expected_topology, (str, bytes)):
        for idx_t, t_item in enumerate(expected_topology):
            if t_item is not None and str(t_item).strip():
                normalize_bus_topology(str(t_item), field_name=f"expected_topology[{idx_t}]")

    norm_expectations_ex: list[tuple[str, int, bool]] = []
    combined_expectations: list[tuple[str, int] | str] = [
        *expectations,
        *(expect_text if expect_text is not None else ()),
    ]
    for exp_item in combined_expectations:
        if isinstance(exp_item, str):
            raw_s = exp_item.strip()
            if not raw_s:
                raise ValueError("empty text pattern in expectations")
            parsed_eq = False
            if "=" in raw_s:
                lhs_s, rhs_s = raw_s.rsplit("=", 1)
                lhs_clean = lhs_s.strip()
                rhs_clean = rhs_s.strip()
                try:
                    c_int_eq = int(rhs_clean)
                    parsed_eq = True
                except ValueError:
                    c_int_eq = 1
                if parsed_eq:
                    if not lhs_clean:
                        raise ValueError("empty text pattern in expectations")
                    if c_int_eq < 0:
                        raise ValueError(f"expected count for pattern {lhs_clean!r} must be non-negative, got {c_int_eq}")
                    norm_expectations_ex.append((lhs_clean, c_int_eq, True))
                    continue
            norm_expectations_ex.append((raw_s, 1, False))
        else:
            pat, exp_cnt = exp_item
            p_str = str(pat).strip()
            if not p_str:
                raise ValueError("empty text pattern in expectations")
            c_int = int(exp_cnt)
            if c_int < 0:
                raise ValueError(f"expected count for pattern {p_str!r} must be non-negative, got {c_int}")
            norm_expectations_ex.append((p_str, c_int, True))

    needs_visual_gate = bool(visual_gate or emit_redline_dxf_path is not None or emit_redline_png_path is not None)
    gc_was_on = gc.isenabled()
    if gc_was_on:
        gc.disable()
    try:
        return _audit_electrical_sld_impl(
            path,
            norm_expectations_ex=norm_expectations_ex,
            crossing_limit=crossing_limit,
            dxf_doc=dxf_doc,
            labels_only=labels_only,
            eff_expected_xfmrs=eff_expected_xfmrs,
            expected_topology=expected_topology,
            needs_visual_gate=needs_visual_gate,
            inner_border=inner_border,
            titleblock_zone=titleblock_zone,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )
    finally:
        if gc_was_on:
            gc.enable()


def _audit_electrical_sld_impl(
    path: Path | str | Any,
    *,
    norm_expectations_ex: list[tuple[str, int, bool]],
    crossing_limit: int,
    dxf_doc: Any | None,
    labels_only: bool,
    eff_expected_xfmrs: int | None,
    expected_topology: str | Sequence[str] | None,
    needs_visual_gate: bool,
    inner_border: Sequence[float] | None,
    titleblock_zone: Sequence[float] | None,
    emit_redline_dxf_path: Path | str | None,
    emit_redline_png_path: Path | str | None,
) -> dict[str, Any]:
    fast_snap: dict[str, Any] | None = None
    doc: Any = None
    if dxf_doc is not None:
        if isinstance(path, (str, Path)):
            p_cand = Path(path).expanduser()
            dxf_path: Path | None = p_cand.resolve(strict=False)
            if dxf_path.exists() and dxf_path.is_dir():
                raise ValueError(f"expected a DXF file path, got directory: {dxf_path}")
        else:
            dxf_path = None
        doc = dxf_doc
    elif isinstance(path, (str, Path)):
        dxf_path, identity = dxf_file_stat_key(path)
        if dxf_path.is_dir():
            raise ValueError(f"expected a DXF file path, got directory: {dxf_path}")
        if not needs_visual_gate and 0 < identity[1] <= DEFAULT_MAX_INPUT_BYTES:
            # Hash the very bytes being parsed. A second file open can observe
            # an editor's later save and associate it with the previous digest.
            with dxf_path.open("rb", buffering=0) as stream:
                raw = stream.read(identity[1] + 1)
            doc, fast_snap = _read_sld_bytes(raw, identity)
            del raw
        if fast_snap is None and doc is None:
            doc = read_dxf_readonly_cached(dxf_path)
    else:
        dxf_path = None
        doc = path

    equip_line_rows: list[tuple[float, float, float, float]] | None = None
    equip_other: dict[int, list[tuple[str, tuple[float, ...]]]] = {}
    not_single: list[int] = []
    if fast_snap is not None:
        raw_entity_count = int(fast_snap["raw_entity_count"])
        total_entity_count = raw_entity_count
        # Only detach report-facing values. Never expose the cache's nested
        # geometry checks for a caller to accidentally change on a later run.
        type_counts_dict: dict[str, int] = fast_snap["type_counts"].copy()
        layer_counts_dict: dict[str, int] = fast_snap["layer_counts"].copy()
        text_items: list[tuple[str, float, float]] = fast_snap["text_items"]
        texts: list[str] = fast_snap["texts"]
        fault_badge_entity_count = int(fast_snap["fault_badge_entity_count"])
        fault_badge_texts: list[str] = list(fast_snap["fault_badge_texts"])
        segments: list[tuple[float, float, float, float]] = fast_snap["segments"]
        fast_segments_arr: Any = fast_snap.get("segments_arr")
        equip_entities: list[Any] = fast_snap["equip_entities"]
        equip_prims_cached: list[list[tuple[str, tuple[float, ...]]]] = fast_snap["equip_prims_cached"]
        fast_equip_np_pack: Any = fast_snap.get("equip_np_pack")
        equip_circle_count = int(fast_snap["equip_circle_count"])
        equip_line_count = int(fast_snap["equip_line_count"])
        bus_entity_count = int(fast_snap["bus_entity_count"])
        bus_segs: list[tuple[float, float, float, float]] = fast_snap["bus_segs"]
        wire_entity_count = int(fast_snap["wire_entity_count"])
        wire_segs: list[tuple[float, float, float, float]] = fast_snap["wire_segs"]
        fast_wire_arr: Any = fast_snap.get("wire_arr")
        fast_wire_bboxes_arr: Any = fast_snap.get("wire_bboxes_arr")
        jumper_wire_indices: set[int] = fast_snap["jumper_wire_indices"]
        fast_containment_checks: dict[str, Any] | None = deepcopy(fast_snap["containment_checks"])
        containment_items: list[tuple[Any, str]] = []
        prims_by_idx: list[list[tuple[str, tuple[float, ...]]]] = []
    else:
        fast_containment_checks = None
        fast_equip_np_pack = None
        fast_segments_arr = None
        fast_wire_arr = None
        fast_wire_bboxes_arr = None
        msp = doc.modelspace()
        raw_entity_count = 0

        def visible_items() -> Iterator[tuple[Any, str, str]]:
            nonlocal raw_entity_count
            for ent in msp:
                kind = ent.dxftype()
                # A LINE has no attribute flags or child objects. Group 60
                # is its only entity visibility flag and defaults to zero.
                if kind == "LINE" and not ent.dxf.__dict__.get("invisible"):
                    raw_entity_count += 1
                    yield ent, ent.dxf.layer or "0", kind
                elif not _is_entity_invisible(ent):
                    raw_entity_count += 1
                    if kind == "INSERT":
                        yield from _expand_modelspace_entities((ent,))
                    else:
                        yield ent, str(getattr(ent.dxf, "layer", "0") or "0"), kind

        type_counts: dict[str, int] = {}
        layer_counts: dict[str, int] = {}
        text_items, fault_badge_texts = [], []
        fault_badge_entity_count = 0
        prims_by_idx, segments = [], []
        equip_entities = []
        equip_prims_cached = []
        equip_circle_count = equip_line_count = bus_entity_count = 0
        bus_segs = []
        wire_entity_count = 0
        wire_segs, jumper_wire_indices = [], set()
        batch_lines = _np is not None and length_hint(msp) >= 256
        if batch_lines:
            equip_line_rows = []
        containment_items = []
        # Derive all views of the current document in one pass. Do not
        # cache decisions across calls: callers may edit the document.
        for ent_e, eff_layer, dtype in visible_items():
            type_counts[dtype] = type_counts.get(dtype, 0) + 1
            layer_counts[eff_layer] = layer_counts.get(eff_layer, 0) + 1
            lu_e = eff_layer if eff_layer in {"WIRE", "EQUIP", "BUS"} else eff_layer.strip().upper()
            # For a straight conductor there is exactly one segment for
            # crossings, graph topology and clipping. Keep curved jumpers
            # and multi-segment entities on the per-entity path below.
            if equip_line_rows is not None and dtype == "LINE" and lu_e in {"WIRE", "EQUIP", "BUS"}:
                start, end = ent_e.dxf.start, ent_e.dxf.end
                line = (start.x, start.y, end.x, end.y)
                segments.append(line)
                if lu_e == "WIRE":
                    wire_entity_count += 1
                    wire_segs.append(line)
                elif lu_e == "EQUIP":
                    equip_line_rows.append(line)
                    equip_line_count += 1
                else:
                    bus_entity_count += 1
                    bus_segs.append(line)
                continue
            if dtype in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
                tv = _text_value(ent_e)
                if tv:
                    text_items.append((tv, *_text_xy(ent_e)))
                    if lu_e == "EL-FAULT-BADGE":
                        fault_badge_texts.append(tv)
            prims = _entity_primitives(ent_e)
            containment_items.append((ent_e, eff_layer))
            prims_by_idx.append(prims)
            if lu_e == "EL-FAULT-BADGE":
                fault_badge_entity_count += 1
            elif lu_e != "QA-REDLINE-DIAG":
                for kind, seg in prims:
                    if kind == "seg":
                        if batch_lines:
                            # Crossings include all visible geometry. Clipping
                            # counts polylines once and ignores frame/title lines.
                            not_single.append(len(segments))
                        segments.append(seg)
            if lu_e == "EQUIP":
                if equip_line_rows is not None:
                    equip_other[len(equip_line_rows)] = prims
                    equip_line_rows.append((0.0, 0.0, 0.0, 0.0))
                else:
                    equip_entities.append(ent_e)
                    equip_prims_cached.append(prims)
                if dtype == "CIRCLE":
                    equip_circle_count += 1
                elif dtype in {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "SPLINE", "ELLIPSE"}:
                    equip_line_count += 1
            elif lu_e == "BUS":
                bus_entity_count += 1
                if dtype in {"ARC", "CIRCLE"}:
                    bus_segs.extend(seg for k, seg in _flatten_entity_path_segments(ent_e) if k == "seg")  # type: ignore[misc]
                else:
                    bus_segs.extend(seg for k, seg in prims if k == "seg")  # type: ignore[misc]
            elif lu_e == "WIRE":
                wire_entity_count += 1
                extra_wires, jumpers = _extract_wire_segments_with_jumpers((ent_e,))
                if jumpers:
                    offset = len(wire_segs)
                    jumper_wire_indices.update(offset + j for j in jumpers)
                wire_segs.extend(extra_wires)
        total_entity_count = sum(type_counts.values())
        type_counts_dict = dict(sorted(type_counts.items()))
        layer_counts_dict = dict(sorted(layer_counts.items()))
        texts = [tv for tv, _, _ in text_items]
        if batch_lines and len(segments) >= 64:
            fast_segments_arr = _segment_rows(segments)
        if _np is not None and len(wire_segs) >= 96:
            fast_wire_arr = _segment_rows(wire_segs)

    crossings = find_axis_crossings(segments, segments_arr=fast_segments_arr)

    def _count_label_matches(pat_s: str) -> int:
        return sum(1 for text in texts if pat_s in text)

    label_checks: dict[str, dict[str, Any]] = {}
    for pattern, expected, exact_mode in norm_expectations_ex:
        actual_cnt = _count_label_matches(pattern)
        label_checks[pattern] = {
            "expected": expected,
            "actual": actual_cnt,
            "ok": (actual_cnt == expected) if exact_mode else (actual_cnt >= expected),
        }
    failed_labels = [k for k, v in label_checks.items() if not v["ok"]]
    labels_ok = len(failed_labels) == 0

    equip_entity_count = (
        int(fast_snap["equip_entity_count"]) if fast_snap is not None
        else len(equip_line_rows) if equip_line_rows is not None else len(equip_entities)
    )

    if eff_expected_xfmrs is not None:
        expected_xfmr_count = max(0, int(eff_expected_xfmrs))
    else:
        expected_xfmr_count = _infer_expected_transformers_from_expectations(
            [(pat, exp_c) for pat, exp_c, _ in norm_expectations_ex]
        )
    # Each main transformer symbol draws >= 2 overlapping winding circles on EQUIP
    min_expected_equip_circles = max(1 if expected_xfmr_count == 0 else 2 * expected_xfmr_count, 0)

    bus_tap_count = 0
    bus_taps_np = None
    if bus_segs and wire_segs:
        b_bbs = [(_seg_bbox(bs), bs) for bs in bus_segs]
        all_bx0 = min(bb[0] for bb, _ in b_bbs) - 1.0
        all_by0 = min(bb[1] for bb, _ in b_bbs) - 1.0
        all_bx1 = max(bb[2] for bb, _ in b_bbs) + 1.0
        all_by1 = max(bb[3] for bb, _ in b_bbs) + 1.0
        has_jmp = bool(jumper_wire_indices)
        use_tap_arrays = _np is not None and len(wire_segs) >= 128 and len(b_bbs) <= 64
        tap_kernel = getattr(_sld_graph, "bus_taps", None)
        if use_tap_arrays and tap_kernel is not None and fast_wire_arr is not None:
            mask_jmp = _np.zeros(len(wire_segs), dtype=bool)
            if has_jmp:
                mask_jmp[list(jumper_wire_indices)] = True
            records = tap_kernel(fast_wire_arr, _np.asarray(bus_segs, dtype=_np.float64), mask_jmp, 1.0, 0.45)
            if records is not None:
                bus_taps_np = _np.frombuffer(records, dtype=_np.int32).reshape(-1, 3)
        if bus_taps_np is not None:
            hit_w = _np.zeros(len(wire_segs), dtype=bool)
            hit_w[bus_taps_np[(bus_taps_np[:, 2] & 1) != 0, 1]] = True
            bus_tap_count = int(hit_w.sum())
        elif use_tap_arrays:
            w_tap_arr = fast_wire_arr if fast_wire_arr is not None else _np.asarray(wire_segs, dtype=_np.float64)
            # Query the expanded box of each bus individually. The global
            # envelope spans all voltage levels, including most of the sheet.
            hit_w = _np.zeros(len(w_tap_arr), dtype=bool)
            wx0, wy0, wx1, wy1 = _np.ascontiguousarray(w_tap_arr.T)
            for (bx0, by0, bx1, by1), bus in b_bbs:
                for px, py in ((wx0, wy0), (wx1, wy1)):
                    candidate = _np.flatnonzero(
                        (px >= bx0 - 1.0) & (px <= bx1 + 1.0)
                        & (py >= by0 - 1.0) & (py <= by1 + 1.0) & ~hit_w
                    )
                    if candidate.size:
                        d2 = _pt_seg_dist2_np(px[candidate], py[candidate], *bus)
                        hit_w[candidate] = _np.sqrt(d2) <= 1.0
            if has_jmp:
                hit_w[list(jumper_wire_indices)] = False
            bus_tap_count = int(hit_w.sum())
        elif len(b_bbs) <= 32:
            for w_i, (wx1, wy1, wx2, wy2) in enumerate(wire_segs):
                if has_jmp and w_i in jumper_wire_indices:
                    continue
                hit_tap_b = False
                if all_bx0 <= wx1 <= all_bx1 and all_by0 <= wy1 <= all_by1:
                    for (bbx0, bby0, bbx1, bby1), bs_seg in b_bbs:
                        if bbx0 - 1.0 <= wx1 <= bbx1 + 1.0 and bby0 - 1.0 <= wy1 <= bby1 + 1.0:
                            if _point_to_segment_distance(wx1, wy1, bs_seg) <= 1.0:
                                hit_tap_b = True
                                break
                if not hit_tap_b and all_bx0 <= wx2 <= all_bx1 and all_by0 <= wy2 <= all_by1:
                    for (bbx0, bby0, bbx1, bby1), bs_seg in b_bbs:
                        if bbx0 - 1.0 <= wx2 <= bbx1 + 1.0 and bby0 - 1.0 <= wy2 <= bby1 + 1.0:
                            if _point_to_segment_distance(wx2, wy2, bs_seg) <= 1.0:
                                hit_tap_b = True
                                break
                if hit_tap_b:
                    bus_tap_count += 1
        else:
            tap_cell_sz = 14.0
            tap_b_grid = _build_bbox_grid([bb for bb, _ in b_bbs], pad=1.0, cell_size=tap_cell_sz)
            for w_i, (wx1, wy1, wx2, wy2) in enumerate(wire_segs):
                if has_jmp and w_i in jumper_wire_indices:
                    continue
                cand_b1 = _query_bbox_grid(tap_b_grid, (wx1, wy1, wx1, wy1), pad=0.0, cell_size=tap_cell_sz)
                if any(_point_to_segment_distance(wx1, wy1, bus_segs[b_i]) <= 1.0 for b_i in cand_b1):
                    bus_tap_count += 1
                    continue
                cand_b2 = _query_bbox_grid(tap_b_grid, (wx2, wy2, wx2, wy2), pad=0.0, cell_size=tap_cell_sz)
                if any(_point_to_segment_distance(wx2, wy2, bus_segs[b_i]) <= 1.0 for b_i in cand_b2):
                    bus_tap_count += 1
    direct_bus_crossings = find_axis_crossings(bus_segs)
    containment_checks = (
        fast_containment_checks
        if fast_containment_checks is not None
        else _audit_frame_and_title_block_containment(
            containment_items, prims_by_idx,
            line_segments=segments if equip_line_rows is not None else (),
            line_rows=fast_segments_arr, not_single=not_single,
        )
    )

    if labels_only:
        equipment_checks: dict[str, Any] = {
            "verified": False,
            "passed": None,
            "equip_entity_count": equip_entity_count,
            "equip_circle_count": equip_circle_count,
            "equip_line_count": equip_line_count,
            "bus_entity_count": bus_entity_count,
            "wire_entity_count": wire_entity_count,
            "note_zh": "仅请求文字标签计数，未核验 EQUIP 设备图元。",
        }
        connectivity_checks: dict[str, Any] = {
            "verified": False,
            "passed": None,
            "bus_segment_count": len(bus_segs),
            "wire_segment_count": len(wire_segs),
            "bus_tap_count": bus_tap_count,
            "direct_bus_crossings_count": len(direct_bus_crossings),
            "covered_checks": [],
            "note_zh": "仅请求文字标签计数，未核验母线与间隔连接。",
        }
        verification_scope = "labels_only"
        if labels_ok:
            status = "labels_passed_equipment_unverified"
            summary_zh = "标签通过、设备未核验"
        else:
            status = "failed"
            summary_zh = f"标签计数未通过：{', '.join(failed_labels)}"
    else:
        graph_stats = _audit_equipment_wire_bus_graph(
            equip_entities,
            wire_segs,
            bus_segs,
            equip_prims_override=equip_prims_cached,
            equip_line_rows=equip_line_rows,
            equip_other=equip_other,
            equip_np_pack=fast_equip_np_pack,
            wire_arr_override=fast_wire_arr,
            wire_bboxes_arr_override=fast_wire_bboxes_arr,
            bus_taps_np=bus_taps_np,
            jumper_wire_indices=jumper_wire_indices,
            text_items=text_items,
            expected_topology=expected_topology,
        )
        equip_issues: list[str] = []
        if equip_entity_count == 0:
            equip_issues.append("missing_equip_entities")
        if bus_entity_count == 0:
            equip_issues.append("missing_bus_entities")
        if wire_entity_count == 0:
            equip_issues.append("missing_wire_entities")
        detected_xfmr_count = int(graph_stats["transformer_cluster_count"])
        if expected_xfmr_count > 0 and detected_xfmr_count < expected_xfmr_count:
            equip_issues.append(
                f"missing_main_transformer_symbols(detected={detected_xfmr_count}<expected={expected_xfmr_count})"
            )
        if expected_xfmr_count > 0 and equip_circle_count < min_expected_equip_circles:
            equip_issues.append(
                f"insufficient_transformer_winding_circles({equip_circle_count}<{min_expected_equip_circles})"
            )
        equip_ok = len(equip_issues) == 0

        conn_issues: list[str] = []
        if len(bus_segs) == 0:
            conn_issues.append("no_busbar_segments")
        if bus_tap_count == 0:
            conn_issues.append("no_wire_taps_on_busbar")
        if len(direct_bus_crossings) > 0:
            conn_issues.append(f"direct_bus_to_bus_crossings({len(direct_bus_crossings)})")
        if graph_stats["cross_voltage_short_count"] > 0:
            conn_issues.append(
                f"cross_voltage_bus_short_circuit({graph_stats['cross_voltage_short_count']})"
            )
        if graph_stats.get("same_voltage_bus_short_count", 0) > 0:
            conn_issues.append(
                f"double_bus_direct_short_circuit({graph_stats['same_voltage_bus_short_count']})"
            )
        if graph_stats.get("wire_bus_crossing_count", 0) > 0:
            conn_issues.append(
                f"wire_piercing_busbar_without_junction({graph_stats['wire_bus_crossing_count']})"
            )
        if containment_checks["out_of_frame_entity_count"] > 0:
            conn_issues.append(
                f"entity_outside_inner_frame({containment_checks['out_of_frame_entity_count']})"
            )
        if containment_checks["title_block_intrusion_count"] > 0:
            conn_issues.append(
                f"title_block_zone_intrusion({containment_checks['title_block_intrusion_count']})"
            )
        for sec_fail in graph_stats.get("section_balance_failures", ()):
            conn_issues.append(sec_fail)
        for br_fail in graph_stats.get("bridge_topology_failures", ()):
            conn_issues.append(br_fail)
        if graph_stats["detached_equip_entity_count"] > 0:
            conn_issues.append(
                f"equip_terminals_detached_from_wires({graph_stats['detached_equip_entity_count']})"
            )
        if graph_stats["two_port_missing_terminal_count"] > 0:
            conn_issues.append(
                f"two_port_equip_missing_terminal({graph_stats['two_port_missing_terminal_count']})"
            )
        for xf_fail in graph_stats["transformer_terminal_failures"]:
            conn_issues.append(xf_fail)
        if graph_stats["bus_unreachable_equip_entity_count"] > 0:
            conn_issues.append(
                f"equip_unreachable_from_busbar({graph_stats['bus_unreachable_equip_entity_count']})"
            )
        if graph_stats["disconnected_wire_segment_count"] > 0:
            conn_issues.append(
                f"wire_segments_disconnected_from_busbar({graph_stats['disconnected_wire_segment_count']})"
            )
        conn_ok = len(conn_issues) == 0

        equipment_checks = {
            "verified": True,
            "passed": equip_ok,
            "equip_entity_count": equip_entity_count,
            "equip_circle_count": equip_circle_count,
            "equip_line_count": equip_line_count,
            "bus_entity_count": bus_entity_count,
            "wire_entity_count": wire_entity_count,
            "detected_transformer_count": detected_xfmr_count,
            "expected_transformer_count": expected_xfmr_count,
            "issues": equip_issues,
        }
        connectivity_checks = {
            "verified": True,
            "passed": conn_ok,
            "bus_segment_count": len(bus_segs),
            "wire_segment_count": len(wire_segs),
            "bus_tap_count": bus_tap_count,
            "direct_bus_crossings_count": len(direct_bus_crossings),
            "cross_voltage_short_count": graph_stats["cross_voltage_short_count"],
            "same_voltage_bus_short_count": graph_stats.get("same_voltage_bus_short_count", 0),
            "wire_bus_crossing_count": graph_stats.get("wire_bus_crossing_count", 0),
            "out_of_frame_entity_count": containment_checks["out_of_frame_entity_count"],
            "title_block_intrusion_count": containment_checks["title_block_intrusion_count"],
            "section_balance_failures": graph_stats.get("section_balance_failures", []),
            "bus_band_counts": graph_stats.get("bus_band_counts", []),
            "equip_cluster_count": graph_stats["equip_cluster_count"],
            "connected_equip_cluster_count": graph_stats["connected_equip_cluster_count"],
            "detached_equip_cluster_count": graph_stats["detached_equip_cluster_count"],
            "detached_equip_entity_count": graph_stats["detached_equip_entity_count"],
            "two_port_missing_terminal_count": graph_stats["two_port_missing_terminal_count"],
            "transformer_cluster_count": graph_stats["transformer_cluster_count"],
            "transformer_terminal_failures": graph_stats["transformer_terminal_failures"],
            "bus_unreachable_equip_entity_count": graph_stats["bus_unreachable_equip_entity_count"],
            "disconnected_wire_segment_count": graph_stats["disconnected_wire_segment_count"],
            "bridge_topology_checks": graph_stats.get("bridge_topology_checks", []),
            "covered_checks": [
                "busbar_segments_present",
                "bay_wire_to_busbar_tap_landing",
                "equip_symbol_terminal_to_wire_landing",
                "two_port_opposite_terminal_continuity",
                "transformer_hv_lv_dual_bus_reachability",
                "bus_to_wire_to_equip_graph_continuity",
                "no_direct_bus_to_bus_cross_short",
                "no_same_voltage_double_bus_direct_short",
                "no_unbridged_wire_piercing_busbar",
                "inner_frame_and_title_block_containment",
                "split_bridge_section_balance",
                "inner_outer_bridge_breaker_placement",
            ],
            "issues": conn_issues,
        }
        verification_scope = "labels_equipment_and_connectivity"
        if labels_ok and equip_ok and conn_ok:
            status = "passed"
            summary_zh = (
                f"标签计数通过，设备图元核验通过（EQUIP={equip_entity_count}，设备组={graph_stats['equip_cluster_count']}），"
                f"母线—导线—设备端子连接检查通过（母线={len(bus_segs)}，间隔接入点={bus_tap_count}）。"
            )
        else:
            status = "failed"
            fail_parts: list[str] = []
            if not labels_ok:
                fail_parts.append(f"标签不匹配({', '.join(failed_labels)})")
            if not equip_ok:
                fail_parts.append(f"设备图元缺失或不足({', '.join(equip_issues)})")
            if not conn_ok:
                fail_parts.append(f"母线或设备连接异常({', '.join(conn_issues)})")
            summary_zh = "电气主接线审计未通过：" + "；".join(fail_parts)

    fault_badge_checks = {
        "present": fault_badge_entity_count > 0,
        "passed": bool(containment_checks["passed"]),
        "layer": "EL-FAULT-BADGE",
        "entity_count": fault_badge_entity_count,
        "k1_present": any("K1" in t for t in fault_badge_texts),
        "k2_present": any("K2" in t for t in fault_badge_texts),
        "texts": fault_badge_texts,
    }

    vg_report: dict[str, Any] | None = None
    if needs_visual_gate:
        from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

        vg_report = run_visual_containment_gate(
            doc if (dxf_doc is not None and doc is not None) else (dxf_path if dxf_path is not None else doc),
            inner_border=inner_border,
            titleblock_zone=titleblock_zone,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )
        if not labels_only and vg_report["status"] != "passed":
            status = "failed"
            summary_zh = f"{summary_zh}；视觉包容门禁未通过({vg_report['violation_count']}项)"

    all_errors: list[str] = [f"label_mismatch:{k}" for k in failed_labels]
    if not labels_only:
        all_errors.extend(equipment_checks.get("issues", ()))
        all_errors.extend(connectivity_checks.get("issues", ()))
        if vg_report is not None and vg_report["status"] != "passed":
            all_errors.append(f"visual_gate_violations({vg_report['violation_count']})")

    out_report: dict[str, Any] = {
        "path": str(dxf_path) if dxf_path is not None else "<in-memory-dxf>",
        "status": status,
        "passed": status in {"passed", "labels_passed_equipment_unverified"},
        "verification_scope": verification_scope,
        "summary_zh": summary_zh,
        "entity_count": total_entity_count,
        "raw_entity_count": raw_entity_count,
        "type_counts": type_counts_dict,
        "layer_counts": layer_counts_dict,
        "text_count": len(texts),
        "label_checks": label_checks,
        "text_checks": label_checks,
        "expectations": label_checks,
        "failed_expectations": failed_labels,
        "missing_expected_text": failed_labels,
        "out_of_bounds_count": containment_checks["out_of_frame_entity_count"],
        "errors": all_errors,
        "equipment_checks": equipment_checks,
        "connectivity_checks": connectivity_checks,
        "containment_checks": containment_checks,
        "fault_badge_checks": fault_badge_checks,
        "axis_crossings_count": len(crossings),
        "axis_crossings_sample": crossings[:crossing_limit],
    }
    if vg_report is not None:
        out_report["visual_gate"] = vg_report
    return out_report


def generate_electrical_sld_bundle(
    spec: Mapping[str, Any],
    output_dir: Path | str,
    *,
    stem: str = "electrical_sld",
    expect_text: Sequence[tuple[str, int] | str] | None = None,
    render_lock=None,
    fault_spec: Mapping[str, Any] | None = None,
    auto_size_from_fault: bool = False,
    visual_gate: bool = False,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
) -> dict[str, Any]:
    """Generate electrical SLD DXF/SVG/PDF + PNG preview + SLD audit report."""
    from cad_skill_core.process import (
        CHECKS_SUFFIX,
        JOURNAL_SUFFIX,
        build_check_markers,
        build_process_journal,
        emit_progress,
        emit_stage_event,
        write_json_atomic,
    )
    from cad_skill_core.process.progress import has_stage_sink

    validated_levels = validate_electrical_sld_spec(spec)
    declared_xfmr_count = sum(
        len(as_list(lvl.get("transformers") or None))
        for lvl in validated_levels
    )
    clean_stem = _validate_safe_stem(stem)
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    has_fault_badges = bool(
        auto_size_from_fault
        or fault_spec is not None
        or spec.get("auto_size_from_fault")
        or spec.get("fault_spec") is not None
    )
    stream_primitives = has_stage_sink()
    layer_names = ["BORDER", "BUS", "WIRE", "EQUIP", "TEXT", "TITLE"] + (["EL-FAULT-BADGE"] if has_fault_badges else [])

    def _on_stage(diag: Diagram, rec: dict[str, Any]) -> None:
        emit_progress(rec["index"] + 1, None, f"第 {rec['index'] + 1} 步：{rec['title']}")
        if not stream_primitives:
            return
        event: dict[str, Any] = {
            "type": "stage",
            "live": True,
            "index": rec["index"],
            "id": f"s{rec['index'] + 1:02d}",
            "key": rec["key"],
            "title": rec["title"],
            "group": rec["group"],
            "basis": rec["basis"],
            "elapsed_ms": rec["elapsed_ms"],
            "entity_count": rec["end"] - rec["start"],
            "sheet_bounds": [0.0, 0.0, diag.width, diag.height],
            "layers": layer_names,
            "primitives": [
                entity_primitive(diag.entities[i], f"~{i}")
                for i in range(rec["start"], rec["end"])
            ],
        }
        emit_stage_event(event)

    diagram = draw_diagram(
        spec,
        stage_listener=_on_stage,
        fault_spec=fault_spec,
        auto_size_from_fault=auto_size_from_fault,
    )
    dxf_path = _safe_child(out_root, f"{clean_stem}.dxf")
    svg_path = _safe_child(out_root, f"{clean_stem}.svg")
    pdf_path = _safe_child(out_root, f"{clean_stem}.pdf")

    if render_lock is not None:
        with render_lock:
            symbol_font = resolve_bundle_symbol_font(diagram)
    else:
        symbol_font = resolve_bundle_symbol_font(diagram)
    handles = export_dxf(diagram, dxf_path, unicode_font=symbol_font["filename"] if symbol_font else None)
    export_svg(diagram, svg_path, unicode_family=symbol_font["family"] if symbol_font else None)
    pdf_font = symbol_font["pdf_name"] if symbol_font else None
    if render_lock is not None:
        with render_lock:
            export_pdf(diagram, pdf_path, font_name=pdf_font)
    else:
        export_pdf(diagram, pdf_path, font_name=pdf_font)

    journal = build_process_journal(
        dxf_path,
        stage_records_with_handles(diagram, handles),
        domain="electrical_sld",
        generator="cad_skill_core.electrical.sld",
        meta={"sheet_bounds": [0.0, 0.0, diagram.width, diagram.height]},
    )
    journal_path = _safe_child(out_root, f"{clean_stem}{JOURNAL_SUFFIX}")
    write_json_atomic(journal, journal_path)

    preview_dir = out_root / "preview"
    font_map = build_auto_style_font_map(dxf_path)
    if render_lock is not None:
        with render_lock:
            prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    else:
        prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    png_src = preview_dir / prev["images"][0]
    png_path = _safe_child(out_root, f"{clean_stem}.png")
    png_path.write_bytes(png_src.read_bytes())

    audit_report = audit_electrical_sld(
        dxf_path,
        expect_text or [],
        40,
        labels_only=False,
        expected_transformers=declared_xfmr_count,
        expected_topology=[str(lvl.get("bus_topology") or lvl.get("bus", "")) for lvl in validated_levels],
        visual_gate=visual_gate,
        emit_redline_dxf_path=emit_redline_dxf_path,
        emit_redline_png_path=emit_redline_png_path,
    )
    reopened = ezdxf.readfile(dxf_path)
    ez_audit = reopened.audit()
    failed_expectations = list(audit_report["failed_expectations"])
    plan_ok = True if diagram.layout_plan is None else bool(diagram.layout_plan.constraints_verified)
    status = "passed" if (not ez_audit.has_errors and audit_report["status"] == "passed" and plan_ok) else "failed"

    audit_json_path = out_root / "audit.json"
    audit_payload = {
        "domain": "electrical_sld",
        "drawing_time_plan": drawing_plan(reopened),
        "symbol_font": symbol_font,
        "status": status,
        "ezdxf_audit_errors": len(ez_audit.errors),
        "failed_text_expectations": failed_expectations,
        "sld_audit": audit_report,
    }
    audit_json_path.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    checks = build_check_markers(
        dxf_path,
        journal,
        text_checks=audit_report.get("label_checks"),
        extra_not_checked=[
            {
                "item": "主接线拓扑方案选型合理性与短路动热稳定校验",
                "reason": "本模块核验受控拓扑枚举（单母线/单母分段/双母线）、标签数量、EQUIP 设备图元及母线接入点；接线方案选型与继保短路整定需设计人复核。",
            }
        ],
    )
    checks_path = _safe_child(out_root, f"{clean_stem}{CHECKS_SUFFIX}")
    write_json_atomic(checks, checks_path)

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in (dxf_path, svg_path, pdf_path, png_path, audit_json_path, journal_path, checks_path)
    ]
    error_cnt = (
        len(ez_audit.errors)
        + len(failed_expectations)
        + len(audit_report["equipment_checks"].get("issues", []))
        + len(audit_report["connectivity_checks"].get("issues", []))
    )
    res_bundle: dict[str, Any] = {
        "status": status,
        "symbol_font": symbol_font,
        "artifacts": artifacts,
        "dxf_path": str(dxf_path.resolve()),
        "drawing_time_plan": audit_payload["drawing_time_plan"],
        "preview_png_path": png_path,
        "layout_plan": diagram.layout_plan.to_dict() if diagram.layout_plan is not None else None,
        "fault_sizing": diagram.fault_sizing,
        "sld_audit": audit_report,
        "audit_summary": {
            "errors": error_cnt,
            "entity_count": audit_report["entity_count"],
            "equip_entity_count": audit_report["equipment_checks"]["equip_entity_count"],
            "bus_tap_count": audit_report["connectivity_checks"]["bus_tap_count"],
            "axis_crossings_count": audit_report["axis_crossings_count"],
        },
        "process": {
            "journal_artifact": journal_path.name,
            "checks_artifact": checks_path.name,
            "stage_count": journal["stage_count"],
            "coverage": journal["coverage"],
            "inferred": False,
            "checks_summary": checks["summary"],
            "stage_titles": [st["title"] for st in journal["stages"]],
        },
    }
    if "visual_gate" in audit_report:
        res_bundle["visual_gate"] = audit_report["visual_gate"]
    return res_bundle


__all__ = [
    "BusTopology",
    "Diagram",
    "LevelLayoutSlot",
    "SUPPORTED_BUS_TOPOLOGIES",
    "SldLayoutPlan",
    "audit_electrical_sld",
    "default_output_name",
    "draw_diagram",
    "entity_primitive",
    "export_dxf",
    "export_pdf",
    "export_svg",
    "find_axis_crossings",
    "generate_electrical_sld_bundle",
    "normalize_bus_topology",
    "parse_sld_expectation",
    "solve_sld_layout_plan",
    "stage_records_with_handles",
    "validate_electrical_sld_spec",
]
