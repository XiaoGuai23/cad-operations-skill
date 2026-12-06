"""Electrical substation main single-line diagram (SLD) generation & audit runtime."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
import gc
import json
from math import atan2, cos, degrees, floor, hypot, isfinite, radians, sin
from pathlib import Path
import re
import threading
from typing import Any, Sequence

import ezdxf
from ezdxf import path as ezpath

from cad_skill_core.dxf_safety import (
    BINARY_DXF_SENTINEL,
    DEFAULT_MAX_ABS_COORD,
    DEFAULT_MAX_DXF_ENTITIES,
    DEFAULT_MAX_INPUT_BYTES,
    _READONLY_DXF_CACHE,
    _READONLY_DXF_CACHE_LOCK,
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


def _text_xy(entity: Any) -> tuple[float, float]:
    dtype = entity.dxftype()
    if dtype in {"TEXT", "ATTRIB", "ATTDEF"}:
        try:
            if (
                entity.dxf.hasattr("align_point")
                and (int(getattr(entity.dxf, "halign", 0) or 0) != 0 or int(getattr(entity.dxf, "valign", 0) or 0) != 0)
            ):
                ap = entity.dxf.align_point
                return float(ap.x), float(ap.y)
        except Exception:
            pass
        ins = entity.dxf.insert
        return float(ins.x), float(ins.y)
    if dtype == "MTEXT":
        ins = entity.dxf.insert
        return float(ins.x), float(ins.y)
    return 0.0, 0.0


def _expand_modelspace_entities(
    entities: Sequence[Any],
    *,
    parent_layer: str | None = None,
    depth: int = 0,
    max_depth: int = 16,
) -> list[tuple[Any, str]]:
    """Recursively expand `INSERT` block references with standard AutoCAD/DXF `"0"`-layer inheritance."""
    expanded: list[tuple[Any, str]] = []
    for ent in entities:
        raw_layer = str(getattr(ent.dxf, "layer", "0") or "0")
        eff_layer = parent_layer if (parent_layer is not None and raw_layer.strip() == "0") else raw_layer
        if ent.dxftype() == "INSERT" and depth < max_depth:
            for attrib in getattr(ent, "attribs", ()):
                raw_att = str(getattr(attrib.dxf, "layer", "0") or "0")
                att_layer = eff_layer if raw_att.strip() == "0" else raw_att
                expanded.append((attrib, att_layer))
            try:
                virt = list(ent.virtual_entities())
            except Exception:
                virt = []
            expanded.extend(
                _expand_modelspace_entities(
                    virt,
                    parent_layer=eff_layer,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
            )
        else:
            expanded.append((ent, eff_layer))
    return expanded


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
        c = entity.dxf.center
        return [("circle", (float(c.x), float(c.y), max(0.0, float(entity.dxf.radius))))]
    if dtype == "ARC":
        c = entity.dxf.center
        return [("circle", (float(c.x), float(c.y), max(0.0, float(entity.dxf.radius))))]
    if dtype == "LWPOLYLINE":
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
) -> tuple[list[tuple[float, float, float, float]], set[int]]:
    """Extract `WIRE` segments while preserving small semicircular crossover arcs as insulated jumper bridges."""
    wire_segs: list[tuple[float, float, float, float]] = []
    jumper_indices: set[int] = set()
    for ent in wire_entities:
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


def _build_bbox_grid(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    pad: float = 0.0,
    cell_size: float = 10.0,
) -> dict[int, int | list[int]]:
    inv = 1.0 / cell_size
    grid: dict[int, int | list[int]] = {}
    grid_get = grid.get
    for idx, (x0, y0, x1, y1) in enumerate(bboxes):
        gx0 = floor((x0 - pad) * inv)
        gy0 = floor((y0 - pad) * inv)
        gx1 = floor((x1 + pad) * inv)
        gy1 = floor((y1 + pad) * inv)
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
    grid_get = grid.get
    if gx0 == gx1 and gy0 == gy1:
        cell = grid_get(((gx0 + _CELL_BIAS) << 31) | ((gy0 + _CELL_BIAS) & _CELL_MASK))
        if cell is None:
            return ()
        return cell if type(cell) is list else (cell,)  # type: ignore[return-value]
    out: set[int] = set()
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
    return pairs


def _candidate_pairs_from_bboxes(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    tol: float,
    cell_size: float = 10.0,
) -> list[tuple[int, int]]:
    """Exact Y-banded X-sweep returning all `(i, j)` (`i < j`) whose AABBs overlap within `tol` (zero hash-set)."""
    n = len(bboxes)
    if n < 2:
        return []
    _ = cell_size
    half_pad = 0.51 * max(0.0, tol)
    inv_band = 1.0 / 8.0
    strips: dict[int, list[tuple[float, float, float, float, int, int]]] = {}
    strips_get = strips.get
    for idx, (x0, y0, x1, y1) in enumerate(bboxes):
        s0 = floor((y0 - half_pad) * inv_band)
        s1 = floor((y1 + half_pad) * inv_band)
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
    inv = 1.0 / cell_size
    j_grid: dict[int, list[tuple[float, float, float]]] = {}
    for jx, jy, jr in junction_centers:
        r_eff = max(0.65, jr + 0.20)
        r2 = r_eff * r_eff
        item = (jx, jy, r2)
        gx0 = floor((jx - r_eff) * inv)
        gy0 = floor((jy - r_eff) * inv)
        gx1 = floor((jx + r_eff) * inv)
        gy1 = floor((jy + r_eff) * inv)
        for gx in range(gx0, gx1 + 1):
            hi = (gx + _CELL_BIAS) << 31
            for gy in range(gy0, gy1 + 1):
                ck = hi | ((gy + _CELL_BIAS) & _CELL_MASK)
                lst = j_grid.get(ck)
                if lst is None:
                    j_grid[ck] = [item]
                else:
                    lst.append(item)
    j_get = j_grid.get

    def _has_jdot(px: float, py: float) -> bool:
        gx = floor(px * inv)
        gy = floor(py * inv)
        cand = j_get(((gx + _CELL_BIAS) << 31) | ((gy + _CELL_BIAS) & _CELL_MASK))
        if not cand:
            return False
        for jx, jy, r2 in cand:
            dx = px - jx
            dy = py - jy
            if dx * dx + dy * dy <= r2:
                return True
        return False

    return _has_jdot


def _visual_text_width_units(line: str) -> float:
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
    rad = radians(rot_deg)
    cs, sn = cos(rad), sin(rad)
    x00 = anchor_x + u0 * cs - v0 * sn
    y00 = anchor_y + u0 * sn + v0 * cs
    x10 = anchor_x + u1 * cs - v0 * sn
    y10 = anchor_y + u1 * sn + v0 * cs
    x11 = anchor_x + u1 * cs - v1 * sn
    y11 = anchor_y + u1 * sn + v1 * cs
    x01 = anchor_x + u0 * cs - v1 * sn
    y01 = anchor_y + u0 * sn + v1 * cs
    return (
        min(x00, x10, x11, x01),
        min(y00, y10, y11, y01),
        max(x00, x10, x11, x01),
        max(y00, y10, y11, y01),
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


def _audit_frame_and_title_block_containment(
    expanded_items: Sequence[tuple[Any, str]],
    prims_by_idx: Sequence[list[tuple[str, tuple[float, ...]]]],
    *,
    frame_tol_mm: float = 0.5,
    title_inset_mm: float = 0.5,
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
    wire_bboxes_override: Sequence[tuple[float, float, float, float]] | None = None,
) -> int:
    """Count unbridged WIRE crossings across BUS bars, including multi-step LWPOLYLINEs walking along/across the bus."""
    if not wire_segs or not bus_segs:
        return 0
    tol_aw2 = 0.30 * 0.30
    if wire_close_pairs is not None and not jumper_wire_indices:
        active_wires = wire_segs if isinstance(wire_segs, list) else list(wire_segs)
        n_aw = len(active_wires)
        aw_bboxes = (
            wire_bboxes_override
            if wire_bboxes_override is not None
            else [_seg_bbox(wseg) for wseg in active_wires]
        )
        aw_adj: list[list[int]] = [[] for _ in range(n_aw)]
        for i, j in wire_close_pairs:
            ax1, ay1, ax2, ay2 = active_wires[i]
            bx1_w, by1_w, bx2_w, by2_w = active_wires[j]
            if (
                (ax1 - bx1_w) * (ax1 - bx1_w) + (ay1 - by1_w) * (ay1 - by1_w) <= tol_aw2
                or (ax1 - bx2_w) * (ax1 - bx2_w) + (ay1 - by2_w) * (ay1 - by2_w) <= tol_aw2
                or (ax2 - bx1_w) * (ax2 - bx1_w) + (ay2 - by1_w) * (ay2 - by1_w) <= tol_aw2
                or (ax2 - bx2_w) * (ax2 - bx2_w) + (ay2 - by2_w) * (ay2 - by2_w) <= tol_aw2
            ):
                aw_adj[i].append(j)
                aw_adj[j].append(i)
    elif wire_close_pairs is not None and jumper_wire_indices:
        orig_to_aw = [-1] * len(wire_segs)
        active_wires = []
        aw_bboxes_list: list[tuple[float, float, float, float]] = []
        for w_i, wseg in enumerate(wire_segs):
            if w_i not in jumper_wire_indices:
                orig_to_aw[w_i] = len(active_wires)
                active_wires.append(wseg)
                aw_bboxes_list.append(
                    wire_bboxes_override[w_i] if wire_bboxes_override is not None else _seg_bbox(wseg)
                )
        if not active_wires:
            return 0
        aw_bboxes = aw_bboxes_list
        n_aw = len(active_wires)
        aw_adj = [[] for _ in range(n_aw)]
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
                aw_adj[ai].append(aj)
                aw_adj[aj].append(ai)
    else:
        active_wires = (
            [wseg for w_i, wseg in enumerate(wire_segs) if w_i not in jumper_wire_indices]
            if jumper_wire_indices
            else list(wire_segs)
        )
        if not active_wires:
            return 0
        n_aw = len(active_wires)
        aw_bboxes = [_seg_bbox(wseg) for wseg in active_wires]
        aw_adj = [[] for _ in range(n_aw)]
        for i, j in _candidate_pairs_from_bboxes(aw_bboxes, tol=0.32):
            ax1, ay1, ax2, ay2 = active_wires[i]
            bx1_w, by1_w, bx2_w, by2_w = active_wires[j]
            if (
                (ax1 - bx1_w) * (ax1 - bx1_w) + (ay1 - by1_w) * (ay1 - by1_w) <= tol_aw2
                or (ax1 - bx2_w) * (ax1 - bx2_w) + (ay1 - by2_w) * (ay1 - by2_w) <= tol_aw2
                or (ax2 - bx1_w) * (ax2 - bx1_w) + (ay2 - by1_w) * (ay2 - by1_w) <= tol_aw2
                or (ax2 - bx2_w) * (ax2 - bx2_w) + (ay2 - by2_w) * (ay2 - by2_w) <= tol_aw2
            ):
                aw_adj[i].append(j)
                aw_adj[j].append(i)

    _has_jdot = _build_junction_dot_checker(junction_centers, cell_size=4.0)
    b_pad = max(0.50, min_overshoot_mm + 0.15)
    aw_grid = _build_bbox_grid(aw_bboxes, pad=0.20, cell_size=14.0) if len(bus_segs) > 16 else None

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
        if aw_grid is not None:
            near_wire_ids = sorted(_query_bbox_grid(aw_grid, (bb0, bb1, bb2, bb3), pad=b_pad, cell_size=14.0))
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
        for w_idx in near_wire_ids:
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
                            nbrs = {w_idx, *aw_adj[w_idx]}
                            for nb in list(nbrs):
                                nbrs.update(aw_adj[nb])
                            sds = [
                                (px - bx1) * nx + (py - by1) * ny
                                for k in nbrs
                                for px, py in ((active_wires[k][0], active_wires[k][1]), (active_wires[k][2], active_wires[k][3]))
                            ]
                            if sds and min(sds) < -min_overshoot_mm and max(sds) > min_overshoot_mm:
                                recorded_pts.append((ix, iy))
                                violations += 1

        # 2. Split-at-bus & arbitrary-length stepped/on-bus LWPOLYLINE piercing without junction dot
        near_band_tol = max(0.30, min_overshoot_mm)
        undotted_touch_wires: dict[int, list[tuple[float, float]]] = {}
        for w_idx in near_wire_ids:
            wx1, wy1, wx2, wy2 = active_wires[w_idx]
            touch_pts: list[tuple[float, float]] = []
            for epx, epy in ((wx1, wy1), (wx2, wy2)):
                s_norm = (epx - bx1) * nx + (epy - by1) * ny
                if abs(s_norm) <= near_band_tol:
                    s_along = (epx - bx1) * ux + (epy - by1) * uy
                    if -0.15 <= s_along <= lb + 0.15 and not _has_jdot(epx, epy):
                        touch_pts.append((epx, epy))
            if touch_pts:
                undotted_touch_wires[w_idx] = touch_pts

        visited_uw: set[int] = set()
        for start_w, start_pts in undotted_touch_wires.items():
            if start_w in visited_uw:
                continue
            visited_uw.add(start_w)
            comp_ws = [start_w]
            comp_onbus_pts = list(start_pts)
            q_idx = 0
            while q_idx < len(comp_ws):
                cur_w = comp_ws[q_idx]
                q_idx += 1
                cx1_w, cy1_w, cx2_w, cy2_w = active_wires[cur_w]
                for nb_w in aw_adj[cur_w]:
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
                for nb_w in aw_adj[cw]:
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
    horiz_bars: list[tuple[float, float]] = []
    for x1, y1, x2, y2 in segs:
        if abs(y1 - y2) <= 1e-3 and abs(x2 - x1) > 0.2:
            horiz_bars.append((abs(x2 - x1), 0.5 * (x1 + x2)))
    if len(horiz_bars) < 3:
        return False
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
    if c_circles or len(non_ground_segs) < 2:
        return False

    # 1. Crossed-diagonal `X` breaker (`draw_breaker`, standalone or inside a rectangular frame)
    diag_segs: list[tuple[float, float, float, float, float]] = []
    for x1, y1, x2, y2 in non_ground_segs:
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) > 0.25 and abs(dy) > 0.25 and 0.30 <= abs(dy / dx) <= 3.30:
            diag_segs.append((0.5 * (x1 + x2), 0.5 * (y1 + y2), hypot(dx, dy), dx * dy, abs(dx)))
    for i in range(len(diag_segs)):
        mx1, my1, l1, sgn1, _ = diag_segs[i]
        for j in range(i + 1, len(diag_segs)):
            mx2, my2, l2, sgn2, _ = diag_segs[j]
            if (
                sgn1 * sgn2 < 0.0
                and hypot(mx1 - mx2, my1 - my2) <= 0.40
                and abs(l1 - l2) <= 0.30 * max(l1, l2)
            ):
                return True

    # 2. Closed 4-edge axis-aligned rectangular/square `QF` box symbol
    if len(non_ground_segs) == 4:
        horiz: list[tuple[float, float, float]] = []
        vert: list[tuple[float, float, float]] = []
        for x1, y1, x2, y2 in non_ground_segs:
            if abs(y2 - y1) <= 0.08 and abs(x2 - x1) > 0.40:
                horiz.append((0.5 * (y1 + y2), min(x1, x2), max(x1, x2)))
            elif abs(x2 - x1) <= 0.08 and abs(y2 - y1) > 0.40:
                vert.append((0.5 * (x1 + x2), min(y1, y2), max(y1, y2)))
        if len(horiz) == 2 and len(vert) == 2:
            horiz.sort(key=lambda it: it[0])
            vert.sort(key=lambda it: it[0])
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
    m_adj: list[list[int]] = [[] for _ in range(tot)]

    def _m_edge(u: int, v: int) -> None:
        m_adj[u].append(v)
        m_adj[v].append(u)

    for bi in range(n_b):
        bs_i = bus_segs[bi]
        for bj in range(bi + 1, n_b):
            if _segments_distance(bs_i, bus_segs[bj]) <= metallic_tol_mm:
                _m_edge(bi, bj)

    need_bus_scan = precomputed_bus_wire_edges is None
    need_j_scan = bool(junction_centers) and junction_wire_candidates is None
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
            b_bb = _seg_bbox(bseg)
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
            bb0, bb1, bb2, bb3 = _seg_bbox(bseg)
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
        if junction_wire_candidates is not None:
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                jn = n_b + n_w + ji
                j_tol = max(metallic_tol_mm, jr + 0.15)
                j_tol2 = j_tol * j_tol
                for bi, bseg in enumerate(bus_segs):
                    if _point_to_segment_distance(jx, jy, bseg) <= j_tol:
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
                for bi, bseg in enumerate(bus_segs):
                    if _point_to_segment_distance(jx, jy, bseg) <= j_tol:
                        _m_edge(jn, bi)
                for wi in _query_bbox_grid(eff_w_grid, (jx, jy, jx, jy), pad=j_tol, cell_size=eff_cell_sz):
                    wx1, wy1, wx2, wy2 = wire_segs[wi]
                    if (
                        (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= j_tol2
                        or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= j_tol2
                    ):
                        _m_edge(jn, n_b + wi)
        else:
            j_inv = 0.25  # Index `junction_centers` (few dots) in 4 mm cells instead of indexing all wires
            j_grid: dict[int, list[tuple[int, float, float, float]]] = {}
            jg_get = j_grid.get
            for ji, (jx, jy, jr) in enumerate(junction_centers):
                jn = n_b + n_w + ji
                j_tol = max(metallic_tol_mm, jr + 0.15)
                j_tol2 = j_tol * j_tol
                for bi, bseg in enumerate(bus_segs):
                    if _point_to_segment_distance(jx, jy, bseg) <= j_tol:
                        _m_edge(jn, bi)
                rec_j = (jn, jx, jy, j_tol2)
                gx0 = floor((jx - j_tol) * j_inv)
                gy0 = floor((jy - j_tol) * j_inv)
                gx1 = floor((jx + j_tol) * j_inv)
                gy1 = floor((jy + j_tol) * j_inv)
                for gx in range(gx0, gx1 + 1):
                    hi = (gx + _CELL_BIAS) << 31
                    for gy in range(gy0, gy1 + 1):
                        ck = hi | ((gy + _CELL_BIAS) & _CELL_MASK)
                        lst_j = jg_get(ck)
                        if lst_j is None:
                            j_grid[ck] = [rec_j]
                        else:
                            lst_j.append(rec_j)

            for wi, (wx1, wy1, wx2, wy2) in enumerate(wire_segs):
                ck1 = ((floor(wx1 * j_inv) + _CELL_BIAS) << 31) | ((floor(wy1 * j_inv) + _CELL_BIAS) & _CELL_MASK)
                ck2 = ((floor(wx2 * j_inv) + _CELL_BIAS) << 31) | ((floor(wy2 * j_inv) + _CELL_BIAS) & _CELL_MASK)
                lj1 = jg_get(ck1)
                lj2 = jg_get(ck2) if ck2 != ck1 else None
                if lj1 is not None:
                    wn = n_b + wi
                    for jn, jx, jy, j_tol2 in lj1:
                        if (
                            (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= j_tol2
                            or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= j_tol2
                        ):
                            _m_edge(jn, wn)
                if lj2 is not None:
                    wn = n_b + wi
                    seen_jn = {jn for jn, _, _, _ in lj1} if lj1 is not None else None
                    for jn, jx, jy, j_tol2 in lj2:
                        if seen_jn is not None and jn in seen_jn:
                            continue
                        if (
                            (wx1 - jx) * (wx1 - jx) + (wy1 - jy) * (wy1 - jy) <= j_tol2
                            or (wx2 - jx) * (wx2 - jx) + (wy2 - jy) * (wy2 - jy) <= j_tol2
                        ):
                            _m_edge(jn, wn)

    # Flood-fill ONLY from horizontal busbars (never wasting BFS over isolated feeder segments)
    comp = [-1] * tot
    cid = 0
    for start in horiz_ids:
        if comp[start] != -1:
            continue
        comp[start] = cid
        q = [start]
        hd = 0
        while hd < len(q):
            u = q[hd]
            hd += 1
            for v in m_adj[u]:
                if comp[v] == -1:
                    comp[v] = cid
                    q.append(v)
        cid += 1

    return sum(1 for ba, bb in cand_bus_pairs if comp[ba] != -1 and comp[ba] == comp[bb])


def _audit_equipment_wire_bus_graph(
    equip_entities: Sequence[Any],
    wire_segs: Sequence[tuple[float, float, float, float]],
    bus_segs: Sequence[tuple[float, float, float, float]],
    *,
    equip_prims_override: Sequence[list[tuple[str, tuple[float, ...]]]] | None = None,
    jumper_wire_indices: set[int] | frozenset[int] = frozenset(),
    text_items: Sequence[tuple[str, float, float]] = (),
    expected_topology: str | Sequence[str] | None = None,
    cluster_tol_mm: float = 2.25,
    terminal_tol_mm: float = 2.15,
    wire_join_tol_mm: float = 1.0,
) -> dict[str, Any]:
    """Verify end-to-end electrical continuity across BUS bars, WIRE leads, and EQUIP symbol terminals."""
    equip_prims_per_entity: list[list[tuple[str, tuple[float, ...]]]] = (
        list(equip_prims_override)
        if equip_prims_override is not None
        else [_entity_primitives(ent) for ent in equip_entities]
    )
    n_equip = len(equip_entities)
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

    # Pre-identify segment-only ground-symbol entities using 2D spatial hashing (`O(E)` instead of `O(E^2)`)
    has_circle_entity = [
        any(k == "circle" for k, _ in prims) for prims in equip_prims_per_entity
    ]
    equip_bboxes = [_prim_bounds(prims) for prims in equip_prims_per_entity]
    equip_cand_pairs = _candidate_pairs_from_bboxes(equip_bboxes, tol=cluster_tol_mm, cell_size=8.0)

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

    close_equip_pairs: list[tuple[int, int]] = []
    close_eq_append = close_equip_pairs.append
    for i, j in equip_cand_pairs:
        pi = equip_prims_per_entity[i]
        pj = equip_prims_per_entity[j]
        if not pi or not pj:
            continue
        if len(pi) == 1 and len(pj) == 1:
            k1, d1 = pi[0]
            k2, d2 = pj[0]
            if k1 == "seg" and k2 == "seg":
                if _segs_within_tol(d1, d2, tol_cl2):  # type: ignore[arg-type]
                    close_eq_append((i, j))
            elif k1 == "circle" and k2 == "circle":
                lim = d1[2] + d2[2] + cluster_tol_mm
                if (d1[0] - d2[0]) * (d1[0] - d2[0]) + (d1[1] - d2[1]) * (d1[1] - d2[1]) <= lim * lim:
                    close_eq_append((i, j))
            elif k1 == "circle":
                lim = d1[2] + cluster_tol_mm
                if _seg_pt_dist2(d1[0], d1[1], d2[0], d2[1], d2[2], d2[3]) <= lim * lim:
                    close_eq_append((i, j))
            else:
                lim = d2[2] + cluster_tol_mm
                if _seg_pt_dist2(d2[0], d2[1], d1[0], d1[1], d1[2], d1[3]) <= lim * lim:
                    close_eq_append((i, j))
        elif _prims_within_tol(pi, pj, cluster_tol_mm):
            close_eq_append((i, j))

    seg_only_indices = [i for i in range(n_equip) if equip_prims_per_entity[i] and not has_circle_entity[i]]
    seg_only_set = set(seg_only_indices)
    seg_parent = {i: i for i in seg_only_indices}

    def _seg_find(x: int) -> int:
        while seg_parent[x] != x:
            seg_parent[x] = seg_parent[seg_parent[x]]
            x = seg_parent[x]
        return x

    for i, j in close_equip_pairs:
        if i in seg_only_set and j in seg_only_set:
            ri_s, rj_s = _seg_find(i), _seg_find(j)
            if ri_s != rj_s:
                seg_parent[rj_s] = ri_s

    seg_groups: dict[int, list[int]] = {}
    for i in seg_only_indices:
        seg_groups.setdefault(_seg_find(i), []).append(i)
    ground_entity_indices: set[int] = set()
    for grp in seg_groups.values():
        if len(grp) == 1 and len(equip_prims_per_entity[grp[0]]) < 3:
            continue
        grp_segs = [d for m in grp for k, d in equip_prims_per_entity[m] if k == "seg"]  # type: ignore[misc]
        if len(grp_segs) >= 3 and _has_three_ground_bars(grp_segs):
            ground_entity_indices.update(grp)

    parent = list(range(n_equip))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    for i, j in close_equip_pairs:
        if (has_circle_entity[i] and j in ground_entity_indices) or (
            has_circle_entity[j] and i in ground_entity_indices
        ):
            continue
        _union(i, j)

    clusters_map: dict[int, list[int]] = {}
    for idx in range(n_equip):
        clusters_map.setdefault(_find(idx), []).append(idx)
    clusters: list[list[int]] = list(clusters_map.values())
    n_clusters = len(clusters)
    n_wires = len(wire_segs)
    n_buses = len(bus_segs)

    wire_cell_sz = 16.0
    max_wire_pair_tol = max(wire_join_tol_mm, 0.45)
    wire_bboxes = [_seg_bbox(ws) for ws in wire_segs]
    wire_grid = _build_bbox_grid(wire_bboxes, pad=0.0, cell_size=wire_cell_sz) if n_buses > 16 else None
    wire_close_pairs = _candidate_pairs_from_bboxes(
        wire_bboxes, tol=max_wire_pair_tol, cell_size=wire_cell_sz
    )
    has_jumpers = bool(jumper_wire_indices)

    # Graph node layout: [0 .. n_buses-1] = BUS, [n_buses .. n_buses+n_wires-1] = WIRE,
    # [n_buses+n_wires .. n_buses+n_wires+n_clusters-1] = EQUIP clusters
    total_nodes = n_buses + n_wires + n_clusters
    adj: list[list[int]] = [[] for _ in range(total_nodes)]

    def _add_edge(u: int, v: int) -> None:
        adj[u].append(v)
        adj[v].append(u)

    # 0. BUS <-> BUS direct contacts / overlaps
    for b_i in range(n_buses):
        bseg_i = bus_segs[b_i]
        for b_j in range(b_i + 1, n_buses):
            if _segments_distance(bseg_i, bus_segs[b_j]) <= wire_join_tol_mm:
                _add_edge(b_i, b_j)

    # 1. WIRE <-> BUS taps (spatial-grid accelerated when many buses; insulated jumper arcs skip BUS taps)
    metallic_bus_wire_edges: list[tuple[int, int]] | None = [] if wire_join_tol_mm >= 0.45 else None
    if wire_grid is not None:
        for b_i, bseg in enumerate(bus_segs):
            b_bb = _seg_bbox(bseg)
            for w_i in _query_bbox_grid(wire_grid, b_bb, pad=wire_join_tol_mm, cell_size=wire_cell_sz):
                if has_jumpers and w_i in jumper_wire_indices:
                    continue
                wx1, wy1, wx2, wy2 = wire_segs[w_i]
                d_wb1 = _point_to_segment_distance(wx1, wy1, bseg)
                d_wb = d_wb1 if d_wb1 <= 0.45 else min(d_wb1, _point_to_segment_distance(wx2, wy2, bseg))
                if d_wb <= wire_join_tol_mm:
                    _add_edge(n_buses + w_i, b_i)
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
                    _add_edge(n_buses + w_i, b_i)
                    if metallic_bus_wire_edges is not None and d_wb <= 0.45:
                        metallic_bus_wire_edges.append((b_i, w_i))

    # 2. WIRE <-> WIRE joins (single spatial-sweep pass producing both join edges and 0.45 mm metallic edges)
    metallic_wire_edges: list[tuple[int, int]] = []
    for w_i, w_j in wire_close_pairs:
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
            _add_edge(n_buses + w_i, n_buses + w_j)
        if d_ww <= 0.45:
            metallic_wire_edges.append((w_i, w_j))

    # 3. EQUIP cluster <-> WIRE terminal / tap & BUS junction contact + per-port checks
    detached_cluster_count = 0
    detached_entity_count = 0
    two_port_missing_terminal_count = 0
    transformer_clusters: list[tuple[int, float, list[int], list[int]]] = []
    junction_centers: list[tuple[float, float, float]] = []
    junction_wire_cands: list[list[int]] | None = [] if terminal_tol_mm >= 0.45 else None
    cluster_is_breaker = [False] * n_clusters
    cluster_is_shunt = [False] * n_clusters
    cluster_bboxes: list[tuple[float, float, float, float] | None] = [None] * n_clusters
    bus_bboxes = [_seg_bbox(bs) for bs in bus_segs]
    terminal_tol2 = terminal_tol_mm * terminal_tol_mm
    has_ground_ents = bool(ground_entity_indices)

    # Pre-extract per-cluster primitives & bboxes once, then match wire endpoints & taps in one pass!
    c_prims_all: list[list[tuple[str, tuple[float, ...]]]] = [[] for _ in range(n_clusters)]
    c_circles_all: list[list[tuple[float, ...]]] = [[] for _ in range(n_clusters)]
    c_segs_all: list[list[tuple[float, float, float, float]]] = [[] for _ in range(n_clusters)]
    c_nongnd_all: list[list[tuple[float, float, float, float]]] = [[] for _ in range(n_clusters)]
    touching_wires_all: list[list[tuple[int, float, float]]] = [[] for _ in range(n_clusters)]
    valid_cluster_ids: list[int] = []

    c_ep_cell_sz = 8.0
    c_ep_inv = 1.0 / c_ep_cell_sz
    c_grid_pad = max(terminal_tol_mm, 0.35)
    cluster_ep_grid: dict[int, int | list[int]] = {}
    cep_get = cluster_ep_grid.get

    for c_i, member_indices in enumerate(clusters):
        if len(member_indices) == 1:
            m0 = member_indices[0]
            c_prims = equip_prims_per_entity[m0]
            if not c_prims:
                detached_cluster_count += 1
                detached_entity_count += 1
                continue
            bx0, by0, bx1, by1 = equip_bboxes[m0]
            k0_c, d0_c = c_prims[0]
            if len(c_prims) == 1:
                if k0_c == "circle":
                    c_circles: list[tuple[float, ...]] = [d0_c]
                    c_segs: list[tuple[float, float, float, float]] = []
                    non_ground_segs: list[tuple[float, float, float, float]] = []
                else:
                    c_circles = []
                    c_segs = [d0_c]  # type: ignore[list-item]
                    non_ground_segs = [] if (has_ground_ents and m0 in ground_entity_indices) else c_segs
            else:
                c_circles = [d for k, d in c_prims if k == "circle"]
                c_segs = [d for k, d in c_prims if k == "seg"]  # type: ignore[misc]
                non_ground_segs = [] if (has_ground_ents and m0 in ground_entity_indices) else c_segs
        else:
            c_prims = [pr for m_i in member_indices for pr in equip_prims_per_entity[m_i]]
            if not c_prims:
                detached_cluster_count += 1
                detached_entity_count += len(member_indices)
                continue
            bx0 = min(equip_bboxes[m_i][0] for m_i in member_indices if equip_prims_per_entity[m_i])
            by0 = min(equip_bboxes[m_i][1] for m_i in member_indices if equip_prims_per_entity[m_i])
            bx1 = max(equip_bboxes[m_i][2] for m_i in member_indices if equip_prims_per_entity[m_i])
            by1 = max(equip_bboxes[m_i][3] for m_i in member_indices if equip_prims_per_entity[m_i])
            c_circles = [d for k, d in c_prims if k == "circle"]
            c_segs = [d for k, d in c_prims if k == "seg"]  # type: ignore[misc]
            if not has_ground_ents:
                non_ground_segs = c_segs
            else:
                non_ground_segs = [
                    d
                    for m_i in member_indices
                    if m_i not in ground_entity_indices
                    for k, d in equip_prims_per_entity[m_i]
                    if k == "seg"
                ]  # type: ignore[misc]

        c_bbox = (bx0, by0, bx1, by1)
        cluster_bboxes[c_i] = c_bbox
        c_prims_all[c_i] = c_prims
        c_circles_all[c_i] = c_circles
        c_segs_all[c_i] = c_segs
        c_nongnd_all[c_i] = non_ground_segs
        valid_cluster_ids.append(c_i)

        gx0 = floor((bx0 - c_grid_pad) * c_ep_inv)
        gy0 = floor((by0 - c_grid_pad) * c_ep_inv)
        gx1 = floor((bx1 + c_grid_pad) * c_ep_inv)
        gy1 = floor((by1 + c_grid_pad) * c_ep_inv)
        for gx in range(gx0, gx1 + 1):
            hi = (gx + _CELL_BIAS) << 31
            for gy in range(gy0, gy1 + 1):
                ck = hi | ((gy + _CELL_BIAS) & _CELL_MASK)
                prev = cep_get(ck)
                if prev is None:
                    cluster_ep_grid[ck] = c_i
                elif type(prev) is list:
                    prev.append(c_i)
                else:
                    cluster_ep_grid[ck] = [prev, c_i]  # type: ignore[list-item]

    # 3a. Unified O(W) lookup per wire into `cluster_ep_grid` for BOTH terminal endpoints and 0.35 mm mid-segment taps
    for w_i, wseg in enumerate(wire_segs):
        wx0, wy0, wx1_b, wy1_b = wire_bboxes[w_i]
        gx_w0 = floor(wx0 * c_ep_inv)
        gy_w0 = floor(wy0 * c_ep_inv)
        gx_w1 = floor(wx1_b * c_ep_inv)
        gy_w1 = floor(wy1_b * c_ep_inv)
        if gx_w0 == gx_w1 and gy_w0 == gy_w1:
            cell1 = cep_get(((gx_w0 + _CELL_BIAS) << 31) | ((gy_w0 + _CELL_BIAS) & _CELL_MASK))
            if cell1 is None:
                continue
            cand_cs: Iterable[int] = cell1 if type(cell1) is list else (cell1,)  # type: ignore[assignment]
        elif (gx_w1 - gx_w0) + (gy_w1 - gy_w0) == 1:
            ck1 = ((gx_w0 + _CELL_BIAS) << 31) | ((gy_w0 + _CELL_BIAS) & _CELL_MASK)
            ck2 = ((gx_w1 + _CELL_BIAS) << 31) | ((gy_w1 + _CELL_BIAS) & _CELL_MASK)
            cell1 = cep_get(ck1)
            cell2 = cep_get(ck2)
            if cell1 is None and cell2 is None:
                continue
            if cell2 is None:
                cand_cs = cell1 if type(cell1) is list else (cell1,)  # type: ignore[assignment]
            elif cell1 is None:
                cand_cs = cell2 if type(cell2) is list else (cell2,)  # type: ignore[assignment]
            else:
                s_c: set[int] = set(cell1) if type(cell1) is list else {cell1}  # type: ignore[arg-type]
                if type(cell2) is list:
                    s_c.update(cell2)
                else:
                    s_c.add(cell2)  # type: ignore[arg-type]
                cand_cs = s_c
        else:
            q_cs = _query_bbox_grid(cluster_ep_grid, (wx0, wy0, wx1_b, wy1_b), pad=0.0, cell_size=c_ep_cell_sz)
            if not q_cs:
                continue
            cand_cs = q_cs

        wx1, wy1, wx2, wy2 = wseg
        w_node = n_buses + w_i
        is_jmp_w = has_jumpers and (w_i in jumper_wire_indices)
        for c_i in cand_cs:
            cbb = cluster_bboxes[c_i]
            assert cbb is not None
            bx0, by0, bx1, by1 = cbb
            in1 = bx0 - terminal_tol_mm <= wx1 <= bx1 + terminal_tol_mm and by0 - terminal_tol_mm <= wy1 <= by1 + terminal_tol_mm
            in2 = bx0 - terminal_tol_mm <= wx2 <= bx1 + terminal_tol_mm and by0 - terminal_tol_mm <= wy2 <= by1 + terminal_tol_mm
            c_prims = c_prims_all[c_i]
            if in1 or in2:
                d1_2 = _min_prims_point_dist2(c_prims, wx1, wy1) if in1 else float("inf")
                d2_2 = _min_prims_point_dist2(c_prims, wx2, wy2) if in2 else float("inf")
                ep_d2 = d1_2 if d1_2 <= d2_2 else d2_2
                if ep_d2 <= terminal_tol2:
                    _add_edge(n_buses + n_wires + c_i, w_node)
                    if d1_2 <= d2_2:
                        touching_wires_all[c_i].append((w_i, wx1, wy1))
                    else:
                        touching_wires_all[c_i].append((w_i, wx2, wy2))
                    continue

            if not is_jmp_w and wx1_b + 0.35 >= bx0 and bx1 + 0.35 >= wx0 and wy1_b + 0.35 >= by0 and by1 + 0.35 >= wy0:
                w_prim = ("seg", wseg)
                hit_tap = False
                for pr in c_prims:
                    if _primitive_distance(pr, w_prim) <= 0.35:
                        hit_tap = True
                        break
                if hit_tap:
                    _add_edge(n_buses + n_wires + c_i, w_node)
                    d1_2 = _min_prims_point_dist2(c_prims, wx1, wy1)
                    d2_2 = _min_prims_point_dist2(c_prims, wx2, wy2)
                    if d1_2 <= d2_2:
                        touching_wires_all[c_i].append((w_i, wx1, wy1))
                    else:
                        touching_wires_all[c_i].append((w_i, wx2, wy2))

    # 3b. BUS contacts + per-cluster classification
    for c_i in valid_cluster_ids:
        member_indices = clusters[c_i]
        c_node = n_buses + n_wires + c_i
        c_bbox = cluster_bboxes[c_i]
        assert c_bbox is not None
        bx0, by0, bx1, by1 = c_bbox
        cx_mid = 0.5 * (bx0 + bx1)
        cy_mid = 0.5 * (by0 + by1)
        c_prims = c_prims_all[c_i]
        c_circles = c_circles_all[c_i]
        c_segs = c_segs_all[c_i]
        non_ground_segs = c_nongnd_all[c_i]
        touching_wires = touching_wires_all[c_i]

        bus_contacts = 0
        for b_i, bseg in enumerate(bus_segs):
            if not _bboxes_within_tol(c_bbox, bus_bboxes[b_i], wire_join_tol_mm):
                continue
            b_prim = ("seg", bseg)
            for pr in c_prims:
                if _primitive_distance(pr, b_prim) <= wire_join_tol_mm:
                    _add_edge(c_node, b_i)
                    bus_contacts += 1
                    break

        wire_contacts = len(touching_wires)
        is_single_junction_circle = (
            len(c_segs) == 0 and len(c_circles) >= 1 and all(float(c[2]) <= 1.1 for c in c_circles)
        )
        if is_single_junction_circle:
            jw_list = [w_i for w_i, _, _ in touching_wires] if junction_wire_cands is not None else None
            for jcx, jcy, jcr in c_circles:
                junction_centers.append((float(jcx), float(jcy), float(jcr)))
                if junction_wire_cands is not None and jw_list is not None:
                    junction_wire_cands.append(jw_list)
        is_pure_earth = len(c_circles) == 0 and len(c_segs) in (4, 7) and _has_three_ground_bars(c_segs)
        has_valid_terminal = (wire_contacts > 0 or bus_contacts > 0) if is_single_junction_circle else (wire_contacts > 0)
        if not has_valid_terminal:
            detached_cluster_count += 1
            detached_entity_count += len(member_indices)
            continue

        # Every non-junction, non-earth symbol (`breaker`, `disconnector`, `transformer`, `pt`, `reactor`, `capacitor`)
        # is a 2-port device and must connect to distinct wires on opposite sides of its geometric center.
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

        # Main transformer (`draw_transformer`: 3 winding circles of r >= 2 mm + >= 2 winding lines, never a ground symbol)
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
            cluster_is_breaker[c_i] = _cluster_is_circuit_breaker(non_ground_segs, c_circles)
            if not cluster_is_breaker[c_i]:
                cluster_is_shunt[c_i] = _cluster_is_shunt_device(non_ground_segs, c_circles)

    # 4. Single O(V+E) connected-components pass over `G \ transformer_node_ids` for both
    #    transformer HV/LV busbar reachability and cross-voltage bus short-circuit checks!
    transformer_node_ids = {n_buses + n_wires + tc[0] for tc in transformer_clusters}
    non_xf_comp = [-1] * total_nodes
    comp_buses_map: list[list[int]] = []
    n_non_xf_comps = 0
    for start_nx in range(total_nodes):
        if non_xf_comp[start_nx] != -1 or start_nx in transformer_node_ids:
            continue
        cid_nx = n_non_xf_comps
        n_non_xf_comps += 1
        non_xf_comp[start_nx] = cid_nx
        q_nx = [start_nx]
        b_list_nx: list[int] = [start_nx] if start_nx < n_buses else []
        hd_nx = 0
        while hd_nx < len(q_nx):
            u_nx = q_nx[hd_nx]
            hd_nx += 1
            for v_nx in adj[u_nx]:
                if non_xf_comp[v_nx] == -1 and v_nx not in transformer_node_ids:
                    non_xf_comp[v_nx] = cid_nx
                    q_nx.append(v_nx)
                    if v_nx < n_buses:
                        b_list_nx.append(v_nx)
        comp_buses_map.append(b_list_nx)

    def _reachable_buses_without_transformers(seed_wire_indices: Sequence[int]) -> list[int]:
        if not seed_wire_indices:
            return []
        cids = {non_xf_comp[n_buses + w_idx] for w_idx in seed_wire_indices if non_xf_comp[n_buses + w_idx] >= 0}
        out_b: set[int] = set()
        for cid_v in cids:
            out_b.update(comp_buses_map[cid_v])
        return sorted(out_b)

    transformer_terminal_failures: list[str] = []
    horiz_bus_indices = [b_i for b_i, bseg in enumerate(bus_segs) if abs(bseg[1] - bseg[3]) <= 1.0]
    horiz_bus_ys = {b_i: 0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) for b_i in horiz_bus_indices}

    for xf_ord, (_, xf_cy, hv_ws, lv_ws) in enumerate(transformer_clusters, start=1):
        hv_buses = _reachable_buses_without_transformers(hv_ws)
        lv_buses = _reachable_buses_without_transformers(lv_ws)
        has_upper_bus = any(0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) > xf_cy for b_i in hv_buses)
        # Only horizontal voltage-level busbars define lower voltage levels (never standalone left_vertical_bus!)
        has_any_bus_below = any(horiz_bus_ys[b_i] < xf_cy - 2.0 for b_i in horiz_bus_indices)
        has_lower_bus = any(0.5 * (bus_segs[b_i][1] + bus_segs[b_i][3]) < xf_cy for b_i in lv_buses)
        if not hv_ws or not has_upper_bus:
            transformer_terminal_failures.append(f"xfmr_{xf_ord}_hv_terminal_disconnected_from_upper_bus")
        if not lv_ws or (has_any_bus_below and not has_lower_bus):
            transformer_terminal_failures.append(f"xfmr_{xf_ord}_lv_terminal_disconnected_from_lower_bus")

    # 4b. Verify distinct voltage-level busbars are NEVER directly shorted via WIRE/BUS/non-transformer paths
    bus_band_id: dict[int, int] = {}
    band_anchor_ys: list[float] = []
    for b_i in sorted(horiz_bus_indices, key=lambda idx: horiz_bus_ys[idx]):
        by = horiz_bus_ys[b_i]
        assigned: int | None = None
        for bid, anchor_y in enumerate(band_anchor_ys):
            y_lo, y_hi = min(by, anchor_y), max(by, anchor_y)
            same_xf_side = not any(y_lo < xf_cy < y_hi for _, xf_cy, _, _ in transformer_clusters)
            mid_equip_cnt = sum(
                1
                for cbb in cluster_bboxes
                if cbb is not None and y_lo + 1.5 < 0.5 * (cbb[1] + cbb[3]) < y_hi - 1.5
            ) if 22.0 <= (y_hi - y_lo) <= 26.0 else 0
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
        for b_list_c in comp_buses_map:
            if len(b_list_c) < 2:
                continue
            bands_in_c = sorted({bus_band_id[b_i] for b_i in b_list_c if b_i in bus_band_id})
            for idx_b1 in range(len(bands_in_c) - 1):
                for idx_b2 in range(idx_b1 + 1, len(bands_in_c)):
                    shorted_band_pairs.add((bands_in_c[idx_b1], bands_in_c[idx_b2]))

    # 5. Global flood-fill from all BUS segments to verify continuous BUS -> WIRE -> EQUIP -> WIRE paths
    visited = [False] * total_nodes
    queue: list[int] = list(range(n_buses))
    for b_i in queue:
        visited[b_i] = True
    head = 0
    while head < len(queue):
        cur = queue[head]
        head += 1
        for nxt in adj[cur]:
            if not visited[nxt]:
                visited[nxt] = True
                queue.append(nxt)

    bus_unreachable_equip_entities = sum(
        len(clusters[c_i]) for c_i in range(n_clusters) if not visited[n_buses + n_wires + c_i]
    )
    disconnected_wire_segments = sum(1 for w_i in range(n_wires) if not visited[n_buses + w_i])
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
    )
    wire_bus_crossing_count = _count_wire_piercing_busbar_violations(
        wire_segs,
        bus_segs,
        junction_centers,
        jumper_wire_indices=jumper_wire_indices,
        wire_close_pairs=wire_close_pairs,
        wire_bboxes_override=wire_bboxes,
    )

    # 6. Reconstruct feeder-bay <-> bus-section/bridge <-> transformer-HV graph per voltage band
    #    and verify inner_bridge (`内桥`) vs outer_bridge (`外桥`) HV circuit-breaker placement
    #    plus multi-section (`I段`/`II段`) feeder/transformer balance and `I母`/`II母` PT balance.
    seen_branch = [False] * total_nodes
    branch_id_of_node = [-1] * total_nodes
    band_branches: dict[int, list[tuple[int, list[int], int, bool, bool]]] = {}
    eq_node_base = n_buses + n_wires
    n_branch_comps = 0
    for start_u in range(n_buses, total_nodes):
        if start_u in transformer_node_ids or seen_branch[start_u]:
            continue
        seen_branch[start_u] = True
        comp_idx = n_branch_comps
        n_branch_comps += 1
        comp_u = [start_u]
        touched_by_band: dict[int, list[int]] | None = None
        seen_bus_u: set[int] | None = None
        comp_brk_cnt = 0
        comp_has_shunt = False
        comp_has_wire = False
        hd_b = 0
        while hd_b < len(comp_u):
            cur_u = comp_u[hd_b]
            hd_b += 1
            branch_id_of_node[cur_u] = comp_idx
            if cur_u >= eq_node_base:
                c_u = cur_u - eq_node_base
                if cluster_is_breaker[c_u]:
                    comp_brk_cnt += 1
                if cluster_is_shunt[c_u]:
                    comp_has_shunt = True
            else:
                comp_has_wire = True
            for nxt_u in adj[cur_u]:
                if nxt_u < n_buses:
                    if seen_bus_u is None:
                        seen_bus_u = {nxt_u}
                        bid_u = bus_band_id.get(nxt_u)
                        if bid_u is not None:
                            touched_by_band = {bid_u: [nxt_u]}
                    elif nxt_u not in seen_bus_u:
                        seen_bus_u.add(nxt_u)
                        bid_u = bus_band_id.get(nxt_u)
                        if bid_u is not None:
                            if touched_by_band is None:
                                touched_by_band = {bid_u: [nxt_u]}
                            else:
                                touched_by_band.setdefault(bid_u, []).append(nxt_u)
                    continue
                if nxt_u in transformer_node_ids or seen_branch[nxt_u]:
                    continue
                seen_branch[nxt_u] = True
                comp_u.append(nxt_u)
        if touched_by_band is not None:
            for bid_u, tb_list in touched_by_band.items():
                band_branches.setdefault(bid_u, []).append(
                    (comp_idx, tb_list, comp_brk_cnt, comp_has_shunt, comp_has_wire)
                )

    branch_down_xfmrs: dict[int, list[float]] = {}
    branch_up_xfmrs: dict[int, list[float]] = {}
    for _, xf_cy, hv_ws, lv_ws in transformer_clusters:
        for cid_h in {branch_id_of_node[n_buses + w_i] for w_i in hv_ws if branch_id_of_node[n_buses + w_i] >= 0}:
            branch_down_xfmrs.setdefault(cid_h, []).append(xf_cy)
        for cid_l in {branch_id_of_node[n_buses + w_i] for w_i in lv_ws if branch_id_of_node[n_buses + w_i] >= 0}:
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
        "bus_unreachable_equip_entity_count": bus_unreachable_equip_entities,
        "disconnected_wire_segment_count": disconnected_wire_segments,
        "bridge_topology_checks": bridge_topology_checks,
        "bridge_topology_failures": bridge_topology_failures,
    }


def find_axis_crossings(segments: list[tuple[float, float, float, float]]) -> list[tuple[float, float]]:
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


_FAST_LINE_ENT = _FastSldEntity("LINE")
_FAST_CIRCLE_ENT = _FastSldEntity("CIRCLE")
_FAST_ARC_ENT = _FastSldEntity("ARC")
_FAST_LWPOLY_ENT = _FastSldEntity("LWPOLYLINE")

_FAST_SLD_CACHE_MAX = 16
_FAST_SLD_CACHE_LOCK = threading.Lock()
_FAST_SLD_CACHE: OrderedDict[tuple[str, int, int, int], dict[str, Any]] = OrderedDict()
_FAST_ALLOWED_TYPES = frozenset({"LINE", "CIRCLE", "ARC", "TEXT", "LWPOLYLINE"})
_DXF_CODE_MAP: dict[str, int] = {}
for _c_num in (0, 1, 2, 3, 5, 6, 7, 8, 10, 11, 20, 21, 30, 31, 38, 39, 40, 41, 42, 43, 48, 50, 51, 60, 62, 67, 70, 71, 72, 73, 90, 100, 210, 220, 230, 330, 370, 410, 1000, 1001, 1002, 1070, 1071):
    _DXF_CODE_MAP[str(_c_num)] = _c_num
    _DXF_CODE_MAP[f"{_c_num:3d}"] = _c_num
    _DXF_CODE_MAP[f" {_c_num}"] = _c_num
    _DXF_CODE_MAP[f"  {_c_num}"] = _c_num

_FAST_STD_ENT_RE = re.compile(
    r"  0\n(?:"
    r"LINE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbLine\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 11\n([^\n]+)\n 21\n([^\n]+)\n 31\n[^\n]+(?=\n  0\n|\Z)"
    r"|CIRCLE\n  5\n[^\n]+\n330\n[^\n]+\n100\nAcDbEntity\n  8\n([^\n]+)\n100\nAcDbCircle\n 10\n([^\n]+)\n 20\n([^\n]+)\n 30\n[^\n]+\n 40\n([^\n]+)(?=\n  0\n|\Z)"
    r")"
)


def _try_fast_parse_ascii_sld(
    dxf_path: Path,
    cache_key: tuple[str, int, int, int],
) -> dict[str, Any] | None:
    """Fast C-slice extractor for flat ASCII SLD DXFs; returns `None` to fall back to `ezdxf` on any complex/binary entity."""
    with _FAST_SLD_CACHE_LOCK:
        cached = _FAST_SLD_CACHE.get(cache_key)
        if cached is not None:
            _FAST_SLD_CACHE.move_to_end(cache_key)
            return cached

    st_size = cache_key[1]
    if st_size <= 0 or st_size > DEFAULT_MAX_INPUT_BYTES:
        return None
    try:
        raw_bytes = dxf_path.read_bytes()
    except Exception:
        return None
    if raw_bytes.startswith(BINARY_DXF_SENTINEL):
        return None

    raw_text = raw_bytes.decode("utf-8", errors="replace")
    ent_marker_idx = raw_text.find("\nENTITIES\n")
    if ent_marker_idx < 0:
        ent_marker_idx = raw_text.find("\nENTITIES\r\n")
    if ent_marker_idx < 0:
        return None

    body_start = raw_text.find("\n", ent_marker_idx + 1) + 1
    endsec_idx = raw_text.find("\nENDSEC\n", body_start)
    if endsec_idx < 0:
        endsec_idx = raw_text.find("\nENDSEC\r\n", body_start)
    if endsec_idx < 0:
        return None
    prev_nl = raw_text.rfind("\n", body_start, endsec_idx)
    if prev_nl < body_start:
        ent_body = ""
    else:
        if raw_text[prev_nl + 1 : endsec_idx].strip() != "0":
            return None
        ent_body = raw_text[body_start:prev_nl]

    if "\r" in ent_body:
        ent_body = ent_body.replace("\r\n", "\n").replace("\r", "\n")

    raw_entity_count = 0
    type_counts: Counter[str] = Counter()
    layer_counts: Counter[str] = Counter()
    text_items: list[tuple[str, float, float]] = []
    texts: list[str] = []
    fault_badge_entity_count = 0
    fault_badge_texts: list[str] = []
    segments: list[tuple[float, float, float, float]] = []
    equip_entities: list[_FastSldEntity] = []
    equip_prims_cached: list[list[tuple[str, tuple[float, ...]]]] = []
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
    layer_meta_cache: dict[str, tuple[str, int]] = {}

    def _get_layer_meta(raw_l: str) -> tuple[str, int]:
        m = layer_meta_cache.get(raw_l)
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
        res_m = (clean_l, role)
        layer_meta_cache[raw_l] = res_m
        return res_m

    code_get = _DXF_CODE_MAP.get
    segs_append = segments.append
    eq_ent_append = equip_entities.append
    eq_prims_append = equip_prims_cached.append
    w_segs_append = wire_segs.append
    b_segs_append = bus_segs.append
    cs_segs_append = contain_single_segs.append
    cs_circs_append = contain_single_circles.append
    ct_append = contain_text_items.append
    fast_text_eq_ent = _FastSldEntity("TEXT")

    max_coord = DEFAULT_MAX_ABS_COORD
    max_ents = DEFAULT_MAX_DXF_ENTITIES
    line_cnt_fast = 0
    circle_cnt_fast = 0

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
            if cur_type not in _FAST_ALLOWED_TYPES or raw_entity_count >= max_ents:
                return False

            raw_layer = "0"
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
                else:
                    nxt_type = ""
                if not (
                    -max_coord <= x1 <= max_coord
                    and -max_coord <= y1 <= max_coord
                    and -max_coord <= x2 <= max_coord
                    and -max_coord <= y2 <= max_coord
                ):
                    return False
                layer, role = _get_layer_meta(raw_layer)
                seg4 = (x1, y1, x2, y2)
                if role not in (4, 7):
                    segs_append(seg4)
                if role == 1:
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
                else:
                    nxt_type = ""
                if not (isfinite(cx) and isfinite(cy) and isfinite(r) and abs(cx) <= max_coord and abs(cy) <= max_coord and abs(r) <= max_coord):
                    return False
                layer, role = _get_layer_meta(raw_layer)
                if role in (2, 3):
                    return False
                rc = r if r > 0.0 else 0.0
                if role == 1:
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
                else:
                    nxt_type = ""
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
                layer, role = _get_layer_meta(raw_layer)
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
                else:
                    nxt_type = ""
                if not (isfinite(ix) and isfinite(iy) and max(abs(ix), abs(iy), abs(ax2), abs(ay2)) <= max_coord):
                    return False
                layer, role = _get_layer_meta(raw_layer)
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
                    text_items.append((t_val, tx_pt, ty_pt))
                    texts.append(t_val)
                if role == 4:
                    fault_badge_entity_count += 1
                    if t_val:
                        fault_badge_texts.append(t_val)
                elif role == 1:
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
                else:
                    nxt_type = ""
                if cur_vx is not None:
                    pts_xy.append((cur_vx, cur_vy))
                if any(not (isfinite(px) and isfinite(py) and max(abs(px), abs(py)) <= max_coord) for px, py in pts_xy):
                    return False
                if (flags & 1) and len(pts_xy) >= 2:
                    pts_xy.append(pts_xy[0])
                layer, role = _get_layer_meta(raw_layer)
                poly_segs = [(a[0], a[1], b[0], b[1]) for a, b in zip(pts_xy, pts_xy[1:])]
                if role not in (4, 7):
                    segments.extend(poly_segs)
                if role == 1:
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
            layer_counts[layer] += 1
            cur_type = nxt_type
        return True

    # Zero-splitlines C-regex chunk stream in exact document order
    if ent_body and ent_body.startswith("  0\n"):
        n_body = len(ent_body)
        pos_b = 0
        std_match = _FAST_STD_ENT_RE.match
        while pos_b < n_body:
            if raw_entity_count >= max_ents:
                return None
            m_std = std_match(ent_body, pos_b)
            if m_std is not None:
                g1 = m_std.group(1)
                if g1 is not None:
                    x1 = float(m_std.group(2))
                    y1 = float(m_std.group(3))
                    x2 = float(m_std.group(4))
                    y2 = float(m_std.group(5))
                    if not (
                        -max_coord <= x1 <= max_coord
                        and -max_coord <= y1 <= max_coord
                        and -max_coord <= x2 <= max_coord
                        and -max_coord <= y2 <= max_coord
                    ):
                        return None
                    layer, role = _get_layer_meta(g1)
                    seg4 = (x1, y1, x2, y2)
                    if role not in (4, 7):
                        segs_append(seg4)
                    if role == 1:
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
                else:
                    raw_l_c = m_std.group(6)
                    cx = float(m_std.group(7))
                    cy = float(m_std.group(8))
                    r = float(m_std.group(9))
                    if not (-max_coord <= cx <= max_coord and -max_coord <= cy <= max_coord and -max_coord <= r <= max_coord):
                        return None
                    layer, role = _get_layer_meta(raw_l_c)
                    if role in (2, 3):
                        return None
                    rc = r if r > 0.0 else 0.0
                    if role == 1:
                        eq_ent_append(_FAST_CIRCLE_ENT)
                        eq_prims_append([("circle", (cx, cy, rc))])
                        equip_circle_count += 1
                    elif role == 4:
                        fault_badge_entity_count += 1
                        cs_circs_append((cx, cy, rc))
                    circle_cnt_fast += 1
                raw_entity_count += 1
                layer_counts[layer] += 1
                end_p = m_std.end()
                pos_b = end_p + 1 if end_p < n_body else n_body
            else:
                nxt_z = ent_body.find("\n  0\n", pos_b + 4)
                while nxt_z >= 0 and std_match(ent_body, nxt_z + 1) is None:
                    nxt_z = ent_body.find("\n  0\n", nxt_z + 5)
                end_run = nxt_z if nxt_z >= 0 else n_body
                if not _parse_lines_span(ent_body[pos_b:end_run].splitlines()):
                    return None
                pos_b = (nxt_z + 1) if nxt_z >= 0 else n_body
        if line_cnt_fast:
            type_counts["LINE"] += line_cnt_fast
        if circle_cnt_fast:
            type_counts["CIRCLE"] += circle_cnt_fast
    elif ent_body:
        if not _parse_lines_span(ent_body.splitlines()):
            return None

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
        "equip_entities": equip_entities,
        "equip_prims_cached": equip_prims_cached,
        "equip_circle_count": equip_circle_count,
        "equip_line_count": equip_line_count,
        "bus_entity_count": bus_entity_count,
        "bus_segs": bus_segs,
        "wire_entity_count": wire_entity_count,
        "wire_segs": wire_segs,
        "jumper_wire_indices": jumper_wire_indices,
        "containment_checks": containment_checks,
    }
    with _FAST_SLD_CACHE_LOCK:
        _FAST_SLD_CACHE[cache_key] = snapshot
        _FAST_SLD_CACHE.move_to_end(cache_key)
        while len(_FAST_SLD_CACHE) > _FAST_SLD_CACHE_MAX:
            _FAST_SLD_CACHE.popitem(last=False)
    return snapshot


def audit_electrical_sld(
    path: Path | str | Any,
    expectations: Sequence[tuple[str, int]] = (),
    crossing_limit: int = 40,
    *,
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

    norm_expectations: list[tuple[str, int]] = []
    for pat, exp_cnt in expectations:
        p_str = str(pat).strip()
        if not p_str:
            raise ValueError("empty text pattern in expectations")
        c_int = int(exp_cnt)
        if c_int < 0:
            raise ValueError(f"expected count for pattern {p_str!r} must be non-negative, got {c_int}")
        norm_expectations.append((p_str, c_int))

    needs_visual_gate = bool(visual_gate or emit_redline_dxf_path is not None or emit_redline_png_path is not None)
    gc_was_on = gc.isenabled()
    if gc_was_on:
        gc.disable()
    try:
        return _audit_electrical_sld_impl(
            path,
            norm_expectations=norm_expectations,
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
    norm_expectations: list[tuple[str, int]],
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
        p_in = Path(path).expanduser().resolve(strict=True)
        if p_in.is_dir():
            raise ValueError(f"expected a DXF file path, got directory: {p_in}")
        dxf_path = p_in
        if not needs_visual_gate:
            _, stat_key = dxf_file_stat_key(dxf_path)
            with _READONLY_DXF_CACHE_LOCK:
                cached_doc = _READONLY_DXF_CACHE.get(stat_key)
                if cached_doc is not None:
                    _READONLY_DXF_CACHE.move_to_end(stat_key)
                    doc = cached_doc
            if doc is None:
                fast_snap = _try_fast_parse_ascii_sld(dxf_path, stat_key)
        if fast_snap is None and doc is None:
            doc = read_dxf_readonly_cached(dxf_path)
    else:
        dxf_path = None
        doc = path

    if fast_snap is not None:
        raw_entity_count = int(fast_snap["raw_entity_count"])
        total_entity_count = raw_entity_count
        type_counts_dict: dict[str, int] = fast_snap["type_counts"]
        layer_counts_dict: dict[str, int] = fast_snap["layer_counts"]
        text_items: list[tuple[str, float, float]] = fast_snap["text_items"]
        texts: list[str] = fast_snap["texts"]
        fault_badge_entity_count = int(fast_snap["fault_badge_entity_count"])
        fault_badge_texts: list[str] = fast_snap["fault_badge_texts"]
        segments: list[tuple[float, float, float, float]] = fast_snap["segments"]
        equip_entities: list[Any] = fast_snap["equip_entities"]
        equip_prims_cached: list[list[tuple[str, tuple[float, ...]]]] = fast_snap["equip_prims_cached"]
        equip_circle_count = int(fast_snap["equip_circle_count"])
        equip_line_count = int(fast_snap["equip_line_count"])
        bus_entity_count = int(fast_snap["bus_entity_count"])
        bus_segs: list[tuple[float, float, float, float]] = fast_snap["bus_segs"]
        wire_entity_count = int(fast_snap["wire_entity_count"])
        wire_segs: list[tuple[float, float, float, float]] = fast_snap["wire_segs"]
        jumper_wire_indices: set[int] = fast_snap["jumper_wire_indices"]
        fast_containment_checks: dict[str, Any] | None = fast_snap["containment_checks"]
        expanded_items: Sequence[tuple[Any, str]] = ()
        prims_by_idx: list[list[tuple[str, tuple[float, ...]]]] = []
    else:
        fast_containment_checks = None
        msp = doc.modelspace()
        raw_entities = list(msp)
        raw_entity_count = len(raw_entities)
        expanded_items = _expand_modelspace_entities(raw_entities)
        total_entity_count = len(expanded_items)
        type_counts_dict = dict(sorted(Counter(e.dxftype() for e, _ in expanded_items).items()))
        layer_counts_dict = dict(sorted(Counter(eff_layer for _, eff_layer in expanded_items).items()))
        text_items = [(tv, *_text_xy(e)) for e, _ in expanded_items if (tv := _text_value(e))]
        texts = [tv for tv, _, _ in text_items]
        fault_badge_entities = [e for e, eff_layer in expanded_items if eff_layer.strip().upper() == "EL-FAULT-BADGE"]
        fault_badge_entity_count = len(fault_badge_entities)
        fault_badge_texts = [tv for e in fault_badge_entities if (tv := _text_value(e))]
        prims_by_idx = [_entity_primitives(e) for e, _ in expanded_items]
        segments = [
            seg
            for (_, eff_layer), prims in zip(expanded_items, prims_by_idx)
            if eff_layer.strip().upper() not in {"EL-FAULT-BADGE", "QA-REDLINE-DIAG"}
            for kind, seg in prims
            if kind == "seg"
        ]  # type: ignore[misc]
        equip_entities = []
        equip_prims_cached = []
        bus_entities: list[Any] = []
        bus_segs = []
        wire_entities: list[Any] = []
        for idx_e, (ent_e, eff_layer) in enumerate(expanded_items):
            lu_e = eff_layer.upper()
            if lu_e == "EQUIP":
                equip_entities.append(ent_e)
                equip_prims_cached.append(prims_by_idx[idx_e])
            elif lu_e == "BUS":
                bus_entities.append(ent_e)
                if ent_e.dxftype() in {"ARC", "CIRCLE"}:
                    bus_segs.extend(seg for k, seg in _flatten_entity_path_segments(ent_e) if k == "seg")  # type: ignore[misc]
                else:
                    bus_segs.extend(seg for k, seg in prims_by_idx[idx_e] if k == "seg")  # type: ignore[misc]
            elif lu_e == "WIRE":
                wire_entities.append(ent_e)
        bus_entity_count = len(bus_entities)
        wire_entity_count = len(wire_entities)
        equip_circle_count = sum(1 for e in equip_entities if e.dxftype() == "CIRCLE")
        equip_line_count = sum(
            1 for e in equip_entities if e.dxftype() in {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "SPLINE", "ELLIPSE"}
        )
        wire_segs, jumper_wire_indices = _extract_wire_segments_with_jumpers(wire_entities)

    crossings = find_axis_crossings(segments)

    def _count_label_matches(pat_s: str) -> int:
        alt_s = pat_s.replace("\u2300", "\u03a6") if "\u2300" in pat_s else pat_s
        return sum(1 for text in texts if (pat_s in text or alt_s in text))

    label_checks: dict[str, dict[str, Any]] = {}
    for pattern, expected in norm_expectations:
        actual_cnt = _count_label_matches(pattern)
        label_checks[pattern] = {
            "expected": expected,
            "actual": actual_cnt,
            "ok": actual_cnt == expected,
        }
    failed_labels = [k for k, v in label_checks.items() if not v["ok"]]
    labels_ok = len(failed_labels) == 0

    equip_entity_count = len(equip_entities)

    if eff_expected_xfmrs is not None:
        expected_xfmr_count = max(0, int(eff_expected_xfmrs))
    else:
        expected_xfmr_count = _infer_expected_transformers_from_expectations(norm_expectations)
    # Each main transformer symbol draws >= 2 overlapping winding circles on EQUIP
    min_expected_equip_circles = max(1 if expected_xfmr_count == 0 else 2 * expected_xfmr_count, 0)

    bus_tap_count = 0
    if bus_segs and wire_segs:
        b_bbs = [(_seg_bbox(bs), bs) for bs in bus_segs]
        all_bx0 = min(bb[0] for bb, _ in b_bbs) - 1.0
        all_by0 = min(bb[1] for bb, _ in b_bbs) - 1.0
        all_bx1 = max(bb[2] for bb, _ in b_bbs) + 1.0
        all_by1 = max(bb[3] for bb, _ in b_bbs) + 1.0
        has_jmp = bool(jumper_wire_indices)
        if len(b_bbs) <= 32:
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
        else _audit_frame_and_title_block_containment(expanded_items, prims_by_idx)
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

    out_report: dict[str, Any] = {
        "path": str(dxf_path) if dxf_path is not None else "<in-memory-dxf>",
        "status": status,
        "verification_scope": verification_scope,
        "summary_zh": summary_zh,
        "entity_count": total_entity_count,
        "raw_entity_count": raw_entity_count,
        "type_counts": type_counts_dict,
        "layer_counts": layer_counts_dict,
        "text_count": len(texts),
        "label_checks": label_checks,
        "text_checks": label_checks,
        "failed_expectations": failed_labels,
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
    expect_text: Sequence[tuple[str, int]] | None = None,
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

    handles = export_dxf(diagram, dxf_path)
    export_svg(diagram, svg_path)
    if render_lock is not None:
        with render_lock:
            export_pdf(diagram, pdf_path)
    else:
        export_pdf(diagram, pdf_path)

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
        "artifacts": artifacts,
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
