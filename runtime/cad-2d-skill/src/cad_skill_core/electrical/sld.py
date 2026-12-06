"""Electrical substation main single-line diagram (SLD) generation & audit runtime."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping
import json
from math import cos, floor, hypot, radians, sin
from pathlib import Path
import re
from typing import Any, Sequence

import ezdxf
from ezdxf import path as ezpath

from cad_skill_core.dxf_safety import read_dxf_readonly_cached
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
    tb = (rx * dwy - ry * dwx) / denom
    eps_tb = 0.05 / lb
    if not (-eps_tb <= tb <= 1.0 + eps_tb) or not (0.0 < tw < 1.0):
        return False
    nx, ny = -dby / lb, dbx / lb
    sd1 = (wx1 - bx1) * nx + (wy1 - by1) * ny
    sd2 = (wx2 - bx1) * nx + (wy2 - by1) * ny
    if not (sd1 * sd2 < 0.0 and abs(sd1) > min_overshoot_mm and abs(sd2) > min_overshoot_mm):
        return False
    ix = wx1 + tw * dwx
    iy = wy1 + tw * dwy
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


def _build_bbox_grid(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    pad: float = 0.0,
    cell_size: float = 10.0,
) -> dict[tuple[int, int], list[int]]:
    inv = 1.0 / cell_size
    grid: dict[tuple[int, int], list[int]] = {}
    for idx, (x0, y0, x1, y1) in enumerate(bboxes):
        gx0 = floor((x0 - pad) * inv)
        gy0 = floor((y0 - pad) * inv)
        gx1 = floor((x1 + pad) * inv)
        gy1 = floor((y1 + pad) * inv)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                cell = grid.get((gx, gy))
                if cell is None:
                    grid[(gx, gy)] = [idx]
                else:
                    cell.append(idx)
    return grid


def _query_bbox_grid(
    grid: Mapping[tuple[int, int], list[int]],
    bbox: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
    cell_size: float = 10.0,
) -> set[int]:
    inv = 1.0 / cell_size
    x0, y0, x1, y1 = bbox
    gx0 = floor((x0 - pad) * inv)
    gy0 = floor((y0 - pad) * inv)
    gx1 = floor((x1 + pad) * inv)
    gy1 = floor((y1 + pad) * inv)
    out: set[int] = set()
    for gx in range(gx0, gx1 + 1):
        for gy in range(gy0, gy1 + 1):
            cell = grid.get((gx, gy))
            if cell:
                out.update(cell)
    return out


def _candidate_pairs_from_bboxes(
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    tol: float,
    cell_size: float = 10.0,
) -> list[tuple[int, int]]:
    n = len(bboxes)
    if n < 2:
        return []
    half_pad = 0.51 * max(0.0, tol)
    grid = _build_bbox_grid(bboxes, pad=half_pad, cell_size=cell_size)
    seen_pairs: set[tuple[int, int]] = set()
    pairs: list[tuple[int, int]] = []
    for cell in grid.values():
        m = len(cell)
        if m < 2:
            continue
        for p_a in range(m):
            i = cell[p_a]
            bb_i = bboxes[i]
            for p_b in range(p_a + 1, m):
                j = cell[p_b]
                pair = (i, j) if i < j else (j, i)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                if _bboxes_within_tol(bb_i, bboxes[j], tol):
                    pairs.append(pair)
    return pairs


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

    for idx, (_ent, eff_layer) in enumerate(expanded_items):
        lu = eff_layer.strip().upper()
        if lu in {"BORDER", "FRAME"}:
            prims = prims_by_idx[idx]
            segs = [d for k, d in prims if k == "seg"]  # type: ignore[misc]
            frame_segs.extend(segs)
            if len(segs) >= 4:
                xs = [x for x1, _y1, x2, _y2 in segs for x in (x1, x2)]
                ys = [y for _x1, y1, _x2, y2 in segs for y in (y1, y2)]
                rx0, ry0, rx1, ry1 = min(xs), min(ys), max(xs), max(ys)
                if (rx1 - rx0) >= 80.0 and (ry1 - ry0) >= 60.0:
                    frame_rects.append((rx0, ry0, rx1, ry1))
        elif lu in {"TITLE", "TITLE_BLOCK", "TITLEBLOCK"}:
            title_segs.extend(d for k, d in prims_by_idx[idx] if k == "seg")  # type: ignore[misc]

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
    has_any_tb_xdata = False
    for ent_chk, _l_chk in expanded_items:
        if ent_chk.dxftype() in {"TEXT", "MTEXT", "ATTRIB"}:
            try:
                if ent_chk.has_xdata("CAD_TITLEBLOCK"):
                    has_any_tb_xdata = True
                    break
            except Exception:
                pass

    if inner_frame_bbox is not None or title_block_bbox is not None:
        from cad_skill_core.inspection.visual_gate import _compute_text_oriented_box

        for idx, (ent_obj, eff_layer) in enumerate(expanded_items):
            lu = eff_layer.strip().upper()
            dtype = ent_obj.dxftype()
            if dtype in {"TEXT", "MTEXT", "ATTRIB"} and lu not in {"BORDER", "FRAME", "TITLE", "TITLE_BLOCK", "TITLEBLOCK"}:
                t_info = _compute_text_oriented_box(ent_obj)
                if t_info is None:
                    continue
                bx0, by0, bx1, by1 = t_info["bbox"]
                if inner_frame_bbox is not None:
                    fx0, fy0, fx1, fy1 = inner_frame_bbox
                    if (
                        bx0 < fx0 - frame_tol_mm
                        or bx1 > fx1 + frame_tol_mm
                        or by0 < fy0 - frame_tol_mm
                        or by1 > fy1 + frame_tol_mm
                    ):
                        oob_count += 1
                if title_block_bbox is not None and has_any_tb_xdata:
                    is_tb_xd = False
                    try:
                        is_tb_xd = bool(ent_obj.has_xdata("CAD_TITLEBLOCK"))
                    except Exception:
                        is_tb_xd = False
                    if not is_tb_xd:
                        ix0 = title_block_bbox[0] + title_inset_mm
                        iy0 = title_block_bbox[1] + title_inset_mm
                        ix1 = title_block_bbox[2] - title_inset_mm
                        iy1 = title_block_bbox[3] - title_inset_mm
                        if not (bx1 <= ix0 or bx0 >= ix1 or by1 <= iy0 or by0 >= iy1):
                            tb_intrusion_count += 1
                continue

            if lu not in {"BUS", "WIRE", "EQUIP", "EL-FAULT-BADGE"}:
                continue
            prims = prims_by_idx[idx]
            if not prims:
                continue
            if inner_frame_bbox is not None:
                fx0, fy0, fx1, fy1 = inner_frame_bbox
                bx0, by0, bx1, by1 = _prim_bounds(prims)
                if (
                    bx0 < fx0 - frame_tol_mm
                    or bx1 > fx1 + frame_tol_mm
                    or by0 < fy0 - frame_tol_mm
                    or by1 > fy1 + frame_tol_mm
                ):
                    oob_count += 1
            if title_block_bbox is not None:
                ix0 = title_block_bbox[0] + title_inset_mm
                iy0 = title_block_bbox[1] + title_inset_mm
                ix1 = title_block_bbox[2] - title_inset_mm
                iy1 = title_block_bbox[3] - title_inset_mm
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
) -> int:
    """Count unbridged WIRE crossings across BUS bars, including multi-step LWPOLYLINEs walking along/across the bus."""
    active_wires = [wseg for w_i, wseg in enumerate(wire_segs) if w_i not in jumper_wire_indices]
    if not active_wires or not bus_segs:
        return 0

    n_aw = len(active_wires)
    aw_bboxes = [_seg_bbox(wseg) for wseg in active_wires]
    aw_grid = _build_bbox_grid(aw_bboxes, pad=0.20, cell_size=10.0)
    aw_adj: list[list[int]] = [[] for _ in range(n_aw)]
    for i, j in _candidate_pairs_from_bboxes(aw_bboxes, tol=0.32, cell_size=10.0):
        ax1, ay1, ax2, ay2 = active_wires[i]
        bx1_w, by1_w, bx2_w, by2_w = active_wires[j]
        if (
            hypot(ax1 - bx1_w, ay1 - by1_w) <= 0.30
            or hypot(ax1 - bx2_w, ay1 - by2_w) <= 0.30
            or hypot(ax2 - bx1_w, ay2 - by1_w) <= 0.30
            or hypot(ax2 - bx2_w, ay2 - by2_w) <= 0.30
        ):
            aw_adj[i].append(j)
            aw_adj[j].append(i)

    violations = 0
    for bseg in bus_segs:
        bx1, by1, bx2, by2 = bseg
        dbx, dby = bx2 - bx1, by2 - by1
        lb = hypot(dbx, dby)
        if lb <= 1e-6:
            continue
        ux, uy = dbx / lb, dby / lb
        nx, ny = -uy, ux

        near_wire_ids = sorted(_query_bbox_grid(aw_grid, _seg_bbox(bseg), pad=max(0.50, min_overshoot_mm + 0.15), cell_size=10.0))
        if not near_wire_ids:
            continue

        recorded_pts: list[tuple[float, float]] = []

        def _has_jdot(px: float, py: float) -> bool:
            return any(hypot(px - jx, py - jy) <= max(0.65, jr + 0.20) for jx, jy, jr in junction_centers)

        def _already_recorded(px: float, py: float) -> bool:
            return any(hypot(px - rx, py - ry) <= 0.60 for rx, ry in recorded_pts)

        # 1. Single-segment interior crossings across bseg + micro-segment crossings
        for w_idx in near_wire_ids:
            wseg = active_wires[w_idx]
            if _wire_pierces_bus_without_junction(wseg, bseg, junction_centers, min_overshoot_mm=min_overshoot_mm):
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

        # 2. Split-at-bus & arbitrary-length stepped/on-bus LWPOLYLINE piercing without junction dot:
        #    BFS across any connected chain of near-bus un-dotted WIRE segments (`|s_norm| <= max(0.30, min_overshoot_mm)`)
        #    so 3+, 5+, or N-segment staircase polylines walking along `bseg` before exiting the other side NEVER evade!
        near_band_tol = max(0.30, min_overshoot_mm)
        undotted_touch_wires: dict[int, list[tuple[float, float]]] = {}
        for w_idx in near_wire_ids:
            wx1, wy1, wx2, wy2 = active_wires[w_idx]
            touch_pts: list[tuple[float, float]] = []
            for epx, epy in ((wx1, wy1), (wx2, wy2)):
                s_along = (epx - bx1) * ux + (epy - by1) * uy
                s_norm = (epx - bx1) * nx + (epy - by1) * ny
                if -0.15 <= s_along <= lb + 0.15 and abs(s_norm) <= near_band_tol and not _has_jdot(epx, epy):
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
                    # Only traverse across shared un-dotted endpoints (junction dots terminate valid taps)
                    nx1_w, ny1_w, nx2_w, ny2_w = active_wires[nb_w]
                    shared_undotted = any(
                        hypot(pa[0] - pb[0], pa[1] - pb[1]) <= 0.35 and not _has_jdot(0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
                        for pa in ((cx1_w, cy1_w), (cx2_w, cy2_w))
                        for pb in ((nx1_w, ny1_w), (nx2_w, ny2_w))
                    )
                    if shared_undotted:
                        visited_uw.add(nb_w)
                        comp_ws.append(nb_w)
                        comp_onbus_pts.extend(undotted_touch_wires[nb_w])

            # Collect normal signed offsets from `comp_ws` plus 1 hop into off-bus neighbors attached at un-dotted vertices
            extended_ws = set(comp_ws)
            for cw in comp_ws:
                cx1_w, cy1_w, cx2_w, cy2_w = active_wires[cw]
                for nb_w in aw_adj[cw]:
                    if nb_w in extended_ws:
                        continue
                    nx1_w, ny1_w, nx2_w, ny2_w = active_wires[nb_w]
                    if any(
                        hypot(pa[0] - pb[0], pa[1] - pb[1]) <= 0.35 and not _has_jdot(0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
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
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len2))
    return hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _segments_distance(
    s1: tuple[float, float, float, float], s2: tuple[float, float, float, float]
) -> float:
    x1, y1, x2, y2 = s1
    x3, y3, x4, y4 = s2

    def _ccw(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
        return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

    d1 = _ccw(x3, y3, x4, y4, x1, y1)
    d2 = _ccw(x3, y3, x4, y4, x2, y2)
    d3 = _ccw(x1, y1, x2, y2, x3, y3)
    d4 = _ccw(x1, y1, x2, y2, x4, y4)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)):
        return 0.0
    return min(
        _point_to_segment_distance(x1, y1, s2),
        _point_to_segment_distance(x2, y2, s2),
        _point_to_segment_distance(x3, y3, s1),
        _point_to_segment_distance(x4, y4, s1),
    )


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
    return max(0.0, hypot(px - cx, py - cy) - r)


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
    xs: list[float] = []
    ys: list[float] = []
    for kind, data in prims:
        if kind == "seg":
            x1, y1, x2, y2 = data
            xs.extend((x1, x2))
            ys.extend((y1, y2))
        else:
            cx, cy, r = data
            xs.extend((cx - r, cx + r))
            ys.extend((cy - r, cy + r))
    return (min(xs), min(ys), max(xs), max(ys)) if xs else (0.0, 0.0, 0.0, 0.0)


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


def _count_same_voltage_direct_bus_shorts(
    bus_segs: Sequence[tuple[float, float, float, float]],
    wire_segs: Sequence[tuple[float, float, float, float]],
    junction_centers: Sequence[tuple[float, float, float]],
    transformer_ys: Sequence[float] = (),
    *,
    jumper_wire_indices: set[int] | frozenset[int] = frozenset(),
    metallic_tol_mm: float = 0.45,
    wire_close_pairs: Sequence[tuple[int, int]] | None = None,
    wire_grid: Mapping[tuple[int, int], list[int]] | None = None,
) -> int:
    """Count pairs of same-voltage parallel (`I母`/`II母`) or split (`I段`/`II段`) horizontal busbars
    that are directly shorted through pure metallic conductors (`BUS`/`WIRE`/junction dots) without
    passing through any circuit breaker or disconnector symbol.
    """
    n_b = len(bus_segs)
    if n_b < 2:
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

    w_bboxes = [_seg_bbox(ws) for ws in wire_segs] if (wire_close_pairs is None or wire_grid is None) else []
    eff_w_grid = wire_grid if wire_grid is not None else _build_bbox_grid(w_bboxes, pad=0.55, cell_size=10.0)
    eff_w_pairs = (
        wire_close_pairs
        if wire_close_pairs is not None
        else _candidate_pairs_from_bboxes(w_bboxes, tol=metallic_tol_mm, cell_size=10.0)
    )

    for bi, bseg in enumerate(bus_segs):
        b_bb = _seg_bbox(bseg)
        for wi in _query_bbox_grid(eff_w_grid, b_bb, pad=metallic_tol_mm, cell_size=10.0):
            if wi in jumper_wire_indices:
                continue
            wx1, wy1, wx2, wy2 = wire_segs[wi]
            if (
                _point_to_segment_distance(wx1, wy1, bseg) <= metallic_tol_mm
                or _point_to_segment_distance(wx2, wy2, bseg) <= metallic_tol_mm
            ):
                _m_edge(n_b + wi, bi)

    for wi, wj in eff_w_pairs:
        wx1, wy1, wx2, wy2 = wire_segs[wi]
        wseg_j = wire_segs[wj]
        ox1, oy1, ox2, oy2 = wseg_j
        wi_jmp = wi in jumper_wire_indices
        wj_jmp = wj in jumper_wire_indices
        if wi_jmp and wj_jmp:
            joined = (
                hypot(wx1 - ox1, wy1 - oy1) <= metallic_tol_mm
                or hypot(wx1 - ox2, wy1 - oy2) <= metallic_tol_mm
                or hypot(wx2 - ox1, wy2 - oy1) <= metallic_tol_mm
                or hypot(wx2 - ox2, wy2 - oy2) <= metallic_tol_mm
            )
        elif wi_jmp:
            joined = (
                _point_to_segment_distance(wx1, wy1, wseg_j) <= metallic_tol_mm
                or _point_to_segment_distance(wx2, wy2, wseg_j) <= metallic_tol_mm
            )
        elif wj_jmp:
            joined = (
                _point_to_segment_distance(ox1, oy1, wire_segs[wi]) <= metallic_tol_mm
                or _point_to_segment_distance(ox2, oy2, wire_segs[wi]) <= metallic_tol_mm
            )
        else:
            joined = (
                _point_to_segment_distance(wx1, wy1, wseg_j) <= metallic_tol_mm
                or _point_to_segment_distance(wx2, wy2, wseg_j) <= metallic_tol_mm
                or _point_to_segment_distance(ox1, oy1, wire_segs[wi]) <= metallic_tol_mm
                or _point_to_segment_distance(ox2, oy2, wire_segs[wi]) <= metallic_tol_mm
            )
        if joined:
            _m_edge(n_b + wi, n_b + wj)

    for ji, (jx, jy, jr) in enumerate(junction_centers):
        jn = n_b + n_w + ji
        j_tol = max(metallic_tol_mm, jr + 0.15)
        for bi, bseg in enumerate(bus_segs):
            if _point_to_segment_distance(jx, jy, bseg) <= j_tol:
                _m_edge(jn, bi)
        for wi in _query_bbox_grid(eff_w_grid, (jx, jy, jx, jy), pad=j_tol, cell_size=10.0):
            wx1, wy1, wx2, wy2 = wire_segs[wi]
            if hypot(wx1 - jx, wy1 - jy) <= j_tol or hypot(wx2 - jx, wy2 - jy) <= j_tol:
                _m_edge(jn, n_b + wi)

    comp = [-1] * tot
    cid = 0
    for start in range(tot):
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

    horiz_ids = [bi for bi, bseg in enumerate(bus_segs) if abs(bseg[1] - bseg[3]) <= 1.0]
    short_pairs = 0
    for pos_a, ba in enumerate(horiz_ids):
        ya = 0.5 * (bus_segs[ba][1] + bus_segs[ba][3])
        for bb in horiz_ids[pos_a + 1 :]:
            if comp[ba] != comp[bb]:
                continue
            yb = 0.5 * (bus_segs[bb][1] + bus_segs[bb][3])
            dy = abs(ya - yb)
            y_lo, y_hi = min(ya, yb), max(ya, yb)
            has_xf_between = any(y_lo + 1.0 < xfy < y_hi - 1.0 for xfy in transformer_ys)
            if has_xf_between:
                continue
            is_parallel_double_or_3_2 = 3.5 <= dy <= 32.0
            is_collinear_split_gap = dy <= 1.0 and _segments_distance(bus_segs[ba], bus_segs[bb]) > 2.0
            if is_parallel_double_or_3_2 or is_collinear_split_gap:
                short_pairs += 1
    return short_pairs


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
    equip_cand_pairs = _candidate_pairs_from_bboxes(equip_bboxes, tol=cluster_tol_mm, cell_size=10.0)

    seg_only_indices = [i for i in range(n_equip) if equip_prims_per_entity[i] and not has_circle_entity[i]]
    seg_only_set = set(seg_only_indices)
    seg_parent = {i: i for i in seg_only_indices}

    def _seg_find(x: int) -> int:
        while seg_parent[x] != x:
            seg_parent[x] = seg_parent[seg_parent[x]]
            x = seg_parent[x]
        return x

    for i, j in equip_cand_pairs:
        if i not in seg_only_set or j not in seg_only_set:
            continue
        if _seg_find(i) == _seg_find(j):
            continue
        pi = equip_prims_per_entity[i]
        pj = equip_prims_per_entity[j]
        if min(_primitive_distance(a, b) for a in pi for b in pj) <= cluster_tol_mm:
            seg_parent[_seg_find(j)] = _seg_find(i)

    seg_groups: dict[int, list[int]] = {}
    for i in seg_only_indices:
        seg_groups.setdefault(_seg_find(i), []).append(i)
    ground_entity_indices: set[int] = set()
    for grp in seg_groups.values():
        grp_segs = [d for m in grp for k, d in equip_prims_per_entity[m] if k == "seg"]  # type: ignore[misc]
        if _has_three_ground_bars(grp_segs):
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

    for i, j in equip_cand_pairs:
        if _find(i) == _find(j):
            continue
        pi = equip_prims_per_entity[i]
        pj = equip_prims_per_entity[j]
        if not pi or not pj:
            continue
        if (has_circle_entity[i] and j in ground_entity_indices) or (
            has_circle_entity[j] and i in ground_entity_indices
        ):
            continue
        if min(_primitive_distance(a, b) for a in pi for b in pj) <= cluster_tol_mm:
            _union(i, j)

    clusters_map: dict[int, list[int]] = {}
    for idx in range(n_equip):
        clusters_map.setdefault(_find(idx), []).append(idx)
    clusters: list[list[int]] = list(clusters_map.values())
    n_clusters = len(clusters)
    n_wires = len(wire_segs)
    n_buses = len(bus_segs)

    wire_bboxes = [_seg_bbox(ws) for ws in wire_segs]
    wire_grid = _build_bbox_grid(wire_bboxes, pad=0.55 * max(wire_join_tol_mm, 0.45), cell_size=10.0)
    wire_close_pairs = _candidate_pairs_from_bboxes(
        wire_bboxes, tol=max(wire_join_tol_mm, 0.45), cell_size=10.0
    )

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

    # 1. WIRE <-> BUS taps (spatial-grid accelerated; insulated jumper arcs skip BUS taps)
    for b_i, bseg in enumerate(bus_segs):
        b_bb = _seg_bbox(bseg)
        for w_i in _query_bbox_grid(wire_grid, b_bb, pad=wire_join_tol_mm, cell_size=10.0):
            if w_i in jumper_wire_indices:
                continue
            wx1, wy1, wx2, wy2 = wire_segs[w_i]
            if (
                _point_to_segment_distance(wx1, wy1, bseg) <= wire_join_tol_mm
                or _point_to_segment_distance(wx2, wy2, bseg) <= wire_join_tol_mm
            ):
                _add_edge(n_buses + w_i, b_i)

    # 2. WIRE <-> WIRE joins (spatial-grid accelerated; jumper arcs join strictly at their endpoints)
    for w_i, w_j in wire_close_pairs:
        wx1, wy1, wx2, wy2 = wire_segs[w_i]
        wseg_j = wire_segs[w_j]
        ox1, oy1, ox2, oy2 = wseg_j
        wi_jmp = w_i in jumper_wire_indices
        wj_jmp = w_j in jumper_wire_indices
        if wi_jmp and wj_jmp:
            joined_w = (
                hypot(wx1 - ox1, wy1 - oy1) <= wire_join_tol_mm
                or hypot(wx1 - ox2, wy1 - oy2) <= wire_join_tol_mm
                or hypot(wx2 - ox1, wy2 - oy1) <= wire_join_tol_mm
                or hypot(wx2 - ox2, wy2 - oy2) <= wire_join_tol_mm
            )
        elif wi_jmp:
            joined_w = (
                _point_to_segment_distance(wx1, wy1, wseg_j) <= wire_join_tol_mm
                or _point_to_segment_distance(wx2, wy2, wseg_j) <= wire_join_tol_mm
            )
        elif wj_jmp:
            joined_w = (
                _point_to_segment_distance(ox1, oy1, wire_segs[w_i]) <= wire_join_tol_mm
                or _point_to_segment_distance(ox2, oy2, wire_segs[w_i]) <= wire_join_tol_mm
            )
        else:
            joined_w = (
                _point_to_segment_distance(wx1, wy1, wseg_j) <= wire_join_tol_mm
                or _point_to_segment_distance(wx2, wy2, wseg_j) <= wire_join_tol_mm
                or _point_to_segment_distance(ox1, oy1, wire_segs[w_i]) <= wire_join_tol_mm
                or _point_to_segment_distance(ox2, oy2, wire_segs[w_i]) <= wire_join_tol_mm
            )
        if joined_w:
            _add_edge(n_buses + w_i, n_buses + w_j)

    # 3. EQUIP cluster <-> WIRE terminal / tap & BUS junction contact + per-port checks
    detached_cluster_count = 0
    detached_entity_count = 0
    two_port_missing_terminal_count = 0
    transformer_clusters: list[tuple[int, float, list[int], list[int]]] = []
    junction_centers: list[tuple[float, float, float]] = []
    cluster_is_breaker = [False] * n_clusters
    cluster_is_shunt = [False] * n_clusters
    cluster_bboxes: list[tuple[float, float, float, float] | None] = [None] * n_clusters
    bus_bboxes = [_seg_bbox(bs) for bs in bus_segs]
    wire_query_pad = max(terminal_tol_mm, 0.35)

    for c_i, member_indices in enumerate(clusters):
        c_node = n_buses + n_wires + c_i
        c_prims = [pr for m_i in member_indices for pr in equip_prims_per_entity[m_i]]
        if not c_prims:
            detached_cluster_count += 1
            detached_entity_count += len(member_indices)
            continue

        bx0 = min(equip_bboxes[m_i][0] for m_i in member_indices if equip_prims_per_entity[m_i])
        by0 = min(equip_bboxes[m_i][1] for m_i in member_indices if equip_prims_per_entity[m_i])
        bx1 = max(equip_bboxes[m_i][2] for m_i in member_indices if equip_prims_per_entity[m_i])
        by1 = max(equip_bboxes[m_i][3] for m_i in member_indices if equip_prims_per_entity[m_i])
        c_bbox = (bx0, by0, bx1, by1)
        cluster_bboxes[c_i] = c_bbox
        cx_mid = 0.5 * (bx0 + bx1)
        cy_mid = 0.5 * (by0 + by1)
        c_circles = [d for k, d in c_prims if k == "circle"]
        c_segs = [d for k, d in c_prims if k == "seg"]  # type: ignore[misc]
        non_ground_segs = [
            d
            for m_i in member_indices
            if m_i not in ground_entity_indices
            for k, d in equip_prims_per_entity[m_i]
            if k == "seg"
        ]  # type: ignore[misc]

        touching_wires: list[tuple[int, float, float]] = []
        cand_w_ids = _query_bbox_grid(wire_grid, c_bbox, pad=wire_query_pad, cell_size=10.0)
        for w_i in sorted(cand_w_ids):
            if not _bboxes_within_tol(c_bbox, wire_bboxes[w_i], wire_query_pad):
                continue
            wseg = wire_segs[w_i]
            wx1, wy1, wx2, wy2 = wseg
            d1 = min(_primitive_point_distance(pr, wx1, wy1) for pr in c_prims)
            d2 = min(_primitive_point_distance(pr, wx2, wy2) for pr in c_prims)
            ep_dist = min(d1, d2)
            tap_dist = (
                float("inf")
                if w_i in jumper_wire_indices or ep_dist <= terminal_tol_mm
                else min((_primitive_distance(pr, ("seg", wseg)) for pr in c_prims), default=float("inf"))
            )
            if ep_dist <= terminal_tol_mm or tap_dist <= 0.35:
                _add_edge(c_node, n_buses + w_i)
                if d1 <= d2:
                    touching_wires.append((w_i, wx1, wy1))
                else:
                    touching_wires.append((w_i, wx2, wy2))

        bus_contacts = 0
        for b_i, bseg in enumerate(bus_segs):
            if not _bboxes_within_tol(c_bbox, bus_bboxes[b_i], wire_join_tol_mm):
                continue
            b_dist = min((_primitive_distance(pr, ("seg", bseg)) for pr in c_prims), default=float("inf"))
            if b_dist <= wire_join_tol_mm:
                _add_edge(c_node, b_i)
                bus_contacts += 1

        wire_contacts = len(touching_wires)
        is_single_junction_circle = (
            len(c_segs) == 0 and len(c_circles) >= 1 and all(float(c[2]) <= 1.1 for c in c_circles)
        )
        if is_single_junction_circle:
            for jcx, jcy, jcr in c_circles:
                junction_centers.append((float(jcx), float(jcy), float(jcr)))
        is_pure_earth = len(c_circles) == 0 and len(c_segs) in {4, 7} and _has_three_ground_bars(c_segs)
        has_valid_terminal = (wire_contacts > 0 or bus_contacts > 0) if is_single_junction_circle else (wire_contacts > 0)
        if not has_valid_terminal:
            detached_cluster_count += 1
            detached_entity_count += len(member_indices)
            continue

        # Every non-junction, non-earth symbol (`breaker`, `disconnector`, `transformer`, `pt`, `reactor`, `capacitor`)
        # is a 2-port device and must connect to distinct wires on opposite sides of its geometric center.
        if not is_single_junction_circle and not is_pure_earth:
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
            len(c_circles) in {2, 3}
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

    # 4. Verify each main transformer's HV and LV terminals independently reach upper vs lower voltage-level busbars
    #    WITHOUT backfeeding through any transformer cluster!
    transformer_node_ids = {n_buses + n_wires + tc[0] for tc in transformer_clusters}
    transformer_terminal_failures: list[str] = []

    def _reachable_buses_without_transformers(seed_wire_indices: Sequence[int]) -> list[int]:
        if not seed_wire_indices:
            return []
        seen = [False] * total_nodes
        q: list[int] = []
        for w_idx in seed_wire_indices:
            wn = n_buses + w_idx
            if not seen[wn]:
                seen[wn] = True
                q.append(wn)
        hd = 0
        while hd < len(q):
            u = q[hd]
            hd += 1
            for v in adj[u]:
                if v in transformer_node_ids or seen[v]:
                    continue
                seen[v] = True
                q.append(v)
        return [b_i for b_i in range(n_buses) if seen[b_i]]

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
    #     (double-bus I/II bars are separated by DOUBLE_BUS_GAP = 6.0 mm and share one voltage-level band;
    #      any two horizontal busbars separated by > 7.5 mm belong to distinct voltage levels;
    #      vertical busbars attached to a single horizontal band inherit that band, while standalone
    #      vertical busbars form bands by X proximity and Y separation).
    bus_band_id: dict[int, int] = {}
    band_anchor_ys: list[float] = []
    for b_i in sorted(horiz_bus_indices, key=lambda idx: horiz_bus_ys[idx]):
        by = horiz_bus_ys[b_i]
        assigned: int | None = None
        for bid, anchor_y in enumerate(band_anchor_ys):
            y_lo, y_hi = min(by, anchor_y), max(by, anchor_y)
            same_xf_side = not any(y_lo < xf_cy < y_hi for _, xf_cy, _, _ in transformer_clusters)
            # In 3/2 breaker (`one_and_half`) topology, I母 and II母 sit 24.0 mm apart with >=3 breakers between them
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
        for start_b in bus_band_id:
            src_band = bus_band_id[start_b]
            seen_s = [False] * total_nodes
            seen_s[start_b] = True
            q_s: list[int] = [start_b]
            hd_s = 0
            while hd_s < len(q_s):
                u = q_s[hd_s]
                hd_s += 1
                for v in adj[u]:
                    if v in transformer_node_ids or seen_s[v]:
                        continue
                    seen_s[v] = True
                    q_s.append(v)
                    if v < n_buses and v in bus_band_id and bus_band_id[v] != src_band:
                        pair = (min(src_band, bus_band_id[v]), max(src_band, bus_band_id[v]))
                        shorted_band_pairs.add(pair)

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
    )
    wire_bus_crossing_count = _count_wire_piercing_busbar_violations(
        wire_segs,
        bus_segs,
        junction_centers,
        jumper_wire_indices=jumper_wire_indices,
    )

    # 6. Reconstruct feeder-bay <-> bus-section/bridge <-> transformer-HV graph per voltage band
    #    and verify inner_bridge (`内桥`) vs outer_bridge (`外桥`) HV circuit-breaker placement
    #    plus multi-section (`I段`/`II段`) feeder/transformer balance and `I母`/`II母` PT balance.
    branch_comps: list[list[int]] = []
    seen_branch = [False] * total_nodes
    for start_u in range(n_buses, total_nodes):
        if start_u in transformer_node_ids or seen_branch[start_u]:
            continue
        seen_branch[start_u] = True
        comp_u = [start_u]
        hd_b = 0
        while hd_b < len(comp_u):
            cur_u = comp_u[hd_b]
            hd_b += 1
            for nxt_u in adj[cur_u]:
                if nxt_u < n_buses or nxt_u in transformer_node_ids or seen_branch[nxt_u]:
                    continue
                seen_branch[nxt_u] = True
                comp_u.append(nxt_u)
        branch_comps.append(comp_u)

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

        for comp_u in branch_comps:
            touched_b = {v for u in comp_u for v in adj[u] if v < n_buses and bus_band_id.get(v) == bid}
            if not touched_b:
                continue
            touched_secs = {bus_to_sec[b_i] for b_i in touched_b if b_i in bus_to_sec}
            comp_set = set(comp_u)
            comp_wires = [u - n_buses for u in comp_u if n_buses <= u < n_buses + n_wires]
            comp_brk_cnt = sum(
                1 for u in comp_u if u >= n_buses + n_wires and cluster_is_breaker[u - n_buses - n_wires]
            )
            comp_has_shunt = any(
                u >= n_buses + n_wires and cluster_is_shunt[u - n_buses - n_wires] for u in comp_u
            )
            down_xfmrs = [
                xf_idx
                for xf_idx, (_, xf_cy, hv_ws, _) in enumerate(transformer_clusters)
                if xf_cy < b_mean_y and any((n_buses + w_i) in comp_set for w_i in hv_ws)
            ]
            up_xfmrs = [
                xf_idx
                for xf_idx, (_, xf_cy, _, lv_ws) in enumerate(transformer_clusters)
                if xf_cy > b_mean_y and any((n_buses + w_i) in comp_set for w_i in lv_ws)
            ]

            if len(distinct_y_bars) == 2 and comp_has_shunt and not down_xfmrs and not up_xfmrs:
                touched_bar_ids = {
                    min(range(len(distinct_y_bars)), key=lambda k: abs(horiz_bus_ys[b_i] - distinct_y_bars[k]))
                    for b_i in touched_b
                    if b_i in horiz_bus_ys
                }
                if len(touched_bar_ids) == 1:
                    single_bar_shunt_bars.append(next(iter(touched_bar_ids)))

            if len(touched_secs) >= 2 and not down_xfmrs and not up_xfmrs:
                tie_branches += 1
                tie_breakers += comp_brk_cnt
            elif down_xfmrs:
                tx_hv_branches += len(down_xfmrs)
                if comp_brk_cnt >= 1:
                    tx_hv_breaker_branches += len(down_xfmrs)
                for s_id in touched_secs:
                    sec_tx_hv[s_id] += len(down_xfmrs)
            elif up_xfmrs:
                tx_lv_branches += len(up_xfmrs)
                for s_id in touched_secs:
                    sec_tx_lv[s_id] += len(up_xfmrs)
            elif comp_has_shunt:
                for s_id in touched_secs:
                    sec_shunts[s_id] += 1
            elif len(comp_wires) >= 1:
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


def audit_electrical_sld(
    path: Path | str | Any,
    expectations: Sequence[tuple[str, int]] = (),
    crossing_limit: int = 40,
    *,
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

    if isinstance(path, (str, Path)):
        dxf_path: Path | None = Path(path).expanduser().resolve(strict=True)
        if dxf_path.is_dir():
            raise ValueError(f"expected a DXF file path, got directory: {dxf_path}")
        doc = read_dxf_readonly_cached(dxf_path)
    else:
        dxf_path = None
        doc = path

    msp = doc.modelspace()
    raw_entities = list(msp)
    expanded_items = _expand_modelspace_entities(raw_entities)
    type_counts = Counter(e.dxftype() for e, _ in expanded_items)
    layer_counts = Counter(eff_layer for _, eff_layer in expanded_items)
    text_items = [(tv, *_text_xy(e)) for e, _ in expanded_items if (tv := _text_value(e))]
    texts = [tv for tv, _, _ in text_items]
    fault_badge_entities = [e for e, eff_layer in expanded_items if eff_layer.strip().upper() == "EL-FAULT-BADGE"]
    fault_badge_texts = [tv for e in fault_badge_entities if (tv := _text_value(e))]
    prims_by_idx = [_entity_primitives(e) for e, _ in expanded_items]
    segments = [
        seg
        for (_, eff_layer), prims in zip(expanded_items, prims_by_idx)
        if eff_layer.strip().upper() not in {"EL-FAULT-BADGE", "QA-REDLINE-DIAG"}
        for kind, seg in prims
        if kind == "seg"
    ]  # type: ignore[misc]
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

    equip_entities: list[Any] = []
    equip_prims_cached: list[list[tuple[str, tuple[float, ...]]]] = []
    bus_entities: list[Any] = []
    bus_segs: list[tuple[float, float, float, float]] = []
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

    equip_entity_count = len(equip_entities)
    bus_entity_count = len(bus_entities)
    wire_entity_count = len(wire_entities)
    equip_circle_count = sum(1 for e in equip_entities if e.dxftype() == "CIRCLE")
    equip_line_count = sum(
        1 for e in equip_entities if e.dxftype() in {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "SPLINE", "ELLIPSE"}
    )

    if eff_expected_xfmrs is not None:
        expected_xfmr_count = max(0, int(eff_expected_xfmrs))
    else:
        expected_xfmr_count = _infer_expected_transformers_from_expectations(norm_expectations)
    # Each main transformer symbol draws >= 2 overlapping winding circles on EQUIP
    min_expected_equip_circles = max(1 if expected_xfmr_count == 0 else 2 * expected_xfmr_count, 0)

    wire_segs, jumper_wire_indices = _extract_wire_segments_with_jumpers(wire_entities)
    bus_tap_count = 0
    if bus_segs and wire_segs:
        tap_b_grid = _build_bbox_grid([_seg_bbox(bs) for bs in bus_segs], pad=1.0, cell_size=10.0)
        for w_i, (wx1, wy1, wx2, wy2) in enumerate(wire_segs):
            if w_i in jumper_wire_indices:
                continue
            cand_b1 = _query_bbox_grid(tap_b_grid, (wx1, wy1, wx1, wy1), pad=0.0, cell_size=10.0)
            if any(_point_to_segment_distance(wx1, wy1, bus_segs[b_i]) <= 1.0 for b_i in cand_b1):
                bus_tap_count += 1
                continue
            cand_b2 = _query_bbox_grid(tap_b_grid, (wx2, wy2, wx2, wy2), pad=0.0, cell_size=10.0)
            if any(_point_to_segment_distance(wx2, wy2, bus_segs[b_i]) <= 1.0 for b_i in cand_b2):
                bus_tap_count += 1
    direct_bus_crossings = find_axis_crossings(bus_segs)
    containment_checks = _audit_frame_and_title_block_containment(expanded_items, prims_by_idx)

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
        "present": len(fault_badge_entities) > 0,
        "passed": bool(containment_checks["passed"]),
        "layer": "EL-FAULT-BADGE",
        "entity_count": len(fault_badge_entities),
        "k1_present": any("K1" in t for t in fault_badge_texts),
        "k2_present": any("K2" in t for t in fault_badge_texts),
        "texts": fault_badge_texts,
    }

    vg_report: dict[str, Any] | None = None
    if visual_gate or emit_redline_dxf_path is not None or emit_redline_png_path is not None:
        from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

        vg_report = run_visual_containment_gate(
            dxf_path if dxf_path is not None else doc,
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
        "entity_count": len(expanded_items),
        "raw_entity_count": len(raw_entities),
        "type_counts": dict(sorted(type_counts.items())),
        "layer_counts": dict(sorted(layer_counts.items())),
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
