"""Cross-Discipline Visual Containment & Redline Diagnostic Overlay Gate (Pillar 5b).

Provides a fast 2D spatial-hash visual quality gate (`run_visual_containment_gate`,
schema `cad-visual-gate-report/v1`) usable across Electrical SLD, Civil Bridge,
Mechanical 2D, HVAC/BIM, Process P&ID, and Environmental WWTP drawings.

Detects:
  - `BORDER_OVERFLOW`: engineering geometry/text extending outside the usable `inner_border`
  - `TITLEBLOCK_INTRUSION`: non-titleblock geometry/text invading `titleblock_zone`
  - `TEXT_OVERLAP`: colliding `TEXT` / `MTEXT` / `DIMENSION` bounding boxes (excluding
    table/schedule cells separated by drawn divider lines)
  - `SYMBOL_COLLISION`: overlapping distinct `INSERT` block symbols on active engineering layers
  - `TEXT_WIRE_OVERLAP`: electrical WIRE/BUS conductors passing through annotation text

When `emit_redline_dxf_path` and/or `emit_redline_png_path` is supplied and violations
are detected (or `always_emit=True`), clones the drawing and stamps a dedicated red
diagnostic layer `QA-REDLINE-DIAG` (ACI 1) containing:
  - Outward-scalloped revision clouds (`LWPOLYLINE` with arc bulges) encircling each violation
  - Congestion-avoiding numbered leader callouts + error badges (`[V01] TITLEBLOCK_INTRUSION`, ...)
  - Summary diagnostic legend table + crisp color PNG raster preview.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
import gc
import io
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import ezdxf
from ezdxf import path as ezpath
from PIL import Image, ImageDraw, ImageFont

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.dxf_safety import (
    DEFAULT_MAX_ABS_COORD,
    DEFAULT_MAX_DXF_ENTITIES,
    DEFAULT_MAX_INPUT_BYTES,
    DEFAULT_MAX_INSERT_ARRAY_CELLS,
    DXFBombError,
    inspect_dxf_safety_limits,
    read_dxf_readonly_cached,
)

VISUAL_GATE_SCHEMA = "cad-visual-gate-report/v1"
REDLINE_DIAG_LAYER = "QA-REDLINE-DIAG"

_FRAME_LAYERS = frozenset(
    {
        "BORDER",
        "FRAME",
        "SHEET_BORDER",
        "OUTER_BORDER",
        "INNER_BORDER",
        "SHEET_FRAME",
        "TK",
        "图框",
    }
)
_TITLE_LAYERS = frozenset(
    {
        "TITLE",
        "TITLE_BLOCK",
        "TITLEBLOCK",
        "TITLE-BLOCK",
        "TTLB",
        "A-ANNO-TTLB",
        "标题栏",
    }
)
_TABLE_DIVIDER_LAYERS = _FRAME_LAYERS | _TITLE_LAYERS | frozenset(
    {
        "SCHEDULE",
        "TERMINAL",
        "TABLE",
        "LEGEND",
        "BOM",
        "明细表",
    }
)
_IGNORED_LAYERS = frozenset({"DEFPOINTS", REDLINE_DIAG_LAYER})
_MTEXT_CTRL_RE = re.compile(r"\\(?:[A-Za-z][^;]*;|[LloOkK~{}])|[{}]")

BBox2D = tuple[float, float, float, float]


class SpatialHashGrid2D:
    """Fast uniform 2D spatial hash grid for O(N + K) bounding-box intersection queries."""

    def __init__(self, cell_size: float = 16.0, *, max_cells_per_axis: int = 96) -> None:
        self.cell_size = max(1.0, float(cell_size))
        self.inv_cell = 1.0 / self.cell_size
        self.max_cells_per_axis = max(8, int(max_cells_per_axis))
        self._cells: dict[tuple[int, int], list[int]] = {}
        self._oversized: list[int] = []
        self._bboxes: dict[int, BBox2D] = {}

    def _cell_span(self, box: BBox2D, pad: float = 0.0) -> tuple[int, int, int, int] | None:
        x0, y0, x1, y1 = box
        gx0 = math.floor((x0 - pad) * self.inv_cell)
        gy0 = math.floor((y0 - pad) * self.inv_cell)
        gx1 = math.floor((x1 + pad) * self.inv_cell)
        gy1 = math.floor((y1 + pad) * self.inv_cell)
        if (gx1 - gx0) > self.max_cells_per_axis or (gy1 - gy0) > self.max_cells_per_axis:
            return None
        return gx0, gy0, gx1, gy1

    def insert(self, item_id: int, box: BBox2D, *, pad: float = 0.0) -> None:
        self._bboxes[item_id] = box
        span = self._cell_span(box, pad=pad)
        if span is None:
            self._oversized.append(item_id)
            return
        gx0, gy0, gx1, gy1 = span
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                bucket = self._cells.get((gx, gy))
                if bucket is None:
                    self._cells[(gx, gy)] = [item_id]
                else:
                    bucket.append(item_id)

    def query(self, box: BBox2D, *, pad: float = 0.0) -> set[int]:
        out: set[int] = set(self._oversized)
        span = self._cell_span(box, pad=pad)
        if span is None:
            for item_id, ibox in self._bboxes.items():
                if _bboxes_overlap(box, ibox, pad=pad):
                    out.add(item_id)
            return out
        gx0, gy0, gx1, gy1 = span
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                bucket = self._cells.get((gx, gy))
                if bucket:
                    out.update(bucket)
        return out

    def candidate_pairs(self, *, tol: float = 0.0) -> list[tuple[int, int]]:
        seen: set[tuple[int, int]] = set()
        pairs: list[tuple[int, int]] = []
        for bucket in self._cells.values():
            m = len(bucket)
            if m < 2:
                continue
            for a_i in range(m):
                id_a = bucket[a_i]
                bb_a = self._bboxes[id_a]
                for b_i in range(a_i + 1, m):
                    id_b = bucket[b_i]
                    if id_a == id_b:
                        continue
                    pair = (id_a, id_b) if id_a < id_b else (id_b, id_a)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    if _bboxes_overlap(bb_a, self._bboxes[id_b], pad=tol):
                        pairs.append(pair)
        if self._oversized:
            all_ids = sorted(self._bboxes.keys())
            for id_a in self._oversized:
                bb_a = self._bboxes[id_a]
                for id_b in all_ids:
                    if id_a == id_b:
                        continue
                    pair = (id_a, id_b) if id_a < id_b else (id_b, id_a)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    if _bboxes_overlap(bb_a, self._bboxes[id_b], pad=tol):
                        pairs.append(pair)
        return pairs


def _bboxes_overlap(a: BBox2D, b: BBox2D, *, pad: float = 0.0) -> bool:
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def _normalize_box_arg(raw: Sequence[float] | Mapping[str, float] | None, *, name: str) -> BBox2D | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        x0 = float(raw.get("xmin", raw.get("x0", raw.get("left", 0.0))))
        y0 = float(raw.get("ymin", raw.get("y0", raw.get("bottom", 0.0))))
        if "xmax" in raw or "x1" in raw or "right" in raw:
            x1 = float(raw.get("xmax", raw.get("x1", raw.get("right", 0.0))))
        else:
            x1 = x0 + float(raw["width"])
        if "ymax" in raw or "y1" in raw or "top" in raw:
            y1 = float(raw.get("ymax", raw.get("y1", raw.get("top", 0.0))))
        else:
            y1 = y0 + float(raw["height"])
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
        x0, y0, x1, y1 = (float(v) for v in raw)
    else:
        raise ValueError(f"{name} must be a 4-tuple (xmin, ymin, xmax, ymax) or mapping, got {raw!r}")
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)) or x1 <= x0 or y1 <= y0:
        raise ValueError(f"{name} requires finite xmin < xmax and ymin < ymax, got {(x0, y0, x1, y1)!r}")
    return (x0, y0, x1, y1)


def _visual_line_width_units(line: str) -> float:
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


def _plain_mtext_lines(raw_text: str) -> list[str]:
    if not raw_text:
        return []
    s = str(raw_text).replace("\\P", "\n").replace("\\p", "\n").replace("\r\n", "\n")
    s = _MTEXT_CTRL_RE.sub("", s)
    lines = [ln for ln in s.split("\n") if ln.strip()]
    return lines


def _compute_text_oriented_box(ent: Any) -> dict[str, Any] | None:
    """Return text metadata with both axis-aligned `bbox` and 4 oriented corners `corners`."""
    dtype = ent.dxftype()
    dxf_ns = ent.dxf
    if dtype in {"TEXT", "ATTRIB"}:
        txt = str(dxf_ns.get("text", "") or "")
        txt_s = txt.strip()
        if not txt_s:
            return None
        h = float(dxf_ns.get("height", 2.5) or 2.5)
        w_fac = float(dxf_ns.get("width", 1.0) or 1.0)
        if not (math.isfinite(h) and h > 1e-6 and math.isfinite(w_fac) and w_fac > 0.0):
            return None
        rot_deg = float(dxf_ns.get("rotation", 0.0) or 0.0)
        halign = int(dxf_ns.get("halign", 0) or 0)
        valign = int(dxf_ns.get("valign", 0) or 0)
        ins = dxf_ns.insert
        ix, iy = float(ins.x), float(ins.y)

        if halign in {3, 5} and dxf_ns.hasattr("align_point"):
            ap = dxf_ns.align_point
            ax2, ay2 = float(ap.x), float(ap.y)
            span = math.hypot(ax2 - ix, ay2 - iy)
            if span > 1e-4:
                rot_deg = math.degrees(math.atan2(ay2 - iy, ax2 - ix))
                tw = span
                anchor_x, anchor_y = ix, iy
                u0, u1 = 0.0, tw
                v0, v1 = 0.0, h
            else:
                tw = max(0.4 * h, _visual_line_width_units(txt) * h * w_fac)
                anchor_x, anchor_y = ix, iy
                u0, u1 = 0.0, tw
                v0, v1 = 0.0, h
        else:
            tw = max(0.4 * h, _visual_line_width_units(txt) * h * w_fac)
            if (halign != 0 or valign != 0) and dxf_ns.hasattr("align_point"):
                ap = dxf_ns.align_point
                anchor_x, anchor_y = float(ap.x), float(ap.y)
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

        # Slightly inset cap leading for overlap checks while preserving full bbox for containment
        iu0 = u0 + 0.04 * (u1 - u0)
        iu1 = u1 - 0.04 * (u1 - u0)
        iv0 = v0 + 0.08 * h
        iv1 = v1 - 0.08 * h
        if abs(rot_deg) <= 1e-9:
            bx0, by0, bx1, by1 = anchor_x + u0, anchor_y + v0, anchor_x + u1, anchor_y + v1
            obx0, oby0, obx1, oby1 = anchor_x + iu0, anchor_y + iv0, anchor_x + iu1, anchor_y + iv1
            return {
                "text": txt_s,
                "height": h,
                "rotation_deg": 0.0,
                "bbox": (bx0, by0, bx1, by1),
                "overlap_bbox": (obx0, oby0, obx1, oby1),
                "raw_corners": [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)],
                "corners": [(obx0, oby0), (obx1, oby0), (obx1, oby1), (obx0, oby1)],
            }
        rad = math.radians(rot_deg)
        cs, sn = math.cos(rad), math.sin(rad)
        raw_corners = [
            (anchor_x + u * cs - v * sn, anchor_y + u * sn + v * cs)
            for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1))
        ]
        inner_corners = [
            (anchor_x + u * cs - v * sn, anchor_y + u * sn + v * cs)
            for u, v in ((iu0, iv0), (iu1, iv0), (iu1, iv1), (iu0, iv1))
        ]
        xs = [p[0] for p in raw_corners]
        ys = [p[1] for p in raw_corners]
        ixs = [p[0] for p in inner_corners]
        iys = [p[1] for p in inner_corners]
        return {
            "text": txt_s,
            "height": h,
            "rotation_deg": rot_deg,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "overlap_bbox": (min(ixs), min(iys), max(ixs), max(iys)),
            "raw_corners": raw_corners,
            "corners": inner_corners,
        }

    if dtype == "MTEXT":
        lines = _plain_mtext_lines(getattr(ent, "text", ""))
        if not lines:
            return None
        h = float(ent.dxf.get("char_height", 2.5) or 2.5)
        if not (math.isfinite(h) and h > 1e-6):
            return None
        ls_fac = float(ent.dxf.get("line_spacing_factor", 1.0) or 1.0)
        raw_tw = max(_visual_line_width_units(ln) * h for ln in lines)
        col_w = float(ent.dxf.get("width", 0.0) or 0.0)
        if col_w > h and raw_tw > col_w:
            est_lines = sum(max(1, math.ceil((_visual_line_width_units(ln) * h) / col_w)) for ln in lines)
            tw = col_w
            th = h + max(0, est_lines - 1) * (1.60 * h * ls_fac)
        else:
            tw = max(0.4 * h, raw_tw)
            th = h + max(0, len(lines) - 1) * (1.60 * h * ls_fac)

        att = int(ent.dxf.get("attachment_point", 1) or 1)
        ins = ent.dxf.insert
        anchor_x, anchor_y = float(ins.x), float(ins.y)
        try:
            rot_deg = float(ent.get_rotation())
        except Exception:
            rot_deg = float(ent.dxf.get("rotation", 0.0) or 0.0)

        h_col = (att - 1) % 3  # 0=left, 1=center, 2=right
        v_row = (att - 1) // 3  # 0=top, 1=middle, 2=bottom
        u0, u1 = (0.0, tw) if h_col == 0 else ((-0.5 * tw, 0.5 * tw) if h_col == 1 else (-tw, 0.0))
        v0, v1 = (-th, 0.0) if v_row == 0 else ((-0.5 * th, 0.5 * th) if v_row == 1 else (0.0, th))

        rad = math.radians(rot_deg)
        cs, sn = math.cos(rad), math.sin(rad)
        iu0, iu1 = u0 + 0.04 * tw, u1 - 0.04 * tw
        iv0, iv1 = v0 + 0.08 * h, v1 - 0.08 * h
        raw_corners = [
            (anchor_x + u * cs - v * sn, anchor_y + u * sn + v * cs)
            for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1))
        ]
        inner_corners = [
            (anchor_x + u * cs - v * sn, anchor_y + u * sn + v * cs)
            for u, v in ((iu0, iv0), (iu1, iv0), (iu1, iv1), (iu0, iv1))
        ]
        xs = [p[0] for p in raw_corners]
        ys = [p[1] for p in raw_corners]
        ixs = [p[0] for p in inner_corners]
        iys = [p[1] for p in inner_corners]
        return {
            "text": " ".join(lines),
            "height": h,
            "rotation_deg": rot_deg,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "overlap_bbox": (min(ixs), min(iys), max(ixs), max(iys)),
            "raw_corners": raw_corners,
            "corners": inner_corners,
        }
    return None


def _extract_geom_segments_and_bbox(ent: Any) -> tuple[list[tuple[float, float, float, float]], BBox2D | None]:
    """Extract 2D line segments (flattening curves/bulges) and exact bounding box for non-text primitive."""
    dtype = ent.dxftype()
    if dtype == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        x1, y1, x2, y2 = float(s.x), float(s.y), float(e.x), float(e.y)
        return [(x1, y1, x2, y2)], (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    if dtype == "CIRCLE":
        c = ent.dxf.center
        cx, cy = float(c.x), float(c.y)
        r = max(0.0, float(ent.dxf.radius))
        segs = []
        n_s = 16
        pts = [(cx + r * math.cos(2.0 * math.pi * k / n_s), cy + r * math.sin(2.0 * math.pi * k / n_s)) for k in range(n_s + 1)]
        for a, b in zip(pts, pts[1:]):
            segs.append((a[0], a[1], b[0], b[1]))
        return segs, (cx - r, cy - r, cx + r, cy + r)

    if dtype == "LWPOLYLINE":
        raw_pts = list(ent.get_points("xyb"))
        if not raw_pts:
            return [], None
        has_bulge = any(abs(float(p[2])) > 1e-8 for p in raw_pts)
        if not has_bulge:
            pts = [(float(p[0]), float(p[1])) for p in raw_pts]
            if ent.closed and len(pts) >= 2:
                pts.append(pts[0])
            segs = [(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:])]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return segs, (min(xs), min(ys), max(xs), max(ys))

    if dtype in {"ARC", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE", "HATCH", "SOLID", "TRACE", "3DFACE", "LEADER"}:
        try:
            p_obj = ezpath.make_path(ent)
            sub_polys = [[(float(v.x), float(v.y)) for v in sp.flattening(0.30)] for sp in p_obj.sub_paths()]
            segs: list[tuple[float, float, float, float]] = []
            xs: list[float] = []
            ys: list[float] = []
            for pts in sub_polys:
                for px, py in pts:
                    xs.append(px)
                    ys.append(py)
                for a, b in zip(pts, pts[1:]):
                    if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-9:
                        segs.append((a[0], a[1], b[0], b[1]))
            if xs and ys:
                return segs, (min(xs), min(ys), max(xs), max(ys))
        except Exception:
            pass
        if dtype == "LEADER":
            verts = [(float(v.x), float(v.y)) for v in getattr(ent, "vertices", ())]
            if len(verts) >= 2:
                segs = [(a[0], a[1], b[0], b[1]) for a, b in zip(verts, verts[1:])]
                return segs, (min(p[0] for p in verts), min(p[1] for p in verts), max(p[0] for p in verts), max(p[1] for p in verts))
    return [], None


def _reconstruct_axis_rects_from_segments(
    segs: Sequence[tuple[float, float, float, float]],
    *,
    join_tol: float = 0.35,
) -> list[BBox2D]:
    """Reconstruct closed 4-edge axis-aligned rectangles from individual horizontal/vertical LINEs."""
    horiz: list[tuple[float, float, float]] = []
    vert: list[tuple[float, float, float]] = []
    for x1, y1, x2, y2 in segs:
        if abs(y2 - y1) <= 0.25 and abs(x2 - x1) >= 12.0:
            horiz.append((0.5 * (y1 + y2), min(x1, x2), max(x1, x2)))
        elif abs(x2 - x1) <= 0.25 and abs(y2 - y1) >= 10.0:
            vert.append((0.5 * (x1 + x2), min(y1, y2), max(y1, y2)))

    rects: list[BBox2D] = []
    seen: set[tuple[int, int, int, int]] = set()
    for i in range(len(horiz)):
        ya, ax0, ax1 = horiz[i]
        for j in range(i + 1, len(horiz)):
            yb, bx0, bx1 = horiz[j]
            y_lo, y_hi = (ya, yb) if ya < yb else (yb, ya)
            if y_hi - y_lo < 10.0:
                continue
            if abs(ax0 - bx0) > join_tol or abs(ax1 - bx1) > join_tol:
                continue
            x_lo = 0.5 * (ax0 + bx0)
            x_hi = 0.5 * (ax1 + bx1)
            has_left = any(
                abs(vx - x_lo) <= join_tol and vy0 <= y_lo + join_tol and vy1 >= y_hi - join_tol
                for vx, vy0, vy1 in vert
            )
            has_right = any(
                abs(vx - x_hi) <= join_tol and vy0 <= y_lo + join_tol and vy1 >= y_hi - join_tol
                for vx, vy0, vy1 in vert
            )
            if has_left and has_right:
                key = (round(x_lo * 2), round(y_lo * 2), round(x_hi * 2), round(y_hi * 2))
                if key not in seen:
                    seen.add(key)
                    rects.append((x_lo, y_lo, x_hi, y_hi))
    return rects


def _detect_inner_border_and_titleblock(
    closed_poly_rects: Sequence[tuple[BBox2D, str]],
    frame_segs: Sequence[tuple[float, float, float, float]],
    title_segs: Sequence[tuple[float, float, float, float]],
    insert_blocks: Sequence[dict[str, Any]],
    *,
    explicit_inner_border: BBox2D | None,
    explicit_titleblock: BBox2D | None,
) -> tuple[BBox2D | None, BBox2D | None, bool]:
    """Auto-detect `(inner_border, titleblock_zone, has_drawn_titleblock_frame)`."""
    border_cands: list[BBox2D] = [
        box for box, lu in closed_poly_rects if lu in _FRAME_LAYERS and (box[2] - box[0]) >= 80.0 and (box[3] - box[1]) >= 60.0
    ]
    border_cands.extend(_reconstruct_axis_rects_from_segments(frame_segs))

    inner_border = explicit_inner_border
    if inner_border is None and border_cands:
        max_w = max(b[2] - b[0] for b in border_cands)
        max_h = max(b[3] - b[1] for b in border_cands)
        sheet_frames = [
            b for b in border_cands if (b[2] - b[0]) >= 0.72 * max_w and (b[3] - b[1]) >= 0.72 * max_h
        ]
        if sheet_frames:
            inner_border = min(sheet_frames, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))

    tb_rect_cands: list[BBox2D] = [
        box for box, lu in closed_poly_rects if lu in (_TITLE_LAYERS | _FRAME_LAYERS)
    ]
    tb_rect_cands.extend(_reconstruct_axis_rects_from_segments(title_segs))
    tb_rect_cands.extend(_reconstruct_axis_rects_from_segments(frame_segs))
    for ib in insert_blocks:
        bname = str(ib.get("block_name", ""))
        lu = str(ib.get("layer_upper", ""))
        xd_kind = ib.get("xdata_kind")
        if xd_kind == "TITLEBLOCK" or (
            not _is_engineering_content_layer(lu)
            and _classify_sheet_furniture_block_name(bname) == "TITLEBLOCK"
        ):
            tb_rect_cands.append(ib["bbox"])

    drawn_tb_boxes: list[BBox2D] = []
    if inner_border is not None:
        fx0, fy0, fx1, fy1 = inner_border
        fw, fh = fx1 - fx0, fy1 - fy0
        for rx0, ry0, rx1, ry1 in tb_rect_cands:
            rw, rh = rx1 - rx0, ry1 - ry0
            if (
                45.0 <= rw <= 0.78 * fw
                and 12.0 <= rh <= 0.48 * fh
                and abs(rx1 - fx1) <= 18.0
                and abs(ry0 - fy0) <= 18.0
            ):
                drawn_tb_boxes.append((rx0, ry0, rx1, ry1))
    else:
        for rx0, ry0, rx1, ry1 in tb_rect_cands:
            rw, rh = rx1 - rx0, ry1 - ry0
            if 60.0 <= rw <= 220.0 and 15.0 <= rh <= 80.0 and ry0 <= 35.0:
                drawn_tb_boxes.append((rx0, ry0, rx1, ry1))

    has_drawn_tb = len(drawn_tb_boxes) > 0
    if explicit_titleblock is not None:
        # Check if any drawn title/frame segments actually populate the explicit titleblock box
        ex0, ey0, ex1, ey1 = explicit_titleblock
        has_drawn_in_explicit = has_drawn_tb or any(
            ex0 - 2.0 <= 0.5 * (s[0] + s[2]) <= ex1 + 2.0 and ey0 - 2.0 <= 0.5 * (s[1] + s[3]) <= ey1 + 2.0
            for s in (*title_segs, *frame_segs)
            if not (abs(s[1] - ey0) <= 0.5 or abs(s[1] - ey1) <= 0.5 or abs(s[0] - ex0) <= 0.5 or abs(s[0] - ex1) <= 0.5)
        )
        return inner_border, explicit_titleblock, has_drawn_in_explicit

    if drawn_tb_boxes:
        tb_zone = (
            min(b[0] for b in drawn_tb_boxes),
            min(b[1] for b in drawn_tb_boxes),
            max(b[2] for b in drawn_tb_boxes),
            max(b[3] for b in drawn_tb_boxes),
        )
        return inner_border, tb_zone, True

    return inner_border, None, False


def _segment_intersects_open_rect(
    seg: tuple[float, float, float, float],
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> bool:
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


def _oriented_quads_overlap_sat(
    quad_a: Sequence[tuple[float, float]],
    quad_b: Sequence[tuple[float, float]],
    *,
    min_penetration: float = 0.25,
) -> bool:
    """Separating Axis Theorem (SAT) test for two convex 2D quads with minimum penetration depth."""
    for quad in (quad_a, quad_b):
        for k in range(4):
            p0 = quad[k]
            p1 = quad[(k + 1) % 4]
            ex, ey = p1[0] - p0[0], p1[1] - p0[1]
            el = math.hypot(ex, ey)
            if el <= 1e-9:
                continue
            nx, ny = -ey / el, ex / el
            proj_a = [px * nx + py * ny for px, py in quad_a]
            proj_b = [px * nx + py * ny for px, py in quad_b]
            ov = min(max(proj_a), max(proj_b)) - max(min(proj_a), min(proj_b))
            if ov <= min_penetration:
                return False
    return True


def _segments_strictly_cross(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> bool:
    dax, day = ax2 - ax1, ay2 - ay1
    dbx, dby = bx2 - bx1, by2 - by1
    denom = dax * dby - day * dbx
    if abs(denom) <= 1e-9:
        return False
    rx, ry = bx1 - ax1, by1 - ay1
    ta = (rx * dby - ry * dbx) / denom
    tb = (rx * day - ry * dax) / denom
    return 0.02 < ta < 0.98 and -0.02 <= tb <= 1.02


def _make_scalloped_revcloud_points(
    box: BBox2D,
    *,
    pad_mm: float = 2.4,
    bulge: float = 0.52,
    max_arcs: int = 64,
) -> list[tuple[float, float, float]]:
    """Build counter-clockwise `(x, y, bulge)` vertices for an outward-scalloped AutoCAD revision cloud.

    Caps total arc segments per cloud at `<= max_arcs` (default 64) so large site-plan violations
    never allocate tens of thousands of polyline vertices.
    """
    cx0 = box[0] - pad_mm
    cy0 = box[1] - pad_mm
    cx1 = box[2] + pad_mm
    cy1 = box[3] + pad_mm
    w = max(3.0, cx1 - cx0)
    h = max(3.0, cy1 - cy0)
    perim = 2.0 * (w + h)
    cap_arcs = max(8, int(max_arcs))
    chord = max(2.2, min(6.5, perim / 14.0), perim / float(cap_arcs))
    max_edge_arcs = max(2, cap_arcs // 2)

    corners = [(cx0, cy0), (cx1, cy0), (cx1, cy1), (cx0, cy1)]
    edge_lens = [
        math.hypot(corners[(k + 1) % 4][0] - corners[k][0], corners[(k + 1) % 4][1] - corners[k][1])
        for k in range(4)
    ]
    raw_divs = [max(2, min(max_edge_arcs, int(round(el / chord)))) for el in edge_lens]
    tot_divs = sum(raw_divs)
    if tot_divs > cap_arcs:
        scale_d = cap_arcs / float(tot_divs)
        raw_divs = [max(2, int(math.floor(nd * scale_d))) for nd in raw_divs]

    pts_xyb: list[tuple[float, float, float]] = []
    for k in range(4):
        x_a, y_a = corners[k]
        x_b, y_b = corners[(k + 1) % 4]
        n_div = raw_divs[k]
        for s_i in range(n_div):
            t = s_i / float(n_div)
            pts_xyb.append((round(x_a + t * (x_b - x_a), 3), round(y_a + t * (y_b - y_a), 3), bulge))
    return pts_xyb


def _clone_dxf_document(dxf_path_or_doc: Path | str | Any, resolved_path: Path | None) -> Any:
    if resolved_path is not None:
        return ezdxf.readfile(resolved_path)
    stream = io.StringIO()
    dxf_path_or_doc.write(stream)
    stream.seek(0)
    return ezdxf.read(stream)


def _pick_pil_font(size_px: int) -> Any:
    candidates = (
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        r"C:\Windows\Fonts\ARIALUNI.TTF",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    )
    for fp in candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, max(10, int(size_px)))
            except Exception:
                continue
    return ImageFont.load_default()


def _render_redline_png(doc: Any, png_path: Path, world_bounds: BBox2D) -> None:
    """Deterministic 2x-supersampled color PNG rasterizer highlighting `QA-REDLINE-DIAG` in vivid red."""
    wx0, wy0, wx1, wy1 = world_bounds
    pad_w = max(8.0, 0.03 * (wx1 - wx0))
    pad_h = max(8.0, 0.03 * (wy1 - wy0))
    vx0, vy0, vx1, vy1 = wx0 - pad_w, wy0 - pad_h, wx1 + pad_w, wy1 + pad_h
    span_x = max(10.0, vx1 - vx0)
    span_y = max(10.0, vy1 - vy0)

    target_w = 1800
    target_h = max(600, min(1600, int(round(target_w * (span_y / span_x)))))
    ss = 2
    cw, ch = target_w * ss, target_h * ss
    scale = min((cw - 40) / span_x, (ch - 40) / span_y)
    ox = 0.5 * (cw - span_x * scale)
    oy = 0.5 * (ch - span_y * scale)

    def to_px(wx: float, wy: float) -> tuple[float, float]:
        return ox + (wx - vx0) * scale, ch - (oy + (wy - vy0) * scale)

    img = Image.new("RGBA", (cw, ch), (255, 255, 255, 255))
    overlay = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    draw_base = ImageDraw.Draw(img)
    draw_ov = ImageDraw.Draw(overlay)

    base_ents: list[tuple[Any, str]] = []
    diag_ents: list[Any] = []

    def _collect(entities: Sequence[Any], parent_layer: str | None = None, depth: int = 0) -> None:
        for e in entities:
            raw_l = str(e.dxf.get("layer", "0") or "0")
            eff_l = parent_layer if (parent_layer and raw_l == "0") else raw_l
            if eff_l.upper() == REDLINE_DIAG_LAYER:
                diag_ents.append(e)
                continue
            if e.dxftype() == "INSERT" and depth < 8:
                rc_p = max(1, int(getattr(e.dxf, "row_count", 1) or 1))
                cc_p = max(1, int(getattr(e.dxf, "column_count", 1) or 1))
                if rc_p > 1 or cc_p > 1:
                    try:
                        for mi_cell in e.multi_insert():
                            _collect([mi_cell], parent_layer=eff_l, depth=depth + 1)
                        continue
                    except Exception:
                        pass
                for att in getattr(e, "attribs", ()):
                    base_ents.append((att, eff_l))
                try:
                    _collect(list(e.virtual_entities()), parent_layer=eff_l, depth=depth + 1)
                except Exception:
                    pass
            elif e.dxftype() == "DIMENSION" and depth < 8:
                try:
                    _collect(list(e.virtual_entities()), parent_layer=eff_l, depth=depth + 1)
                except Exception:
                    base_ents.append((e, eff_l))
            else:
                base_ents.append((e, eff_l))

    _collect(list(doc.modelspace()))

    font_cache: dict[int, Any] = {}

    def _font_for_mm(h_mm: float) -> Any:
        px_h = max(12, min(96, int(round(h_mm * scale * 0.92))))
        if px_h not in font_cache:
            font_cache[px_h] = _pick_pil_font(px_h)
        return font_cache[px_h]

    # 1. Draw base engineering layers in crisp dark slate
    for ent, eff_l in base_ents:
        lu = eff_l.upper()
        if lu in _IGNORED_LAYERS:
            continue
        dt = ent.dxftype()
        if dt in {"TEXT", "ATTRIB", "MTEXT"}:
            tinfo = _compute_text_oriented_box(ent)
            if tinfo is None:
                continue
            bx0, by0, bx1, by1 = tinfo["bbox"]
            px0, py1 = to_px(bx0, by0)
            px1, py0 = to_px(bx1, by1)
            fnt = _font_for_mm(tinfo["height"])
            draw_base.text((px0, py0), tinfo["text"], fill=(45, 52, 64, 255), font=fnt)
            continue
        segs, _ = _extract_geom_segments_and_bbox(ent)
        lw_px = 3 if lu in (_FRAME_LAYERS | {"BUS", "TANK_OUTLINE", "OUTLINE"}) else 2
        col = (30, 36, 46, 255) if lu not in {"TANK_HATCH", "GRID"} else (140, 148, 160, 255)
        for x1, y1, x2, y2 in segs:
            p1 = to_px(x1, y1)
            p2 = to_px(x2, y2)
            draw_base.line([p1, p2], fill=col, width=lw_px)

    # 2. Draw QA-REDLINE-DIAG layer in vivid crimson red (#DC1818) with soft translucent cloud tint
    red_stroke = (220, 24, 24, 255)
    red_fill_soft = (255, 48, 48, 36)
    badge_bg = (255, 245, 245, 238)

    for ent in diag_ents:
        dt = ent.dxftype()
        if dt in {"TEXT", "MTEXT"}:
            tinfo = _compute_text_oriented_box(ent)
            if tinfo is None:
                continue
            bx0, by0, bx1, by1 = tinfo["bbox"]
            px0, py1 = to_px(bx0, by0)
            px1, py0 = to_px(bx1, by1)
            fnt = _font_for_mm(tinfo["height"])
            draw_ov.text((px0, py0), tinfo["text"], fill=red_stroke, font=fnt)
            continue
        segs, bbox_e = _extract_geom_segments_and_bbox(ent)
        if dt == "LWPOLYLINE" and ent.closed and segs:
            raw_pts = list(ent.get_points("xyb"))
            has_bulge = any(abs(float(p[2])) > 0.1 for p in raw_pts)
            poly_px = [to_px(s[0], s[1]) for s in segs] + [to_px(segs[-1][2], segs[-1][3])]
            if len(poly_px) >= 3:
                if has_bulge:
                    draw_ov.polygon(poly_px, fill=red_fill_soft)
                elif bbox_e is not None and (bbox_e[2] - bbox_e[0]) < 130.0 and (bbox_e[3] - bbox_e[1]) < 16.0:
                    draw_ov.polygon(poly_px, fill=badge_bg)
        for x1, y1, x2, y2 in segs:
            draw_ov.line([to_px(x1, y1), to_px(x2, y2)], fill=red_stroke, width=4)

    composited = Image.alpha_composite(img, overlay).convert("RGB")
    final_img = composited.resize((target_w, target_h), resample=Image.Resampling.LANCZOS)

    png_dest = Path(png_path).expanduser().resolve()
    png_dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=png_dest.parent,
        prefix=f".{png_dest.stem}-",
        suffix=".png",
        delete=False,
    ) as tf:
        tmp_png = Path(tf.name)
    try:
        final_img.save(tmp_png, format="PNG")
        os.replace(tmp_png, png_dest)
    finally:
        tmp_png.unlink(missing_ok=True)


def _emit_redline_diagnostic_artifacts(
    dxf_path_or_doc: Path | str | Any,
    resolved_path: Path | None,
    violations: Sequence[Mapping[str, Any]],
    all_bboxes: Sequence[BBox2D],
    inner_border: BBox2D | None,
    *,
    emit_redline_dxf_path: Path | str | None,
    emit_redline_png_path: Path | str | None,
) -> dict[str, Any]:
    doc = _clone_dxf_document(dxf_path_or_doc, resolved_path)
    if REDLINE_DIAG_LAYER not in doc.layers:
        doc.layers.add(REDLINE_DIAG_LAYER, color=1, lineweight=35)
    else:
        lyr = doc.layers.get(REDLINE_DIAG_LAYER)
        lyr.color = 1

    diag_style = "QA_DIAG_ZH"
    if diag_style not in doc.styles:
        try:
            doc.styles.add(diag_style, font="SimSun.ttf")
        except Exception:
            diag_style = "Standard"

    msp = doc.modelspace()

    # Determine overall sheet bounds
    ref_boxes: list[BBox2D] = list(all_bboxes)
    if inner_border is not None:
        ref_boxes.append(inner_border)
    if ref_boxes:
        sx0 = min(b[0] for b in ref_boxes)
        sy0 = min(b[1] for b in ref_boxes)
        sx1 = max(b[2] for b in ref_boxes)
        sy1 = max(b[3] for b in ref_boxes)
    else:
        sx0, sy0, sx1, sy1 = 0.0, 0.0, 420.0, 297.0
    sheet_w = max(100.0, sx1 - sx0)
    sheet_h = max(80.0, sy1 - sy0)
    diag_scale = max(0.75, min(2.2, math.hypot(sheet_w, sheet_h) / 480.0))

    congestion_grid = SpatialHashGrid2D(cell_size=max(12.0, 18.0 * diag_scale))
    for i_b, bb in enumerate(all_bboxes):
        congestion_grid.insert(i_b, bb)
    next_occ_id = len(all_bboxes) + 10

    cloud_count = 0
    callout_count = 0
    txt_h = round(2.6 * diag_scale, 2)
    badge_h = round(5.2 * diag_scale, 2)
    cloud_pad = round(2.4 * diag_scale, 2)

    candidate_dirs = (
        (1.0, 1.0),
        (-1.0, 1.0),
        (1.0, -1.0),
        (-1.0, -1.0),
        (0.0, 1.25),
        (0.0, -1.25),
        (1.35, 0.25),
        (-1.35, 0.25),
        (0.65, 1.55),
        (-0.65, 1.55),
        (0.65, -1.55),
        (-0.65, -1.55),
    )

    for v in violations[:60]:
        vid = str(v["id"])
        vcode = str(v["code"])
        vbox = tuple(float(c) for c in v["bbox_mm"])  # type: ignore[assignment]
        cloud_pts = _make_scalloped_revcloud_points(vbox, pad_mm=cloud_pad, bulge=0.52)
        msp.add_lwpolyline(
            cloud_pts,
            format="xyb",
            close=True,
            dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
        )
        cloud_count += 1
        c_box: BBox2D = (vbox[0] - cloud_pad, vbox[1] - cloud_pad, vbox[2] + cloud_pad, vbox[3] + cloud_pad)
        congestion_grid.insert(next_occ_id, c_box)
        next_occ_id += 1

        badge_text = f"[{vid}] {vcode}"
        badge_w = round(max(26.0 * diag_scale, (_visual_line_width_units(badge_text) + 1.4) * txt_h), 2)
        vcx = 0.5 * (c_box[0] + c_box[2])
        vcy = 0.5 * (c_box[1] + c_box[3])
        half_cw = 0.5 * (c_box[2] - c_box[0])
        half_ch = 0.5 * (c_box[3] - c_box[1])

        best_cand: tuple[float, BBox2D, tuple[float, float], tuple[float, float]] | None = None
        for dist_mul in (1.0, 1.75):
            lead_r = (8.5 * dist_mul) * diag_scale
            for dx_u, dy_u in candidate_dirs:
                anchor_cx = vcx + (half_cw if dx_u >= 0 else -half_cw) * (0.85 if abs(dx_u) > 0.1 else 0.0)
                anchor_cy = vcy + (half_ch if dy_u >= 0 else -half_ch) * (0.85 if abs(dy_u) > 0.1 else 0.0)
                elbow_x = anchor_cx + dx_u * lead_r
                elbow_y = anchor_cy + dy_u * lead_r
                if dx_u >= 0.0:
                    bx0_c, bx1_c = elbow_x, elbow_x + badge_w
                else:
                    bx0_c, bx1_c = elbow_x - badge_w, elbow_x
                by0_c = elbow_y - 0.5 * badge_h
                by1_c = elbow_y + 0.5 * badge_h
                cand_box: BBox2D = (bx0_c, by0_c, bx1_c, by1_c)

                hits = congestion_grid.query(cand_box, pad=0.8)
                ov_area = 0.0
                for hid in hits:
                    ob = congestion_grid._bboxes[hid]
                    ow = min(cand_box[2], ob[2]) - max(cand_box[0], ob[0])
                    oh = min(cand_box[3], ob[3]) - max(cand_box[1], ob[1])
                    if ow > 0.0 and oh > 0.0:
                        ov_area += ow * oh * (4.0 if hid >= len(all_bboxes) + 10 else 1.0)
                out_pen = 0.0
                if bx0_c < sx0 or bx1_c > sx1 or by0_c < sy0 or by1_c > sy1:
                    out_pen = 35.0
                score = ov_area + out_pen + 0.05 * dist_mul
                if best_cand is None or score < best_cand[0]:
                    best_cand = (score, cand_box, (anchor_cx, anchor_cy), (elbow_x, elbow_y))
                    if score <= 0.06:
                        break
            if best_cand is not None and best_cand[0] <= 0.06:
                break

        assert best_cand is not None
        _, b_box, (acx, acy), (elx, ely) = best_cand
        congestion_grid.insert(next_occ_id, b_box)
        next_occ_id += 1

        # Leader line + arrowhead triangle at cloud boundary + badge rectangle + error label
        msp.add_lwpolyline(
            [(acx, acy), (elx, ely)],
            dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
        )
        ldx, ldy = elx - acx, ely - acy
        llen = math.hypot(ldx, ldy)
        if llen > 1e-4:
            ux, uy = ldx / llen, ldy / llen
            arr_l = 2.4 * diag_scale
            arr_w = 0.85 * diag_scale
            msp.add_lwpolyline(
                [
                    (acx, acy),
                    (acx + ux * arr_l - uy * arr_w, acy + uy * arr_l + ux * arr_w),
                    (acx + ux * arr_l + uy * arr_w, acy + uy * arr_l - ux * arr_w),
                ],
                close=True,
                dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
            )
        msp.add_lwpolyline(
            [(b_box[0], b_box[1]), (b_box[2], b_box[1]), (b_box[2], b_box[3]), (b_box[0], b_box[3])],
            close=True,
            dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
        )
        msp.add_text(
            badge_text,
            dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1, "height": txt_h, "style": diag_style},
        ).set_placement((b_box[0] + 1.1 * diag_scale, b_box[1] + 0.24 * badge_h))
        callout_count += 1

    # Summary Diagnostic Legend Table placed cleanly in the right QA margin strip (zero drawing occlusion!)
    leg_x0 = sx1 + 10.0 * diag_scale
    leg_w = 112.0 * diag_scale
    shown_rows = list(violations[:12])
    row_h = 6.0 * diag_scale
    n_table_rows = 4 + max(1, len(shown_rows))
    leg_h = n_table_rows * row_h
    leg_y1 = sy1
    leg_y0 = leg_y1 - leg_h

    msp.add_lwpolyline(
        [(leg_x0, leg_y0), (leg_x0 + leg_w, leg_y0), (leg_x0 + leg_w, leg_y1), (leg_x0, leg_y1)],
        close=True,
        dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
    )
    counts = Counter(str(v["code"]) for v in violations)
    verdict_str = "PASSED (0 DEFECTS)" if not violations else f"FAILED ({len(violations)} VIOLATIONS)"
    header_lines = [
        "QA VISUAL CONTAINMENT REDLINE LEGEND",
        f"Schema: {VISUAL_GATE_SCHEMA} | {verdict_str}",
        f"OVERFLOW={counts.get('BORDER_OVERFLOW', 0)}  TB_INTR={counts.get('TITLEBLOCK_INTRUSION', 0)}",
        f"TXT_OVLP={counts.get('TEXT_OVERLAP', 0)}  SYM_COL={counts.get('SYMBOL_COLLISION', 0)}"
        f"  WIRE={counts.get('TEXT_WIRE_OVERLAP', 0)}",
    ]
    if not shown_rows:
        detail_lines = ["[OK] All containment & overlap gates passed."]
    else:
        detail_lines = [
            f"[{v['id']}] {v['code']} @({v['location_mm'][0]:.1f},{v['location_mm'][1]:.1f})"
            for v in shown_rows
        ]
    all_leg_lines = header_lines + detail_lines
    for r_i, ltxt in enumerate(all_leg_lines):
        ry_line = leg_y1 - (r_i + 1) * row_h
        if r_i < len(all_leg_lines) - 1:
            msp.add_line(
                (leg_x0, ry_line),
                (leg_x0 + leg_w, ry_line),
                dxfattribs={"layer": REDLINE_DIAG_LAYER, "color": 1},
            )
        msp.add_text(
            ltxt,
            dxfattribs={
                "layer": REDLINE_DIAG_LAYER,
                "color": 1,
                "height": round(2.2 * diag_scale, 2),
                "style": diag_style,
            },
        ).set_placement((leg_x0 + 2.0 * diag_scale, ry_line + 0.25 * row_h))

    doc.header["$EXTMIN"] = (min(sx0, leg_x0), min(sy0, leg_y0), 0.0)
    doc.header["$EXTMAX"] = (leg_x0 + leg_w, max(sy1, leg_y1), 0.0)

    out_dxf: Path | None = None
    if emit_redline_dxf_path is not None:
        out_dxf = Path(emit_redline_dxf_path).expanduser().resolve()
        out_dxf.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=out_dxf.parent,
            prefix=f".{out_dxf.stem}-",
            suffix=".dxf",
            delete=False,
        ) as tf:
            tmp_dxf = Path(tf.name)
        try:
            save_dxf(doc, tmp_dxf)
            aud = ezdxf.readfile(tmp_dxf).audit()
            if aud.has_errors:
                raise RuntimeError(f"Redline diagnostic DXF failed ezdxf.audit() with {len(aud.errors)} errors")
            os.replace(tmp_dxf, out_dxf)
        finally:
            tmp_dxf.unlink(missing_ok=True)

    out_png: Path | None = None
    if emit_redline_png_path is not None:
        out_png = Path(emit_redline_png_path).expanduser().resolve()
        full_bounds: BBox2D = (
            min(sx0, leg_x0),
            min(sy0, leg_y0),
            leg_x0 + leg_w,
            max(sy1, leg_y1),
        )
        _render_redline_png(doc, out_png, full_bounds)

    return {
        "emitted": True,
        "layer": REDLINE_DIAG_LAYER,
        "dxf_path": str(out_dxf) if out_dxf is not None else None,
        "png_path": str(out_png) if out_png is not None else None,
        "revision_cloud_count": cloud_count,
        "callout_count": callout_count,
    }


_STRAY_ENG_TEXT_IN_TB_RE = re.compile(
    r"(?:\d+\s*#\s*(?:主变|变压器|出线|进线|母线|馈线|机组|水泵|风机)"
    r"|\b\d+(?:\.\d+)?\s*(?:MVA|kVA)\b.*\b\d+(?:\.\d+)?\s*kV\b"
    r"|\bDN\s*\d+\b.*(?:i\s*=|Z\d?\s*=))",
    re.IGNORECASE,
)
_TB_FIELD_LABEL_PREFIX_RE = re.compile(
    r"^\s*(?:图\s*名|图\s*号|工\s*程|项\s*目|比\s*例|日\s*期|制\s*图|设\s*计|校\s*核|审\s*核|审\s*定|批\s*准|专\s*业|班\s*级|导\s*师|学\s*号|规\s*模|稳态校核|动态工况|title|drawing|scale|date|sheet|rev)\b",
    re.IGNORECASE,
)


_ENGINEERING_LAYER_TOKENS = frozenset(
    {
        "EQUIP",
        "EQUIPMENT",
        "PIPE",
        "PIPING",
        "PROCESS",
        "DUCT",
        "HVAC",
        "WIRE",
        "WIRING",
        "BUS",
        "BUSBAR",
        "CABLE",
        "FEEDER",
        "BREAKER",
        "RELAY",
        "SWITCH",
        "SYMBOL",
        "VALVE",
        "PUMP",
        "MOTOR",
        "INSTRUMENT",
        "INST",
        "STRUCT",
        "STRUCTURE",
        "STEEL",
        "WALL",
        "COLUMN",
        "COL",
        "BEAM",
        "SLAB",
        "FOUNDATION",
        "PIER",
        "GIRDER",
        "REBAR",
        "TANK",
        "MANHOLE",
        "MECHANICAL",
        "MECH",
        "OUTLINE",
        "VISIBLE",
        "HIDDEN",
        "CENTER",
        "HOLES",
        "HOLE",
        "BOLT",
        "FASTENER",
        "PART",
        "GEAR",
        "SHAFT",
        "WELD",
        "TCC",
        "CURVE",
        "FAULT",
    }
)
_ENGINEERING_BLOCK_VETO_TOKENS = (_ENGINEERING_LAYER_TOKENS - {"INST"}) | frozenset(
    {
        "PORTAL",
        "DOOR",
        "WINDOW",
        "SKID",
        "CHASSIS",
        "RACK",
        "SUBRACK",
        "SUBTITLE",
    }
)
_IDENT_SPLIT_RE = re.compile(r"[-_./\s]+")
_STRICT_TITLEBLOCK_NAME_RE = re.compile(
    r"^(?:[A-Z0-9]{1,12}[-_]+)*(?:TITLE[-_]*(?:BLOCK|BLK)|TB[-_]*(?:BLOCK|BLK)|TTLB)"
    r"(?:[-_]+(?:A[0-4]|H|V|GB|ISO|STD|\d{1,3}))*$"
    r"|^(?:[A-Z0-9]{1,8}[-_]*)?(?:标准)?(?:标题栏|图签)(?:[-_]*[A-Z0-9]{1,4})?$",
    re.IGNORECASE,
)
_STRICT_SHEET_FRAME_NAME_RE = re.compile(
    r"^(?:(?:GB|ISO|DIN|ANSI|JIS|CN|STD|ENT|CAD)[-_]+)*"
    r"(?:(?:SHEET|DRAWING|DWG|PAGE|PAPER|OUTER|INNER|A[0-4])[-_]*(?:FRAME|BORDER)"
    r"|(?:FRAME|BORDER)[-_]*(?:A[0-4]|SHEET|DRAWING|DWG)"
    r"|(?:GB|ISO|STD)[-_]*(?:FRAME|BORDER))"
    r"(?:[-_]+(?:A[0-4]|H|V|LANDSCAPE|PORTRAIT|\d{1,3}))*$"
    r"|^(?:[A-Z0-9]{1,8}[-_]*)?(?:标准)?图框(?:[-_]*[A-Z0-9]{1,4})?$",
    re.IGNORECASE,
)
_EMPTY_INT_TUPLE: tuple[int, ...] = ()


def _is_engineering_content_layer(layer_upper: str) -> bool:
    if not layer_upper or layer_upper in (_FRAME_LAYERS | _TITLE_LAYERS | {"0", "TEXT", "DIM"}):
        return False
    if layer_upper in _ENGINEERING_LAYER_TOKENS:
        return True
    return any(tok in _ENGINEERING_LAYER_TOKENS for tok in _IDENT_SPLIT_RE.split(layer_upper) if tok)


def _get_sheet_furniture_xdata_kind(ent: Any) -> str | None:
    """Return `'TITLEBLOCK'`, `'FRAME'`, or `None` from explicit sheet-furniture XDATA."""
    xdata_obj = getattr(ent, "xdata", None)
    if xdata_obj is None:
        return None
    try:
        if ent.has_xdata("CAD_TITLEBLOCK"):
            return "TITLEBLOCK"
        for pack_appid in ("CAD_ENT_PACK", "ENT_PACK"):
            if ent.has_xdata(pack_appid):
                roles = [str(val).strip().upper() for code, val in ent.get_xdata(pack_appid) if code == 1000]
                if any(r in {"STD_SYMBOL", "SYMBOL", "EQUIPMENT", "PART"} for r in roles):
                    return None
                if any(r in {"TITLE_BLOCK", "TITLEBLOCK", "TB_FIELD"} for r in roles):
                    return "TITLEBLOCK"
                if any(r in {"SHEET_FRAME", "BORDER", "FRAME", "COUNTERSIGN_BAR"} for r in roles):
                    return "FRAME"
                if pack_appid == "ENT_PACK" and not roles:
                    return "TITLEBLOCK"
        if hasattr(xdata_obj, "data"):
            for appid in xdata_obj.data.keys():
                au = str(appid).upper()
                if "TITLEBLOCK" in au or "TTLB" in au or "CAD_TITLE" in au:
                    return "TITLEBLOCK"
    except Exception:
        pass
    return None


def _entity_has_titleblock_xdata(ent: Any) -> bool:
    return _get_sheet_furniture_xdata_kind(ent) == "TITLEBLOCK"


def _classify_sheet_furniture_block_name(bname: str) -> str | None:
    """Strictly classify `bname` into `'TITLEBLOCK'`, `'FRAME'`, or `None` (never matching `STEEL_FRAME`, `MOTOR_FRAME`, `SUBTITLE`, etc.)."""
    bu = bname.strip().upper()
    if not bu or bu.startswith("*"):
        return None
    if any(tok in _ENGINEERING_BLOCK_VETO_TOKENS for tok in _IDENT_SPLIT_RE.split(bu) if tok):
        return None
    if _STRICT_TITLEBLOCK_NAME_RE.fullmatch(bu):
        return "TITLEBLOCK"
    if _STRICT_SHEET_FRAME_NAME_RE.fullmatch(bu):
        return "FRAME"
    return None


def _is_verified_sheet_furniture_insert(
    block_name: str,
    layer_upper: str,
    bbox: BBox2D,
    *,
    xdata_kind: str | None,
    inner_border: BBox2D | None,
    titleblock_zone: BBox2D | None,
) -> tuple[bool, bool]:
    """Two-factor sheet-furniture verification returning `(is_sheet_furniture, is_titleblock_insert)`.

    Factor 1 (Layer Veto): Top-level `INSERT`s on engineering layers (`EQUIP`, `PIPE`, `STEEL`, `OUTLINE`, etc.)
      without explicit `CAD_TITLEBLOCK` / `CAD_ENT_PACK` titleblock XDATA are NEVER exempted.
    Factor 2 (Strict Lexical Pattern + Geometric Fit): Even on neutral/frame/title layers (`0`, `FRAME`, `BORDER`, `TITLE`),
      the block name must match strict sheet-frame or titleblock naming patterns AND its world `bbox` must geometrically
      match `titleblock_zone` (as a titleblock) or hug/enclose `inner_border` (as a sheet frame).
    """
    if xdata_kind == "TITLEBLOCK":
        return True, True
    if xdata_kind == "FRAME":
        in_tb = bool(titleblock_zone is not None and _bboxes_overlap(bbox, titleblock_zone))
        return True, in_tb

    if _is_engineering_content_layer(layer_upper):
        return False, False

    lex_kind = _classify_sheet_furniture_block_name(block_name)
    if lex_kind is None:
        return False, False

    bx0, by0, bx1, by1 = bbox
    bw, bh = bx1 - bx0, by1 - by0

    if lex_kind == "TITLEBLOCK":
        if titleblock_zone is None:
            return False, False
        tx0, ty0, tx1, ty1 = titleblock_zone
        tw, th = tx1 - tx0, ty1 - ty0
        tol_x = max(3.5, 0.05 * tw)
        tol_y = max(3.5, 0.06 * th)
        if (
            bx0 >= tx0 - tol_x
            and by0 >= ty0 - tol_y
            and bx1 <= tx1 + tol_x
            and by1 <= ty1 + tol_y
            and bw >= 0.60 * tw
            and bh >= 0.50 * th
        ):
            return True, True
        return False, False

    if lex_kind == "FRAME":
        if inner_border is None:
            return False, False
        fx0, fy0, fx1, fy1 = inner_border
        fw, fh = fx1 - fx0, fy1 - fy0
        if (
            bx0 <= fx0 + 3.5
            and by0 <= fy0 + 3.5
            and bx1 >= fx1 - 3.5
            and by1 >= fy1 - 3.5
            and (fx0 - bx0) <= max(38.0, 0.14 * fw)
            and (fy0 - by0) <= max(28.0, 0.12 * fh)
            and (bx1 - fx1) <= max(28.0, 0.12 * fw)
            and (by1 - fy1) <= max(28.0, 0.12 * fh)
        ):
            return True, True
        return False, False

    return False, False


Affine2D = tuple[float, float, float, float, float, float]


def _compose_affine_2d(m1: Affine2D, m2: Affine2D) -> Affine2D:
    a1, b1, tx1, c1, d1, ty1 = m1
    a2, b2, tx2, c2, d2, ty2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        a1 * tx2 + b1 * ty2 + tx1,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        c1 * tx2 + d1 * ty2 + ty1,
    )


def _insert_planar_affine(ent: Any, doc: Any) -> Affine2D | None:
    """Return 2D affine matrix `(a, b, tx, c, d, ty)` for single planar `INSERT`, or `None` for `MINSERT`/3D OCS."""
    dxf_ns = ent.dxf
    rc = int(getattr(dxf_ns, "row_count", 1) or 1)
    cc = int(getattr(dxf_ns, "column_count", 1) or 1)
    if rc > 1 or cc > 1:
        return None
    try:
        ext = dxf_ns.extrusion
        if abs(float(ext.x)) > 1e-6 or abs(float(ext.y)) > 1e-6 or float(ext.z) < 1.0 - 1e-6:
            return None
    except Exception:
        pass
    sx = float(dxf_ns.get("xscale", 1.0) or 1.0)
    sy = float(dxf_ns.get("yscale", 1.0) or 1.0)
    rot_deg = float(dxf_ns.get("rotation", 0.0) or 0.0)
    ins = dxf_ns.insert
    ix, iy = float(ins.x), float(ins.y)
    if not all(math.isfinite(v) for v in (sx, sy, rot_deg, ix, iy)) or abs(sx) <= 1e-9 or abs(sy) <= 1e-9:
        return None

    bname = str(dxf_ns.get("name", "") or "")
    bx, by = 0.0, 0.0
    try:
        blk_rec = doc.blocks.get(bname)
        if blk_rec is not None and getattr(blk_rec, "block", None) is not None:
            bp = blk_rec.block.dxf.base_point
            bx, by = float(bp.x), float(bp.y)
    except Exception:
        bx, by = 0.0, 0.0

    if abs(rot_deg) <= 1e-9:
        return (sx, 0.0, ix - sx * bx, 0.0, sy, iy - sy * by)

    rad = math.radians(rot_deg)
    cs, sn = math.cos(rad), math.sin(rad)
    a = sx * cs
    b = -sy * sn
    c = sx * sn
    d = sy * cs
    tx = ix - a * bx - b * by
    ty = iy - c * bx - d * by
    return (a, b, tx, c, d, ty)


def _get_geom_item_segments(gitem: dict[str, Any]) -> Sequence[tuple[float, float, float, float]]:
    """Return world segments for `gitem`, lazily materializing compiled planar block templates on demand."""
    segs = gitem.get("segments")
    if segs is not None:
        return segs
    tpl_segs = gitem.get("_tpl_segs")
    aff: Affine2D | None = gitem.get("_aff")
    if not tpl_segs or aff is None:
        return ()
    aa, ab, atx, ac, ad, aty = aff
    if abs(aa - 1.0) <= 1e-9 and abs(ad - 1.0) <= 1e-9 and abs(ab) <= 1e-9 and abs(ac) <= 1e-9:
        mat = [(sx1 + atx, sy1 + aty, sx2 + atx, sy2 + aty) for sx1, sy1, sx2, sy2, _ in tpl_segs]
    else:
        mat = [
            (aa * sx1 + ab * sy1 + atx, ac * sx1 + ad * sy1 + aty, aa * sx2 + ab * sy2 + atx, ac * sx2 + ad * sy2 + aty)
            for sx1, sy1, sx2, sy2, _ in tpl_segs
        ]
    gitem["segments"] = mat
    return mat


def _median_positive(vals: Sequence[float], default: float) -> float:
    clean = sorted(v for v in vals if math.isfinite(v) and v > 1e-6)
    if not clean:
        return default
    mid = len(clean) // 2
    if len(clean) % 2 == 1:
        return clean[mid]
    return 0.5 * (clean[mid - 1] + clean[mid])


def run_visual_containment_gate(
    dxf_path_or_doc: Path | str | Any,
    *,
    inner_border: Sequence[float] | Mapping[str, float] | None = None,
    titleblock_zone: Sequence[float] | Mapping[str, float] | None = None,
    check_text_overlap: bool = True,
    check_symbol_overlap: bool = True,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
    always_emit: bool = False,
    border_tol_mm: float = 0.5,
    titleblock_inset_mm: float = 0.5,
    text_overlap_tol_mm: float = 0.20,
    symbol_overlap_tol_mm: float = 0.15,
) -> dict[str, Any]:
    """Run zero-blind-spot cross-discipline visual containment & collision gate (`visual_gate/v2`, schema `cad-visual-gate-report/v1`)."""
    if isinstance(dxf_path_or_doc, (str, Path)):
        resolved_path: Path | None = Path(dxf_path_or_doc)

        def _safe_load_dxf(p_in: Path) -> Any:
            fsize = p_in.stat().st_size
            if fsize > DEFAULT_MAX_INPUT_BYTES:
                raise DXFBombError(
                    f"DXF safety guard blocked {p_in.name}: file size {fsize} bytes exceeds limit ({DEFAULT_MAX_INPUT_BYTES})"
                )
            inspect_dxf_safety_limits(
                p_in,
                max_entities=DEFAULT_MAX_DXF_ENTITIES,
                max_abs_coord=DEFAULT_MAX_ABS_COORD,
                max_insert_cells=DEFAULT_MAX_INSERT_ARRAY_CELLS,
            )
            return ezdxf.readfile(p_in)

        doc = read_dxf_readonly_cached(resolved_path, _loader=_safe_load_dxf)
        doc_fn = getattr(doc, "filename", None)
        resolved_path = Path(doc_fn) if doc_fn else resolved_path.expanduser().resolve(strict=True)
    else:
        resolved_path = None
        doc = dxf_path_or_doc

    explicit_border = _normalize_box_arg(inner_border, name="inner_border")
    explicit_tb = _normalize_box_arg(titleblock_zone, name="titleblock_zone")

    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        closed_poly_rects: list[tuple[BBox2D, str]] = []
        frame_segs: list[tuple[float, float, float, float]] = []
        title_segs: list[tuple[float, float, float, float]] = []
        divider_segs: list[tuple[float, float, float, float]] = []
        title_frame_seq_records: list[tuple[int, BBox2D, str]] = []
        engineering_seq_indices: list[int] = []

        geom_items: list[dict[str, Any]] = []
        text_items: list[dict[str, Any]] = []
        symbol_items: list[dict[str, Any]] = []
        all_raw_bboxes: list[BBox2D] = []

        # Cache compiled planar block templates (`block_name -> dict | None`) for O(1) instantiation on 900+ block site plans
        block_template_cache: dict[str, dict[str, Any] | None] = {}

        def _compile_block_template(bname: str, depth: int = 0) -> dict[str, Any] | None:
            if depth > 8:
                return {"segs": [], "texts": [], "bbox": None, "has_special_layer_segs": False}
            if bname in block_template_cache:
                return block_template_cache[bname]
            try:
                blk_layout = doc.blocks.get(bname)
            except Exception:
                blk_layout = None
            if blk_layout is None:
                block_template_cache[bname] = None
                return None

            # Guard cyclic block references
            block_template_cache[bname] = None
            loc_segs: list[tuple[float, float, float, float, str | None]] = []
            loc_texts: list[dict[str, Any]] = []
            xs_l: list[float] = []
            ys_l: list[float] = []
            has_special_segs = False

            for be in blk_layout:
                if not getattr(be, "is_alive", True):
                    continue
                bdt = be.dxftype()
                bl_raw = str(be.dxf.get("layer", "0") or "0").strip()
                blu = bl_raw.upper()
                if blu in _IGNORED_LAYERS:
                    continue
                inh_layer: str | None = None if bl_raw == "0" else bl_raw

                if bdt == "INSERT":
                    if depth >= 8:
                        continue
                    child_aff = _insert_planar_affine(be, doc)
                    sub_bname = str(be.dxf.get("name", "") or "")
                    if child_aff is None:
                        # MINSERT or 3D OCS inside block definition -> use virtual_entities fallback for this block
                        block_template_cache[bname] = None
                        return None
                    # Also bail to virtual fallback if nested INSERT carries instance ATTRIBs
                    if getattr(be, "attribs", ()):
                        block_template_cache[bname] = None
                        return None
                    sub_tpl = _compile_block_template(sub_bname, depth + 1)
                    if sub_tpl is None:
                        block_template_cache[bname] = None
                        return None
                    ca, cb, ctx, cc, cd, cty = child_aff
                    sub_is_tb = blu in _TITLE_LAYERS or (
                        not _is_engineering_content_layer(blu)
                        and _classify_sheet_furniture_block_name(sub_bname) == "TITLEBLOCK"
                    )
                    for sx1, sy1, sx2, sy2, sl_opt in sub_tpl["segs"]:
                        eff_sl = sl_opt if sl_opt is not None else inh_layer
                        if eff_sl is not None and eff_sl.upper() in _TABLE_DIVIDER_LAYERS:
                            has_special_segs = True
                        nx1 = ca * sx1 + cb * sy1 + ctx
                        ny1 = cc * sx1 + cd * sy1 + cty
                        nx2 = ca * sx2 + cb * sy2 + ctx
                        ny2 = cc * sx2 + cd * sy2 + cty
                        loc_segs.append((nx1, ny1, nx2, ny2, eff_sl))
                        xs_l.extend((nx1, nx2))
                        ys_l.extend((ny1, ny2))
                    for stxt in sub_tpl["texts"]:
                        eff_tl = stxt["layer_opt"] if stxt["layer_opt"] is not None else inh_layer
                        raw_c = [(ca * px + cb * py + ctx, cc * px + cd * py + cty) for px, py in stxt["raw_corners"]]
                        inn_c = [(ca * px + cb * py + ctx, cc * px + cd * py + cty) for px, py in stxt["corners"]]
                        scale_h = math.hypot(cc, cd)
                        rot_add = math.degrees(math.atan2(cc, ca))
                        loc_texts.append(
                            {
                                "dxftype": stxt["dxftype"],
                                "layer_opt": eff_tl,
                                "text": stxt["text"],
                                "height": stxt["height"] * scale_h,
                                "rotation_deg": stxt["rotation_deg"] + rot_add,
                                "raw_corners": raw_c,
                                "corners": inn_c,
                                "is_tb": stxt["is_tb"] or sub_is_tb,
                                "has_tb_xdata": stxt["has_tb_xdata"],
                            }
                        )
                        for px, py in raw_c:
                            xs_l.append(px)
                            ys_l.append(py)
                    continue

                if bdt == "DIMENSION":
                    block_template_cache[bname] = None
                    return None

                if bdt in {"TEXT", "MTEXT", "ATTRIB"}:
                    t_loc = _compute_text_oriented_box(be)
                    if t_loc is not None:
                        bx0, by0, bx1, by1 = t_loc["bbox"]
                        raw_c_est = list(t_loc.get("raw_corners") or [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)])
                        loc_texts.append(
                            {
                                "dxftype": bdt,
                                "layer_opt": inh_layer,
                                "text": t_loc["text"],
                                "height": t_loc["height"],
                                "rotation_deg": t_loc["rotation_deg"],
                                "raw_corners": raw_c_est,
                                "corners": t_loc["corners"],
                                "is_tb": blu in _TITLE_LAYERS,
                                "has_tb_xdata": _entity_has_titleblock_xdata(be),
                            }
                        )
                        xs_l.extend((bx0, bx1))
                        ys_l.extend((by0, by1))
                    continue

                # Curves under non-uniform scaling inside nested blocks work accurately because we flatten segments in local space!
                b_segs, b_bb = _extract_geom_segments_and_bbox(be)
                if inh_layer is not None and blu in _TABLE_DIVIDER_LAYERS and b_segs:
                    has_special_segs = True
                for sx1, sy1, sx2, sy2 in b_segs:
                    loc_segs.append((sx1, sy1, sx2, sy2, inh_layer))
                if b_bb is not None:
                    xs_l.extend((b_bb[0], b_bb[2]))
                    ys_l.extend((b_bb[1], b_bb[3]))

            tpl_bb: BBox2D | None = (min(xs_l), min(ys_l), max(xs_l), max(ys_l)) if (xs_l and ys_l) else None
            compiled = {
                "segs": loc_segs,
                "texts": loc_texts,
                "bbox": tpl_bb,
                "has_special_layer_segs": has_special_segs,
            }
            block_template_cache[bname] = compiled
            return compiled

        def _expand_virtual_insert_recursive(
            ins_ent: Any,
            *,
            parent_layer: str,
            parent_is_tb_blk: bool,
            parent_has_tb_xdata: bool,
            occ_prefix: str,
            root_handle: str,
            seq_idx: int,
            depth: int,
            v_counter: list[int],
            sub_segs_out: list[tuple[float, float, float, float]],
            sub_xs_out: list[float],
            sub_ys_out: list[float],
            text_indices_out: list[int],
        ) -> None:
            if depth > 8 or v_counter[0] > 50000:
                return
            rc_v = max(1, int(getattr(ins_ent.dxf, "row_count", 1) or 1))
            cc_v = max(1, int(getattr(ins_ent.dxf, "column_count", 1) or 1))
            if rc_v > 1 or cc_v > 1:
                if rc_v * cc_v > DEFAULT_MAX_INSERT_ARRAY_CELLS:
                    raise DXFBombError(
                        f"DXF safety guard blocked MINSERT array ({cc_v}x{rc_v}={rc_v * cc_v}) exceeding {DEFAULT_MAX_INSERT_ARRAY_CELLS}"
                    )
                for m_idx, cell_ins in enumerate(ins_ent.multi_insert()):
                    if v_counter[0] > 50000:
                        break
                    _expand_virtual_insert_recursive(
                        cell_ins,
                        parent_layer=parent_layer,
                        parent_is_tb_blk=parent_is_tb_blk,
                        parent_has_tb_xdata=parent_has_tb_xdata,
                        occ_prefix=f"{occ_prefix}#m{m_idx}",
                        root_handle=root_handle,
                        seq_idx=seq_idx,
                        depth=depth + 1,
                        v_counter=v_counter,
                        sub_segs_out=sub_segs_out,
                        sub_xs_out=sub_xs_out,
                        sub_ys_out=sub_ys_out,
                        text_indices_out=text_indices_out,
                    )
                return

            for att in getattr(ins_ent, "attribs", ()):
                att_l = str(att.dxf.get("layer", "0") or "0").strip()
                eff_al = parent_layer if att_l == "0" else att_l
                alu = eff_al.upper()
                if alu in _IGNORED_LAYERS:
                    continue
                atinfo = _compute_text_oriented_box(att)
                if atinfo is not None:
                    v_counter[0] += 1
                    all_raw_bboxes.append(atinfo["bbox"])
                    sub_xs_out.extend((atinfo["bbox"][0], atinfo["bbox"][2]))
                    sub_ys_out.extend((atinfo["bbox"][1], atinfo["bbox"][3]))
                    text_indices_out.append(len(text_items))
                    text_items.append(
                        {
                            "item_id": f"{occ_prefix}:V{v_counter[0]}",
                            "handle": root_handle,
                            "seq_idx": seq_idx,
                            "layer": eff_al,
                            "layer_upper": alu,
                            "dxftype": "ATTRIB",
                            "from_titleblock_insert": parent_is_tb_blk or (alu in _TITLE_LAYERS),
                            "from_sheet_frame_insert": False,
                            "has_tb_xdata": parent_has_tb_xdata or _entity_has_titleblock_xdata(att),
                            **atinfo,
                        }
                    )
            try:
                v_ents = list(ins_ent.virtual_entities())
            except Exception:
                v_ents = []
            for ve in v_ents:
                if v_counter[0] > 50000:
                    break
                vdt = ve.dxftype()
                vl_raw = str(ve.dxf.get("layer", "0") or "0").strip()
                eff_vl = parent_layer if vl_raw == "0" else vl_raw
                vlu = eff_vl.upper()
                if vlu in _IGNORED_LAYERS:
                    continue
                if vdt == "INSERT":
                    vbname = str(ve.dxf.get("name", "") or "")
                    child_tb = parent_is_tb_blk or (
                        not _is_engineering_content_layer(vlu)
                        and _classify_sheet_furniture_block_name(vbname) == "TITLEBLOCK"
                    )
                    child_xd = parent_has_tb_xdata or _entity_has_titleblock_xdata(ve)
                    _expand_virtual_insert_recursive(
                        ve,
                        parent_layer=eff_vl,
                        parent_is_tb_blk=child_tb,
                        parent_has_tb_xdata=child_xd,
                        occ_prefix=occ_prefix,
                        root_handle=root_handle,
                        seq_idx=seq_idx,
                        depth=depth + 1,
                        v_counter=v_counter,
                        sub_segs_out=sub_segs_out,
                        sub_xs_out=sub_xs_out,
                        sub_ys_out=sub_ys_out,
                        text_indices_out=text_indices_out,
                    )
                elif vdt == "DIMENSION" and depth < 8:
                    try:
                        dv_sub = list(ve.virtual_entities())
                    except Exception:
                        dv_sub = []
                    for dve in dv_sub:
                        dv_dt = dve.dxftype()
                        if dv_dt in {"TEXT", "MTEXT", "ATTRIB"}:
                            dtinfo = _compute_text_oriented_box(dve)
                            if dtinfo is not None:
                                v_counter[0] += 1
                                all_raw_bboxes.append(dtinfo["bbox"])
                                sub_xs_out.extend((dtinfo["bbox"][0], dtinfo["bbox"][2]))
                                sub_ys_out.extend((dtinfo["bbox"][1], dtinfo["bbox"][3]))
                                text_indices_out.append(len(text_items))
                                text_items.append(
                                    {
                                        "item_id": f"{occ_prefix}:V{v_counter[0]}",
                                        "handle": root_handle,
                                        "seq_idx": seq_idx,
                                        "layer": eff_vl,
                                        "layer_upper": vlu,
                                        "dxftype": "DIMENSION_TEXT",
                                        "from_titleblock_insert": parent_is_tb_blk,
                                        "from_sheet_frame_insert": False,
                                        "has_tb_xdata": parent_has_tb_xdata,
                                        **dtinfo,
                                    }
                                )
                        else:
                            ds_v, dbb_v = _extract_geom_segments_and_bbox(dve)
                            sub_segs_out.extend(ds_v)
                            if dbb_v is not None:
                                sub_xs_out.extend((dbb_v[0], dbb_v[2]))
                                sub_ys_out.extend((dbb_v[1], dbb_v[3]))
                elif vdt in {"TEXT", "MTEXT", "ATTRIB"}:
                    vtinfo = _compute_text_oriented_box(ve)
                    if vtinfo is not None:
                        v_counter[0] += 1
                        all_raw_bboxes.append(vtinfo["bbox"])
                        sub_xs_out.extend((vtinfo["bbox"][0], vtinfo["bbox"][2]))
                        sub_ys_out.extend((vtinfo["bbox"][1], vtinfo["bbox"][3]))
                        text_indices_out.append(len(text_items))
                        text_items.append(
                            {
                                "item_id": f"{occ_prefix}:V{v_counter[0]}",
                                "handle": root_handle,
                                "seq_idx": seq_idx,
                                "layer": eff_vl,
                                "layer_upper": vlu,
                                "dxftype": vdt,
                                "from_titleblock_insert": parent_is_tb_blk or (vlu in _TITLE_LAYERS),
                                "from_sheet_frame_insert": False,
                                "has_tb_xdata": parent_has_tb_xdata or _entity_has_titleblock_xdata(ve),
                                **vtinfo,
                            }
                        )
                else:
                    v_counter[0] += 1
                    v_segs, v_bb = _extract_geom_segments_and_bbox(ve)
                    sub_segs_out.extend(v_segs)
                    if v_bb is not None:
                        sub_xs_out.extend((v_bb[0], v_bb[2]))
                        sub_ys_out.extend((v_bb[1], v_bb[3]))
                    if vlu in _TABLE_DIVIDER_LAYERS:
                        divider_segs.extend(v_segs)
                    if vlu in _FRAME_LAYERS:
                        frame_segs.extend(v_segs)
                    if vlu in _TITLE_LAYERS:
                        title_segs.extend(v_segs)

        for seq_idx, ent in enumerate(doc.modelspace()):
            if not getattr(ent, "is_alive", True):
                continue
            dxf_ns = ent.dxf
            raw_layer = str(dxf_ns.get("layer", "0") or "0").strip()
            lu = raw_layer.upper()
            if lu in _IGNORED_LAYERS:
                continue
            handle = str(dxf_ns.get("handle", "") or "").upper() or f"SEQ{seq_idx}"
            dtype = ent.dxftype()
            ent_xd_kind = _get_sheet_furniture_xdata_kind(ent)
            ent_has_tb_xd = ent_xd_kind == "TITLEBLOCK"

            if dtype in {"TEXT", "MTEXT", "ATTRIB"}:
                tinfo = _compute_text_oriented_box(ent)
                if tinfo is not None:
                    all_raw_bboxes.append(tinfo["bbox"])
                    if lu in (_TITLE_LAYERS | _FRAME_LAYERS) or ent_xd_kind is not None:
                        title_frame_seq_records.append((seq_idx, tinfo["bbox"], lu))
                    text_items.append(
                        {
                            "item_id": f"{handle}:0",
                            "handle": handle,
                            "seq_idx": seq_idx,
                            "layer": raw_layer,
                            "layer_upper": lu,
                            "dxftype": dtype,
                            "from_titleblock_insert": False,
                            "from_sheet_frame_insert": ent_xd_kind == "FRAME",
                            "has_tb_xdata": ent_has_tb_xd,
                            **tinfo,
                        }
                    )
                continue

            if dtype == "INSERT":
                bname = str(dxf_ns.get("name", "") or "")
                rc_top = max(1, int(getattr(dxf_ns, "row_count", 1) or 1))
                cc_top = max(1, int(getattr(dxf_ns, "column_count", 1) or 1))
                if rc_top * cc_top > DEFAULT_MAX_INSERT_ARRAY_CELLS:
                    raise DXFBombError(
                        f"DXF safety guard blocked MINSERT array ({cc_top}x{rc_top}={rc_top * cc_top}) exceeding {DEFAULT_MAX_INSERT_ARRAY_CELLS}"
                    )
                is_minsert = rc_top > 1 or cc_top > 1
                if is_minsert:
                    ins_cells: Sequence[tuple[str, Any]] = [
                        (f"{handle}#m{m_idx}", m_ent) for m_idx, m_ent in enumerate(ent.multi_insert())
                    ]
                else:
                    ins_cells = ((handle, ent),)

                lex_cand_kind = (
                    None
                    if _is_engineering_content_layer(lu)
                    else _classify_sheet_furniture_block_name(bname)
                )
                cand_frame_feed = (ent_xd_kind == "FRAME") or (lex_cand_kind == "FRAME" and not is_minsert)
                tpl_shared = _compile_block_template(bname, 0)

                for occ_id, cell_ent in ins_cells:
                    aff = _insert_planar_affine(cell_ent, doc)
                    tpl = tpl_shared if aff is not None else None

                    if aff is not None and tpl is not None:
                        aa, ab, atx, ac, ad, aty = aff
                        is_pure_trans = (
                            abs(aa - 1.0) <= 1e-9
                            and abs(ad - 1.0) <= 1e-9
                            and abs(ab) <= 1e-9
                            and abs(ac) <= 1e-9
                        )
                        cell_attribs = getattr(cell_ent, "attribs", ())
                        need_eager_segs = (
                            lu in _TABLE_DIVIDER_LAYERS
                            or tpl["has_special_layer_segs"]
                            or cand_frame_feed
                            or not is_pure_trans
                        )

                        # Zero-allocation fast path for pure-translation engineering blocks without ATTRIBs/TEXTs
                        if is_pure_trans and not need_eager_segs and not cell_attribs and not tpl["texts"]:
                            tpl_bb_fast = tpl["bbox"]
                            if tpl_bb_fast is not None:
                                lb0, lb1, lb2, lb3 = tpl_bb_fast
                                ins_bb_fast: BBox2D = (lb0 + atx, lb1 + aty, lb2 + atx, lb3 + aty)
                                all_raw_bboxes.append(ins_bb_fast)
                                symbol_items.append(
                                    {
                                        "occ_id": occ_id,
                                        "handle": handle,
                                        "seq_idx": seq_idx,
                                        "layer": raw_layer,
                                        "layer_upper": lu,
                                        "dxftype": "INSERT",
                                        "block_name": bname,
                                        "xdata_kind": ent_xd_kind,
                                        "is_minsert": is_minsert,
                                        "bbox": ins_bb_fast,
                                        "segments": None,
                                        "_tpl_segs": tpl["segs"],
                                        "_aff": aff,
                                        "text_indices": _EMPTY_INT_TUPLE,
                                    }
                                )
                            continue

                        sub_segs: list[tuple[float, float, float, float]] | None = [] if need_eager_segs else None
                        sub_xs: list[float] = []
                        sub_ys: list[float] = []
                        cell_txt_indices: list[int] = []
                        v_idx = 0

                        for att in cell_attribs:
                            att_l = str(att.dxf.get("layer", "0") or "0").strip()
                            eff_al = raw_layer if att_l == "0" else att_l
                            alu = eff_al.upper()
                            if alu in _IGNORED_LAYERS:
                                continue
                            atinfo = _compute_text_oriented_box(att)
                            if atinfo is not None:
                                v_idx += 1
                                all_raw_bboxes.append(atinfo["bbox"])
                                sub_xs.extend((atinfo["bbox"][0], atinfo["bbox"][2]))
                                sub_ys.extend((atinfo["bbox"][1], atinfo["bbox"][3]))
                                cell_txt_indices.append(len(text_items))
                                text_items.append(
                                    {
                                        "item_id": f"{occ_id}:A{v_idx}",
                                        "handle": handle,
                                        "seq_idx": seq_idx,
                                        "layer": eff_al,
                                        "layer_upper": alu,
                                        "dxftype": "ATTRIB",
                                        "from_titleblock_insert": alu in _TITLE_LAYERS,
                                        "from_sheet_frame_insert": False,
                                        "has_tb_xdata": ent_has_tb_xd or _entity_has_titleblock_xdata(att),
                                        **atinfo,
                                    }
                                )

                        if is_pure_trans:
                            if sub_segs is not None:
                                for sx1, sy1, sx2, sy2, sl_opt in tpl["segs"]:
                                    eff_l_s = raw_layer if sl_opt is None else sl_opt
                                    elu_s = eff_l_s.upper()
                                    ws = (sx1 + atx, sy1 + aty, sx2 + atx, sy2 + aty)
                                    sub_segs.append(ws)
                                    if elu_s in _TABLE_DIVIDER_LAYERS or cand_frame_feed:
                                        divider_segs.append(ws)
                                    if elu_s in _FRAME_LAYERS or (cand_frame_feed and elu_s == "0"):
                                        frame_segs.append(ws)
                                    if elu_s in _TITLE_LAYERS:
                                        title_segs.append(ws)
                            if tpl["bbox"] is not None:
                                lb0, lb1, lb2, lb3 = tpl["bbox"]
                                sub_xs.extend((lb0 + atx, lb2 + atx))
                                sub_ys.extend((lb1 + aty, lb3 + aty))
                        else:
                            assert sub_segs is not None
                            for sx1, sy1, sx2, sy2, sl_opt in tpl["segs"]:
                                eff_l_s = raw_layer if sl_opt is None else sl_opt
                                elu_s = eff_l_s.upper()
                                wx1 = aa * sx1 + ab * sy1 + atx
                                wy1 = ac * sx1 + ad * sy1 + aty
                                wx2 = aa * sx2 + ab * sy2 + atx
                                wy2 = ac * sx2 + ad * sy2 + aty
                                ws = (wx1, wy1, wx2, wy2)
                                sub_segs.append(ws)
                                sub_xs.extend((wx1, wx2))
                                sub_ys.extend((wy1, wy2))
                                if elu_s in _TABLE_DIVIDER_LAYERS or cand_frame_feed:
                                    divider_segs.append(ws)
                                if elu_s in _FRAME_LAYERS or (cand_frame_feed and elu_s == "0"):
                                    frame_segs.append(ws)
                                if elu_s in _TITLE_LAYERS:
                                    title_segs.append(ws)

                        sc_h = 1.0 if is_pure_trans else math.hypot(ac, ad)
                        rot_off = 0.0 if is_pure_trans else math.degrees(math.atan2(ac, aa))
                        for ltxt in tpl["texts"]:
                            eff_tl = raw_layer if ltxt["layer_opt"] is None else ltxt["layer_opt"]
                            tlu_i = eff_tl.upper()
                            if tlu_i in _IGNORED_LAYERS:
                                continue
                            v_idx += 1
                            if is_pure_trans:
                                w_raw_c = [(px + atx, py + aty) for px, py in ltxt["raw_corners"]]
                                w_inn_c = [(px + atx, py + aty) for px, py in ltxt["corners"]]
                            else:
                                w_raw_c = [(aa * px + ab * py + atx, ac * px + ad * py + aty) for px, py in ltxt["raw_corners"]]
                                w_inn_c = [(aa * px + ab * py + atx, ac * px + ad * py + aty) for px, py in ltxt["corners"]]
                            rxs = [p[0] for p in w_raw_c]
                            rys = [p[1] for p in w_raw_c]
                            ixs = [p[0] for p in w_inn_c]
                            iys = [p[1] for p in w_inn_c]
                            w_bb: BBox2D = (min(rxs), min(rys), max(rxs), max(rys))
                            w_obb: BBox2D = (min(ixs), min(iys), max(ixs), max(iys))
                            all_raw_bboxes.append(w_bb)
                            sub_xs.extend((w_bb[0], w_bb[2]))
                            sub_ys.extend((w_bb[1], w_bb[3]))
                            cell_txt_indices.append(len(text_items))
                            text_items.append(
                                {
                                    "item_id": f"{occ_id}:T{v_idx}",
                                    "handle": handle,
                                    "seq_idx": seq_idx,
                                    "layer": eff_tl,
                                    "layer_upper": tlu_i,
                                    "dxftype": ltxt["dxftype"],
                                    "from_titleblock_insert": ltxt["is_tb"] or (tlu_i in _TITLE_LAYERS),
                                    "from_sheet_frame_insert": False,
                                    "has_tb_xdata": ent_has_tb_xd or ltxt["has_tb_xdata"],
                                    "text": ltxt["text"],
                                    "height": max(1e-4, ltxt["height"] * sc_h),
                                    "rotation_deg": ltxt["rotation_deg"] + rot_off,
                                    "bbox": w_bb,
                                    "overlap_bbox": w_obb,
                                    "corners": w_inn_c,
                                }
                            )

                        if sub_xs and sub_ys:
                            ins_bb: BBox2D = (min(sub_xs), min(sub_ys), max(sub_xs), max(sub_ys))
                            all_raw_bboxes.append(ins_bb)
                            symbol_items.append(
                                {
                                    "occ_id": occ_id,
                                    "handle": handle,
                                    "seq_idx": seq_idx,
                                    "layer": raw_layer,
                                    "layer_upper": lu,
                                    "dxftype": "INSERT",
                                    "block_name": bname,
                                    "xdata_kind": ent_xd_kind,
                                    "is_minsert": is_minsert,
                                    "bbox": ins_bb,
                                    "segments": sub_segs,
                                    "_tpl_segs": tpl["segs"] if sub_segs is None else None,
                                    "_aff": aff if sub_segs is None else None,
                                    "text_indices": tuple(cell_txt_indices) if cell_txt_indices else _EMPTY_INT_TUPLE,
                                }
                            )
                    else:
                        sub_segs_v: list[tuple[float, float, float, float]] = []
                        sub_xs_v: list[float] = []
                        sub_ys_v: list[float] = []
                        cell_txt_v: list[int] = []
                        _expand_virtual_insert_recursive(
                            cell_ent,
                            parent_layer=raw_layer,
                            parent_is_tb_blk=False,
                            parent_has_tb_xdata=ent_has_tb_xd,
                            occ_prefix=occ_id,
                            root_handle=handle,
                            seq_idx=seq_idx,
                            depth=0,
                            v_counter=[0],
                            sub_segs_out=sub_segs_v,
                            sub_xs_out=sub_xs_v,
                            sub_ys_out=sub_ys_v,
                            text_indices_out=cell_txt_v,
                        )
                        if cand_frame_feed and lu == "0" and sub_segs_v:
                            frame_segs.extend(sub_segs_v)
                            divider_segs.extend(sub_segs_v)
                        if sub_xs_v and sub_ys_v:
                            ins_bb_v: BBox2D = (min(sub_xs_v), min(sub_ys_v), max(sub_xs_v), max(sub_ys_v))
                            all_raw_bboxes.append(ins_bb_v)
                            symbol_items.append(
                                {
                                    "occ_id": occ_id,
                                    "handle": handle,
                                    "seq_idx": seq_idx,
                                    "layer": raw_layer,
                                    "layer_upper": lu,
                                    "dxftype": "INSERT",
                                    "block_name": bname,
                                    "xdata_kind": ent_xd_kind,
                                    "is_minsert": is_minsert,
                                    "bbox": ins_bb_v,
                                    "segments": sub_segs_v,
                                    "text_indices": tuple(cell_txt_v) if cell_txt_v else _EMPTY_INT_TUPLE,
                                }
                            )
                continue

            if dtype == "DIMENSION":
                dim_segs: list[tuple[float, float, float, float]] = []
                dim_xs: list[float] = []
                dim_ys: list[float] = []
                try:
                    dv_ents = list(ent.virtual_entities())
                except Exception:
                    dv_ents = []
                d_sub_idx = 0
                for dve in dv_ents:
                    dvdt = dve.dxftype()
                    if dvdt in {"TEXT", "MTEXT"}:
                        dtinfo = _compute_text_oriented_box(dve)
                        if dtinfo is not None:
                            d_sub_idx += 1
                            all_raw_bboxes.append(dtinfo["bbox"])
                            text_items.append(
                                {
                                    "item_id": f"{handle}:D{d_sub_idx}",
                                    "handle": handle,
                                    "seq_idx": seq_idx,
                                    "layer": raw_layer,
                                    "layer_upper": lu,
                                    "dxftype": "DIMENSION_TEXT",
                                    "from_titleblock_insert": False,
                                    "from_sheet_frame_insert": False,
                                    "has_tb_xdata": ent_has_tb_xd,
                                    **dtinfo,
                                }
                            )
                    else:
                        ds, dbb = _extract_geom_segments_and_bbox(dve)
                        dim_segs.extend(ds)
                        if dbb is not None:
                            dim_xs.extend((dbb[0], dbb[2]))
                            dim_ys.extend((dbb[1], dbb[3]))
                if dim_xs and dim_ys:
                    dbb_all: BBox2D = (min(dim_xs), min(dim_ys), max(dim_xs), max(dim_ys))
                    all_raw_bboxes.append(dbb_all)
                    engineering_seq_indices.append(seq_idx)
                    geom_items.append(
                        {
                            "handle": handle,
                            "layer": raw_layer,
                            "layer_upper": lu,
                            "dxftype": "DIMENSION",
                            "bbox": dbb_all,
                            "segments": dim_segs,
                        }
                    )
                continue

            segs, gbb = _extract_geom_segments_and_bbox(ent)
            if gbb is None:
                continue
            all_raw_bboxes.append(gbb)
            if lu in _TABLE_DIVIDER_LAYERS or ent_xd_kind == "FRAME":
                divider_segs.extend(segs)
            if lu in _FRAME_LAYERS or ent_xd_kind == "FRAME":
                frame_segs.extend(segs)
                title_frame_seq_records.append((seq_idx, gbb, lu))
            if lu in _TITLE_LAYERS or ent_xd_kind == "TITLEBLOCK":
                title_segs.extend(segs)
                title_frame_seq_records.append((seq_idx, gbb, lu))
            if dtype in {"LWPOLYLINE", "POLYLINE"}:
                is_closed = bool(getattr(ent, "closed", False) or getattr(ent, "is_closed", False))
                if not is_closed and len(segs) >= 4:
                    is_closed = math.hypot(segs[0][0] - segs[-1][2], segs[0][1] - segs[-1][3]) <= 0.25
                if is_closed and len(segs) >= 4:
                    axis_aligned = all(abs(s[1] - s[3]) <= 0.30 or abs(s[0] - s[2]) <= 0.30 for s in segs)
                    if axis_aligned:
                        closed_poly_rects.append((gbb, lu))

            if lu not in (_FRAME_LAYERS | _TITLE_LAYERS) and ent_xd_kind is None:
                if lu not in (_TABLE_DIVIDER_LAYERS | {"TEXT", "0", "DIM", "ELEV_MARK", "GROUND"}):
                    engineering_seq_indices.append(seq_idx)
                geom_items.append(
                    {
                        "handle": handle,
                        "layer": raw_layer,
                        "layer_upper": lu,
                        "dxftype": dtype,
                        "bbox": gbb,
                        "segments": segs,
                    }
                )

        det_border, det_tb, _ = _detect_inner_border_and_titleblock(
            closed_poly_rects,
            frame_segs,
            title_segs,
            symbol_items,
            explicit_inner_border=explicit_border,
            explicit_titleblock=explicit_tb,
        )

        # Two-factor verification of all expanded INSERT / MINSERT occurrences now that `det_border` & `det_tb` are resolved
        for ins_rec in symbol_items:
            if ins_rec["is_minsert"] and ins_rec["xdata_kind"] is None:
                is_furn, is_tb_furn = False, False
            else:
                is_furn, is_tb_furn = _is_verified_sheet_furniture_insert(
                    ins_rec["block_name"],
                    ins_rec["layer_upper"],
                    ins_rec["bbox"],
                    xdata_kind=ins_rec["xdata_kind"],
                    inner_border=det_border,
                    titleblock_zone=det_tb,
                )
            ins_rec["is_verified_sheet_furniture"] = is_furn
            if is_furn:
                title_frame_seq_records.append((ins_rec["seq_idx"], ins_rec["bbox"], ins_rec["layer_upper"]))
                is_frame_kind = (
                    ins_rec["xdata_kind"] == "FRAME"
                    or _classify_sheet_furniture_block_name(ins_rec["block_name"]) == "FRAME"
                )
                for t_idx in ins_rec["text_indices"]:
                    if is_tb_furn:
                        text_items[t_idx]["from_titleblock_insert"] = True
                    if is_frame_kind:
                        text_items[t_idx]["from_sheet_frame_insert"] = True
                # If verified titleblock/frame INSERT had segments on neutral layer, register internal dividers
                if is_tb_furn and det_tb is not None:
                    for s_f in _get_geom_item_segments(ins_rec):
                        title_segs.append(s_f)
                        divider_segs.append(s_f)
            else:
                engineering_seq_indices.append(ins_rec["seq_idx"])
                geom_items.append(ins_rec)

        # Adaptive spatial-hash cell sizing (Perf-6): scale dynamically with sheet span & median entity sizes
        # so 60m x 60m (`60,000 mm`) site drawings never dump 900+ blocks into `SpatialHashGrid2D._oversized`!
        if det_border is not None:
            min_sheet_span = max(20.0, min(det_border[2] - det_border[0], det_border[3] - det_border[1]))
        elif all_raw_bboxes:
            min_sheet_span = max(
                20.0,
                min(
                    max(b[2] for b in all_raw_bboxes) - min(b[0] for b in all_raw_bboxes),
                    max(b[3] for b in all_raw_bboxes) - min(b[1] for b in all_raw_bboxes),
                ),
            )
        else:
            min_sheet_span = 297.0

        sample_step_g = max(1, len(geom_items) // 64)
        med_geom_span = _median_positive(
            [max(g["bbox"][2] - g["bbox"][0], g["bbox"][3] - g["bbox"][1]) for g in geom_items[::sample_step_g]],
            18.0,
        )
        cell_size = max(10.0, med_geom_span * 1.25, min_sheet_span / 48.0)

        violations: list[dict[str, Any]] = []

        def _add_violation(
            code: str,
            *,
            layer: str,
            handles: Sequence[str],
            bbox: BBox2D,
            detail: str,
        ) -> None:
            vid = f"V{len(violations) + 1:02d}"
            cx = round(0.5 * (bbox[0] + bbox[2]), 3)
            cy = round(0.5 * (bbox[1] + bbox[3]), 3)
            uniq_handles = list(dict.fromkeys(h for h in handles if h))
            violations.append(
                {
                    "id": vid,
                    "code": code,
                    "severity": "error",
                    "layer": layer,
                    "handles": uniq_handles,
                    "bbox_mm": [round(v, 3) for v in bbox],
                    "location_mm": [cx, cy],
                    "detail": detail,
                }
            )

        # 1. BORDER_OVERFLOW (geometry + non-frame text extending outside `det_border`)
        if det_border is not None:
            fx0, fy0, fx1, fy1 = det_border
            for gitem in geom_items:
                bx0, by0, bx1, by1 = gitem["bbox"]
                if (
                    bx0 < fx0 - border_tol_mm
                    or bx1 > fx1 + border_tol_mm
                    or by0 < fy0 - border_tol_mm
                    or by1 > fy1 + border_tol_mm
                ):
                    _add_violation(
                        "BORDER_OVERFLOW",
                        layer=gitem["layer"],
                        handles=[gitem["handle"]],
                        bbox=(bx0, by0, bx1, by1),
                        detail=(
                            f"{gitem['dxftype']} on layer '{gitem['layer']}' bbox "
                            f"[{bx0:.2f},{by0:.2f},{bx1:.2f},{by1:.2f}] overflows inner border "
                            f"[{fx0:.2f},{fy0:.2f},{fx1:.2f},{fy1:.2f}]"
                        ),
                    )
            for titem in text_items:
                if titem["layer_upper"] in _FRAME_LAYERS or titem.get("from_sheet_frame_insert"):
                    continue
                bx0, by0, bx1, by1 = titem["bbox"]
                eff_tol = max(border_tol_mm, 0.12 * float(titem["height"]))
                if (
                    bx0 < fx0 - eff_tol
                    or bx1 > fx1 + eff_tol
                    or by0 < fy0 - eff_tol
                    or by1 > fy1 + eff_tol
                ):
                    _add_violation(
                        "BORDER_OVERFLOW",
                        layer=titem["layer"],
                        handles=[titem["handle"]],
                        bbox=(bx0, by0, bx1, by1),
                        detail=(
                            f"{titem['dxftype']} {titem['text']!r} on layer '{titem['layer']}' "
                            f"overflows inner border [{fx0:.2f},{fy0:.2f},{fx1:.2f},{fy1:.2f}]"
                        ),
                    )

        # 2. TITLEBLOCK_INTRUSION (queried via SpatialHashGrid2D; strict XDATA / INSERT / subdivided-grid verification)
        if det_tb is not None:
            tx0, ty0, tx1, ty1 = det_tb
            ix0 = tx0 + titleblock_inset_mm
            iy0 = ty0 + titleblock_inset_mm
            ix1 = tx1 - titleblock_inset_mm
            iy1 = ty1 - titleblock_inset_mm
            if ix1 > ix0 and iy1 > iy0:
                geom_grid = SpatialHashGrid2D(cell_size=cell_size)
                for g_i, gitem in enumerate(geom_items):
                    geom_grid.insert(g_i, gitem["bbox"])
                for g_i in sorted(geom_grid.query((ix0, iy0, ix1, iy1))):
                    gitem = geom_items[g_i]
                    segs_g = _get_geom_item_segments(gitem)
                    if segs_g:
                        hit_tb = any(_segment_intersects_open_rect(s, ix0, iy0, ix1, iy1) for s in segs_g)
                    else:
                        hit_tb = _bboxes_overlap(gitem["bbox"], (ix0, iy0, ix1, iy1))
                    if hit_tb:
                        gb = gitem["bbox"]
                        clip_box: BBox2D = (
                            max(gb[0], tx0 - 2.0),
                            max(gb[1], ty0 - 2.0),
                            min(gb[2], tx1 + 2.0),
                            min(gb[3], ty1 + 2.0),
                        )
                        eff_box = clip_box if (clip_box[2] > clip_box[0] and clip_box[3] > clip_box[1]) else gb
                        _add_violation(
                            "TITLEBLOCK_INTRUSION",
                            layer=gitem["layer"],
                            handles=[gitem["handle"]],
                            bbox=eff_box,
                            detail=(
                                f"{gitem['dxftype']} on layer '{gitem['layer']}' intrudes into "
                                f"titleblock zone [{tx0:.2f},{ty0:.2f},{tx1:.2f},{ty1:.2f}]"
                            ),
                        )

                # Identify genuine internal titleblock cell divider segments inside `det_tb`
                tb_internal_dividers: list[tuple[float, float, float, float]] = []
                for s_tb in (*title_segs, *frame_segs):
                    mx_s = 0.5 * (s_tb[0] + s_tb[2])
                    my_s = 0.5 * (s_tb[1] + s_tb[3])
                    if not (tx0 - 1.0 <= mx_s <= tx1 + 1.0 and ty0 - 1.0 <= my_s <= ty1 + 1.0):
                        continue
                    on_outer_edge = (
                        (abs(s_tb[1] - s_tb[3]) <= 0.4 and (abs(my_s - ty0) <= 1.2 or abs(my_s - ty1) <= 1.2))
                        or (abs(s_tb[0] - s_tb[2]) <= 0.4 and (abs(mx_s - tx0) <= 1.2 or abs(mx_s - tx1) <= 1.2))
                    )
                    if not on_outer_edge and math.hypot(s_tb[2] - s_tb[0], s_tb[3] - s_tb[1]) >= 4.0:
                        tb_internal_dividers.append(s_tb)

                tb_stage_seqs = [
                    sq
                    for sq, sbb, _ in title_frame_seq_records
                    if _bboxes_overlap(sbb, (tx0 - 1.5, ty0 - 1.5, tx1 + 1.5, ty1 + 1.5))
                    and not (
                        abs(sbb[0] - (det_border[0] if det_border else -1e9)) <= 1.0
                        and abs(sbb[3] - (det_border[3] if det_border else 1e9)) <= 1.0
                    )
                ]

                txt_cell_sz = max(10.0, _median_positive([t["bbox"][2] - t["bbox"][0] for t in text_items[:64]], 16.0) * 1.5)
                txt_tb_grid = SpatialHashGrid2D(cell_size=txt_cell_sz)
                for t_i, titem in enumerate(text_items):
                    txt_tb_grid.insert(t_i, titem["bbox"])
                for t_i in sorted(txt_tb_grid.query((ix0, iy0, ix1, iy1))):
                    titem = text_items[t_i]
                    tlu = titem["layer_upper"]
                    tb_b = titem["bbox"]
                    if not _bboxes_overlap(tb_b, (ix0, iy0, ix1, iy1)):
                        continue
                    straddles_tb_border = (
                        tb_b[0] < tx0 - 1.5
                        or tb_b[1] < ty0 - 1.5
                        or tb_b[2] > tx1 + 1.5
                        or tb_b[3] > ty1 + 1.5
                    )
                    if tlu in (_TITLE_LAYERS | _FRAME_LAYERS) and not straddles_tb_border:
                        continue
                    if (titem["from_titleblock_insert"] or titem["has_tb_xdata"]) and not straddles_tb_border:
                        continue

                    # For plain TEXT/0 entities without titleblock INSERT ownership or XDATA:
                    # NEVER whitelist a bare outer titleblock rectangle! Only exempt genuine multi-cell titleblock
                    # table fields drawn in the contiguous titleblock stage without crossing cell dividers.
                    is_allowed_legacy_cell = False
                    if (
                        not straddles_tb_border
                        and tlu in {"TEXT", "0"}
                        and len(tb_internal_dividers) >= 1
                        and tb_stage_seqs
                    ):
                        t_seq = int(titem["seq_idx"])
                        nearest_tb_seq = min(abs(t_seq - sq) for sq in tb_stage_seqs)
                        min_tb_sq = min(tb_stage_seqs)
                        intervening_eng = any(min_tb_sq < esq < t_seq for esq in engineering_seq_indices)
                        txt_str = str(titem["text"])
                        looks_stray_eng = bool(_STRAY_ENG_TEXT_IN_TB_RE.search(txt_str)) and not bool(
                            _TB_FIELD_LABEL_PREFIX_RE.search(txt_str)
                        )
                        # Check text does not pierce across an internal titleblock cell divider
                        in_tb_b = titem["overlap_bbox"]
                        pierces_tb_div = any(
                            _segment_intersects_open_rect(
                                dseg,
                                in_tb_b[0] + 0.35 * float(titem["height"]),
                                in_tb_b[1] + 0.25 * float(titem["height"]),
                                in_tb_b[2] - 0.35 * float(titem["height"]),
                                in_tb_b[3] - 0.25 * float(titem["height"]),
                            )
                            for dseg in tb_internal_dividers
                        )
                        if nearest_tb_seq <= 28 and not intervening_eng and not looks_stray_eng and not pierces_tb_div:
                            is_allowed_legacy_cell = True

                    if not is_allowed_legacy_cell:
                        _add_violation(
                            "TITLEBLOCK_INTRUSION",
                            layer=titem["layer"],
                            handles=[titem["handle"]],
                            bbox=tb_b,
                            detail=(
                                f"{titem['dxftype']} {titem['text']!r} on layer '{titem['layer']}' "
                                f"intrudes into titleblock zone [{tx0:.2f},{ty0:.2f},{tx1:.2f},{ty1:.2f}]"
                            ),
                        )

        # 3. TEXT_OVERLAP (spatial-hash accelerated + unique item_id + true geometric divider penetration check)
        if check_text_overlap and text_items:
            sample_step_t = max(1, len(text_items) // 64)
            t_cell_size = max(
                10.0,
                _median_positive(
                    [max(t["overlap_bbox"][2] - t["overlap_bbox"][0], t["overlap_bbox"][3] - t["overlap_bbox"][1]) for t in text_items[::sample_step_t]],
                    16.0,
                )
                * 1.6,
            )
            t_grid = SpatialHashGrid2D(cell_size=t_cell_size)
            for t_i, titem in enumerate(text_items):
                t_grid.insert(t_i, titem["overlap_bbox"])

            # Electrical SLD conductors may pass through a label even without any text/text pair.
            # Restrict this to explicit line and annotation layers to avoid leaders, hatches and grids.
            for wire in geom_items:
                if wire["layer_upper"] not in {"WIRE", "BUS"} or wire["dxftype"] not in {"LINE", "LWPOLYLINE", "POLYLINE"}:
                    continue
                for t_i in sorted(t_grid.query(wire["bbox"])):
                    label = text_items[t_i]
                    if label["layer_upper"] != "TEXT" or label["dxftype"] not in {"TEXT", "MTEXT"}:
                        continue
                    x0, y0, x1, y1 = label["overlap_bbox"]
                    pad = max(text_overlap_tol_mm, 0.09 * label["height"])
                    if any(_segment_intersects_open_rect(s, x0 + pad, y0 + pad, x1 - pad, y1 - pad)
                           for s in _get_geom_item_segments(wire)):
                        _add_violation(
                            "TEXT_WIRE_OVERLAP",
                            layer=label["layer"],
                            handles=[label["handle"], wire["handle"]],
                            bbox=label["bbox"],
                            detail=f"{wire['layer']} crosses label {label['text']!r}",
                        )

            div_cell_size = max(t_cell_size, cell_size)
            div_grid = SpatialHashGrid2D(cell_size=div_cell_size)
            for d_i, ds in enumerate(divider_segs):
                dbb_d: BBox2D = (min(ds[0], ds[2]), min(ds[1], ds[3]), max(ds[0], ds[2]), max(ds[1], ds[3]))
                div_grid.insert(d_i, dbb_d)

            for i_a, i_b in t_grid.candidate_pairs(tol=0.0):
                ta = text_items[i_a]
                tb = text_items[i_b]
                if ta["item_id"] == tb["item_id"]:
                    continue
                ba = ta["overlap_bbox"]
                bb = tb["overlap_bbox"]
                ox0, oy0 = max(ba[0], bb[0]), max(ba[1], bb[1])
                ox1, oy1 = min(ba[2], bb[2]), min(ba[3], bb[3])
                ow, oh = ox1 - ox0, oy1 - oy0
                min_h = min(float(ta["height"]), float(tb["height"]))
                req_w = max(text_overlap_tol_mm, 0.18 * min_h)
                req_h = max(text_overlap_tol_mm, 0.22 * min_h)
                if ow <= req_w or oh <= req_h:
                    continue
                if not _oriented_quads_overlap_sat(ta["corners"], tb["corners"], min_penetration=req_w):
                    continue

                # Exclude ONLY minor font-metric boundary grazes across a table divider when each text stays on its own side;
                # NEVER suppress a real geometric collision where one text overflows across the divider onto the neighbor!
                cax, cay = 0.5 * (ba[0] + ba[2]), 0.5 * (ba[1] + ba[3])
                cbx, cby = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
                if (
                    math.hypot(cbx - cax, cby - cay) > 0.6 * min_h
                    and divider_segs
                    and min(ow, oh) <= 0.48 * min_h
                ):
                    seg_box: BBox2D = (min(cax, cbx), min(cay, cby), max(cax, cbx), max(cay, cby))
                    cleanly_partitioned = False
                    max_graze = 0.35 * min_h
                    for d_id in div_grid.query(seg_box, pad=0.5):
                        dx1, dy1, dx2, dy2 = divider_segs[d_id]
                        if not _segments_strictly_cross(cax, cay, cbx, cby, dx1, dy1, dx2, dy2):
                            continue
                        dlen = math.hypot(dx2 - dx1, dy2 - dy1)
                        if dlen <= 1e-6:
                            continue
                        nx_d, ny_d = -(dy2 - dy1) / dlen, (dx2 - dx1) / dlen
                        if (cbx - cax) * nx_d + (cby - cay) * ny_d < 0.0:
                            nx_d, ny_d = -nx_d, -ny_d
                        prot_a = max((px - dx1) * nx_d + (py - dy1) * ny_d for px, py in ta["corners"])
                        prot_b = max(-((px - dx1) * nx_d + (py - dy1) * ny_d) for px, py in tb["corners"])
                        if prot_a <= max_graze and prot_b <= max_graze:
                            cleanly_partitioned = True
                            break
                    if cleanly_partitioned:
                        continue

                _add_violation(
                    "TEXT_OVERLAP",
                    layer=ta["layer"],
                    handles=[ta["handle"], tb["handle"]],
                    bbox=(min(ba[0], bb[0]), min(ba[1], bb[1]), max(ba[2], bb[2]), max(ba[3], bb[3])),
                    detail=f"Overlapping text boxes: {ta['text']!r} and {tb['text']!r} (overlap {ow:.2f}x{oh:.2f} mm)",
                )

        # 4. SYMBOL_COLLISION (active engineering INSERT/MINSERT block bboxes with adaptive symbol grid)
        active_symbols = [
            s
            for s in symbol_items
            if s["layer_upper"] not in _IGNORED_LAYERS and not s.get("is_verified_sheet_furniture")
        ]
        if check_symbol_overlap and len(active_symbols) >= 2:
            sample_step_s = max(1, len(active_symbols) // 64)
            sym_cell_size = max(
                10.0,
                _median_positive(
                    [max(s["bbox"][2] - s["bbox"][0], s["bbox"][3] - s["bbox"][1]) for s in active_symbols[::sample_step_s]],
                    16.0,
                )
                * 1.5,
                min_sheet_span / 64.0,
            )
            s_grid = SpatialHashGrid2D(cell_size=sym_cell_size)
            for s_i, sitem in enumerate(active_symbols):
                s_grid.insert(s_i, sitem["bbox"])
            for i_a, i_b in s_grid.candidate_pairs(tol=0.0):
                sa = active_symbols[i_a]
                sb = active_symbols[i_b]
                ba = sa["bbox"]
                bb = sb["bbox"]
                ow = min(ba[2], bb[2]) - max(ba[0], bb[0])
                oh = min(ba[3], bb[3]) - max(ba[1], bb[1])
                if ow > symbol_overlap_tol_mm and oh > symbol_overlap_tol_mm:
                    _add_violation(
                        "SYMBOL_COLLISION",
                        layer=sa["layer"],
                        handles=[sa["handle"], sb["handle"]],
                        bbox=(min(ba[0], bb[0]), min(ba[1], bb[1]), max(ba[2], bb[2]), max(ba[3], bb[3])),
                        detail=(
                            f"Colliding engineering symbols {sa['block_name']!r} and {sb['block_name']!r} "
                            f"(overlap {ow:.2f}x{oh:.2f} mm)"
                        ),
                    )
    finally:
        if gc_was_enabled:
            gc.enable()

    counts_map = Counter(v["code"] for v in violations)
    should_emit = (emit_redline_dxf_path is not None or emit_redline_png_path is not None) and (
        len(violations) > 0 or bool(always_emit)
    )
    if should_emit:
        redline_info = _emit_redline_diagnostic_artifacts(
            dxf_path_or_doc,
            resolved_path,
            violations,
            all_raw_bboxes,
            det_border,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )
    else:
        redline_info = {
            "emitted": False,
            "layer": REDLINE_DIAG_LAYER,
            "dxf_path": None,
            "png_path": None,
            "revision_cloud_count": 0,
            "callout_count": 0,
        }

    passed = len(violations) == 0
    return {
        "schema_version": VISUAL_GATE_SCHEMA,
        "schema": VISUAL_GATE_SCHEMA,
        "engine_version": "visual_gate/v2",
        "status": "passed" if passed else "failed",
        "passed": passed,
        "source_path": str(resolved_path) if resolved_path is not None else None,
        "inner_border_mm": [round(v, 3) for v in det_border] if det_border is not None else None,
        "titleblock_zone_mm": [round(v, 3) for v in det_tb] if det_tb is not None else None,
        "entity_count": len(geom_items) + len(text_items),
        "text_entity_count": len(text_items),
        "symbol_entity_count": len(active_symbols),
        "spatial_grid_cell_mm": round(cell_size, 2),
        "violation_count": len(violations),
        "counts_by_code": {
            "BORDER_OVERFLOW": counts_map.get("BORDER_OVERFLOW", 0),
            "TITLEBLOCK_INTRUSION": counts_map.get("TITLEBLOCK_INTRUSION", 0),
            "TEXT_OVERLAP": counts_map.get("TEXT_OVERLAP", 0),
            "TEXT_WIRE_OVERLAP": counts_map.get("TEXT_WIRE_OVERLAP", 0),
            "SYMBOL_COLLISION": counts_map.get("SYMBOL_COLLISION", 0),
        },
        "violations": violations,
        "redline_diagnostic": redline_info,
    }


__all__ = [
    "REDLINE_DIAG_LAYER",
    "SpatialHashGrid2D",
    "VISUAL_GATE_SCHEMA",
    "run_visual_containment_gate",
]
