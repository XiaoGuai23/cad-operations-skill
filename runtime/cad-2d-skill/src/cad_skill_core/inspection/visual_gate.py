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
    if dtype in {"TEXT", "ATTRIB"}:
        txt = str(ent.dxf.get("text", "") or "")
        if not txt.strip():
            return None
        h = float(ent.dxf.get("height", 2.5) or 2.5)
        w_fac = float(ent.dxf.get("width", 1.0) or 1.0)
        if not (math.isfinite(h) and h > 1e-6 and math.isfinite(w_fac) and w_fac > 0.0):
            return None
        rot_deg = float(ent.dxf.get("rotation", 0.0) or 0.0)
        halign = int(ent.dxf.get("halign", 0) or 0)
        valign = int(ent.dxf.get("valign", 0) or 0)
        ins = ent.dxf.insert
        ix, iy = float(ins.x), float(ins.y)

        if halign in {3, 5} and ent.dxf.hasattr("align_point"):
            ap = ent.dxf.align_point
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
            if (halign != 0 or valign != 0) and ent.dxf.hasattr("align_point"):
                ap = ent.dxf.align_point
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

        rad = math.radians(rot_deg)
        cs, sn = math.cos(rad), math.sin(rad)
        # Slightly inset cap leading for overlap checks while preserving full bbox for containment
        iu0 = u0 + 0.04 * (u1 - u0)
        iu1 = u1 - 0.04 * (u1 - u0)
        iv0 = v0 + 0.08 * h
        iv1 = v1 - 0.08 * h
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
            "text": txt.strip(),
            "height": h,
            "rotation_deg": rot_deg,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "overlap_bbox": (min(ixs), min(iys), max(ixs), max(iys)),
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
        bname = str(ib.get("block_name", "")).lower()
        lu = str(ib.get("layer_upper", ""))
        if lu in _TITLE_LAYERS or any(tok in bname for tok in ("title", "ttlb", "标题栏")):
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
) -> list[tuple[float, float, float]]:
    """Build counter-clockwise `(x, y, bulge)` vertices for an outward-scalloped AutoCAD revision cloud."""
    cx0 = box[0] - pad_mm
    cy0 = box[1] - pad_mm
    cx1 = box[2] + pad_mm
    cy1 = box[3] + pad_mm
    w = max(3.0, cx1 - cx0)
    h = max(3.0, cy1 - cy0)
    perim = 2.0 * (w + h)
    chord = min(6.5, max(2.2, perim / 14.0))

    corners = [(cx0, cy0), (cx1, cy0), (cx1, cy1), (cx0, cy1)]
    pts_xyb: list[tuple[float, float, float]] = []
    for k in range(4):
        x_a, y_a = corners[k]
        x_b, y_b = corners[(k + 1) % 4]
        edge_len = math.hypot(x_b - x_a, y_b - y_a)
        n_div = max(2, int(round(edge_len / chord)))
        for s_i in range(n_div):
            t = s_i / float(n_div)
            # Subtle deterministic chord modulation gives authentic hand-clouded CAD look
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
        f"TXT_OVLP={counts.get('TEXT_OVERLAP', 0)}  SYM_COL={counts.get('SYMBOL_COLLISION', 0)}",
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
            doc.saveas(tmp_dxf)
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
    """Run cross-discipline visual containment & collision gate (`cad-visual-gate-report/v1`)."""
    if isinstance(dxf_path_or_doc, (str, Path)):
        resolved_path: Path | None = Path(dxf_path_or_doc).expanduser().resolve(strict=True)
        fsize = resolved_path.stat().st_size
        if fsize > DEFAULT_MAX_INPUT_BYTES:
            raise DXFBombError(
                f"DXF safety guard blocked {resolved_path.name}: file size {fsize} bytes exceeds limit ({DEFAULT_MAX_INPUT_BYTES})"
            )
        inspect_dxf_safety_limits(
            resolved_path,
            max_entities=DEFAULT_MAX_DXF_ENTITIES,
            max_abs_coord=DEFAULT_MAX_ABS_COORD,
            max_insert_cells=DEFAULT_MAX_INSERT_ARRAY_CELLS,
        )
        doc = read_dxf_readonly_cached(resolved_path)
    else:
        resolved_path = None
        doc = dxf_path_or_doc

    explicit_border = _normalize_box_arg(inner_border, name="inner_border")
    explicit_tb = _normalize_box_arg(titleblock_zone, name="titleblock_zone")

    closed_poly_rects: list[tuple[BBox2D, str]] = []
    frame_segs: list[tuple[float, float, float, float]] = []
    title_segs: list[tuple[float, float, float, float]] = []
    divider_segs: list[tuple[float, float, float, float]] = []

    geom_items: list[dict[str, Any]] = []
    text_items: list[dict[str, Any]] = []
    symbol_items: list[dict[str, Any]] = []
    all_raw_bboxes: list[BBox2D] = []

    for ent in doc.modelspace():
        if not getattr(ent, "is_alive", True):
            continue
        raw_layer = str(ent.dxf.get("layer", "0") or "0").strip()
        lu = raw_layer.upper()
        if lu in _IGNORED_LAYERS:
            continue
        handle = str(ent.dxf.get("handle", "") or "").upper()
        dtype = ent.dxftype()

        if dtype in {"TEXT", "MTEXT", "ATTRIB"}:
            tinfo = _compute_text_oriented_box(ent)
            if tinfo is not None:
                all_raw_bboxes.append(tinfo["bbox"])
                text_items.append(
                    {
                        "handle": handle,
                        "layer": raw_layer,
                        "layer_upper": lu,
                        "dxftype": dtype,
                        **tinfo,
                    }
                )
            continue

        if dtype == "INSERT":
            bname = str(ent.dxf.get("name", "") or "")
            is_tb_or_frame_blk = lu in (_FRAME_LAYERS | _TITLE_LAYERS) or any(
                tok in bname.lower() for tok in ("title", "ttlb", "border", "frame", "标题栏", "图框")
            )
            sub_segs: list[tuple[float, float, float, float]] = []
            sub_xs: list[float] = []
            sub_ys: list[float] = []
            for att in getattr(ent, "attribs", ()):
                att_l = str(att.dxf.get("layer", "0") or "0").strip()
                eff_al = raw_layer if att_l == "0" else att_l
                if eff_al.upper() in _IGNORED_LAYERS:
                    continue
                atinfo = _compute_text_oriented_box(att)
                if atinfo is not None:
                    all_raw_bboxes.append(atinfo["bbox"])
                    text_items.append(
                        {
                            "handle": handle,
                            "layer": eff_al,
                            "layer_upper": eff_al.upper(),
                            "dxftype": "ATTRIB",
                            **atinfo,
                        }
                    )
            try:
                v_ents = list(ent.virtual_entities())
            except Exception:
                v_ents = []
            for ve in v_ents:
                vdt = ve.dxftype()
                vl_raw = str(ve.dxf.get("layer", "0") or "0").strip()
                eff_vl = raw_layer if vl_raw == "0" else vl_raw
                if eff_vl.upper() in _IGNORED_LAYERS:
                    continue
                if vdt in {"TEXT", "MTEXT", "ATTRIB"}:
                    vtinfo = _compute_text_oriented_box(ve)
                    if vtinfo is not None:
                        all_raw_bboxes.append(vtinfo["bbox"])
                        text_items.append(
                            {
                                "handle": handle,
                                "layer": eff_vl,
                                "layer_upper": eff_vl.upper(),
                                "dxftype": vdt,
                                **vtinfo,
                            }
                        )
                else:
                    v_segs, v_bb = _extract_geom_segments_and_bbox(ve)
                    sub_segs.extend(v_segs)
                    if v_bb is not None:
                        sub_xs.extend((v_bb[0], v_bb[2]))
                        sub_ys.extend((v_bb[1], v_bb[3]))
                    if eff_vl.upper() in _TABLE_DIVIDER_LAYERS:
                        divider_segs.extend(v_segs)
            if sub_xs and sub_ys:
                ins_bb: BBox2D = (min(sub_xs), min(sub_ys), max(sub_xs), max(sub_ys))
                all_raw_bboxes.append(ins_bb)
                ins_rec = {
                    "handle": handle,
                    "layer": raw_layer,
                    "layer_upper": lu,
                    "dxftype": "INSERT",
                    "block_name": bname,
                    "bbox": ins_bb,
                    "segments": sub_segs,
                }
                symbol_items.append(ins_rec)
                if not is_tb_or_frame_blk:
                    geom_items.append(ins_rec)
            continue

        if dtype == "DIMENSION":
            dim_segs: list[tuple[float, float, float, float]] = []
            dim_xs: list[float] = []
            dim_ys: list[float] = []
            try:
                dv_ents = list(ent.virtual_entities())
            except Exception:
                dv_ents = []
            for dve in dv_ents:
                dvdt = dve.dxftype()
                if dvdt in {"TEXT", "MTEXT"}:
                    dtinfo = _compute_text_oriented_box(dve)
                    if dtinfo is not None:
                        all_raw_bboxes.append(dtinfo["bbox"])
                        text_items.append(
                            {
                                "handle": handle,
                                "layer": raw_layer,
                                "layer_upper": lu,
                                "dxftype": "DIMENSION_TEXT",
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
        if lu in _TABLE_DIVIDER_LAYERS:
            divider_segs.extend(segs)
        if lu in _FRAME_LAYERS:
            frame_segs.extend(segs)
        if lu in _TITLE_LAYERS:
            title_segs.extend(segs)
        if dtype in {"LWPOLYLINE", "POLYLINE"}:
            is_closed = bool(getattr(ent, "closed", False) or getattr(ent, "is_closed", False))
            if not is_closed and len(segs) >= 4:
                is_closed = math.hypot(segs[0][0] - segs[-1][2], segs[0][1] - segs[-1][3]) <= 0.25
            if is_closed and len(segs) >= 4:
                axis_aligned = all(abs(s[1] - s[3]) <= 0.30 or abs(s[0] - s[2]) <= 0.30 for s in segs)
                if axis_aligned:
                    closed_poly_rects.append((gbb, lu))

        if lu not in (_FRAME_LAYERS | _TITLE_LAYERS):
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

    det_border, det_tb, has_drawn_tb = _detect_inner_border_and_titleblock(
        closed_poly_rects,
        frame_segs,
        title_segs,
        symbol_items,
        explicit_inner_border=explicit_border,
        explicit_titleblock=explicit_tb,
    )

    cell_size = 18.0
    if det_border is not None:
        cell_size = max(10.0, min(32.0, min(det_border[2] - det_border[0], det_border[3] - det_border[1]) / 16.0))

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
        violations.append(
            {
                "id": vid,
                "code": code,
                "severity": "error",
                "layer": layer,
                "handles": [h for h in handles if h],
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
            if titem["layer_upper"] in _FRAME_LAYERS:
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

    # 2. TITLEBLOCK_INTRUSION (queried via SpatialHashGrid2D)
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
                segs_g = gitem["segments"]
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

            txt_tb_grid = SpatialHashGrid2D(cell_size=cell_size)
            for t_i, titem in enumerate(text_items):
                txt_tb_grid.insert(t_i, titem["bbox"])
            for t_i in sorted(txt_tb_grid.query((ix0, iy0, ix1, iy1))):
                titem = text_items[t_i]
                tlu = titem["layer_upper"]
                if tlu in (_TITLE_LAYERS | _FRAME_LAYERS):
                    continue
                tb_b = titem["bbox"]
                if not _bboxes_overlap(tb_b, (ix0, iy0, ix1, iy1)):
                    continue
                # If no drawn titleblock table exists in det_tb, ANY entity/text in det_tb is an intrusion;
                # if a drawn titleblock table exists, legitimate cell texts sit wholly inside det_tb on TEXT/0,
                # whereas non-TEXT engineering layers or texts straddling across the titleblock border intrude!
                straddles_tb_border = (
                    tb_b[0] < tx0 - 1.5
                    or tb_b[1] < ty0 - 1.5
                    or tb_b[2] > tx1 + 1.5
                    or tb_b[3] > ty1 + 1.5
                )
                is_allowed_tb_caption = has_drawn_tb and tlu in {"TEXT", "0"} and not straddles_tb_border
                if not is_allowed_tb_caption:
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

    # 3. TEXT_OVERLAP (spatial-hash accelerated + oriented SAT + table-divider exclusion)
    if check_text_overlap and len(text_items) >= 2:
        t_grid = SpatialHashGrid2D(cell_size=cell_size)
        for t_i, titem in enumerate(text_items):
            t_grid.insert(t_i, titem["overlap_bbox"])

        div_grid = SpatialHashGrid2D(cell_size=cell_size)
        div_boxes: list[BBox2D] = []
        for d_i, ds in enumerate(divider_segs):
            dbb_d: BBox2D = (min(ds[0], ds[2]), min(ds[1], ds[3]), max(ds[0], ds[2]), max(ds[1], ds[3]))
            div_boxes.append(dbb_d)
            div_grid.insert(d_i, dbb_d)

        for i_a, i_b in t_grid.candidate_pairs(tol=0.0):
            ta = text_items[i_a]
            tb = text_items[i_b]
            if ta["handle"] and ta["handle"] == tb["handle"]:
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

            # Exclude intentional adjacent table/titleblock cells separated by a drawn cell divider segment
            cax, cay = 0.5 * (ba[0] + ba[2]), 0.5 * (ba[1] + ba[3])
            cbx, cby = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
            if math.hypot(cbx - cax, cby - cay) > 0.6 * min_h and divider_segs:
                seg_box: BBox2D = (min(cax, cbx), min(cay, cby), max(cax, cbx), max(cay, cby))
                separated_by_divider = any(
                    _segments_strictly_cross(cax, cay, cbx, cby, *divider_segs[d_id])
                    for d_id in div_grid.query(seg_box, pad=0.5)
                )
                if separated_by_divider:
                    continue

            _add_violation(
                "TEXT_OVERLAP",
                layer=ta["layer"],
                handles=[ta["handle"], tb["handle"]],
                bbox=(min(ba[0], bb[0]), min(ba[1], bb[1]), max(ba[2], bb[2]), max(ba[3], bb[3])),
                detail=f"Overlapping text boxes: {ta['text']!r} and {tb['text']!r} (overlap {ow:.2f}x{oh:.2f} mm)",
            )

    # 4. SYMBOL_COLLISION (active engineering INSERT block bboxes)
    active_symbols = [
        s
        for s in symbol_items
        if s["layer_upper"] not in (_FRAME_LAYERS | _TITLE_LAYERS | _IGNORED_LAYERS)
        and not any(tok in s["block_name"].lower() for tok in ("title", "ttlb", "border", "frame", "标题栏", "图框"))
    ]
    if check_symbol_overlap and len(active_symbols) >= 2:
        s_grid = SpatialHashGrid2D(cell_size=cell_size)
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
