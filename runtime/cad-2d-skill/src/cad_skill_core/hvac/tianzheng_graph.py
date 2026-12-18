"""Joint BIM-Graph semantic reconstructor for Tianzheng (`TDb*` / `TCH_*`) and native architectural DXF plans.

Fuses decoded Tianzheng proxy entities (`TDbAxis`, `TDbWall`, `TDbColumn`, `TDbOpening`, `TDbRoom`) with
native CAD geometry into a unified `cad-bim-semantic-graph/v1` topological model:
1. Normalized structural grid axes & exact pairwise `grid_nodes` (`"A-1"`, `"B-2"`, ...);
2. Eccentricity-aware column-to-grid snapping (`snap_confidence`, `offset_vec_mm`, wall-junction weighting);
3. Column/corner/T-junction/doorway wall centerline healing, planar subdivision, degree-1 spur pruning,
   and half-edge (DCEL) minimal interior face extraction for exact room polygons, exterior wall lengths/orientations,
   and symmetric room-to-room adjacency.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
import gc
import math
from pathlib import Path
import re
import tempfile
from typing import Any

import ezdxf
from ezdxf.document import Drawing
from ezdxf.math import Matrix44

from .tianzheng_proxy import (
    _DEFAULT_WALL_HALF_THICKNESS_MM,
    _axis_orientation,
    _clean_axis_label_candidate,
    _clean_polygon_vertices,
    _collect_block_insert_transforms,
    _is_identity_2d_matrix,
    _line_intersection_2d,
    _lwpoly_xy_points,
    _minimum_area_obb_2d,
    _polygon_area_and_centroid,
    inspect_and_decode_tianzheng,
)

BIM_GRAPH_SCHEMA = "cad-bim-semantic-graph/v1"

_NATIVE_AXIS_LAYERS = frozenset({"AXIS", "ARCH-AXIS", "A-AXIS", "DOTE", "AD-AXIS", "S-AXIS"})
_NATIVE_WALL_LAYERS = frozenset({"WALL", "ARCH-WALL", "A-WALL", "S-WALL", "WALL-EXT", "WALL-INT"})
_NATIVE_COLUMN_LAYERS = frozenset({"COLUMN", "ARCH-COLUMN", "A-COLS", "A-COLUMN", "S-COLS", "S-COLUMN", "COLS"})
_NATIVE_OPENING_LAYERS = frozenset(
    {
        "DOOR",
        "WINDOW",
        "WIN",
        "ARCH-DOOR",
        "ARCH-WINDOW",
        "A-DOOR",
        "A-WIN",
        "A-WIND",
        "A-WINDOW",
        "A-GLAZ",
        "LVTRY_WINDOW",
        "WINDOW_DOOR",
        "DOOR_WINDOW",
    }
)
_WIN_BLOCK_CODE_RE = re.compile(r"^(?:C|TC|PC|BC|LC|GC|BYC)\d{3,4}(?:$|[-_A-Z])", re.IGNORECASE)
_DOOR_BLOCK_CODE_RE = re.compile(r"^(?:M|FM|JM|TLM|GM|BM|KM|PM)\d{3,4}(?:$|[-_A-Z])", re.IGNORECASE)

_NON_ROOM_TEXT_RE = re.compile(
    r"^(?:"
    r"DN\d+|"
    r"[+-±]?\d+\.\d{2,3}|"
    r"1:\d+|"
    r"(?:FM|JM|MC|LC|[CM])\d{2,4}|"
    r"L\d+(?:[～~-]\s*L?\d+)?|"
    r"\d+片|"
    r"[ΦφdD]\d+.*"
    r")$",
    re.IGNORECASE,
)
_ROOM_CODE_ONLY_RE = re.compile(r"^[A-Za-z]?\d{2,4}[A-Za-z]?$|^R\d{1,4}$")
_ROOM_CODE_AND_NAME_RE = re.compile(r"^([A-Za-z]?\d{2,4}[A-Za-z]?)\s*[\s\-_:：/]+\s*(.+)$")
_OUTDOOR_COURTYARD_TEXT_RE = re.compile(
    r"(?:中庭|庭院|内院|天井|采光井|下沉庭院|露天|室外|中庭花园|COURTYARD|ATRIUM|PATIO|LIGHTWELL|OUTDOOR)",
    re.IGNORECASE,
)
_MTEXT_STRIP_RE = re.compile(r"\\P", re.IGNORECASE)
_MTEXT_FMT_RE = re.compile(r"\{?\\[A-Za-z0-9]+[^;]*;|[{}]")

_INSUNITS_TO_MM_SCALE: dict[int, float] = {
    0: 1.0,          # Unitless (assume architectural mm)
    1: 25.4,         # Inches
    2: 304.8,        # Feet
    3: 1_609_344.0,  # Miles
    4: 1.0,          # Millimeters
    5: 10.0,         # Centimeters
    6: 1000.0,       # Meters
    7: 1_000_000.0,  # Kilometers
    8: 0.0000254,    # Microinches
    9: 0.0254,       # Mils
    10: 914.4,       # Yards
    13: 0.001,       # Microns
    14: 100.0,       # Decimeters
}


def _doc_insunits_to_mm_scale(doc: Drawing | None) -> float:
    """Resolve DXF `$INSUNITS` header code to millimeter multiplier (default `1.0` for mm / unitless)."""
    if doc is None:
        return 1.0
    try:
        raw_u = int(doc.header.get("$INSUNITS", 4) or 0)
    except Exception:
        raw_u = 4
    return _INSUNITS_TO_MM_SCALE.get(raw_u, 1.0)


class _FastSegGrid2D:
    """Lightweight 2D spatial hash grid with supercover DDA segment traversal for $O(1)$ neighborhood queries."""

    __slots__ = ("cell_size", "inv_cell", "cells", "oversized")

    def __init__(self, cell_size_mm: float = 4000.0) -> None:
        cs = max(10.0, float(cell_size_mm))
        self.cell_size = cs
        self.inv_cell = 1.0 / cs
        self.cells: dict[int, list[int]] = {}
        self.oversized: list[int] = []

    def insert_segment(self, item_id: int, x0: float, y0: float, x1: float, y1: float, pad: float = 0.0) -> None:
        cs = self.cell_size
        inv = self.inv_cell
        cells = self.cells
        if pad > 0.0:
            xmin = (x0 if x0 <= x1 else x1) - pad
            ymin = (y0 if y0 <= y1 else y1) - pad
            xmax = (x1 if x0 <= x1 else x0) + pad
            ymax = (y1 if y0 <= y1 else y0) + pad
            ix0 = int(xmin // cs)
            iy0 = int(ymin // cs)
            ix1 = int(xmax // cs)
            iy1 = int(ymax // cs)
            if ix0 == ix1 and iy0 == iy1:
                key = ((ix0 + 0x80000000) << 32) | ((iy0 + 0x80000000) & 0xFFFFFFFF)
                lst = cells.get(key)
                if lst is None:
                    cells[key] = [item_id]
                else:
                    lst.append(item_id)
                return
            if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) <= 64:
                for gx in range(ix0, ix1 + 1):
                    gx_hi = (gx + 0x80000000) << 32
                    for gy in range(iy0, iy1 + 1):
                        key = gx_hi | ((gy + 0x80000000) & 0xFFFFFFFF)
                        lst = cells.get(key)
                        if lst is None:
                            cells[key] = [item_id]
                        else:
                            lst.append(item_id)
                return
        else:
            gx0 = int(x0 // cs)
            gy0 = int(y0 // cs)
            gx1 = int(x1 // cs)
            gy1 = int(y1 // cs)
            if gx0 == gx1 and gy0 == gy1:
                key = ((gx0 + 0x80000000) << 32) | ((gy0 + 0x80000000) & 0xFFFFFFFF)
                lst = cells.get(key)
                if lst is None:
                    cells[key] = [item_id]
                else:
                    lst.append(item_id)
                return
            if gx0 == gx1 and abs(gy1 - gy0) <= 128:
                gx_hi = (gx0 + 0x80000000) << 32
                ylo = gy0 if gy0 <= gy1 else gy1
                yhi = gy1 if gy0 <= gy1 else gy0
                for gy in range(ylo, yhi + 1):
                    key = gx_hi | ((gy + 0x80000000) & 0xFFFFFFFF)
                    lst = cells.get(key)
                    if lst is None:
                        cells[key] = [item_id]
                    else:
                        lst.append(item_id)
                return
            if gy0 == gy1 and abs(gx1 - gx0) <= 128:
                gy_lo = (gy0 + 0x80000000) & 0xFFFFFFFF
                xlo = gx0 if gx0 <= gx1 else gx1
                xhi = gx1 if gx0 <= gx1 else gx0
                for gx in range(xlo, xhi + 1):
                    key = ((gx + 0x80000000) << 32) | gy_lo
                    lst = cells.get(key)
                    if lst is None:
                        cells[key] = [item_id]
                    else:
                        lst.append(item_id)
                return

        # Amanatides-Woo 2D supercover DDA with optional 1-cell halo
        gx = int(x0 // cs)
        gy = int(y0 // cs)
        gx_end = int(x1 // cs)
        gy_end = int(y1 // cs)
        halo = max(0, int(math.ceil(pad * inv))) if pad > 0.0 else 0
        steps_lim = abs(gx_end - gx) + abs(gy_end - gy) + 2
        if steps_lim * ((2 * halo + 1) ** 2) > 4096:
            self.oversized.append(item_id)
            return

        visited: set[int] = set()

        def _mark(cx: int, cy: int) -> None:
            if halo == 0:
                key = ((cx + 0x80000000) << 32) | ((cy + 0x80000000) & 0xFFFFFFFF)
                if key not in visited:
                    visited.add(key)
                    lst = cells.get(key)
                    if lst is None:
                        cells[key] = [item_id]
                    else:
                        lst.append(item_id)
            else:
                for hx in range(cx - halo, cx + halo + 1):
                    hx_hi = (hx + 0x80000000) << 32
                    for hy in range(cy - halo, cy + halo + 1):
                        key = hx_hi | ((hy + 0x80000000) & 0xFFFFFFFF)
                        if key not in visited:
                            visited.add(key)
                            lst = cells.get(key)
                            if lst is None:
                                cells[key] = [item_id]
                            else:
                                lst.append(item_id)

        _mark(gx, gy)
        if gx == gx_end and gy == gy_end:
            return
        dx = (x1 - x0) * inv
        dy = (y1 - y0) * inv
        step_x = 1 if dx > 0.0 else (-1 if dx < 0.0 else 0)
        step_y = 1 if dy > 0.0 else (-1 if dy < 0.0 else 0)
        u0 = x0 * inv
        v0 = y0 * inv
        if step_x != 0:
            nxt_x = (gx + 1) if step_x > 0 else gx
            t_max_x = (nxt_x - u0) / dx
            t_delta_x = abs(1.0 / dx)
        else:
            t_max_x = float("inf")
            t_delta_x = float("inf")
        if step_y != 0:
            nxt_y = (gy + 1) if step_y > 0 else gy
            t_max_y = (nxt_y - v0) / dy
            t_delta_y = abs(1.0 / dy)
        else:
            t_max_y = float("inf")
            t_delta_y = float("inf")

        for _ in range(steps_lim):
            if gx == gx_end and gy == gy_end:
                break
            if abs(t_max_x - t_max_y) <= 1e-12:
                _mark(gx + step_x, gy)
                _mark(gx, gy + step_y)
                gx += step_x
                gy += step_y
                t_max_x += t_delta_x
                t_max_y += t_delta_y
            elif t_max_x < t_max_y:
                gx += step_x
                t_max_x += t_delta_x
            else:
                gy += step_y
                t_max_y += t_delta_y
            _mark(gx, gy)

    def iter_aabb(self, xmin: float, ymin: float, xmax: float, ymax: float) -> Sequence[int] | set[int]:
        cs = self.cell_size
        ix0 = int(xmin // cs)
        iy0 = int(ymin // cs)
        ix1 = int(xmax // cs)
        iy1 = int(ymax // cs)
        if not self.oversized and ix0 == ix1 and iy0 == iy1:
            return self.cells.get(((ix0 + 0x80000000) << 32) | ((iy0 + 0x80000000) & 0xFFFFFFFF), ())
        return self.query_aabb(xmin, ymin, xmax, ymax)

    def query_aabb(self, xmin: float, ymin: float, xmax: float, ymax: float) -> set[int]:
        cs = self.cell_size
        ix0 = int(xmin // cs)
        iy0 = int(ymin // cs)
        ix1 = int(xmax // cs)
        iy1 = int(ymax // cs)
        out: set[int] = set(self.oversized)
        cells = self.cells
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > 4096:
            for lst in cells.values():
                out.update(lst)
            return out
        for gx in range(ix0, ix1 + 1):
            gx_hi = (gx + 0x80000000) << 32
            for gy in range(iy0, iy1 + 1):
                lst = cells.get(gx_hi | ((gy + 0x80000000) & 0xFFFFFFFF))
                if lst:
                    out.update(lst)
        return out

    def query_segment(self, x0: float, y0: float, x1: float, y1: float, pad: float = 0.0) -> set[int]:
        cs = self.cell_size
        inv = self.inv_cell
        xmin = (x0 if x0 <= x1 else x1) - pad
        ymin = (y0 if y0 <= y1 else y1) - pad
        xmax = (x1 if x0 <= x1 else x0) + pad
        ymax = (y1 if y0 <= y1 else y0) + pad
        ix0 = int(xmin // cs)
        iy0 = int(ymin // cs)
        ix1 = int(xmax // cs)
        iy1 = int(ymax // cs)
        cells = self.cells
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) <= 64:
            out_aabb: set[int] = set(self.oversized)
            for gx in range(ix0, ix1 + 1):
                gx_hi = (gx + 0x80000000) << 32
                for gy in range(iy0, iy1 + 1):
                    lst = cells.get(gx_hi | ((gy + 0x80000000) & 0xFFFFFFFF))
                    if lst:
                        out_aabb.update(lst)
            return out_aabb

        gx = int(x0 // cs)
        gy = int(y0 // cs)
        gx_end = int(x1 // cs)
        gy_end = int(y1 // cs)
        halo = max(0, int(math.ceil(pad * inv))) if pad > 0.0 else 0
        steps_lim = abs(gx_end - gx) + abs(gy_end - gy) + 2
        out: set[int] = set(self.oversized)
        if steps_lim * ((2 * halo + 1) ** 2) > 4096:
            for lst in cells.values():
                out.update(lst)
            return out

        visited: set[int] = set()

        def _collect(cx: int, cy: int) -> None:
            if halo == 0:
                key = ((cx + 0x80000000) << 32) | ((cy + 0x80000000) & 0xFFFFFFFF)
                if key not in visited:
                    visited.add(key)
                    lst = cells.get(key)
                    if lst:
                        out.update(lst)
            else:
                for hx in range(cx - halo, cx + halo + 1):
                    hx_hi = (hx + 0x80000000) << 32
                    for hy in range(cy - halo, cy + halo + 1):
                        key = hx_hi | ((hy + 0x80000000) & 0xFFFFFFFF)
                        if key not in visited:
                            visited.add(key)
                            lst = cells.get(key)
                            if lst:
                                out.update(lst)

        _collect(gx, gy)
        if gx == gx_end and gy == gy_end:
            return out
        dx = (x1 - x0) * inv
        dy = (y1 - y0) * inv
        step_x = 1 if dx > 0.0 else (-1 if dx < 0.0 else 0)
        step_y = 1 if dy > 0.0 else (-1 if dy < 0.0 else 0)
        u0 = x0 * inv
        v0 = y0 * inv
        if step_x != 0:
            nxt_x = (gx + 1) if step_x > 0 else gx
            t_max_x = (nxt_x - u0) / dx
            t_delta_x = abs(1.0 / dx)
        else:
            t_max_x = float("inf")
            t_delta_x = float("inf")
        if step_y != 0:
            nxt_y = (gy + 1) if step_y > 0 else gy
            t_max_y = (nxt_y - v0) / dy
            t_delta_y = abs(1.0 / dy)
        else:
            t_max_y = float("inf")
            t_delta_y = float("inf")

        for _ in range(steps_lim):
            if gx == gx_end and gy == gy_end:
                break
            if abs(t_max_x - t_max_y) <= 1e-12:
                _collect(gx + step_x, gy)
                _collect(gx, gy + step_y)
                gx += step_x
                gy += step_y
                t_max_x += t_delta_x
                t_max_y += t_delta_y
            elif t_max_x < t_max_y:
                gx += step_x
                t_max_x += t_delta_x
            else:
                gy += step_y
                t_max_y += t_delta_y
            _collect(gx, gy)
        return out


def _is_axis_layer(layer: str) -> bool:
    lu = layer.strip().upper()
    if lu in _NATIVE_AXIS_LAYERS:
        return True
    if "DIM" in lu or "WALL" in lu:
        return False
    return "AXIS" in lu or "DOTE" in lu


def _is_wall_layer(layer: str) -> bool:
    lu = layer.strip().upper()
    if lu in _NATIVE_WALL_LAYERS:
        return True
    if any(ex in lu for ex in ("CURT", "DIM", "HATCH", "FILL", "TEXT", "AXIS")):
        return False
    return lu.endswith("-WALL") or "WALL" in lu


def _is_column_layer(layer: str) -> bool:
    lu = layer.strip().upper()
    if lu in _NATIVE_COLUMN_LAYERS:
        return True
    if "DIM" in lu or "TEXT" in lu or "AXIS" in lu:
        return False
    return "COLUMN" in lu or "COLS" in lu


def _classify_opening_layer(layer: str) -> tuple[bool, bool, bool]:
    """Return `(is_opening_layer, is_pure_door_layer, is_pure_window_layer)` for `layer`."""
    lu = layer.strip().upper()
    if not lu or any(ex in lu for ex in ("WALL", "AXIS", "DIM", "COLUMN", "COLS", "HATCH", "FILL", "TEXT")):
        return (False, False, False)
    has_door = "DOOR" in lu or "门" in lu
    has_win = "WIN" in lu or "GLAZ" in lu or "窗" in lu
    if lu in _NATIVE_OPENING_LAYERS or has_door or has_win:
        return (True, has_door and not has_win, has_win and not has_door)
    return (False, False, False)


def _is_opening_layer(layer: str) -> bool:
    return _classify_opening_layer(layer)[0]


def _is_proxy_window_opening(op: Any) -> bool:
    if isinstance(op, Mapping):
        op_kind = str(op.get("opening_type") or op.get("kind") or "").strip().lower()
        op_tag = str(op.get("tag") or op.get("label") or op.get("name") or "").strip()
        op_lyr = str(op.get("layer") or "").strip()
        sill_v = float(op.get("sill_mm", 0.0) or 0.0)
    else:
        op_kind = str(getattr(op, "opening_type", "") or getattr(op, "kind", "")).strip().lower()
        op_tag = str(getattr(op, "tag", "") or getattr(op, "label", "") or "").strip()
        op_lyr = str(getattr(op, "layer", "") or "").strip()
        sill_v = float(getattr(op, "sill_mm", 0.0) or 0.0)
    if "door" in op_kind or "门" in op_kind:
        return False
    if "win" in op_kind or "窗" in op_kind or "glaz" in op_kind:
        return True
    if op_lyr and _classify_opening_layer(op_lyr)[2]:
        return True
    if op_tag and _WIN_BLOCK_CODE_RE.match(op_tag):
        return True
    if not op_kind and sill_v > 50.0 and not (op_tag and _DOOR_BLOCK_CODE_RE.match(op_tag)):
        return True
    return False


def _entity_text_xy_and_string(ent: Any) -> tuple[float, float, str] | None:
    dt = ent.dxftype()
    if dt == "TEXT":
        dxf_ns = ent.dxf
        raw_s = str(getattr(dxf_ns, "text", "") or "").strip()
        if not raw_s:
            return None
        halign = int(dxf_ns.get("halign", 0) or 0)
        valign = int(dxf_ns.get("valign", 0) or 0)
        if halign == 0 and valign == 0 and dxf_ns.hasattr("insert"):
            ins = dxf_ns.insert
            return (float(ins.x), float(ins.y), raw_s)
        px, py = 0.0, 0.0
        got_pt = False
        try:
            _align, p_pt = ent.get_placement()
            if p_pt is not None:
                px, py = float(p_pt[0]), float(p_pt[1])
                got_pt = True
        except Exception:
            pass
        if not got_pt:
            if dxf_ns.hasattr("align_point") and (halign != 0 or valign != 0):
                ap = dxf_ns.align_point
                px, py = float(ap.x), float(ap.y)
            elif dxf_ns.hasattr("insert"):
                ins = dxf_ns.insert
                px, py = float(ins.x), float(ins.y)
            else:
                return None
        return (px, py, raw_s)
    if dt == "MTEXT":
        raw_mt = str(ent.plain_text() if hasattr(ent, "plain_text") else (ent.text or ""))
        clean_mt = _MTEXT_FMT_RE.sub("", _MTEXT_STRIP_RE.sub(" ", raw_mt)).strip()
        if not clean_mt or not ent.dxf.hasattr("insert"):
            return None
        ins = ent.dxf.insert
        return (float(ins.x), float(ins.y), clean_mt)
    return None


def _point_to_segment_dist_and_proj(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> tuple[float, float, float, float]:
    """Return `(dist_mm, proj_x, proj_y, t_clamped_0_1)` from `(px, py)` to segment `(x1, y1)-(x2, y2)`."""
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return (math.hypot(px - x1, py - y1), x1, y1, 0.0)
    t = ((px - x1) * dx + (py - y1) * dy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    qx, qy = x1 + t * dx, y1 + t * dy
    return (math.hypot(px - qx, py - qy), qx, qy, t)


_N_WALL_ANG_BUCKETS = 90
_WALL_ANG_STEP = math.pi / _N_WALL_ANG_BUCKETS
_WALL_ANG_HALF_STEP = 0.5 * _WALL_ANG_STEP
_WALL_ANG_NORMALS: tuple[tuple[float, float], ...] = tuple(
    (
        -math.sin(b * _WALL_ANG_STEP),
        math.cos(b * _WALL_ANG_STEP),
    )
    for b in range(_N_WALL_ANG_BUCKETS)
)


def _undirected_wall_dir_and_bucket(dx: float, dy: float) -> tuple[float, float, int, bool]:
    """Map undirected axis `(dx, dy)` onto zero-aligned `2θ` periodic circle (`0°` -> bucket `0`, `90°` -> bucket `45`)."""
    if dy == 0.0:
        if abs(dx) <= 1e-12:
            return (1.0, 0.0, 0, False)
        return (1.0, 0.0, 0, dx < 0.0)
    if dx == 0.0:
        return (0.0, 1.0, _N_WALL_ANG_BUCKETS // 2, dy < 0.0)
    sl = math.hypot(dx, dy)
    if sl <= 1e-12:
        return (1.0, 0.0, 0, False)
    ux, uy = dx / sl, dy / sl
    flipped = False
    if uy < -1e-12 or (abs(uy) <= 1e-12 and ux < 0.0):
        ux, uy = -ux, -uy
        flipped = True
    theta = math.atan2(uy, ux) % math.pi
    if theta >= math.pi or theta < 0.0:
        theta = 0.0
    ang_b = int(math.floor(((theta + _WALL_ANG_HALF_STEP) % math.pi) / _WALL_ANG_STEP)) % _N_WALL_ANG_BUCKETS
    return (ux, uy, ang_b, flipped)


def _paired_axis_walls(
    segments: Sequence[tuple[str, float, float, float, float]],
) -> list[dict[str, Any]] | None:
    """Sweep isolated, exactly aligned wall-face pairs in one dimension.

    A face must have a unique possible partner and the same merged coverage
    along its entire length. Return None for ambiguous offsets, partial pairs,
    jambs or oblique lines, which need the general local-normal algorithm.
    """
    horizontal: dict[float, list[tuple[float, float, int]]] = {}
    vertical: dict[float, list[tuple[float, float, int]]] = {}
    total_length = 0.0
    for idx, (_, x1, y1, x2, y2) in enumerate(segments):
        if y1 == y2:
            lane, offset, a, b = horizontal, y1, x1, x2
        elif x1 == x2:
            lane, offset, a, b = vertical, x1, y1, y2
        else:
            return None
        if a > b:
            a, b = b, a
        if b - a >= 40.0:
            if not (2.0 * a).is_integer() or not (2.0 * b).is_integer():
                return None
            total_length += b - a
            lane.setdefault(offset, []).append((a, b, idx))

    def _merge(spans: list[tuple[float, float, int]]) -> list[tuple[float, float, int, str]]:
        spans.sort()
        lo, hi, first = spans[0]
        handle = segments[first][0]
        runs = []
        for a, b, idx in spans[1:]:
            if a - hi > 20.0:
                runs.append((lo, hi, first, handle))
                lo, hi, first, handle = a, b, idx, segments[idx][0]
            else:
                if idx < first:
                    first = idx
                if b > hi:
                    hi = b
        runs.append((lo, hi, first, handle))
        return runs

    ordered: list[tuple[float, int, dict[str, Any]]] = []
    for lanes in (horizontal, vertical):
        offsets = sorted(lanes)
        if len(offsets) % 2:
            return None
        # The general merge averages offsets with segment-length weights.
        # Require exact half-mm inputs and quarter-mm² weighted sums within
        # binary64's significand, including up to one 20 mm join per segment.
        if any(
            not (2.0 * s).is_integer() or abs(s) * (total_length + 20.0 * len(segments)) >= 2**51
            for s in offsets
        ):
            return None
        for i in range(0, len(offsets), 2):
            s1, s2 = offsets[i : i + 2]
            if not 80.0 <= s2 - s1 <= 420.0 or (i and s1 - offsets[i - 1] <= 420.0):
                return None
            face_a, face_b = _merge(lanes[s1]), _merge(lanes[s2])
            if len(face_a) != len(face_b):
                return None
            for (lo, hi, ia, ha), (a, b, ib, hb) in zip(face_a, face_b):
                if lo != a or hi != b or hi - lo < 350.0:
                    return None
                # The general pass orders components by first occurrence, but
                # takes the handle at the lower end of the winning component.
                first, handle = (ia, ha) if ia < ib else (ib, hb)
                mid = round(0.5 * (s1 + s2), 3)
                start, end = round(lo, 3), round(hi, 3)
                if lanes is horizontal:
                    x1, y1, x2, y2 = start, mid, end, mid
                else:
                    x1, y1, x2, y2 = mid, start, mid, end
                wall = {
                    "handle": handle, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "half_thickness_mm": round(0.5 * round(s2 - s1, 2), 2),
                    "source": "native",
                }
                ordered.append((lo - hi, first, wall))
    ordered.sort()
    return [wall for _, _, wall in ordered]


def _collapse_native_wall_segments_to_centerlines(
    raw_segs: list[tuple[str, float, float, float, float]],
    existing_proxy_walls: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse double-line native CAD walls (`80..420 mm` apart) to centerlines and fuse with single-line walls."""
    if not raw_segs:
        return []

    # 1. Filter out native wall lines already represented by a `DecodedWall` centerline
    if existing_proxy_walls:
        filtered: list[tuple[str, float, float, float, float]] = []
        for h_s, x1, y1, x2, y2 in raw_segs:
            sl = math.hypot(x2 - x1, y2 - y1)
            if sl < 40.0:
                continue
            ux, uy = (x2 - x1) / sl, (y2 - y1) / sl
            covered = False
            for pw in existing_proxy_walls:
                pl = math.hypot(pw["x2"] - pw["x1"], pw["y2"] - pw["y1"])
                if pl < 1.0:
                    continue
                pux, puy = (pw["x2"] - pw["x1"]) / pl, (pw["y2"] - pw["y1"]) / pl
                if abs(ux * puy - uy * pux) > 0.04:
                    continue
                d_perp = abs((x1 - pw["x1"]) * (-puy) + (y1 - pw["y1"]) * pux)
                if d_perp > pw["half_thickness_mm"] + 45.0:
                    continue
                t0 = (x1 - pw["x1"]) * pux + (y1 - pw["y1"]) * puy
                t1 = (x2 - pw["x1"]) * pux + (y2 - pw["y1"]) * puy
                ov = min(pl, max(t0, t1)) - max(0.0, min(t0, t1))
                if ov >= 0.5 * sl:
                    covered = True
                    break
            if not covered:
                filtered.append((h_s, x1, y1, x2, y2))
    else:
        filtered = raw_segs

    if not filtered:
        return []

    paired = _paired_axis_walls(filtered)
    if paired is not None:
        return paired

    # 2. Merge collinear contiguous/overlapping native segments via 2D spatial grid + exact local-normal Union-Find
    #    Zero static-bucket-normal global-coordinate projection -> 0.000 mm parasitic drift at any angle/span!
    canon_segs: list[tuple[str, float, float, float, float, float, float, int, float]] = []
    merge_grid = _FastSegGrid2D(cell_size_mm=4500.0)
    half_ang_b = _N_WALL_ANG_BUCKETS // 2
    for h_s, x1, y1, x2, y2 in filtered:
        dx_s = x2 - x1
        dy_s = y2 - y1
        if dy_s == 0.0:
            sl = abs(dx_s)
            if sl < 40.0:
                continue
            if dx_s < 0.0:
                x1, x2 = x2, x1
            ux, uy, ang_b = 1.0, 0.0, 0
        elif dx_s == 0.0:
            sl = abs(dy_s)
            if sl < 40.0:
                continue
            if dy_s < 0.0:
                y1, y2 = y2, y1
            ux, uy, ang_b = 0.0, 1.0, half_ang_b
        else:
            sl = math.hypot(dx_s, dy_s)
            if sl < 40.0:
                continue
            ux, uy, ang_b, flipped = _undirected_wall_dir_and_bucket(dx_s, dy_s)
            if flipped:
                x1, y1, x2, y2 = x2, y2, x1, y1
        idx_f = len(canon_segs)
        canon_segs.append((h_s, x1, y1, x2, y2, ux, uy, ang_b, sl))
        merge_grid.insert_segment(idx_f, x1, y1, x2, y2, pad=22.0)

    if not canon_segs:
        return []

    n_f = len(canon_segs)
    uf_parent = list(range(n_f))
    uf_ref: list[tuple[float, float, float, float]] = [
        (ux, uy, -uy * (0.5 * (x1 + x2)) + ux * (0.5 * (y1 + y2)), sl)
        for _h, x1, y1, x2, y2, ux, uy, _ab, sl in canon_segs
    ]

    def _uf_find(x: int) -> int:
        while uf_parent[x] != x:
            uf_parent[x] = uf_parent[uf_parent[x]]
            x = uf_parent[x]
        return x

    for i in range(n_f):
        _hi, x1_i, y1_i, x2_i, y2_i, uxi, uyi, abi, _sli = canon_segs[i]
        ti0 = uxi * x1_i + uyi * y1_i
        ti1 = uxi * x2_i + uyi * y2_i
        if ti0 > ti1:
            ti0, ti1 = ti1, ti0
        si_own = -uyi * (0.5 * (x1_i + x2_i)) + uxi * (0.5 * (y1_i + y2_i))
        xmin_q = (x1_i if x1_i <= x2_i else x2_i) - 22.0
        ymin_q = (y1_i if y1_i <= y2_i else y2_i) - 22.0
        xmax_q = (x2_i if x1_i <= x2_i else x1_i) + 22.0
        ymax_q = (y2_i if y1_i <= y2_i else y1_i) + 22.0
        cands_m = (
            merge_grid.iter_aabb(xmin_q, ymin_q, xmax_q, ymax_q)
            if (int(xmax_q // 4500.0) - int(xmin_q // 4500.0) + 1) * (int(ymax_q // 4500.0) - int(ymin_q // 4500.0) + 1) <= 64
            else merge_grid.query_segment(x1_i, y1_i, x2_i, y2_i, pad=22.0)
        )
        for j in cands_m:
            if j <= i:
                continue
            _hj, x1_j, y1_j, x2_j, y2_j, uxj, uyj, abj, _slj = canon_segs[j]
            dab = (abj - abi) % _N_WALL_ANG_BUCKETS
            if dab not in (0, 1, _N_WALL_ANG_BUCKETS - 1):
                continue
            if abs(uxi * uyj - uyi * uxj) > 0.02:
                continue
            ri = _uf_find(i)
            rj = _uf_find(j)
            if ri == rj:
                continue

            tj0 = uxi * x1_j + uyi * y1_j
            tj1 = uxi * x2_j + uyi * y2_j
            if tj0 > tj1:
                tj0, tj1 = tj1, tj0
            ov_lo = ti0 if ti0 >= tj0 else tj0
            ov_hi = ti1 if ti1 <= tj1 else tj1
            if ov_hi - ov_lo < -20.0:
                continue

            # Evaluate exact transverse distance at the contact / overlap midpoint `t_ref`
            if uxj == uxi and uyj == uyi:
                sj_own = -uyi * (0.5 * (x1_j + x2_j)) + uxi * (0.5 * (y1_j + y2_j))
                if abs(sj_own - si_own) > 12.0:
                    continue
            else:
                t_ref = 0.5 * (ov_lo + ov_hi)
                px_i = -uyi * si_own + uxi * t_ref
                py_i = uxi * si_own + uyi * t_ref
                bux, buy = (uxj, uyj) if (uxi * uxj + uyi * uyj >= 0.0) else (-uxj, -uyj)
                sj_own = -buy * (0.5 * (x1_j + x2_j)) + bux * (0.5 * (y1_j + y2_j))
                tb_ref = bux * px_i + buy * py_i
                px_j = -buy * sj_own + bux * tb_ref
                py_j = bux * sj_own + buy * tb_ref
                if abs((px_j - px_i) * (-uyi) + (py_j - py_i) * uxi) > 12.0:
                    continue

            # Guard component-level straightness before union
            rux_i, ruy_i, rs_i, rlen_i = uf_ref[ri]
            rux_j, ruy_j, rs_j, rlen_j = uf_ref[rj]
            if abs(rux_i * ruy_j - ruy_i * rux_j) > 0.02:
                continue
            if rlen_i >= rlen_j:
                if (
                    abs((-ruy_i * x1_j + rux_i * y1_j) - rs_i) > 12.0
                    or abs((-ruy_i * x2_j + rux_i * y2_j) - rs_i) > 12.0
                ):
                    continue
                uf_parent[rj] = ri
                uf_ref[ri] = (rux_i, ruy_i, rs_i, rlen_i + rlen_j)
            else:
                if (
                    abs((-ruy_j * x1_i + rux_j * y1_i) - rs_j) > 12.0
                    or abs((-ruy_j * x2_i + rux_j * y2_i) - rs_j) > 12.0
                ):
                    continue
                uf_parent[ri] = rj
                uf_ref[rj] = (rux_j, ruy_j, rs_j, rlen_i + rlen_j)

    comp_members: dict[int, list[int]] = {}
    for idx_f in range(n_f):
        comp_members.setdefault(_uf_find(idx_f), []).append(idx_f)

    # Compact 12-tuple per merged segment: `(handle, ux, uy, ang_b, s_perp, t0, t1, seg_len, x1, y1, x2, y2)`
    merged_segs: list[tuple[str, float, float, int, float, float, float, float, float, float, float, float]] = []
    for members in comp_members.values():
        h0, x1_0, y1_0, x2_0, y2_0, ux0, uy0, ab0, _sl0 = canon_segs[members[0]]
        if len(members) == 1:
            t_a = ux0 * x1_0 + uy0 * y1_0
            t_b = ux0 * x2_0 + uy0 * y2_0
            t_lo, t_hi = (t_a, t_b) if t_a <= t_b else (t_b, t_a)
            s_perp = -uy0 * (0.5 * (x1_0 + x2_0)) + ux0 * (0.5 * (y1_0 + y2_0))
            merged_segs.append(
                (
                    h0,
                    ux0,
                    uy0,
                    ab0,
                    s_perp,
                    t_lo,
                    t_hi,
                    t_hi - t_lo,
                    x1_0 if t_a <= t_b else x2_0,
                    y1_0 if t_a <= t_b else y2_0,
                    x2_0 if t_a <= t_b else x1_0,
                    y2_0 if t_a <= t_b else y1_0,
                )
            )
            continue

        sum_ux = 0.0
        sum_uy = 0.0
        w_tot = 0.0
        for m_idx in members:
            _hm, _x1, _y1, _x2, _y2, uxm, uym, _abm, slm = canon_segs[m_idx]
            if uxm * ux0 + uym * uy0 < 0.0:
                uxm, uym = -uxm, -uym
            sum_ux += slm * uxm
            sum_uy += slm * uym
            w_tot += slm
        gux, guy, ang_b, _ = _undirected_wall_dir_and_bucket(sum_ux, sum_uy)
        s_acc = 0.0
        spans: list[tuple[float, float, str]] = []
        for m_idx in members:
            hm, x1_m, y1_m, x2_m, y2_m, _uxm, _uym, _abm, slm = canon_segs[m_idx]
            mx_m, my_m = 0.5 * (x1_m + x2_m), 0.5 * (y1_m + y2_m)
            s_acc += slm * (-guy * mx_m + gux * my_m)
            ta_g = gux * x1_m + guy * y1_m
            tb_g = gux * x2_m + guy * y2_m
            t_lo, t_hi = (ta_g, tb_g) if ta_g <= tb_g else (tb_g, ta_g)
            spans.append((t_lo, t_hi, hm))
        s_perp = s_acc / max(w_tot, 1e-9)
        spans.sort(key=lambda item: (item[0], item[1]))
        cur_lo, cur_hi, cur_h = spans[0]
        ox, oy = -guy * s_perp, gux * s_perp
        for n_lo, n_hi, n_h in spans[1:]:
            if n_lo <= cur_hi + 20.0:
                if n_hi > cur_hi:
                    cur_hi = n_hi
            else:
                merged_segs.append(
                    (
                        cur_h,
                        gux,
                        guy,
                        ang_b,
                        s_perp,
                        cur_lo,
                        cur_hi,
                        cur_hi - cur_lo,
                        ox + gux * cur_lo,
                        oy + guy * cur_lo,
                        ox + gux * cur_hi,
                        oy + guy * cur_hi,
                    )
                )
                cur_lo, cur_hi, cur_h = n_lo, n_hi, n_h
        merged_segs.append(
            (
                cur_h,
                gux,
                guy,
                ang_b,
                s_perp,
                cur_lo,
                cur_hi,
                cur_hi - cur_lo,
                ox + gux * cur_lo,
                oy + guy * cur_lo,
                ox + gux * cur_hi,
                oy + guy * cur_hi,
            )
        )

    # 3. Pair opposite faces of double-line walls (`80..420 mm` apart) via 2D supercover DDA grid + cyclic angle filter
    n_m = len(merged_segs)
    consumed = [False] * n_m
    face_lines_paired: list[tuple[float, float, float, float, float, float]] = []  # (ux, uy, s_lo, s_hi, t_min, t_max)
    out_walls: list[dict[str, Any]] = []

    pair_grid = _FastSegGrid2D(cell_size_mm=4000.0)
    for idx_m, sm in enumerate(merged_segs):
        if sm[7] >= 250.0:
            pair_grid.insert_segment(idx_m, sm[8], sm[9], sm[10], sm[11], pad=0.0)

    # Sort long segments first so full outer wall lines collect their inner room wall counterparts cleanly
    order_long = sorted(range(n_m), key=lambda idx: -merged_segs[idx][7])
    for idx_a in order_long:
        if consumed[idx_a]:
            continue
        sa_h, ux, uy, ab_a, sa_s_perp, sa_t0, sa_t1, sa_len, sa_x1, sa_y1, sa_x2, sa_y2 = merged_segs[idx_a]
        if sa_len < 350.0:
            continue

        # Group candidate parallel partner segments by their signed perpendicular offset `ds` in `sa`'s reference frame
        partner_groups: dict[int, list[tuple[int, float, float, float, float, float, float, float]]] = {}
        px0_q = (sa_x1 if sa_x1 <= sa_x2 else sa_x2) - 450.0
        py0_q = (sa_y1 if sa_y1 <= sa_y2 else sa_y2) - 450.0
        px1_q = (sa_x2 if sa_x1 <= sa_x2 else sa_x1) + 450.0
        py1_q = (sa_y2 if sa_y1 <= sa_y2 else sa_y1) + 450.0
        if (int(px1_q // 4000.0) - int(px0_q // 4000.0) + 1) * (int(py1_q // 4000.0) - int(py0_q // 4000.0) + 1) <= 64:
            raw_p_iter: Iterable[int] = pair_grid.iter_aabb(px0_q, py0_q, px1_q, py1_q)
        else:
            raw_p_iter = pair_grid.query_segment(sa_x1, sa_y1, sa_x2, sa_y2, pad=450.0)
        cand_partner_idxs = sorted(
            ib_c
            for ib_c in raw_p_iter
            if ib_c != idx_a
            and not consumed[ib_c]
            and ((merged_segs[ib_c][3] - ab_a) % _N_WALL_ANG_BUCKETS) in (0, 1, _N_WALL_ANG_BUCKETS - 1)
        )
        for idx_b in cand_partner_idxs:
            _sb_h, sb_ux, sb_uy, _sb_ab, s_b_own, _sb_t0, _sb_t1, sb_len, sb_x1, sb_y1, sb_x2, sb_y2 = merged_segs[idx_b]
            if abs(ux * sb_uy - uy * sb_ux) > 0.025:
                continue
            bux, buy = sb_ux, sb_uy
            if ux * bux + uy * buy < 0.0:
                bux, buy = -bux, -buy
                s_b_own = -s_b_own

            tb0 = ux * sb_x1 + uy * sb_y1
            tb1 = ux * sb_x2 + uy * sb_y2
            b_lo, b_hi = (tb0, tb1) if tb0 <= tb1 else (tb1, tb0)
            ov_lo = sa_t0 if sa_t0 >= b_lo else b_lo
            ov_hi = sa_t1 if sa_t1 <= b_hi else b_hi
            ov = ov_hi - ov_lo
            min_len_ab = sa_len if sa_len <= sb_len else sb_len
            if ov < (200.0 if 200.0 >= 0.55 * min_len_ab else 0.55 * min_len_ab):
                continue

            # Evaluate transverse wall thickness at the overlap midpoint `t_ov` using exact segment unit normals
            t_ov = 0.5 * (ov_lo + ov_hi)
            pa_x = -uy * sa_s_perp + ux * t_ov
            pa_y = ux * sa_s_perp + uy * t_ov
            if bux == ux and buy == uy:
                ds = s_b_own - sa_s_perp
                if not (80.0 <= abs(ds) <= 420.0):
                    continue
                pb_x = -uy * s_b_own + ux * t_ov
                pb_y = ux * s_b_own + uy * t_ov
            else:
                tb_ov = bux * pa_x + buy * pa_y
                pb_x = -buy * s_b_own + bux * tb_ov
                pb_y = bux * s_b_own + buy * tb_ov
                ds = (pb_x - pa_x) * (-uy) + (pb_y - pa_y) * ux
                if not (80.0 <= abs(ds) <= 420.0):
                    continue
            bucket = int(round(ds / 10.0))
            partner_groups.setdefault(bucket, []).append((idx_b, ov, bux, buy, pa_x, pa_y, pb_x, pb_y))

        if not partner_groups:
            continue

        # Pick partner offset bucket with maximum total overlap along `sa`
        best_partners: list[tuple[int, float, float, float, float, float, float, float]] = []
        best_ov_sum = 0.0
        for cand_items in partner_groups.values():
            ov_sum = sum(item[1] for item in cand_items)
            if ov_sum > best_ov_sum:
                best_ov_sum = ov_sum
                best_partners = cand_items

        if best_ov_sum < max(300.0, 0.45 * sa_len):
            continue

        # Compute overlap-weighted bisector direction `(mux, muy)` of both faces
        sum_ux = best_ov_sum * ux + sum(ov_i * bux_i for _, ov_i, bux_i, _, _, _, _, _ in best_partners)
        sum_uy = best_ov_sum * uy + sum(ov_i * buy_i for _, ov_i, _, buy_i, _, _, _, _ in best_partners)
        m_norm = math.hypot(sum_ux, sum_uy)
        mux, muy = (sum_ux / m_norm, sum_uy / m_norm) if m_norm > 1e-9 else (ux, uy)

        sa_s_acc = sum(ov_i * (-muy * pax + mux * pay) for _, ov_i, _, _, pax, pay, _, _ in best_partners)
        sb_s_acc = sum(ov_i * (-muy * pbx + mux * pby) for _, ov_i, _, _, _, _, pbx, pby in best_partners)
        sa_s_eff = sa_s_acc / best_ov_sum
        sb_s_eff = sb_s_acc / best_ov_sum
        thk = round(abs(sb_s_eff - sa_s_eff), 2)
        s_mid = 0.5 * (sa_s_eff + sb_s_eff)

        t_all = [mux * sa_x1 + muy * sa_y1, mux * sa_x2 + muy * sa_y2]
        for ib, _, _, _, _, _, _, _ in best_partners:
            consumed[ib] = True
            sb_m = merged_segs[ib]
            t_all.extend((mux * sb_m[8] + muy * sb_m[9], mux * sb_m[10] + muy * sb_m[11]))
        consumed[idx_a] = True
        t_min, t_max = min(t_all), max(t_all)
        ox, oy = -muy * s_mid, mux * s_mid
        out_walls.append(
            {
                "handle": sa_h,
                "x1": round(ox + mux * t_min, 3),
                "y1": round(oy + muy * t_min, 3),
                "x2": round(ox + mux * t_max, 3),
                "y2": round(oy + muy * t_max, 3),
                "half_thickness_mm": round(0.5 * thk, 2),
                "source": "native",
            }
        )
        s_lo, s_hi = (sa_s_eff, sb_s_eff) if sa_s_eff <= sb_s_eff else (sb_s_eff, sa_s_eff)
        face_lines_paired.append((mux, muy, s_lo, s_hi, t_min, t_max))

    # 4. Keep remaining single-line native walls while dropping short transverse end-caps/jambs of paired double walls
    paired_endcap_grid: _FastSegGrid2D | None = None
    if len(face_lines_paired) > 16 and any(not consumed[i] and merged_segs[i][7] <= 460.0 for i in range(n_m)):
        paired_endcap_grid = _FastSegGrid2D(cell_size_mm=4500.0)
        for idx_p, wd in enumerate(out_walls):
            paired_endcap_grid.insert_segment(idx_p, wd["x1"], wd["y1"], wd["x2"], wd["y2"], pad=300.0)

    for idx_rem, seg in enumerate(merged_segs):
        if consumed[idx_rem]:
            continue
        seg_h, seg_ux, seg_uy, _seg_ab, _seg_sp, _seg_t0, _seg_t1, seg_len, seg_x1, seg_y1, seg_x2, seg_y2 = seg
        if seg_len <= 460.0 and face_lines_paired:
            is_endcap = False
            cand_p_idxs: Iterable[int] = (
                paired_endcap_grid.iter_aabb(
                    min(seg_x1, seg_x2) - 60.0,
                    min(seg_y1, seg_y2) - 60.0,
                    max(seg_x1, seg_x2) + 60.0,
                    max(seg_y1, seg_y2) + 60.0,
                )
                if paired_endcap_grid is not None
                else range(len(face_lines_paired))
            )
            for p_idx in cand_p_idxs:
                pux, puy, s_lo, s_hi, t_min, t_max = face_lines_paired[p_idx]
                dot_par = abs(seg_ux * pux + seg_uy * puy)
                if dot_par > 0.25:
                    continue
                s1 = -puy * seg_x1 + pux * seg_y1
                s2 = -puy * seg_x2 + pux * seg_y2
                t1 = pux * seg_x1 + puy * seg_y1
                if (
                    min(s1, s2) >= s_lo - 30.0
                    and max(s1, s2) <= s_hi + 30.0
                    and (t_min - 60.0 <= t1 <= t_max + 60.0)
                ):
                    is_endcap = True
                    break
            if is_endcap:
                continue
        if seg_len >= 200.0:
            out_walls.append(
                {
                    "handle": seg_h,
                    "x1": round(seg_x1, 3),
                    "y1": round(seg_y1, 3),
                    "x2": round(seg_x2, 3),
                    "y2": round(seg_y2, 3),
                    "half_thickness_mm": _DEFAULT_WALL_HALF_THICKNESS_MM,
                    "source": "native",
                }
            )

    return out_walls


def _detect_multiline_glazing_clusters(
    glazing_segs: Sequence[tuple[float, float, float, float, bool]],
) -> list[tuple[float, float, float]]:
    """Find multi-line parallel window glazing symbols (`>= 3` parallel lines on layer `0` or `>= 2` on mixed opening layer)."""
    n_g = len(glazing_segs)
    if n_g < 2:
        return []
    grid = _FastSegGrid2D(cell_size_mm=2400.0)
    canon: list[tuple[float, float, float, float, float, float, int, float, bool]] = []
    for idx_g, (x1, y1, x2, y2, on_op_lyr) in enumerate(glazing_segs):
        ux, uy, ab, flipped = _undirected_wall_dir_and_bucket(x2 - x1, y2 - y1)
        if flipped:
            x1, y1, x2, y2 = x2, y2, x1, y1
        sl = math.hypot(x2 - x1, y2 - y1)
        if sl < 300.0:
            continue
        idx_c = len(canon)
        canon.append((x1, y1, x2, y2, ux, uy, ab, sl, on_op_lyr))
        grid.insert_segment(idx_c, x1, y1, x2, y2, pad=360.0)

    out_clusters: list[tuple[float, float, float]] = []
    used = [False] * len(canon)
    for i, (x1_i, y1_i, x2_i, y2_i, uxi, uyi, abi, sli, on_op_i) in enumerate(canon):
        if used[i]:
            continue
        ti0 = uxi * x1_i + uyi * y1_i
        ti1 = uxi * x2_i + uyi * y2_i
        if ti0 > ti1:
            ti0, ti1 = ti1, ti0
        si = -uyi * (0.5 * (x1_i + x2_i)) + uxi * (0.5 * (y1_i + y2_i))
        grp = [i]
        any_op_lyr = on_op_i
        for j in grid.iter_aabb(
            min(x1_i, x2_i) - 360.0,
            min(y1_i, y2_i) - 360.0,
            max(x1_i, x2_i) + 360.0,
            max(y1_i, y2_i) + 360.0,
        ):
            if j == i:
                continue
            x1_j, y1_j, x2_j, y2_j, uxj, uyj, abj, slj, on_op_j = canon[j]
            if ((abj - abi) % _N_WALL_ANG_BUCKETS) not in (0, 1, _N_WALL_ANG_BUCKETS - 1):
                continue
            if abs(uxi * uyj - uyi * uxj) > 0.05:
                continue
            sj = -uyi * (0.5 * (x1_j + x2_j)) + uxi * (0.5 * (y1_j + y2_j))
            ds_abs = abs(sj - si)
            if not (5.0 <= ds_abs <= 360.0):
                continue
            tj0 = uxi * x1_j + uyi * y1_j
            tj1 = uxi * x2_j + uyi * y2_j
            if tj0 > tj1:
                tj0, tj1 = tj1, tj0
            ov = min(ti1, tj1) - max(ti0, tj0)
            if ov >= 0.70 * min(sli, slj):
                grp.append(j)
                any_op_lyr = any_op_lyr or on_op_j
        req_lines = 2 if any_op_lyr else 3
        if len(grp) >= req_lines:
            for g_i in grp:
                used[g_i] = True
            cx_c = sum(0.5 * (canon[g_i][0] + canon[g_i][2]) for g_i in grp) / len(grp)
            cy_c = sum(0.5 * (canon[g_i][1] + canon[g_i][3]) for g_i in grp) / len(grp)
            w_c = max(canon[g_i][7] for g_i in grp)
            out_clusters.append((cx_c, cy_c, w_c))
    return out_clusters


def _extract_native_geometry(
    doc: Drawing,
    proxy_res: Mapping[str, Any],
    *,
    door_pts_out: list[tuple[float, float, float]] | None = None,
    window_pts_out: list[tuple[float, float, float]] | None = None,
    glazing_segs_out: list[tuple[float, float, float, float]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[tuple[float, float, float]], list[tuple[float, float, str, str]]]:
    """Collect native axes, walls, columns, opening anchors `(x, y, width)`, and text labels `(x, y, text, layer)`."""
    msp = doc.modelspace()
    raw_axis_lines: list[tuple[str, str, float, float, float, float]] = []
    bubble_circles: list[tuple[float, float, float]] = []
    axis_label_pts: list[tuple[float, float, str]] = []
    raw_wall_segs: list[tuple[str, float, float, float, float]] = []
    native_cols: list[dict[str, Any]] = []
    opening_pts: list[tuple[float, float, float]] = []
    all_texts: list[tuple[float, float, str, str]] = []
    cand_glazing_raw: list[tuple[float, float, float, float, bool]] = []

    # Seed openings & texts from decoded Tianzheng proxies
    for op in proxy_res.get("openings", ()):
        if isinstance(op, Mapping):
            ox_p, oy_p, ow_p = float(op["x"]), float(op["y"]), float(op.get("width_mm", 1000.0))
        else:
            ox_p, oy_p, ow_p = float(op.x), float(op.y), float(op.width_mm)
        opening_pts.append((ox_p, oy_p, ow_p))
        if _is_proxy_window_opening(op):
            if window_pts_out is not None:
                window_pts_out.append((ox_p, oy_p, ow_p))
        elif door_pts_out is not None:
            door_pts_out.append((ox_p, oy_p, ow_p))

    for dt_txt in proxy_res.get("texts", ()):
        if isinstance(dt_txt, Mapping):
            tx, ty, ts, tlyr = float(dt_txt["x"]), float(dt_txt["y"]), str(dt_txt["text"]), str(dt_txt.get("layer", ""))
        else:
            tx, ty, ts, tlyr = float(dt_txt.x), float(dt_txt.y), str(dt_txt.text), str(dt_txt.layer)
        all_texts.append((tx, ty, ts, tlyr))
        cand_ax = _clean_axis_label_candidate(ts)
        if cand_ax and _is_axis_layer(tlyr):
            axis_label_pts.append((tx, ty, cand_ax))

    unit_scale = _doc_insunits_to_mm_scale(doc)
    is_unit_mm = abs(unit_scale - 1.0) <= 1e-12
    layer_flags_cache: dict[str, tuple[bool, bool, bool, bool, bool, bool, bool, bool]] = {}

    def _layer_flags(l_raw: str) -> tuple[bool, bool, bool, bool, bool, bool, bool, bool]:
        cached = layer_flags_cache.get(l_raw)
        if cached is not None:
            return cached
        lu = l_raw.strip().upper()
        f_ax = _is_axis_layer(l_raw)
        f_wl = _is_wall_layer(l_raw)
        f_col = _is_column_layer(l_raw)
        f_op, f_pure_door, f_pure_win = _classify_opening_layer(l_raw)
        f_bub = f_ax or lu in {"0", "PUB_TEXT", "ARCH-TEXT"}
        f_zero = lu == "0"
        res_f = (f_ax, f_wl, f_col, f_op, f_pure_door, f_pure_win, f_bub, f_zero)
        layer_flags_cache[l_raw] = res_f
        return res_f

    def _classify_block_name(bname_up: str, f_pure_door: bool, f_pure_win: bool) -> tuple[bool, bool]:
        """Return `(is_door_blk, is_win_blk)` for block name `bname_up` and insert layer flags."""
        has_door_tok = "DOOR" in bname_up or "门" in bname_up or bool(_DOOR_BLOCK_CODE_RE.match(bname_up))
        has_win_tok = "WIN" in bname_up or "GLAZ" in bname_up or "窗" in bname_up or bool(_WIN_BLOCK_CODE_RE.match(bname_up))
        is_win_b = (has_win_tok and not has_door_tok) or (f_pure_win and not has_door_tok)
        is_door_b = (has_door_tok and not has_win_tok) or (f_pure_door and not is_win_b)
        return (is_door_b, is_win_b)

    saw_insert_in_msp = False

    def _scan_container(
        container: Any,
        xforms_prep: Sequence[tuple[str, Matrix44, bool]],
        *,
        blk_is_door: bool = False,
        blk_is_win: bool = False,
    ) -> None:
        nonlocal saw_insert_in_msp
        multi = len(xforms_prep) > 1
        single_id_mm = (len(xforms_prep) == 1) and xforms_prep[0][2] and is_unit_mm and not xforms_prep[0][0]
        raw_dxf_get = dict.get
        for ent in container:
            dt = ent.DXFTYPE
            if dt == "ACAD_PROXY_ENTITY":
                continue
            dxf_ns = ent.dxf
            att_d = getattr(dxf_ns, "__dict__", None)

            if single_id_mm and att_d is not None and not blk_is_door and not blk_is_win:
                lyr = raw_dxf_get(att_d, "layer") or "0"
                l_flags = raw_dxf_get(layer_flags_cache, lyr)
                if l_flags is None:
                    l_flags = _layer_flags(lyr)
                f_ax, f_wl, f_col, f_op, f_pure_door, f_pure_win, f_bub, f_zero = l_flags

                if dt == "LINE":
                    if not (f_ax or f_wl or f_op or f_zero):
                        continue
                    s_pt = raw_dxf_get(att_d, "start")
                    e_pt = raw_dxf_get(att_d, "end")
                    if s_pt is None or e_pt is None:
                        continue
                    x1, y1, x2, y2 = s_pt.x, s_pt.y, e_pt.x, e_pt.y
                    if y1 == y2:
                        seg_len = abs(x2 - x1)
                    elif x1 == x2:
                        seg_len = abs(y2 - y1)
                    else:
                        seg_len = math.hypot(x2 - x1, y2 - y1)
                    eh = str(raw_dxf_get(att_d, "handle") or "")
                    if f_ax and seg_len >= 500.0:
                        raw_axis_lines.append((eh, lyr, x1, y1, x2, y2))
                    elif f_wl and seg_len >= 40.0:
                        raw_wall_segs.append((eh, x1, y1, x2, y2))
                    elif (f_op or f_zero) and 250.0 <= seg_len <= 3600.0:
                        if f_op and seg_len >= 350.0:
                            mx_l, my_l = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
                            opening_pts.append((mx_l, my_l, seg_len))
                            if f_pure_door and door_pts_out is not None:
                                door_pts_out.append((mx_l, my_l, seg_len))
                            elif f_pure_win and window_pts_out is not None:
                                window_pts_out.append((mx_l, my_l, seg_len))
                        if not f_pure_door:
                            if glazing_segs_out is not None:
                                glazing_segs_out.append((x1, y1, x2, y2))
                            if not f_pure_win and seg_len >= 350.0:
                                cand_glazing_raw.append((x1, y1, x2, y2, f_op))
                    continue

                if dt == "TEXT":
                    raw_s = raw_dxf_get(att_d, "text")
                    if raw_s:
                        ts_v = raw_s.strip()
                        if ts_v:
                            if not raw_dxf_get(att_d, "halign") and not raw_dxf_get(att_d, "valign") and "insert" in att_d:
                                ins_p = att_d["insert"]
                                wx, wy = ins_p.x, ins_p.y
                            else:
                                txt_info = _entity_text_xy_and_string(ent)
                                if txt_info is None:
                                    continue
                                wx, wy, ts_v = txt_info
                            all_texts.append((wx, wy, ts_v, lyr))
                            if len(ts_v) <= 8:
                                cand_ax = _clean_axis_label_candidate(ts_v)
                                if cand_ax:
                                    axis_label_pts.append((wx, wy, cand_ax))
                    continue

                if dt == "ARC":
                    if f_op and "center" in att_d:
                        c_pt = att_d["center"]
                        cx, cy = c_pt.x, c_pt.y
                        r_w = abs(float(raw_dxf_get(att_d, "radius") or 900.0))
                        w_arc = 600.0 if r_w < 600.0 else (2400.0 if r_w > 2400.0 else r_w)
                        opening_pts.append((cx, cy, w_arc))
                        if f_pure_win:
                            if window_pts_out is not None:
                                window_pts_out.append((cx, cy, w_arc))
                        elif door_pts_out is not None:
                            door_pts_out.append((cx, cy, w_arc))
                    continue

                if dt == "MTEXT":
                    txt_info = _entity_text_xy_and_string(ent)
                    if txt_info is not None:
                        wx, wy, ts_v = txt_info
                        all_texts.append((wx, wy, ts_v, lyr))
                        if len(ts_v) <= 8:
                            cand_ax = _clean_axis_label_candidate(ts_v)
                            if cand_ax:
                                axis_label_pts.append((wx, wy, cand_ax))
                    continue

            lyr = str(getattr(dxf_ns, "layer", "0") or "0")
            eh = str(getattr(dxf_ns, "handle", "") or "")
            f_ax, f_wl, f_col, f_op, f_pure_door, f_pure_win, f_bub, f_zero = _layer_flags(lyr)
            eff_op = f_op or (f_zero and (blk_is_door or blk_is_win))
            eff_pure_door = f_pure_door or (f_zero and blk_is_door and not blk_is_win)
            eff_pure_win = f_pure_win or (f_zero and blk_is_win and not blk_is_door)

            if single_id_mm and dt == "INSERT":
                saw_insert_in_msp = True

            for ins_prefix, m44, is_id in xforms_prep:
                h_out = f"{ins_prefix}:{eh}" if (multi and ins_prefix) else eh

                if dt == "LINE":
                    if not (f_ax or f_wl or eff_op or f_zero):
                        continue
                    s_pt = dxf_ns.start
                    e_pt = dxf_ns.end
                    if is_id:
                        if is_unit_mm:
                            x1, y1, x2, y2 = float(s_pt.x), float(s_pt.y), float(e_pt.x), float(e_pt.y)
                        else:
                            x1, y1 = float(s_pt.x) * unit_scale, float(s_pt.y) * unit_scale
                            x2, y2 = float(e_pt.x) * unit_scale, float(e_pt.y) * unit_scale
                    else:
                        wx1, wy1, _ = m44.transform((float(s_pt.x), float(s_pt.y), 0.0))
                        wx2, wy2, _ = m44.transform((float(e_pt.x), float(e_pt.y), 0.0))
                        x1, y1, x2, y2 = wx1 * unit_scale, wy1 * unit_scale, wx2 * unit_scale, wy2 * unit_scale
                    seg_len = math.hypot(x2 - x1, y2 - y1)
                    if f_ax and seg_len >= 500.0:
                        raw_axis_lines.append((h_out, lyr, x1, y1, x2, y2))
                    elif f_wl and seg_len >= 40.0:
                        raw_wall_segs.append((h_out, x1, y1, x2, y2))
                    elif (eff_op or f_zero) and 250.0 <= seg_len <= 3600.0:
                        if eff_op and seg_len >= 350.0:
                            mx_l, my_l = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
                            opening_pts.append((mx_l, my_l, seg_len))
                            if eff_pure_door and door_pts_out is not None:
                                door_pts_out.append((mx_l, my_l, seg_len))
                            elif eff_pure_win and window_pts_out is not None:
                                window_pts_out.append((mx_l, my_l, seg_len))
                        if not eff_pure_door:
                            if glazing_segs_out is not None:
                                glazing_segs_out.append((x1, y1, x2, y2))
                            if not eff_pure_win and seg_len >= 350.0:
                                cand_glazing_raw.append((x1, y1, x2, y2, eff_op))
                    continue

                if dt in {"TEXT", "MTEXT"}:
                    txt_info = _entity_text_xy_and_string(ent)
                    if txt_info is not None:
                        if is_id:
                            wx, wy = txt_info[0] * unit_scale, txt_info[1] * unit_scale
                        else:
                            tx_w, ty_w, _ = m44.transform((txt_info[0], txt_info[1], 0.0))
                            wx, wy = tx_w * unit_scale, ty_w * unit_scale
                        all_texts.append((wx, wy, txt_info[2], lyr))
                        if len(txt_info[2]) <= 8:
                            cand_ax = _clean_axis_label_candidate(txt_info[2])
                            if cand_ax:
                                axis_label_pts.append((wx, wy, cand_ax))
                    continue

                if dt == "ARC":
                    if eff_op and dxf_ns.hasattr("center"):
                        c_pt = dxf_ns.center
                        if is_id:
                            cx, cy = float(c_pt.x) * unit_scale, float(c_pt.y) * unit_scale
                        else:
                            tx_w, ty_w, _ = m44.transform((float(c_pt.x), float(c_pt.y), 0.0))
                            cx, cy = tx_w * unit_scale, ty_w * unit_scale
                        r_loc_a = abs(float(dxf_ns.get("radius", 900.0 / unit_scale) or (900.0 / unit_scale)))
                        if is_id:
                            r_w = r_loc_a * unit_scale
                        else:
                            ex_a, ey_a, _ = m44.transform((float(c_pt.x) + r_loc_a, float(c_pt.y), 0.0))
                            r_w = math.hypot(ex_a * unit_scale - cx, ey_a * unit_scale - cy)
                        w_arc = max(600.0, min(2400.0, r_w))
                        opening_pts.append((cx, cy, w_arc))
                        if eff_pure_win:
                            if window_pts_out is not None:
                                window_pts_out.append((cx, cy, w_arc))
                        elif door_pts_out is not None:
                            door_pts_out.append((cx, cy, w_arc))
                    continue

                if dt == "INSERT":
                    saw_insert_in_msp = True
                    if hasattr(ent, "attribs"):
                        for att in ent.attribs:
                            att_info = _entity_text_xy_and_string(att)
                            if att_info is not None:
                                if is_id:
                                    wx, wy = att_info[0] * unit_scale, att_info[1] * unit_scale
                                else:
                                    tx_w, ty_w, _ = m44.transform((att_info[0], att_info[1], 0.0))
                                    wx, wy = tx_w * unit_scale, ty_w * unit_scale
                                cand_ax = _clean_axis_label_candidate(att_info[2])
                                if cand_ax:
                                    axis_label_pts.append((wx, wy, cand_ax))
                    bname_up = str(dxf_ns.get("name", "") or "").upper()
                    is_door_blk, is_win_blk = _classify_block_name(bname_up, eff_pure_door, eff_pure_win)
                    if (eff_op or is_door_blk or is_win_blk) and dxf_ns.hasattr("insert"):
                        ins_p = dxf_ns.insert
                        if is_id:
                            wx, wy = float(ins_p.x) * unit_scale, float(ins_p.y) * unit_scale
                        else:
                            tx_w, ty_w, _ = m44.transform((float(ins_p.x), float(ins_p.y), 0.0))
                            wx, wy = tx_w * unit_scale, ty_w * unit_scale
                        sx_abs = abs(float(dxf_ns.get("xscale", 1.0) or 1.0)) * unit_scale
                        w_ins = min(3600.0, sx_abs) if sx_abs >= 350.0 else 1000.0
                        opening_pts.append((wx, wy, w_ins))
                        if is_win_blk:
                            if window_pts_out is not None:
                                window_pts_out.append((wx, wy, w_ins))
                        elif is_door_blk and door_pts_out is not None:
                            door_pts_out.append((wx, wy, w_ins))
                    continue

                if dt == "CIRCLE" and dxf_ns.hasattr("center"):
                    c_pt = dxf_ns.center
                    if is_id:
                        cx, cy = float(c_pt.x) * unit_scale, float(c_pt.y) * unit_scale
                    else:
                        tx_w, ty_w, _ = m44.transform((float(c_pt.x), float(c_pt.y), 0.0))
                        cx, cy = tx_w * unit_scale, ty_w * unit_scale
                    r_loc = abs(float(dxf_ns.get("radius", 0.0) or 0.0))
                    if not is_id:
                        ex_w, ey_w, _ = m44.transform((float(c_pt.x) + r_loc, float(c_pt.y), 0.0))
                        r_w = math.hypot(ex_w * unit_scale - cx, ey_w * unit_scale - cy)
                    else:
                        r_w = r_loc * unit_scale
                    if f_col and 150.0 <= 2.0 * r_w <= 3500.0:
                        d_mm = round(2.0 * r_w, 2)
                        native_cols.append(
                            {
                                "handle": h_out,
                                "x": round(cx, 3),
                                "y": round(cy, 3),
                                "width_mm": d_mm,
                                "depth_mm": d_mm,
                                "shape": "circle",
                                "rotation_deg": 0.0,
                            }
                        )
                    elif 120.0 <= r_w <= 900.0 and f_bub:
                        bubble_circles.append((cx, cy, r_w))
                    continue

                if dt in {"LWPOLYLINE", "POLYLINE"}:
                    if dt == "LWPOLYLINE":
                        pts_loc = _lwpoly_xy_points(ent)
                        is_cl = bool(ent.closed)
                    else:
                        pts_loc = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                        is_cl = bool(ent.is_closed)
                    if is_id:
                        pts_w = pts_loc if is_unit_mm else [(px * unit_scale, py * unit_scale) for px, py in pts_loc]
                    else:
                        pts_w = []
                        for px, py in pts_loc:
                            wx_p, wy_p, _ = m44.transform((px, py, 0.0))
                            pts_w.append((wx_p * unit_scale, wy_p * unit_scale))
                    if len(pts_w) < 2:
                        continue
                    closed_like = is_cl or (
                        len(pts_w) >= 4 and math.hypot(pts_w[-1][0] - pts_w[0][0], pts_w[-1][1] - pts_w[0][1]) <= 2.0
                    )
                    if f_col and closed_like and len(pts_w) >= 3:
                        cl_pts = _clean_polygon_vertices(pts_w)
                        if len(cl_pts) >= 3:
                            p_area, _, _ = _polygon_area_and_centroid(cl_pts)
                            obb = _minimum_area_obb_2d(cl_pts)
                            if obb is not None:
                                obb_cx, obb_cy, w_mm, h_mm, rot_deg, _ = obb
                                if (
                                    150.0 <= min(w_mm, h_mm)
                                    and max(w_mm, h_mm) <= 3500.0
                                    and p_area >= 0.15 * w_mm * h_mm
                                ):
                                    native_cols.append(
                                        {
                                            "handle": h_out,
                                            "x": round(obb_cx, 3),
                                            "y": round(obb_cy, 3),
                                            "width_mm": round(w_mm, 2),
                                            "depth_mm": round(h_mm, 2),
                                            "shape": "rect",
                                            "rotation_deg": rot_deg,
                                        }
                                    )
                                    continue
                    if f_ax and not closed_like and len(pts_w) == 2:
                        p0, p1 = pts_w[0], pts_w[1]
                        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) >= 500.0:
                            raw_axis_lines.append((h_out, lyr, p0[0], p0[1], p1[0], p1[1]))
                    elif f_wl:
                        for p0, p1 in zip(pts_w, pts_w[1:]):
                            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) >= 40.0:
                                raw_wall_segs.append((h_out, p0[0], p0[1], p1[0], p1[1]))
                        if closed_like and math.hypot(pts_w[-1][0] - pts_w[0][0], pts_w[-1][1] - pts_w[0][1]) >= 40.0:
                            raw_wall_segs.append((h_out, pts_w[-1][0], pts_w[-1][1], pts_w[0][0], pts_w[0][1]))
                    elif eff_op or f_zero:
                        xs_op = [p[0] for p in pts_w]
                        ys_op = [p[1] for p in pts_w]
                        xmin_op, xmax_op = min(xs_op), max(xs_op)
                        ymin_op, ymax_op = min(ys_op), max(ys_op)
                        span_op = max(xmax_op - xmin_op, ymax_op - ymin_op)
                        if eff_op and 350.0 <= span_op <= 3600.0:
                            mx_op, my_op = 0.5 * (xmin_op + xmax_op), 0.5 * (ymin_op + ymax_op)
                            opening_pts.append((mx_op, my_op, span_op))
                            if eff_pure_door and door_pts_out is not None:
                                door_pts_out.append((mx_op, my_op, span_op))
                            elif eff_pure_win and window_pts_out is not None:
                                window_pts_out.append((mx_op, my_op, span_op))
                        if not eff_pure_door and len(pts_w) <= 16:
                            poly_edges = list(zip(pts_w, pts_w[1:]))
                            if closed_like and math.hypot(pts_w[-1][0] - pts_w[0][0], pts_w[-1][1] - pts_w[0][1]) > 1.0:
                                poly_edges.append((pts_w[-1], pts_w[0]))
                            for p0, p1 in poly_edges:
                                sl_p = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                                if 250.0 <= sl_p <= 3600.0:
                                    if glazing_segs_out is not None:
                                        glazing_segs_out.append((p0[0], p0[1], p1[0], p1[1]))
                                    if not eff_pure_win and sl_p >= 350.0:
                                        cand_glazing_raw.append((p0[0], p0[1], p1[0], p1[1], eff_op))

    _scan_container(msp, [("", Matrix44(), True)])
    if saw_insert_in_msp:
        block_inserts = _collect_block_insert_transforms(doc)
        for bname, ins_list in block_inserts.items():
            if bname in doc.blocks and ins_list:
                b_up = bname.upper()
                b_is_door, b_is_win = _classify_block_name(b_up, False, False)
                xforms_b = [(ins_p, m44, _is_identity_2d_matrix(m44)) for ins_p, m44 in ins_list]
                _scan_container(doc.blocks.get(bname), xforms_b, blk_is_door=b_is_door, blk_is_win=b_is_win)

    if cand_glazing_raw:
        for gx_c, gy_c, gw_c in _detect_multiline_glazing_clusters(cand_glazing_raw):
            opening_pts.append((gx_c, gy_c, gw_c))
            if window_pts_out is not None:
                window_pts_out.append((gx_c, gy_c, gw_c))

    # Associate native axis lines with nearby endpoint bubble labels
    native_axes: list[dict[str, Any]] = []
    for h_s, lyr, x1, y1, x2, y2 in raw_axis_lines:
        ax_len = math.hypot(x2 - x1, y2 - y1)
        ux, uy = (x2 - x1) / ax_len, (y2 - y1) / ax_len
        best_lbl = ""
        best_dist = float("inf")
        for tx, ty, cand_lbl in axis_label_pts:
            d_perp = abs((tx - x1) * (-uy) + (ty - y1) * ux)
            if d_perp > 500.0:
                continue
            d_end = min(math.hypot(tx - x1, ty - y1), math.hypot(tx - x2, ty - y2))
            if d_end > 1600.0:
                continue
            in_bubble = any(math.hypot(tx - bcx, ty - bcy) <= br * 1.35 for bcx, bcy, br in bubble_circles)
            eff_d = d_end * (0.5 if in_bubble else 1.0) + d_perp
            if eff_d < best_dist:
                best_dist = eff_d
                best_lbl = cand_lbl
        orient = _axis_orientation(x1, y1, x2, y2)
        native_axes.append(
            {
                "handle": h_s,
                "layer": lyr,
                "x1": round(x1, 3),
                "y1": round(y1, 3),
                "x2": round(x2, 3),
                "y2": round(y2, 3),
                "axis_id": best_lbl if best_lbl else f"AXIS_{h_s}",
                "label": best_lbl,
                "orientation": orient,
            }
        )

    proxy_walls_norm: list[dict[str, Any]] = []
    for w in proxy_res.get("walls", ()):
        if isinstance(w, Mapping):
            proxy_walls_norm.append(
                {
                    "handle": str(w.get("handle", "")),
                    "x1": float(w["x1"]),
                    "y1": float(w["y1"]),
                    "x2": float(w["x2"]),
                    "y2": float(w["y2"]),
                    "half_thickness_mm": float(w.get("half_thickness_mm", _DEFAULT_WALL_HALF_THICKNESS_MM)),
                    "source": "proxy",
                }
            )
        else:
            proxy_walls_norm.append(
                {
                    "handle": str(w.handle),
                    "x1": float(w.x1),
                    "y1": float(w.y1),
                    "x2": float(w.x2),
                    "y2": float(w.y2),
                    "half_thickness_mm": float(w.half_thickness_mm),
                    "source": "proxy",
                }
            )

    native_walls = _collapse_native_wall_segments_to_centerlines(raw_wall_segs, proxy_walls_norm)
    return (native_axes, native_walls, native_cols, opening_pts, all_texts)


def _alpha_axis_label(idx: int) -> str:
    """Convert 0-based index to alphabetic axis label (`A, B, C, ... Z, AA, AB, ...`)."""
    out: list[str] = []
    n = idx
    while True:
        n, rem = divmod(n, 26)
        out.append(chr(ord("A") + rem))
        if n == 0:
            break
        n -= 1
    return "".join(reversed(out))


def _normalize_axes_and_grid_nodes(
    raw_axes: Sequence[Mapping[str, Any]],
    walls: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Deduplicate/normalize axes and compute pairwise `grid_nodes` + per-node wall-pass counts."""
    merged: list[dict[str, Any]] = []
    for a in raw_axes:
        x1, y1 = float(a["x1"]), float(a["y1"])
        x2, y2 = float(a["x2"]), float(a["y2"])
        al = math.hypot(x2 - x1, y2 - y1)
        if al < 100.0:
            continue
        orient = str(a.get("orientation") or _axis_orientation(x1, y1, x2, y2))
        if orient == "vertical":
            if y1 > y2:
                x1, y1, x2, y2 = x2, y2, x1, y1
        elif x1 > x2:
            x1, y1, x2, y2 = x2, y2, x1, y1
        ux, uy = (x2 - x1) / al, (y2 - y1) / al
        lbl = str(a.get("label") or "").strip()
        if lbl.startswith("AXIS_"):
            lbl = ""
        h_s = str(a.get("handle") or "")
        lyr = str(a.get("layer") or "ARCH-AXIS")

        did_merge = False
        for m in merged:
            if abs(ux * m["uy"] - uy * m["ux"]) > 0.015:
                continue
            d_perp = abs((x1 - m["x1"]) * (-m["uy"]) + (y1 - m["y1"]) * m["ux"])
            if d_perp > 25.0:
                continue
            if lbl and m["label"] and lbl != m["label"]:
                continue
            t_pts = [
                0.0,
                m["len"],
                (x1 - m["x1"]) * m["ux"] + (y1 - m["y1"]) * m["uy"],
                (x2 - m["x1"]) * m["ux"] + (y2 - m["y1"]) * m["uy"],
            ]
            t_lo, t_hi = min(t_pts), max(t_pts)
            nx1, ny1 = m["x1"] + m["ux"] * t_lo, m["y1"] + m["uy"] * t_lo
            nx2, ny2 = m["x1"] + m["ux"] * t_hi, m["y1"] + m["uy"] * t_hi
            m["x1"], m["y1"], m["x2"], m["y2"] = nx1, ny1, nx2, ny2
            m["len"] = math.hypot(nx2 - nx1, ny2 - ny1)
            if not m["label"] and lbl:
                m["label"] = lbl
            did_merge = True
            break

        if not did_merge:
            merged.append(
                {
                    "handle": h_s,
                    "layer": lyr,
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "ux": ux,
                    "uy": uy,
                    "len": al,
                    "label": lbl,
                    "orientation": orient,
                }
            )

    vert = sorted([m for m in merged if m["orientation"] == "vertical"], key=lambda m: 0.5 * (m["x1"] + m["x2"]))
    horiz = sorted([m for m in merged if m["orientation"] == "horizontal"], key=lambda m: 0.5 * (m["y1"] + m["y2"]))
    incl = sorted([m for m in merged if m["orientation"] == "inclined"], key=lambda m: (round(m["x1"], 1), round(m["y1"], 1)))

    used_v = {m["label"] for m in vert if m["label"]}
    next_v_num = 1
    for m in vert:
        if not m["label"]:
            while str(next_v_num) in used_v:
                next_v_num += 1
            m["label"] = str(next_v_num)
            used_v.add(m["label"])
            next_v_num += 1

    used_h = {m["label"] for m in horiz if m["label"]}
    next_h_idx = 0
    for m in horiz:
        if not m["label"]:
            while _alpha_axis_label(next_h_idx) in used_h:
                next_h_idx += 1
            m["label"] = _alpha_axis_label(next_h_idx)
            used_h.add(m["label"])
            next_h_idx += 1

    used_i = {m["label"] for m in incl if m["label"]}
    next_i_num = 1
    for m in incl:
        if not m["label"]:
            while f"I{next_i_num}" in used_i:
                next_i_num += 1
            m["label"] = f"I{next_i_num}"
            used_i.add(m["label"])
            next_i_num += 1

    used_ids: set[str] = set()
    axes_out: list[dict[str, Any]] = []
    ordered_internal = vert + horiz + incl
    for idx, m in enumerate(ordered_internal, start=1):
        base_id = m["label"] or f"AX{idx:02d}"
        aid = base_id
        dup_k = 2
        while aid in used_ids:
            aid = f"{base_id}_{dup_k}"
            dup_k += 1
        used_ids.add(aid)
        m["axis_id"] = aid
        axes_out.append(
            {
                "axis_id": aid,
                "label": m["label"],
                "orientation": m["orientation"],
                "x1": round(m["x1"], 3),
                "y1": round(m["y1"], 3),
                "x2": round(m["x2"], 3),
                "y2": round(m["y2"], 3),
                "handle": m["handle"],
                "layer": m["layer"],
            }
        )

    # Pairwise intersections of non-parallel axes
    grid_nodes: list[dict[str, Any]] = []
    seen_node_hash: dict[tuple[int, int], list[tuple[float, float]]] = {}
    seen_node_ids: set[str] = set()

    for i in range(len(ordered_internal)):
        ai = ordered_internal[i]
        for j in range(i + 1, len(ordered_internal)):
            aj = ordered_internal[j]
            sin_ang = abs(ai["ux"] * aj["uy"] - ai["uy"] * aj["ux"])
            if sin_ang < 0.087:
                continue
            inter = _line_intersection_2d((ai["x1"], ai["y1"]), (ai["ux"], ai["uy"]), (aj["x1"], aj["y1"]), (aj["ux"], aj["uy"]))
            if inter is None:
                continue
            ix, iy = inter
            ext_i = max(2500.0, 0.25 * ai["len"])
            ext_j = max(2500.0, 0.25 * aj["len"])
            ti = (ix - ai["x1"]) * ai["ux"] + (iy - ai["y1"]) * ai["uy"]
            tj = (ix - aj["x1"]) * aj["ux"] + (iy - aj["y1"]) * aj["uy"]
            if not (-ext_i <= ti <= ai["len"] + ext_i and -ext_j <= tj <= aj["len"] + ext_j):
                continue
            nbx_g, nby_g = int(math.floor(ix / 10.0)), int(math.floor(iy / 10.0))
            dup_node = False
            for dgx in (-1, 0, 1):
                for dgy in (-1, 0, 1):
                    for px, py in seen_node_hash.get((nbx_g + dgx, nby_g + dgy), ()):
                        if math.hypot(ix - px, iy - py) <= 2.0:
                            dup_node = True
                            break
                    if dup_node:
                        break
                if dup_node:
                    break
            if dup_node:
                continue
            seen_node_hash.setdefault((nbx_g, nby_g), []).append((ix, iy))

            if ai["orientation"] == "horizontal" and aj["orientation"] == "vertical":
                h_ax, v_ax = ai, aj
            elif aj["orientation"] == "horizontal" and ai["orientation"] == "vertical":
                h_ax, v_ax = aj, ai
            elif abs(ai["ux"]) >= abs(aj["ux"]):
                h_ax, v_ax = ai, aj
            else:
                h_ax, v_ax = aj, ai

            raw_nid = f"{h_ax['label']}-{v_ax['label']}"
            nid = raw_nid
            nk = 2
            while nid in seen_node_ids:
                nid = f"{raw_nid}_{nk}"
                nk += 1
            seen_node_ids.add(nid)
            grid_nodes.append(
                {
                    "node_id": nid,
                    "x_axis_id": v_ax["axis_id"],
                    "y_axis_id": h_ax["axis_id"],
                    "x_mm": round(ix, 3),
                    "y_mm": round(iy, 3),
                    "xy_mm": [round(ix, 3), round(iy, 3)],
                }
            )

    grid_nodes.sort(key=lambda gn: (round(gn["y_mm"], 1), round(gn["x_mm"], 1), gn["node_id"]))

    wall_pass_count: dict[str, int] = {}
    if grid_nodes and walls:
        max_pass_r = max((max(float(w["half_thickness_mm"]) + 150.0, 400.0) for w in walls), default=400.0)
        wp_grid = _FastSegGrid2D(cell_size_mm=4500.0)
        for idx_w, w in enumerate(walls):
            wp_grid.insert_segment(idx_w, float(w["x1"]), float(w["y1"]), float(w["x2"]), float(w["y2"]), pad=0.0)
        for gn in grid_nodes:
            gx, gy = gn["x_mm"], gn["y_mm"]
            cnt = 0
            for idx_w in wp_grid.query_aabb(gx - max_pass_r, gy - max_pass_r, gx + max_pass_r, gy + max_pass_r):
                w = walls[idx_w]
                d_w, _, _, _ = _point_to_segment_dist_and_proj(gx, gy, w["x1"], w["y1"], w["x2"], w["y2"])
                if d_w <= max(w["half_thickness_mm"] + 150.0, 400.0):
                    cnt += 1
            wall_pass_count[gn["node_id"]] = cnt
    elif grid_nodes:
        for gn in grid_nodes:
            wall_pass_count[gn["node_id"]] = 0

    return (axes_out, grid_nodes, wall_pass_count)


def _compute_wall_corner_junctions(walls: Sequence[Mapping[str, Any]], tol_mm: float = 450.0) -> list[tuple[float, float]]:
    """Compute approximate pairwise L/T/X wall centerline intersections via 2D spatial grid."""
    junctions: list[tuple[float, float]] = []
    n_w = len(walls)
    if n_w < 2:
        return junctions

    seg_grid = _FastSegGrid2D(cell_size_mm=4500.0)
    dirs_lens: list[tuple[float, float, float]] = []
    for i, wi in enumerate(walls):
        li = math.hypot(wi["x2"] - wi["x1"], wi["y2"] - wi["y1"])
        if li < 1.0:
            dirs_lens.append((1.0, 0.0, 0.0))
            continue
        uxi, uyi = (wi["x2"] - wi["x1"]) / li, (wi["y2"] - wi["y1"]) / li
        dirs_lens.append((uxi, uyi, li))
        seg_grid.insert_segment(i, wi["x1"], wi["y1"], wi["x2"], wi["y2"], pad=tol_mm)

    jct_hash: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for i in range(n_w):
        uxi, uyi, li = dirs_lens[i]
        if li < 1.0:
            continue
        wi = walls[i]
        cand_js = seg_grid.query_aabb(
            min(wi["x1"], wi["x2"]) - tol_mm,
            min(wi["y1"], wi["y2"]) - tol_mm,
            max(wi["x1"], wi["x2"]) + tol_mm,
            max(wi["y1"], wi["y2"]) + tol_mm,
        )
        for j in cand_js:
            if j <= i:
                continue
            uxj, uyj, lj = dirs_lens[j]
            if lj < 1.0 or abs(uxi * uyj - uyi * uxj) < 0.15:
                continue
            wj = walls[j]
            inter = _line_intersection_2d((wi["x1"], wi["y1"]), (uxi, uyi), (wj["x1"], wj["y1"]), (uxj, uyj))
            if inter is None:
                continue
            ix, iy = inter
            ti = (ix - wi["x1"]) * uxi + (iy - wi["y1"]) * uyi
            tj = (ix - wj["x1"]) * uxj + (iy - wj["y1"]) * uyj
            if -tol_mm <= ti <= li + tol_mm and -tol_mm <= tj <= lj + tol_mm:
                jb_x, jb_y = int(math.floor(ix / 60.0)), int(math.floor(iy / 60.0))
                dup = False
                for dx_b in (-1, 0, 1):
                    for dy_b in (-1, 0, 1):
                        for jx, jy in jct_hash.get((jb_x + dx_b, jb_y + dy_b), ()):
                            if math.hypot(ix - jx, iy - jy) <= 30.0:
                                dup = True
                                break
                        if dup:
                            break
                    if dup:
                        break
                if not dup:
                    jct_hash.setdefault((jb_x, jb_y), []).append((ix, iy))
                    junctions.append((ix, iy))
    return junctions


def _snap_columns_to_grid(
    raw_cols: Sequence[Mapping[str, Any]],
    axes: Sequence[Mapping[str, Any]],
    grid_nodes: Sequence[Mapping[str, Any]],
    wall_pass_count: Mapping[str, int],
    wall_junctions: Sequence[tuple[float, float]],
    *,
    axis_snap_tol_mm: float,
) -> list[dict[str, Any]]:
    """Snap architectural/structural columns (including eccentrically offset columns) to grid nodes, axes, or junctions."""
    sorted_cols = sorted(raw_cols, key=lambda c: (round(float(c["y"]), -2), round(float(c["x"]), -2), float(c["x"])))
    out_cols: list[dict[str, Any]] = []

    for idx, col in enumerate(sorted_cols, start=1):
        cid = f"C{idx:02d}"
        cx = float(col["x"])
        cy = float(col["y"])
        w_mm = float(col["width_mm"])
        d_mm = float(col["depth_mm"])
        half_w = 0.5 * w_mm
        half_d = 0.5 * d_mm
        rot_rad = math.radians(float(col.get("rotation_deg", 0.0) or 0.0))
        cos_r, sin_r = math.cos(rot_rad), math.sin(rot_rad)
        shape = str(col.get("shape", "rect"))
        handle_s = str(col.get("handle", ""))

        def _local_footprint_excess(px: float, py: float) -> tuple[float, float, float, float]:
            dx_w, dy_w = px - cx, py - cy
            lx = dx_w * cos_r + dy_w * sin_r
            ly = -dx_w * sin_r + dy_w * cos_r
            if shape == "circle":
                r_col = 0.5 * max(w_mm, d_mm)
                c_dist = math.hypot(dx_w, dy_w)
                f_dist = max(0.0, c_dist - r_col)
                return (abs(lx), abs(ly), f_dist, c_dist)
            ex = max(0.0, abs(lx) - half_w)
            ey = max(0.0, abs(ly) - half_d)
            return (abs(lx), abs(ly), math.hypot(ex, ey), math.hypot(dx_w, dy_w))

        # 1. Evaluate candidate `grid_nodes` inside expanded column bounding box
        node_cands: list[tuple[float, float, float, dict[str, Any]]] = []  # (score, f_dist, c_dist, gn)
        for gn in grid_nodes:
            gx, gy = gn["x_mm"], gn["y_mm"]
            alx, aly, f_dist, c_dist = _local_footprint_excess(gx, gy)
            if alx <= half_w + axis_snap_tol_mm and aly <= half_d + axis_snap_tol_mm and f_dist <= axis_snap_tol_mm * 1.25:
                w_deg = wall_pass_count.get(gn["node_id"], 0)
                # Lower effective cost is better; wall junctions passing through `(gx, gy)` pull eccentric columns strongly
                eff_cost = f_dist * 2.2 + c_dist * 0.45 - min(w_deg, 4) * 35.0
                node_cands.append((eff_cost, f_dist, c_dist, gn))

        if node_cands:
            node_cands.sort(key=lambda item: item[0])
            best_cost, best_f, best_c, best_gn = node_cands[0]
            ambig_cnt = sum(1 for item in node_cands[1:] if item[1] <= axis_snap_tol_mm and item[0] <= best_cost + 150.0)
            sx, sy = best_gn["x_mm"], best_gn["y_mm"]
            w_deg = wall_pass_count.get(best_gn["node_id"], 0)
            max_span = max(math.hypot(half_w, half_d) + axis_snap_tol_mm, 1.0)
            if best_f <= 20.0:
                conf = 0.96 - 0.08 * min(1.0, best_c / max_span) + (0.04 if w_deg >= 2 else 0.0)
                if best_c <= 1.0 and ambig_cnt == 0:
                    conf = 1.0
            else:
                conf = 0.89 - 0.24 * min(1.0, best_f / max(axis_snap_tol_mm, 1.0)) + (0.03 if w_deg >= 2 else 0.0)
            if ambig_cnt > 0:
                conf = max(0.50, conf - 0.15 * min(ambig_cnt, 2))
            conf = min(1.0, max(0.0, conf))
            out_cols.append(
                {
                    "column_id": cid,
                    "handle": handle_s,
                    "shape": shape,
                    "raw_xy_mm": [round(cx, 3), round(cy, 3)],
                    "snapped_xy_mm": [round(sx, 3), round(sy, 3)],
                    "width_mm": round(w_mm, 2),
                    "depth_mm": round(d_mm, 2),
                    "snapped_node_id": best_gn["node_id"],
                    "snapped_axis_id": best_gn["node_id"],
                    "snapped_x_axis": best_gn["x_axis_id"],
                    "snapped_y_axis": best_gn["y_axis_id"],
                    "offset_vec_mm": [round(cx - sx, 3), round(cy - sy, 3)],
                    "offset_mm": round(math.hypot(cx - sx, cy - sy), 3),
                    "snap_mode": "grid_node",
                    "snap_confidence": round(conf, 4),
                    "ambiguous_candidates": ambig_cnt,
                }
            )
            continue

        # 2. Fallback: Single axis snap
        axis_cands: list[tuple[float, float, float, float, dict[str, Any]]] = []
        for ax in axes:
            d_ax, qx, qy, _ = _point_to_segment_dist_and_proj(cx, cy, ax["x1"], ax["y1"], ax["x2"], ax["y2"])
            _, _, f_dist, _ = _local_footprint_excess(qx, qy)
            if f_dist <= axis_snap_tol_mm:
                axis_cands.append((f_dist * 2.0 + d_ax * 0.5, f_dist, qx, qy, ax))

        if axis_cands:
            axis_cands.sort(key=lambda item: item[0])
            best_acost, best_af, sx, sy, best_ax = axis_cands[0]
            ambig_ax = sum(1 for item in axis_cands[1:] if item[0] <= best_acost + 120.0)
            orient = best_ax["orientation"]
            aid = best_ax["axis_id"]
            if orient == "vertical":
                s_axis_id = f"X:{aid}"
                sx_id, sy_id = aid, None
            elif orient == "horizontal":
                s_axis_id = f"Y:{aid}"
                sx_id, sy_id = None, aid
            else:
                s_axis_id = f"AXIS:{aid}"
                sx_id, sy_id = None, None
            conf = max(0.55, min(0.88, 0.86 - 0.22 * (best_af / max(axis_snap_tol_mm, 1.0)) - 0.12 * ambig_ax))
            out_cols.append(
                {
                    "column_id": cid,
                    "handle": handle_s,
                    "shape": shape,
                    "raw_xy_mm": [round(cx, 3), round(cy, 3)],
                    "snapped_xy_mm": [round(sx, 3), round(sy, 3)],
                    "width_mm": round(w_mm, 2),
                    "depth_mm": round(d_mm, 2),
                    "snapped_node_id": None,
                    "snapped_axis_id": s_axis_id,
                    "snapped_x_axis": sx_id,
                    "snapped_y_axis": sy_id,
                    "offset_vec_mm": [round(cx - sx, 3), round(cy - sy, 3)],
                    "offset_mm": round(math.hypot(cx - sx, cy - sy), 3),
                    "snap_mode": "single_axis",
                    "snap_confidence": round(conf, 4),
                    "ambiguous_candidates": ambig_ax,
                }
            )
            continue

        # 3. Fallback: Wall-corner junction snap
        jct_cands: list[tuple[float, float, float, float]] = []
        for jx, jy in wall_junctions:
            alx, aly, f_dist, c_dist = _local_footprint_excess(jx, jy)
            if alx <= half_w + axis_snap_tol_mm and aly <= half_d + axis_snap_tol_mm and f_dist <= axis_snap_tol_mm:
                jct_cands.append((f_dist * 2.0 + c_dist * 0.5, f_dist, jx, jy))

        if jct_cands:
            jct_cands.sort(key=lambda item: item[0])
            best_jcost, best_jf, sx, sy = jct_cands[0]
            ambig_j = sum(1 for item in jct_cands[1:] if item[0] <= best_jcost + 120.0)
            conf = max(0.50, min(0.85, 0.82 - 0.22 * (best_jf / max(axis_snap_tol_mm, 1.0)) - 0.12 * ambig_j))
            out_cols.append(
                {
                    "column_id": cid,
                    "handle": handle_s,
                    "shape": shape,
                    "raw_xy_mm": [round(cx, 3), round(cy, 3)],
                    "snapped_xy_mm": [round(sx, 3), round(sy, 3)],
                    "width_mm": round(w_mm, 2),
                    "depth_mm": round(d_mm, 2),
                    "snapped_node_id": None,
                    "snapped_axis_id": "WALL_JCT",
                    "snapped_x_axis": None,
                    "snapped_y_axis": None,
                    "offset_vec_mm": [round(cx - sx, 3), round(cy - sy, 3)],
                    "offset_mm": round(math.hypot(cx - sx, cy - sy), 3),
                    "snap_mode": "wall_junction",
                    "snap_confidence": round(conf, 4),
                    "ambiguous_candidates": ambig_j,
                }
            )
            continue

        # 4. Unsnapped freestanding column
        out_cols.append(
            {
                "column_id": cid,
                "handle": handle_s,
                "shape": shape,
                "raw_xy_mm": [round(cx, 3), round(cy, 3)],
                "snapped_xy_mm": [round(cx, 3), round(cy, 3)],
                "width_mm": round(w_mm, 2),
                "depth_mm": round(d_mm, 2),
                "snapped_node_id": None,
                "snapped_axis_id": "UNSNAPPED",
                "snapped_x_axis": None,
                "snapped_y_axis": None,
                "offset_vec_mm": [0.0, 0.0],
                "offset_mm": 0.0,
                "snap_mode": "unsnapped",
                "snap_confidence": 0.0,
                "ambiguous_candidates": 0,
            }
        )

    return out_cols


_OPEN_CELL = 2800.0
_OpeningGrid = dict[tuple[int, int], list[tuple[float, float, float]]]


def _index_openings(points: Sequence[tuple[float, float, float]]) -> _OpeningGrid:
    grid: _OpeningGrid = {}
    for x, y, width in points:
        grid.setdefault((math.floor(x / _OPEN_CELL), math.floor(y / _OPEN_CELL)), []).append((x, y, width))
    return grid


def _opening_width_near(grid: _OpeningGrid, mx: float, my: float) -> float:
    if not grid:
        return 0.0
    obx, oby = math.floor(mx / _OPEN_CELL), math.floor(my / _OPEN_CELL)
    best = 0.0
    for dox in (-1, 0, 1):
        for doy in (-1, 0, 1):
            for ox, oy, ow in grid.get((obx + dox, oby + doy), ()):
                if ow > best and math.hypot(ox - mx, oy - my) <= max(0.75 * ow, 900.0):
                    best = ow
    return best


def _heal_wall_centerlines(
    raw_walls: Sequence[Mapping[str, Any]],
    snapped_columns: Sequence[Mapping[str, Any]],
    opening_pts: Sequence[tuple[float, float, float]],
    *,
    wall_gap_heal_mm: float,
    healed_doorways_out: list[tuple[float, float, float]] | None = None,
    door_pts_in: Sequence[tuple[float, float, float]] = (),
    window_pts_in: Sequence[tuple[float, float, float]] = (),
    glazing_segs_in: Sequence[tuple[float, float, float, float]] = (),
) -> list[dict[str, Any]]:
    """Direction-preserving healing of wall endpoints across columns, L-corners, T-junctions, and openings."""
    walls = [
        {
            "handle": str(w.get("handle", "")),
            "x1": float(w["x1"]),
            "y1": float(w["y1"]),
            "x2": float(w["x2"]),
            "y2": float(w["y2"]),
            "half_thickness_mm": float(w.get("half_thickness_mm", _DEFAULT_WALL_HALF_THICKNESS_MM)),
            "source": str(w.get("source", "proxy")),
        }
        for w in raw_walls
        if math.hypot(float(w["x2"]) - float(w["x1"]), float(w["y2"]) - float(w["y1"])) >= 20.0
    ]
    n_w = len(walls)
    if n_w == 0:
        return []

    def _endpoint_column_reach(px: float, py: float) -> tuple[float, tuple[float, float] | None]:
        """Return `(allowed_ext_mm, snapped_anchor_xy)` if `(px, py)` touches or sits near a column."""
        if not snapped_columns:
            return (wall_gap_heal_mm, None)
        best_ext = wall_gap_heal_mm
        best_anchor: tuple[float, float] | None = None
        best_d = float("inf")
        for col in snapped_columns:
            cx, cy = col["raw_xy_mm"]
            hw, hd = 0.5 * col["width_mm"], 0.5 * col["depth_mm"]
            ex = max(0.0, abs(px - cx) - hw)
            ey = max(0.0, abs(py - cy) - hd)
            f_d = math.hypot(ex, ey)
            if f_d <= wall_gap_heal_mm:
                reach = max(col["width_mm"], col["depth_mm"]) + wall_gap_heal_mm
                if f_d < best_d:
                    best_d = f_d
                    best_ext = max(best_ext, reach)
                    best_anchor = (col["snapped_xy_mm"][0], col["snapped_xy_mm"][1])
        return (best_ext, best_anchor)

    def _calc_seg_dir(w: Mapping[str, Any]) -> tuple[float, float, float]:
        dx, dy = w["x2"] - w["x1"], w["y2"] - w["y1"]
        ln = math.hypot(dx, dy)
        if ln <= 1e-6:
            return (1.0, 0.0, 0.0)
        return (dx / ln, dy / ln, ln)

    def _calc_ang_bucket(ux: float, uy: float, ln: float) -> int:
        if ln < 1.0:
            return 0
        if uy < -1e-12 or (abs(uy) <= 1e-12 and ux < 0.0):
            ux, uy = -ux, -uy
        theta = math.atan2(uy, ux) % math.pi
        if theta >= math.pi or theta < 0.0:
            theta = 0.0
        return int(math.floor(((theta + _WALL_ANG_HALF_STEP) % math.pi) / _WALL_ANG_STEP)) % _N_WALL_ANG_BUCKETS

    dirs_cache: list[tuple[float, float, float]] = [_calc_seg_dir(w) for w in walls]
    ang_cache: list[int] = [_calc_ang_bucket(u, v, l) for u, v, l in dirs_cache]

    def _end_xy(w: Mapping[str, Any], ei: int) -> tuple[float, float]:
        return (w["x1"], w["y1"]) if ei == 0 else (w["x2"], w["y2"])

    ep_grid_s1: dict[tuple[int, int], list[int]] | None = None
    ep_cell_s1 = 3000.0
    ep_grid_s2: dict[tuple[int, int], list[int]] | None = None
    ep_cell_s2 = 3000.0

    def _set_end_xy(idx_w: int, ei: int, nx: float, ny: float) -> None:
        w = walls[idx_w]
        if ei == 0:
            w["x1"], w["y1"] = nx, ny
        else:
            w["x2"], w["y2"] = nx, ny
        d_new = _calc_seg_dir(w)
        dirs_cache[idx_w] = d_new
        ang_cache[idx_w] = _calc_ang_bucket(d_new[0], d_new[1], d_new[2])
        if ep_grid_s1 is not None:
            ek_cell = (int(math.floor(nx / ep_cell_s1)), int(math.floor(ny / ep_cell_s1)))
            lst_ep = ep_grid_s1.setdefault(ek_cell, [])
            if not lst_ep or lst_ep[-1] != idx_w:
                lst_ep.append(idx_w)
        if ep_grid_s2 is not None:
            ek_cell2 = (int(math.floor(nx / ep_cell_s2)), int(math.floor(ny / ep_cell_s2)))
            lst_ep2 = ep_grid_s2.setdefault(ek_cell2, [])
            if not lst_ep2 or lst_ep2[-1] != idx_w:
                lst_ep2.append(idx_w)

    def _outward_dir_idx(idx_w: int, ei: int) -> tuple[float, float]:
        ux, uy, _ = dirs_cache[idx_w]
        return (-ux, -uy) if ei == 0 else (ux, uy)

    # Spatial indices for openings, explicit doors, explicit windows, and glazing lines
    open_cell = _OPEN_CELL
    open_grid = _index_openings(opening_pts)
    door_heal_grid = _index_openings(door_pts_in)
    win_heal_grid = _index_openings(window_pts_in)

    glaz_heal_grid: _FastSegGrid2D | None = None
    if glazing_segs_in:
        glaz_heal_grid = _FastSegGrid2D(cell_size_mm=2800.0)
        for idx_gl, (gx1, gy1, gx2, gy2) in enumerate(glazing_segs_in):
            glaz_heal_grid.insert_segment(idx_gl, gx1, gy1, gx2, gy2, pad=0.0)

    def _min_dist_in_grid(
        grid_map: dict[tuple[int, int], list[tuple[float, float, float]]],
        mx: float,
        my: float,
        w_ux: float,
        w_uy: float,
        gap_span_mm: float,
        half_thk_mm: float,
    ) -> float | None:
        if not grid_map:
            return None
        obx = int(math.floor(mx / open_cell))
        oby = int(math.floor(my / open_cell))
        base_r = max(0.65 * gap_span_mm, 650.0)
        best_d: float | None = None
        for dox in (-1, 0, 1):
            for doy in (-1, 0, 1):
                for ox, oy, ow in grid_map.get((obx + dox, oby + doy), ()):
                    dx_o = ox - mx
                    dy_o = oy - my
                    d_perp = abs(-dx_o * w_uy + dy_o * w_ux)
                    if d_perp > max(half_thk_mm + 250.0, min(680.0, 0.55 * ow)):
                        continue
                    d_eucl = math.hypot(dx_o, dy_o)
                    if d_eucl <= max(base_r, 0.75 * ow):
                        if best_d is None or d_eucl < best_d:
                            best_d = d_eucl
        return best_d

    def _has_parallel_glazing_in_gap(
        px_a: float,
        py_a: float,
        px_b: float,
        py_b: float,
        wall_ux: float,
        wall_uy: float,
        gap_span_mm: float,
        half_thk_mm: float,
    ) -> bool:
        if glaz_heal_grid is None or gap_span_mm < 250.0:
            return False
        dx_ab, dy_ab = px_b - px_a, py_b - py_a
        ab_len = math.hypot(dx_ab, dy_ab)
        if ab_len > 1.0:
            gux, guy = dx_ab / ab_len, dy_ab / ab_len
            span_eff = ab_len
        else:
            gux, guy = wall_ux, wall_uy
            span_eff = gap_span_mm
        max_perp = max(half_thk_mm + 200.0, 320.0)
        s_offsets: list[float] = []
        for idx_gl in glaz_heal_grid.iter_aabb(
            min(px_a, px_b) - max_perp,
            min(py_a, py_b) - max_perp,
            max(px_a, px_b) + max_perp,
            max(py_a, py_b) + max_perp,
        ):
            gx1, gy1, gx2, gy2 = glazing_segs_in[idx_gl]
            gl_len = math.hypot(gx2 - gx1, gy2 - gy1)
            if gl_len < 200.0:
                continue
            lux, luy = (gx2 - gx1) / gl_len, (gy2 - gy1) / gl_len
            if abs(lux * guy - luy * gux) > 0.12:
                continue
            s_mid = -guy * (0.5 * (gx1 + gx2) - px_a) + gux * (0.5 * (gy1 + gy2) - py_a)
            if abs(s_mid) > max_perp:
                continue
            ta = (gx1 - px_a) * gux + (gy1 - py_a) * guy
            tb = (gx2 - px_a) * gux + (gy2 - py_a) * guy
            t_lo, t_hi = (ta, tb) if ta <= tb else (tb, ta)
            ov = min(span_eff, t_hi) - max(0.0, t_lo)
            if ov >= 0.50 * min(span_eff, gl_len):
                if any(abs(s_mid - prev_s) >= 8.0 for prev_s in s_offsets):
                    return True
                s_offsets.append(s_mid)
        return False

    # Step 1: Collinear wall bridging across columns, small gaps, and explicit openings
    # Indexed by 2D endpoint spatial cells + zero-aligned cyclic angle buckets (zero static-normal global drift!)
    collinear_tol_perp = max(40.0, min(120.0, 0.45 * wall_gap_heal_mm))
    max_col_span = max((max(c["width_mm"], c["depth_mm"]) for c in snapped_columns), default=0.0)
    max_open_w = max((ow for _ox, _oy, ow in opening_pts), default=0.0)
    max_bridge_global = max(max(2600.0, 1.25 * max_open_w) if opening_pts else 0.0, 1.5 * (max_col_span + wall_gap_heal_mm))
    ep_cell_s1 = max(3000.0, max_bridge_global + collinear_tol_perp + 100.0)
    ep_grid_s1 = {}
    for idx_w, w_item in enumerate(walls):
        if dirs_cache[idx_w][2] < 1.0:
            continue
        k1 = (int(math.floor(w_item["x1"] / ep_cell_s1)), int(math.floor(w_item["y1"] / ep_cell_s1)))
        k2 = (int(math.floor(w_item["x2"] / ep_cell_s1)), int(math.floor(w_item["y2"] / ep_cell_s1)))
        ep_grid_s1.setdefault(k1, []).append(idx_w)
        if k2 != k1:
            ep_grid_s1.setdefault(k2, []).append(idx_w)

    for i in range(n_w):
        uxi, uyi, li = dirs_cache[i]
        if li < 1.0:
            continue
        ab_i = ang_cache[i]

        for ei in (0, 1):
            px_i, py_i = _end_xy(walls[i], ei)
            ebx = int(math.floor(px_i / ep_cell_s1))
            eby = int(math.floor(py_i / ep_cell_s1))
            cand_col_set: set[int] = set()
            for dex in (-1, 0, 1):
                for dey in (-1, 0, 1):
                    for j_cand in ep_grid_s1.get((ebx + dex, eby + dey), ()):
                        if j_cand > i:
                            dab_j = (ang_cache[j_cand] - ab_i) % _N_WALL_ANG_BUCKETS
                            if dab_j in (0, 1, _N_WALL_ANG_BUCKETS - 1):
                                cand_col_set.add(j_cand)
            if not cand_col_set:
                continue
            cand_col_js = sorted(cand_col_set)

            out_ix, out_iy = _outward_dir_idx(i, ei)
            ext_i, anch_i = _endpoint_column_reach(px_i, py_i)

            best_mate: tuple[float, int, int, tuple[float, float] | None, bool, float, float] | None = None
            for j in cand_col_js:
                uxj, uyj, lj = dirs_cache[j]
                if lj < 1.0 or abs(uxi * uyj - uyi * uxj) > 0.035:
                    continue
                wj = walls[j]
                for ej in (0, 1):
                    px_j, py_j = (wj["x1"], wj["y1"]) if ej == 0 else (wj["x2"], wj["y2"])
                    if abs(px_j - px_i) + abs(py_j - py_i) > 4200.0 and not opening_pts and not snapped_columns:
                        continue
                    out_jx, out_jy = (-uxj, -uyj) if ej == 0 else (uxj, uyj)
                    # Outward rays must oppose each other (facing endpoints)
                    if out_ix * out_jx + out_iy * out_jy > -0.85:
                        continue
                    # Exact mutual perpendicular distance evaluated directly between facing endpoints `(px_i, py_i)` & `(px_j, py_j)`
                    d_perp_i = abs((px_j - px_i) * (-uyi) + (py_j - py_i) * uxi)
                    d_perp_j = abs((px_i - px_j) * (-uyj) + (py_i - py_j) * uxj)
                    if max(d_perp_i, d_perp_j) > collinear_tol_perp:
                        continue
                    t_fwd = (px_j - px_i) * out_ix + (py_j - py_i) * out_iy
                    if t_fwd < -20.0:
                        continue
                    ext_j, anch_j = _endpoint_column_reach(px_j, py_j)
                    mx, my = 0.5 * (px_i + px_j), 0.5 * (py_i + py_j)
                    open_w = _opening_width_near(open_grid, mx, my)
                    has_opening = open_w > 0.0
                    max_bridge = max(ext_i, ext_j) + (0.5 * min(ext_i, ext_j))
                    if has_opening:
                        max_bridge = max(max_bridge, 2600.0, 1.25 * open_w)
                    if t_fwd <= max_bridge:
                        if best_mate is None or abs(t_fwd) < best_mate[0]:
                            best_mate = (abs(t_fwd), j, ej, anch_i or anch_j, has_opening, px_j, py_j)

            if best_mate is not None:
                gap_span, j_m, ej_m, anch, had_open, orig_px_j, orig_py_j = best_mate
                orig_px_i, orig_py_i = px_i, py_i
                if anch is not None:
                    t_a = (anch[0] - orig_px_i) * out_ix + (anch[1] - orig_py_i) * out_iy
                    jx_new, jy_new = orig_px_i + out_ix * t_a, orig_py_i + out_iy * t_a
                else:
                    t_mid = 0.5 * ((orig_px_j - orig_px_i) * out_ix + (orig_py_j - orig_py_i) * out_iy)
                    jx_new, jy_new = orig_px_i + out_ix * t_mid, orig_py_i + out_iy * t_mid
                _set_end_xy(i, ei, jx_new, jy_new)
                _set_end_xy(j_m, ej_m, jx_new, jy_new)
                if healed_doorways_out is not None and (had_open or (anch is None and gap_span >= 350.0)):
                    # Semantic decoupling: ONLY walk-through doorways (never WINDOW layer/block/parallel glazing!)
                    half_thk_gap = max(walls[i]["half_thickness_mm"], walls[j_m]["half_thickness_mm"])
                    d_door = _min_dist_in_grid(door_heal_grid, jx_new, jy_new, uxi, uyi, gap_span, half_thk_gap)
                    d_win = _min_dist_in_grid(win_heal_grid, jx_new, jy_new, uxi, uyi, gap_span, half_thk_gap)
                    if d_win is not None and (d_door is None or d_win + 50.0 < d_door):
                        is_door_gap = False
                    elif d_door is not None:
                        is_door_gap = True
                    else:
                        is_door_gap = not _has_parallel_glazing_in_gap(
                            orig_px_i,
                            orig_py_i,
                            orig_px_j,
                            orig_py_j,
                            uxi,
                            uyi,
                            gap_span,
                            half_thk_gap,
                        )
                    if is_door_gap:
                        healed_doorways_out.append((jx_new, jy_new, max(gap_span, 600.0)))

    ep_grid_s1 = None

    # Step 2: Non-parallel L-corner endpoint line-intersection snapping (via 2D endpoint spatial cells)
    connected_end: set[tuple[int, int]] = set()
    corner_pad = wall_gap_heal_mm + max_col_span
    ep_cell_s2 = max(3000.0, 2.0 * corner_pad + 100.0)
    ep_grid_s2 = {}
    for idx_w, w_item in enumerate(walls):
        if dirs_cache[idx_w][2] < 1.0:
            continue
        k1_s2 = (int(math.floor(w_item["x1"] / ep_cell_s2)), int(math.floor(w_item["y1"] / ep_cell_s2)))
        k2_s2 = (int(math.floor(w_item["x2"] / ep_cell_s2)), int(math.floor(w_item["y2"] / ep_cell_s2)))
        ep_grid_s2.setdefault(k1_s2, []).append(idx_w)
        if k2_s2 != k1_s2:
            ep_grid_s2.setdefault(k2_s2, []).append(idx_w)

    for i in range(n_w):
        uxi, uyi, li = dirs_cache[i]
        if li < 1.0:
            continue
        ab_i2 = ang_cache[i]
        wi = walls[i]
        cand_s2_set: set[int] = set()
        for px_e, py_e in ((wi["x1"], wi["y1"]), (wi["x2"], wi["y2"])):
            bx_e = int(math.floor(px_e / ep_cell_s2))
            by_e = int(math.floor(py_e / ep_cell_s2))
            for dex in (-1, 0, 1):
                for dey in (-1, 0, 1):
                    for j_c in ep_grid_s2.get((bx_e + dex, by_e + dey), ()):
                        if j_c > i and ((ang_cache[j_c] - ab_i2) % _N_WALL_ANG_BUCKETS) not in (0, 1, _N_WALL_ANG_BUCKETS - 1):
                            cand_s2_set.add(j_c)
        if not cand_s2_set:
            continue
        for j in sorted(cand_s2_set):
            uxj, uyj, lj = dirs_cache[j]
            if lj < 1.0 or abs(uxi * uyj - uyi * uxj) < 0.15:
                continue
            inter = _line_intersection_2d((wi["x1"], wi["y1"]), (uxi, uyi), (walls[j]["x1"], walls[j]["y1"]), (uxj, uyj))
            if inter is None:
                continue
            ix, iy = inter
            for ei in (0, 1):
                px_i, py_i = _end_xy(wi, ei)
                out_ix, out_iy = _outward_dir_idx(i, ei)
                ext_i, _ = _endpoint_column_reach(px_i, py_i)
                ti_out = (ix - px_i) * out_ix + (iy - py_i) * out_iy
                if not (-min(wall_gap_heal_mm, 0.35 * li) <= ti_out <= ext_i):
                    continue
                for ej in (0, 1):
                    px_j, py_j = _end_xy(walls[j], ej)
                    if abs(px_j - px_i) + abs(py_j - py_i) > 4200.0 and not opening_pts and not snapped_columns:
                        continue
                    out_jx, out_jy = _outward_dir_idx(j, ej)
                    ext_j, _ = _endpoint_column_reach(px_j, py_j)
                    tj_out = (iy - py_j) * out_jy + (ix - px_j) * out_jx
                    if -min(wall_gap_heal_mm, 0.35 * lj) <= tj_out <= ext_j:
                        _set_end_xy(i, ei, ix, iy)
                        _set_end_xy(j, ej, ix, iy)
                        connected_end.add((i, ei))
                        connected_end.add((j, ej))

    ep_grid_s2 = None

    # Step 3: T-junction ray-extension onto interiors of crossing walls (via 2D spatial grid)
    grid_s3 = _FastSegGrid2D(cell_size_mm=4500.0)
    for idx_w, w_item in enumerate(walls):
        grid_s3.insert_segment(idx_w, w_item["x1"], w_item["y1"], w_item["x2"], w_item["y2"], pad=25.0)

    for i in range(n_w):
        uxi, uyi, li = dirs_cache[i]
        if li < 1.0:
            continue
        for ei in (0, 1):
            if (i, ei) in connected_end:
                continue
            px_i, py_i = _end_xy(walls[i], ei)
            near_ks = grid_s3.iter_aabb(px_i - 5.0, py_i - 5.0, px_i + 5.0, py_i + 5.0)
            already_on_wall = any(
                k != i
                and _point_to_segment_dist_and_proj(px_i, py_i, walls[k]["x1"], walls[k]["y1"], walls[k]["x2"], walls[k]["y2"])[0]
                <= 2.0
                for k in near_ks
            )
            if already_on_wall:
                connected_end.add((i, ei))
                continue

            out_ix, out_iy = _outward_dir_idx(i, ei)
            ext_i, _ = _endpoint_column_reach(px_i, py_i)
            rx_end, ry_end = px_i + out_ix * ext_i, py_i + out_iy * ext_i
            ray_cands = grid_s3.iter_aabb(
                min(px_i, rx_end) - 25.0,
                min(py_i, ry_end) - 25.0,
                max(px_i, rx_end) + 25.0,
                max(py_i, ry_end) + 25.0,
            )
            best_hit: tuple[float, float, float] | None = None
            for j in ray_cands:
                if j == i:
                    continue
                uxj, uyj, lj = dirs_cache[j]
                if lj < 1.0 or abs(uxi * uyj - uyi * uxj) < 0.15:
                    continue
                inter = _line_intersection_2d((px_i, py_i), (out_ix, out_iy), (walls[j]["x1"], walls[j]["y1"]), (uxj, uyj))
                if inter is None:
                    continue
                ix, iy = inter
                t_ray = (ix - px_i) * out_ix + (iy - py_i) * out_iy
                s_on_j = (ix - walls[j]["x1"]) * uxj + (iy - walls[j]["y1"]) * uyj
                if -20.0 <= t_ray <= ext_i and -15.0 <= s_on_j <= lj + 15.0:
                    if best_hit is None or abs(t_ray) < best_hit[0]:
                        best_hit = (abs(t_ray), ix, iy)
            if best_hit is not None:
                _set_end_xy(i, ei, best_hit[1], best_hit[2])
                connected_end.add((i, ei))

    # Step 4: Free-end micro-gap healing strictly bounded within wall-thickness end-caps (`gap <= max_wall_thk * 1.35`).
    # NEVER seal unmarked open corridor mouths / alcoves (e.g. `1400 mm` open U-alcove without door/window)!
    # Pre-index segments in 2D spatial grid + zero-aligned cyclic angle filter (zero static-normal drift, O(N) runtime).
    grid_s4 = _FastSegGrid2D(cell_size_mm=4500.0)
    max_thk_all = 240.0
    for idx_w, w_item in enumerate(walls):
        grid_s4.insert_segment(idx_w, w_item["x1"], w_item["y1"], w_item["x2"], w_item["y2"], pad=25.0)
        thk_w = 2.0 * w_item["half_thickness_mm"]
        if thk_w > max_thk_all:
            max_thk_all = thk_w

    is_free_end: dict[tuple[int, int], bool] = {}
    has_any_free_end = False
    for idx_w in range(n_w):
        for ei in (0, 1):
            if (idx_w, ei) in connected_end:
                is_free_end[(idx_w, ei)] = False
                continue
            px, py = _end_xy(walls[idx_w], ei)
            near_ks = grid_s4.iter_aabb(px - 22.0, py - 22.0, px + 22.0, py + 22.0)
            touching = any(
                k != idx_w
                and _point_to_segment_dist_and_proj(px, py, walls[k]["x1"], walls[k]["y1"], walls[k]["x2"], walls[k]["y2"])[0]
                <= 20.0
                for k in near_ks
            )
            if touching:
                connected_end.add((idx_w, ei))
                is_free_end[(idx_w, ei)] = False
            else:
                is_free_end[(idx_w, ei)] = True
                has_any_free_end = True

    if not has_any_free_end:
        return walls

    s4_query_r = max_thk_all * 1.35 + collinear_tol_perp + 50.0
    for i in range(n_w):
        uxi, uyi, li = dirs_cache[i]
        thk_i = 2.0 * walls[i]["half_thickness_mm"]
        if li < max(1.0, 1.5 * thk_i):
            continue
        ab_i = ang_cache[i]

        for ei in (0, 1):
            if not is_free_end.get((i, ei), False) or (i, ei) in connected_end:
                continue
            px_i, py_i = _end_xy(walls[i], ei)
            cand_s4_js = sorted(
                j_c
                for j_c in grid_s4.query_aabb(
                    px_i - s4_query_r,
                    py_i - s4_query_r,
                    px_i + s4_query_r,
                    py_i + s4_query_r,
                )
                if j_c > i and ((ang_cache[j_c] - ab_i) % _N_WALL_ANG_BUCKETS) in (0, 1, _N_WALL_ANG_BUCKETS - 1)
            )
            if not cand_s4_js:
                continue
            out_ix, out_iy = _outward_dir_idx(i, ei)
            best_cap_mate: tuple[float, int, int] | None = None
            for j in cand_s4_js:
                uxj, uyj, lj = dirs_cache[j]
                thk_j = 2.0 * walls[j]["half_thickness_mm"]
                if lj < max(1.0, 1.5 * thk_j) or abs(uxi * uyj - uyi * uxj) > 0.035:
                    continue
                wj = walls[j]
                max_endcap_gap = max(thk_i, thk_j) * 1.35
                for ej in (0, 1):
                    if not is_free_end.get((j, ej), False) or (j, ej) in connected_end:
                        continue
                    px_j, py_j = (wj["x1"], wj["y1"]) if ej == 0 else (wj["x2"], wj["y2"])
                    if abs(px_j - px_i) + abs(py_j - py_i) > max_endcap_gap * 1.5:
                        continue
                    out_jx, out_jy = (-uxj, -uyj) if ej == 0 else (uxj, uyj)
                    if out_ix * out_jx + out_iy * out_jy > -0.85:
                        continue
                    d_perp_i = abs((px_j - px_i) * (-uyi) + (py_j - py_i) * uxi)
                    d_perp_j = abs((px_i - px_j) * (-uyj) + (py_i - py_j) * uxj)
                    if max(d_perp_i, d_perp_j) > collinear_tol_perp:
                        continue
                    t_fwd = (px_j - px_i) * out_ix + (py_j - py_i) * out_iy
                    if 0.0 < t_fwd <= max_endcap_gap:
                        if best_cap_mate is None or t_fwd < best_cap_mate[0]:
                            best_cap_mate = (t_fwd, j, ej)
            if best_cap_mate is not None:
                t_fwd, j_d, ej_d = best_cap_mate
                mx, my = px_i + out_ix * (0.5 * t_fwd), py_i + out_iy * (0.5 * t_fwd)
                _set_end_xy(i, ei, mx, my)
                _set_end_xy(j_d, ej_d, mx, my)
                connected_end.add((i, ei))
                connected_end.add((j_d, ej_d))
                is_free_end[(i, ei)] = False
                is_free_end[(j_d, ej_d)] = False

    return walls


def _point_in_polygon(px: float, py: float, poly: Sequence[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon check (inclusive of points within `5 mm` of boundary, inlined zero-alloc)."""
    n = len(poly)
    if n < 3:
        return False
    inside = False
    x0, y0 = poly[-1]
    for i in range(n):
        x1, y1 = poly[i]
        dx = x1 - x0
        dy = y1 - y0
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            d2 = (px - x0) * (px - x0) + (py - y0) * (py - y0)
        else:
            t = ((px - x0) * dx + (py - y0) * dy) / l2
            if t <= 0.0:
                d2 = (px - x0) * (px - x0) + (py - y0) * (py - y0)
            elif t >= 1.0:
                d2 = (px - x1) * (px - x1) + (py - y1) * (py - y1)
            else:
                qx = x0 + t * dx
                qy = y0 + t * dy
                d2 = (px - qx) * (px - qx) + (py - qy) * (py - qy)
        if d2 <= 25.0:
            return True
        if (y0 > py) != (y1 > py):
            if px < x0 + (py - y0) * dx / dy:
                inside = not inside
        x0, y0 = x1, y1
    return inside


def _polygon_bbox_2d(poly_pts: Sequence[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [float(p[0]) for p in poly_pts]
    ys = [float(p[1]) for p in poly_pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _min_dist_sq_to_polygon_edges(px: float, py: float, poly_pts: Sequence[tuple[float, float]]) -> float:
    n = len(poly_pts)
    best_d2 = float("inf")
    for i in range(n):
        x1, y1 = poly_pts[i]
        x2, y2 = poly_pts[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            d2 = (px - x1) * (px - x1) + (py - y1) * (py - y1)
        else:
            t = ((px - x1) * dx + (py - y1) * dy) / l2
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            qx = x1 + t * dx
            qy = y1 + t * dy
            d2 = (px - qx) * (px - qx) + (py - qy) * (py - qy)
        if d2 < best_d2:
            best_d2 = d2
    return best_d2


def _strict_interior_witness_point(poly_pts: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """Deterministically find a witness point strictly inside `poly_pts` maximizing clearance to all boundary edges.

    Works on arbitrary simple polygons (including concave L-rooms, U-rooms, C-rooms, and courtyard rings) by
    intersecting horizontal scanlines strictly between sorted vertex Y-levels and selecting the interior chord
    sample with maximal minimum distance to every polygon edge.
    """
    n = len(poly_pts)
    if n == 0:
        return (0.0, 0.0)
    if n < 3:
        return (sum(float(p[0]) for p in poly_pts) / n, sum(float(p[1]) for p in poly_pts) / n)
    if n >= 4:
        p0x, p0y = poly_pts[0]
        xmin = xmax = p0x
        ymin = ymax = p0y
        for px_i, py_i in poly_pts[1:]:
            if px_i < xmin:
                xmin = px_i
            elif px_i > xmax:
                xmax = px_i
            if py_i < ymin:
                ymin = py_i
            elif py_i > ymax:
                ymax = py_i
        rw = xmax - xmin
        rh = ymax - ymin
        if rw > 1e-3 and rh > 1e-3:
            is_rect_perim = True
            two_area = 0.0
            for i in range(n):
                x0, y0 = poly_pts[i]
                x1, y1 = poly_pts[(i + 1) % n]
                if abs(x0 - x1) <= 1e-3 and (abs(x0 - xmin) <= 1e-3 or abs(x0 - xmax) <= 1e-3):
                    two_area += x0 * y1 - x1 * y0
                elif abs(y0 - y1) <= 1e-3 and (abs(y0 - ymin) <= 1e-3 or abs(y0 - ymax) <= 1e-3):
                    two_area += x0 * y1 - x1 * y0
                else:
                    is_rect_perim = False
                    break
            if is_rect_perim and abs(0.5 * abs(two_area) - rw * rh) <= 1e-3 * rw * rh:
                return (0.5 * (xmin + xmax), 0.5 * (ymin + ymax))

    ys_exact = sorted({float(p[1]) for p in poly_pts})
    slabs: list[tuple[float, float, float]] = []
    for k in range(len(ys_exact) - 1):
        y_lo, y_hi = ys_exact[k], ys_exact[k + 1]
        dy_slab = y_hi - y_lo
        if dy_slab > 1e-4:
            slabs.append((dy_slab, y_lo, y_hi))

    if not slabs:
        return (sum(float(p[0]) for p in poly_pts) / n, sum(float(p[1]) for p in poly_pts) / n)

    if len(slabs) > 48:
        slabs.sort(key=lambda item: (-item[0], item[1]))
        slabs = slabs[:48]

    y_fracs = (0.25, 0.5, 0.75) if len(slabs) <= 8 else (0.5,)
    best_pt: tuple[float, float] | None = None
    best_key: tuple[float, float] = (-1.0, -1.0)

    for _dy, y_lo, y_hi in slabs:
        for fy in y_fracs:
            y_scan = y_lo + fy * (y_hi - y_lo)
            x_ints: list[float] = []
            for i in range(n):
                x0, y0 = poly_pts[i]
                x1, y1 = poly_pts[(i + 1) % n]
                if (y0 < y_scan < y1) or (y1 < y_scan < y0):
                    x_ints.append(x0 + (y_scan - y0) * (x1 - x0) / (y1 - y0))
            if len(x_ints) < 2:
                continue
            x_ints.sort()
            # Pair even-odd interior intervals `[x_ints[2*m], x_ints[2*m + 1]]`
            chords: list[tuple[float, float, float]] = []
            for idx in range(0, len(x_ints) - 1, 2):
                xl, xr = x_ints[idx], x_ints[idx + 1]
                clen = xr - xl
                if clen > 1e-4:
                    chords.append((clen, xl, xr))
            if not chords:
                continue
            chords.sort(key=lambda item: (-item[0], item[1]))
            for c_rank, (clen, xl, xr) in enumerate(chords):
                x_fracs = (0.5, 0.25, 0.75) if c_rank == 0 else (0.5,)
                for fx in x_fracs:
                    cx = xl + fx * clen
                    d2 = _min_dist_sq_to_polygon_edges(cx, y_scan, poly_pts)
                    cand_key = (d2, clen)
                    if cand_key > best_key:
                        best_key = cand_key
                        best_pt = (cx, y_scan)

    if best_pt is not None:
        return best_pt
    _, cx_f, cy_f = _polygon_area_and_centroid(list(poly_pts))
    return (cx_f, cy_f)


def _point_strictly_inside_polygon(
    pt: Sequence[float],
    poly_pts: Sequence[tuple[float, float]],
    min_edge_clearance_mm: float = 5.0,
    *,
    child_bbox: tuple[float, float, float, float] | None = None,
    parent_bbox: tuple[float, float, float, float] | None = None,
) -> bool:
    """Return `True` iff `pt` lies strictly inside `poly_pts` with edge distance `> min_edge_clearance_mm`.

    When `child_bbox` and `parent_bbox` are supplied, first verifies that `parent_bbox` (with `1e-3 mm` numerical
    tolerance) completely encloses `child_bbox`, rejecting side-by-side rooms sharing a partition wall in $O(1)$.
    """
    n = len(poly_pts)
    if n < 3:
        return False
    if parent_bbox is None:
        parent_bbox = _polygon_bbox_2d(poly_pts)
    px0, py0, px1, py1 = parent_bbox
    if child_bbox is not None:
        cx0, cy0, cx1, cy1 = child_bbox
        if cx0 < px0 - 1e-3 or cy0 < py0 - 1e-3 or cx1 > px1 + 1e-3 or cy1 > py1 + 1e-3:
            return False

    px, py = float(pt[0]), float(pt[1])
    clr = max(0.0, float(min_edge_clearance_mm))
    if px <= px0 + clr or px >= px1 - clr or py <= py0 + clr or py >= py1 - clr:
        return False

    clr_sq = clr * clr
    inside = False
    for i in range(n):
        x0, y0 = poly_pts[i]
        x1, y1 = poly_pts[(i + 1) % n]
        dx, dy = x1 - x0, y1 - y0
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            d2 = (px - x0) * (px - x0) + (py - y0) * (py - y0)
        else:
            t = ((px - x0) * dx + (py - y0) * dy) / l2
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            qx = x0 + t * dx
            qy = y0 + t * dy
            d2 = (px - qx) * (px - qx) + (py - qy) * (py - qy)
        if d2 <= clr_sq:
            return False
        if (y0 > py) != (y1 > py):
            x_int = x0 + (py - y0) * dx / dy
            if px < x_int:
                inside = not inside
    return inside


def _signed_polygon_area(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))


def _room_label(raw: str, layer: str) -> str:
    if _is_axis_layer(layer):
        return ""
    text = raw.strip()
    if _NON_ROOM_TEXT_RE.match(text) or "平面图" in text or (len(text) == 1 and text.isalnum()):
        return ""
    return text


def _room_identity(texts: Sequence[str], index: int, used_ids: set[str]) -> tuple[str, str]:
    code: str | None = None
    name: str | None = None
    for text in texts:
        both = _ROOM_CODE_AND_NAME_RE.match(text)
        if both:
            code = code or both.group(1).strip()
            name = name or both.group(2).strip()
        elif _ROOM_CODE_ONLY_RE.match(text):
            code = code or text
        else:
            name = name or text
    base_id = code or f"R{index + 1:02d}"
    rid = base_id
    suffix = 2
    while rid in used_ids:
        rid = f"{base_id}_{suffix}"
        suffix += 1
    used_ids.add(rid)
    return rid, name or code or rid


def _planarize_axis_grid(
    raw_walls: Sequence[dict[str, Any]],
    opening_pts: Sequence[tuple[float, float, float]],
    wall_gap_heal_mm: float,
    text_labels: Sequence[tuple[float, float, str, str]],
    min_room_area_m2: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[int]] | None:
    """Recognize isolated parallel runs or a complete orthogonal subdivision.

    Verify full coverage of *every* row and column. At each break the adjacent
    intervals must be the only possible mates, and the join must be clear of
    crossing walls. Otherwise defer to general column, corner, spur and weld
    handling. A complete grid has no nested boundaries needing doorway evidence.
    """
    rows: dict[float, list[tuple[float, float, int]]] = {}
    cols: dict[float, list[tuple[float, float, int]]] = {}
    for idx, w in enumerate(raw_walls):
        x1, y1, x2, y2 = w["x1"], w["y1"], w["x2"], w["y2"]
        if y1 == y2 and x2 - x1 >= 20.0:
            rows.setdefault(y1, []).append((x1, x2, idx))
        elif x1 == x2 and y2 - y1 >= 20.0:
            cols.setdefault(x1, []).append((y1, y2, idx))
        else:
            return None
    if bool(rows) != bool(cols) and not opening_pts and 0.0 <= wall_gap_heal_mm < math.inf:
        # With no columns or openings, parallel runs can only join across
        # collinear gaps or end caps. Bound both, plus the 120 mm transverse
        # tolerance (also larger than the split and weld tolerances).
        lanes = rows or cols
        offsets = sorted(lanes)
        if any(not math.isfinite(s) for s in offsets) or any(b - a <= 120.0 for a, b in zip(offsets, offsets[1:])):
            return None
        reach = max(25.0, 1.5 * wall_gap_heal_mm)
        for w in raw_walls:
            half = w["half_thickness_mm"]
            if not math.isfinite(half):
                return None
            reach = max(reach, 1.35 * (2.0 * half))
        for intervals in lanes.values():
            previous_end = -math.inf
            for start, end, _ in sorted(intervals):
                if not math.isfinite(end - start) or start + (end - start) != end or start - previous_end <= reach:
                    return None
                previous_end = end
        # Every edge is isolated and would be pruned as a spur.
        return [w.copy() for w in raw_walls], [], set()

    if len(rows) < 2 or len(cols) < 2 or wall_gap_heal_mm < 0.0:
        return None
    xs, ys = sorted(cols), sorted(rows)
    span = max(xs[-1] - xs[0], ys[-1] - ys[0])
    # Respect the general pass's 1e-6 split-parameter deduplication and
    # 120 mm maximum transverse tolerance. Keep corner arithmetic exact.
    clearance = max(120.0, wall_gap_heal_mm, span * 1e-6)
    for axis in (xs, ys):
        if any(b - a <= clearance for a, b in zip(axis, axis[1:])):
            return None
        if any(not (v * 2.0).is_integer() or math.ulp(v * v) > 0.01 for v in axis):
            return None

    grid = _index_openings(opening_pts)
    reach = wall_gap_heal_mm + 0.5 * wall_gap_heal_mm
    max_reach = max(reach, 2600.0, 1.25 * max(w for _, _, w in opening_pts)) if grid else reach
    walls = [w.copy() for w in raw_walls]
    # For each line, store the source wall index at each orthogonal crossing.
    row_sources: list[list[int]] = []
    col_sources: list[list[int]] = []
    exterior: set[int] = set()
    for lanes, offsets, axis, sources in ((rows, ys, xs, row_sources), (cols, xs, ys, col_sources)):
        horizontal = lanes is rows
        start_key, end_key = ("x1", "x2") if horizontal else ("y1", "y2")
        for offset in offsets:
            intervals = lanes[offset]
            intervals.sort()
            if intervals[0][0] != axis[0] or intervals[-1][1] != axis[-1]:
                return None
            if offset == offsets[0] or offset == offsets[-1]:
                exterior.update(idx for _, _, idx in intervals)
            crossing_ids: list[int] = []
            last_join, end, prev = intervals[0]
            for start, next_end, idx in intervals[1:]:
                gap = start - end
                if gap < 0.0 or gap > max_reach or (not grid and gap > 4200.0):
                    return None
                mid = 0.5 * (start + end)
                xy = (mid, offset) if horizontal else (offset, mid)
                if gap > reach:
                    width = _opening_width_near(grid, *xy)
                    if width <= 0.0 or gap > max(2600.0, 1.25 * width):
                        return None
                # If a non-neighbor could also bridge this interval, the
                # general algorithm's endpoint visitation order matters.
                if crossing_ids and mid - last_join <= max_reach:
                    return None
                k = bisect_left(axis, mid)
                # At most one seam per side, well away from any crossing.
                if not len(crossing_ids) < k < len(axis) or min(mid - axis[k - 1], axis[k] - mid) <= clearance:
                    return None
                if mid - last_join <= clearance or mid != end + 0.5 * gap or mid != start - 0.5 * gap:
                    return None
                crossing_ids.extend([prev] * (k - len(crossing_ids)))
                walls[prev][end_key] = walls[idx][start_key] = mid
                last_join, end, prev = mid, next_end, idx
            crossing_ids.extend([prev] * (len(axis) - len(crossing_ids)))
            sources.append(crossing_ids)

    # Labels on shared boundaries need the general face-area tie-breaker.
    # Explicit courtyards need the general exterior-wall propagation pass.
    labels: dict[tuple[int, int], list[str]] = {}
    for tx, ty, raw, layer in text_labels:
        text = _room_label(raw, layer)
        if not text or tx < xs[0] - 6.0 or tx > xs[-1] + 6.0 or ty < ys[0] - 6.0 or ty > ys[-1] + 6.0:
            continue
        i, j = bisect_left(xs, tx), bisect_left(ys, ty)
        if not 0 < i < len(xs) or not 0 < j < len(ys):
            return None
        if min(tx - xs[i - 1], xs[i] - tx, ty - ys[j - 1], ys[j] - ty) <= 6.0 or _OUTDOOR_COURTYARD_TEXT_RE.search(text):
            return None
        texts = labels.setdefault((i - 1, j - 1), [])
        if text not in texts:
            texts.append(text)

    # Preserve the intersection computed by the first source in input order,
    # including rounding of the normalized split parameter on long segments.
    crossings: list[list[tuple[float, float]]] = []
    for j, y in enumerate(ys):
        row = []
        for i, x in enumerate(xs):
            h, v = row_sources[j][i], col_sources[i][j]
            hw, vw = walls[h], walls[v]
            hx, vy = hw["x1"], vw["y1"]
            dx, dy = hw["x2"] - hx, vw["y2"] - vy
            if h < v:
                point = (hx + ((x - hx) * dy / (dx * dy)) * dx, y)
            else:
                point = (x, vy + ((y - vy) * dx / (dy * dx)) * dy)
            row.append(point)
        crossings.append(row)

    # Every pair of consecutive lines bounds one face. Include its intermediate
    # seam vertices in the shoelace sum, just as in the half-edge walk.
    records = []
    nx, ny = len(xs) - 1, len(ys) - 1
    for j in range(ny):
        y0, y1 = ys[j], ys[j + 1]
        south, north = row_sources[j], row_sources[j + 1]
        for i in range(nx):
            x0, x1 = xs[i], xs[i + 1]
            west, east = col_sources[i], col_sources[i + 1]
            pts = [crossings[j][i]]
            if south[i] != south[i + 1]:
                pts.append((walls[south[i]]["x2"], y0))
            se = len(pts)
            pts.append(crossings[j][i + 1])
            if east[j] != east[j + 1]:
                pts.append((x1, walls[east[j]]["y2"]))
            pts.append(crossings[j + 1][i + 1])
            if north[i] != north[i + 1]:
                pts.append((walls[north[i]]["x2"], y1))
            nw = len(pts)
            pts.append(crossings[j + 1][i])
            if west[j] != west[j + 1]:
                pts.append((x0, walls[west[j]]["y2"]))

            # Start the sum at the first vertex inserted by the source walls,
            # preserving half-edge arithmetic even at a room-area cutoff.
            first = min(south[i], south[i + 1], west[j], west[j + 1], east[j], east[j + 1], north[i], north[i + 1])
            if first in (south[i], west[j]):
                start = 0
            elif first == south[i + 1]:
                start = se - 1
            elif first == west[j + 1]:
                start = nw + 1
            elif first == east[j]:
                start = se
            elif first == east[j + 1]:
                start = se + 1
            else:
                start = nw if first == north[i] else nw - 1
            area = _signed_polygon_area(pts[start:] + pts[:start])
            bx0, by0, bx1, by1 = _polygon_bbox_2d(pts)
            if abs(area - (bx1 - bx0) * (by1 - by0)) > 1.0:
                return None
            if area / 1e6 >= min_room_area_m2:
                cx, cy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
                records.append((round(cy, -2), round(cx, -2), i, j, area))
    # Centers along each axis are >120 mm apart. The first two sort keys
    # therefore uniquely identify a cell, even at a rounding boundary.
    records.sort()
    used: set[str] = set()
    identities = {
        (i, j): _room_identity(labels.get((i, j), ()), idx, used)
        for idx, (_, _, i, j, _) in enumerate(records)
    }
    rooms = []
    for _, _, i, j, area in records:
        rid, name = identities[i, j]
        x0, x1, y0, y1 = xs[i], xs[i + 1], ys[j], ys[j + 1]
        width, height = x1 - x0, y1 - y0
        adjacent = []
        orientations = []
        exposed = 0.0
        for direction, side, a, b in (
            ("north", width, i, j + 1), ("south", width, i, j - 1),
            ("east", height, i + 1, j), ("west", height, i - 1, j),
        ):
            if a < 0 or b < 0 or a >= nx or b >= ny:
                orientations.append(direction)
                exposed += side
            elif (a, b) in identities:
                adjacent.append(identities[a, b][0])
        rooms.append({
            "room_id": rid,
            "room_name": name,
            "polygon_mm": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
            "centroid_mm": [0.5 * (x0 + x1), 0.5 * (y0 + y1)],
            "bbox_mm": [x0, y0, x1, y1],
            "area_m2": round(area / 1e6, 4),
            "perimeter_m": round(2.0 * (width + height) / 1000.0, 4),
            "exterior_wall_length_m": round(exposed / 1000.0, 4),
            "exterior_orientations": orientations,
            "adjacent_rooms": sorted(adjacent),
        })
    return walls, rooms, exterior


def _extract_rooms_via_planar_half_edges(
    healed_walls: Sequence[Mapping[str, Any]],
    text_labels: Sequence[tuple[float, float, str, str]],
    *,
    min_room_area_m2: float,
    door_pts: Sequence[tuple[float, float, float]] = (),
) -> tuple[list[dict[str, Any]], set[int]]:
    """Planarize healed walls, prune degree-1 spurs, and trace DCEL half-edge minimal faces.

    Returns `(rooms_list, exterior_wall_indices)`.
    """
    n_w = len(healed_walls)
    if n_w == 0:
        return ([], set())

    # 1. Collect split parameters `t in [0, 1]` along every wall segment via 2D spatial grid
    split_ts: list[list[float]] = [[0.0, 1.0] for _ in range(n_w)]
    arr_grid = _FastSegGrid2D(cell_size_mm=4500.0)
    seg_geom: list[tuple[float, float, float, float, float, float, float]] = []
    for i, hw in enumerate(healed_walls):
        ax1, ay1, ax2, ay2 = hw["x1"], hw["y1"], hw["x2"], hw["y2"]
        dx_i, dy_i = ax2 - ax1, ay2 - ay1
        li = math.hypot(dx_i, dy_i)
        seg_geom.append((ax1, ay1, ax2, ay2, dx_i, dy_i, li))
        if li >= 1.0:
            arr_grid.insert_segment(i, ax1, ay1, ax2, ay2, pad=26.0)

    for i in range(n_w):
        ax1, ay1, ax2, ay2, dx_i, dy_i, li = seg_geom[i]
        if li < 1.0:
            continue
        cand_js = arr_grid.iter_aabb(
            min(ax1, ax2) - 26.0,
            min(ay1, ay2) - 26.0,
            max(ax1, ax2) + 26.0,
            max(ay1, ay2) + 26.0,
        )
        for j in cand_js:
            if j <= i:
                continue
            bx1, by1, bx2, by2, dx_j, dy_j, lj = seg_geom[j]
            if lj < 1.0:
                continue
            denom = dx_i * dy_j - dy_i * dx_j
            if abs(denom) > 1e-3 * li * lj:
                rx, ry = bx1 - ax1, by1 - ay1
                ti = (rx * dy_j - ry * dx_j) / denom
                tj = (rx * dy_i - ry * dx_i) / denom
                eps_i = 15.0 / li
                eps_j = 15.0 / lj
                if -eps_i <= ti <= 1.0 + eps_i and -eps_j <= tj <= 1.0 + eps_j:
                    split_ts[i].append(min(1.0, max(0.0, ti)))
                    split_ts[j].append(min(1.0, max(0.0, tj)))
            else:
                uxi, uyi = dx_i / li, dy_i / li
                d_perp = abs((bx1 - ax1) * (-uyi) + (by1 - ay1) * uxi)
                if d_perp <= 25.0:
                    for px, py in ((bx1, by1), (bx2, by2)):
                        t_p = ((px - ax1) * dx_i + (py - ay1) * dy_i) / (li * li)
                        if 0.0 <= t_p <= 1.0:
                            split_ts[i].append(t_p)
                    for px, py in ((ax1, ay1), (ax2, ay2)):
                        t_q = ((px - bx1) * dx_j + (py - by1) * dy_j) / (lj * lj)
                        if 0.0 <= t_q <= 1.0:
                            split_ts[j].append(t_q)

    # 2. Build welded planar vertex table (`weld_tol = 18.0 mm`) with 2D hash grid
    weld_tol = 18.0
    weld_tol_sq = weld_tol * weld_tol
    vert_cell = 36.0
    verts: list[tuple[float, float]] = []
    vert_buckets: dict[int, list[int]] = {}

    def _get_vid(px: float, py: float) -> int:
        bx_v = int(px // vert_cell)
        by_v = int(py // vert_cell)
        c_key = ((bx_v + 0x80000000) << 32) | ((by_v + 0x80000000) & 0xFFFFFFFF)
        c_lst = vert_buckets.get(c_key)
        best_v = -1
        best_d2 = weld_tol_sq
        if c_lst is not None:
            for vid in c_lst:
                vx, vy = verts[vid]
                dx_v = px - vx
                dy_v = py - vy
                d2 = dx_v * dx_v + dy_v * dy_v
                if d2 <= 1e-6:
                    return vid
                if d2 <= best_d2:
                    best_d2 = d2
                    best_v = vid
        rx_v = px - bx_v * vert_cell
        ry_v = py - by_v * vert_cell
        dxs = (0, -1) if rx_v <= weld_tol else ((0, 1) if (vert_cell - rx_v) <= weld_tol else (0,))
        dys = (0, -1) if ry_v <= weld_tol else ((0, 1) if (vert_cell - ry_v) <= weld_tol else (0,))
        for dx_b in dxs:
            nbx_hi = (bx_v + dx_b + 0x80000000) << 32
            for dy_b in dys:
                if dx_b == 0 and dy_b == 0:
                    continue
                nb_lst = vert_buckets.get(nbx_hi | ((by_v + dy_b + 0x80000000) & 0xFFFFFFFF))
                if nb_lst is not None:
                    for vid in nb_lst:
                        vx, vy = verts[vid]
                        dx_v = px - vx
                        dy_v = py - vy
                        d2 = dx_v * dx_v + dy_v * dy_v
                        if d2 <= best_d2:
                            best_d2 = d2
                            best_v = vid
        if best_v >= 0:
            return best_v
        new_id = len(verts)
        verts.append((px, py))
        if c_lst is None:
            vert_buckets[c_key] = [new_id]
        else:
            c_lst.append(new_id)
        return new_id

    edge_sources: dict[tuple[int, int], set[int]] = {}
    for w_idx, w in enumerate(healed_walls):
        ax1, ay1, ax2, ay2 = w["x1"], w["y1"], w["x2"], w["y2"]
        ts = sorted(split_ts[w_idx])
        uniq_ts: list[float] = [ts[0]]
        for tv in ts[1:]:
            if tv - uniq_ts[-1] > 1e-6:
                uniq_ts.append(tv)
        vids = [_get_vid(ax1 + t * (ax2 - ax1), ay1 + t * (ay2 - ay1)) for t in uniq_ts]
        for u, v in zip(vids, vids[1:]):
            if u != v:
                ek = (u, v) if u < v else (v, u)
                edge_sources.setdefault(ek, set()).add(w_idx)

    # Secondary vertex-on-edge split pass indexed via `_FastSegGrid2D`
    edge_list_initial = list(edge_sources.keys())
    edge_grid = _FastSegGrid2D(cell_size_mm=2500.0)
    for e_idx, (u_e, v_e) in enumerate(edge_list_initial):
        ux0, uy0 = verts[u_e]
        vx1, vy1 = verts[v_e]
        edge_grid.insert_segment(e_idx, ux0, uy0, vx1, vy1, pad=weld_tol)

    edge_interior_splits: dict[int, list[tuple[float, int]]] = {}
    for vid, (vx, vy) in enumerate(verts):
        for e_idx in edge_grid.iter_aabb(vx - weld_tol, vy - weld_tol, vx + weld_tol, vy + weld_tol):
            u_e, v_e = edge_list_initial[e_idx]
            if vid in (u_e, v_e):
                continue
            ux0, uy0 = verts[u_e]
            vx1, vy1 = verts[v_e]
            d_seg, _, _, t_proj = _point_to_segment_dist_and_proj(vx, vy, ux0, uy0, vx1, vy1)
            if d_seg <= weld_tol and 0.01 < t_proj < 0.99:
                edge_interior_splits.setdefault(e_idx, []).append((t_proj, vid))

    for e_idx, split_vids in edge_interior_splits.items():
        ek_old = edge_list_initial[e_idx]
        srcs = edge_sources.pop(ek_old, None)
        if not srcs:
            continue
        u_e, v_e = ek_old
        split_vids.sort(key=lambda item: item[0])
        chain = [u_e, *[sv for _, sv in split_vids], v_e]
        for a_id, b_id in zip(chain, chain[1:]):
            if a_id != b_id:
                ek_new = (a_id, b_id) if a_id < b_id else (b_id, a_id)
                edge_sources.setdefault(ek_new, set()).update(srcs)

    # 3. Iteratively prune degree-1 dangling spurs so only closed cycle edges remain
    adj: dict[int, set[int]] = {}
    for u, v in edge_sources:
        adj.setdefault(u, set()).add(v)
        adj.setdefault(v, set()).add(u)

    queue_deg1 = [vid for vid, nbs in adj.items() if len(nbs) <= 1]
    while queue_deg1:
        leaf = queue_deg1.pop()
        nbs = adj.pop(leaf, None)
        if not nbs:
            continue
        for nb in list(nbs):
            ek = (leaf, nb) if leaf < nb else (nb, leaf)
            edge_sources.pop(ek, None)
            if nb in adj:
                adj[nb].discard(leaf)
                if len(adj[nb]) <= 1:
                    queue_deg1.append(nb)

    if not edge_sources:
        return ([], set())

    # 4. Build directed half-edges `(u, v)` and sort outgoing half-edges around each vertex by `atan2(dy, dx)`
    outgoing: dict[int, list[int]] = {}
    for u, nbs in adj.items():
        if len(nbs) >= 2:
            ux0, uy0 = verts[u]
            outgoing[u] = sorted(nbs, key=lambda v: math.atan2(verts[v][1] - uy0, verts[v][0] - ux0))

    pos_in_out: dict[tuple[int, int], int] = {}
    for u, ordered_vs in outgoing.items():
        for idx_v, v in enumerate(ordered_vs):
            pos_in_out[(u, v)] = idx_v

    visited_he: set[tuple[int, int]] = set()
    cycles: list[dict[str, Any]] = []
    he_to_cycle: dict[tuple[int, int], int] = {}

    for u_start, ordered_vs in outgoing.items():
        for v_start in ordered_vs:
            he0 = (u_start, v_start)
            if he0 in visited_he:
                continue
            cyc_hes: list[tuple[int, int]] = []
            cur = he0
            valid_cycle = True
            while cur not in visited_he:
                visited_he.add(cur)
                cyc_hes.append(cur)
                cu, cv = cur
                out_cv = outgoing.get(cv)
                if not out_cv or (cv, cu) not in pos_in_out:
                    valid_cycle = False
                    break
                # Transition clockwise around `cv` from twin `(cv -> cu)` to trace minimal interior face on the LEFT
                nxt_idx = (pos_in_out[(cv, cu)] - 1) % len(out_cv)
                cur = (cv, out_cv[nxt_idx])
                if len(cyc_hes) > 2 * len(edge_sources) + 4:
                    valid_cycle = False
                    break

            if not valid_cycle or cur != he0 or len(cyc_hes) < 3:
                continue

            raw_pts = [verts[he[0]] for he in cyc_hes]
            s_area = _signed_polygon_area(raw_pts)
            cid = len(cycles)
            for he in cyc_hes:
                he_to_cycle[he] = cid
            cycles.append(
                {
                    "cycle_id": cid,
                    "half_edges": cyc_hes,
                    "raw_pts": raw_pts,
                    "signed_area": s_area,
                    "abs_area": abs(s_area),
                }
            )

    if not cycles:
        return ([], set())

    pos_cycles = [c for c in cycles if c["signed_area"] > 1e-2]
    neg_cycles = [c for c in cycles if c["signed_area"] < -1e-2]

    # 5. Build Strict Interior-Witness Even-Odd Polygon Containment Tree via 2D Uniform Spatial Grid:
    #    - Precompute each cycle's AABB and strict interior witness point (never on any shared partition wall/vertex!)
    #    - Index `pos_cycles` sorted by `abs_area` ascending in a 2D uniform spatial grid so point-in-polygon queries
    #      and nesting-depth lookups run in O(1) per room/label (early-exiting on minimal enclosing face!)
    for cyc in cycles:
        cyc["bbox"] = _polygon_bbox_2d(cyc["raw_pts"])
        cyc["witness_pt"] = _strict_interior_witness_point(cyc["raw_pts"])

    pos_cycles_asc = sorted(pos_cycles, key=lambda c: c["abs_area"])
    pc_cell_inv = 1.0 / 6000.0
    pc_grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
    pc_oversized: list[dict[str, Any]] = []
    for pc_item in pos_cycles_asc:
        bx0, by0, bx1, by1 = pc_item["bbox"]
        gx0 = int(math.floor((bx0 - 5.0) * pc_cell_inv))
        gy0 = int(math.floor((by0 - 5.0) * pc_cell_inv))
        gx1 = int(math.floor((bx1 + 5.0) * pc_cell_inv))
        gy1 = int(math.floor((by1 + 5.0) * pc_cell_inv))
        if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) <= 512:
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    pc_grid.setdefault((gx, gy), []).append(pc_item)
        else:
            pc_oversized.append(pc_item)

    def _cands_at_xy_asc(qx: float, qy: float) -> Sequence[dict[str, Any]]:
        cell_cands = pc_grid.get((int(math.floor(qx * pc_cell_inv)), int(math.floor(qy * pc_cell_inv))), ())
        if not pc_oversized:
            return cell_cands
        if not cell_cands:
            return pc_oversized
        merged_c: list[dict[str, Any]] = []
        i_c, i_o = 0, 0
        n_c, n_o = len(cell_cands), len(pc_oversized)
        while i_c < n_c and i_o < n_o:
            if cell_cands[i_c]["abs_area"] <= pc_oversized[i_o]["abs_area"]:
                merged_c.append(cell_cands[i_c])
                i_c += 1
            else:
                merged_c.append(pc_oversized[i_o])
                i_o += 1
        if i_c < n_c:
            merged_c.extend(cell_cands[i_c:])
        if i_o < n_o:
            merged_c.extend(pc_oversized[i_o:])
        return merged_c

    min_nest_clearance_mm = 5.0
    unbounded_neg_ids: set[int] = set()
    hole_parent_pos_id: dict[int, int] = {}
    for nc in neg_cycles:
        nc_wit = nc["witness_pt"]
        nc_bbox = nc["bbox"]
        nc_area_lim = nc["abs_area"] + 1.0
        found_parent_cid: int | None = None
        for pc in _cands_at_xy_asc(nc_wit[0], nc_wit[1]):
            if pc["abs_area"] <= nc_area_lim:
                continue
            if _point_strictly_inside_polygon(
                nc_wit,
                pc["raw_pts"],
                min_nest_clearance_mm,
                child_bbox=nc_bbox,
                parent_bbox=pc["bbox"],
            ):
                found_parent_cid = pc["cycle_id"]
                break
        if found_parent_cid is None:
            unbounded_neg_ids.add(nc["cycle_id"])
        else:
            hole_parent_pos_id[nc["cycle_id"]] = found_parent_cid

    holes_by_pos: dict[int, list[dict[str, Any]]] = {}
    for neg_id, pos_id in hole_parent_pos_id.items():
        holes_by_pos.setdefault(pos_id, []).append(cycles[neg_id])

    pos_nesting_depth: dict[int, int] = {}
    for pc in pos_cycles:
        pc_cid = pc["cycle_id"]
        pc_wit = pc["witness_pt"]
        pc_bbox = pc["bbox"]
        pc_area_lim = pc["abs_area"] + 1.0
        depth_cnt = 0
        for par in _cands_at_xy_asc(pc_wit[0], pc_wit[1]):
            if par["cycle_id"] == pc_cid or par["abs_area"] <= pc_area_lim:
                continue
            if _point_strictly_inside_polygon(
                pc_wit,
                par["raw_pts"],
                min_nest_clearance_mm,
                child_bbox=pc_bbox,
                parent_bbox=par["bbox"],
            ):
                depth_cnt += 1
        pos_nesting_depth[pc_cid] = depth_cnt

    # Pre-match raw text labels directly inside each `pos_cycle \ holes_by_pos[pc]` via spatial grid + area-asc early break
    direct_texts_by_pos_cid: dict[int, list[str]] = {pc["cycle_id"]: [] for pc in pos_cycles}
    for tx, ty, raw_t, lyr in text_labels:
        ts = _room_label(raw_t, lyr)
        if not ts:
            continue
        best_pc_cid: int | None = None
        for pc in _cands_at_xy_asc(tx, ty):
            bx0, by0, bx1, by1 = pc["bbox"]
            if tx < bx0 - 5.0 or tx > bx1 + 5.0 or ty < by0 - 5.0 or ty > by1 + 5.0:
                continue
            pc_cid = pc["cycle_id"]
            if _point_in_polygon(tx, ty, pc["raw_pts"]):
                holes_here = holes_by_pos.get(pc_cid)
                if not holes_here or not any(
                    tx >= hc["bbox"][0] - 5.0
                    and tx <= hc["bbox"][2] + 5.0
                    and ty >= hc["bbox"][1] - 5.0
                    and ty <= hc["bbox"][3] + 5.0
                    and _point_in_polygon(tx, ty, hc["raw_pts"])
                    for hc in holes_here
                ):
                    best_pc_cid = pc_cid
                    break
        if best_pc_cid is not None and ts not in direct_texts_by_pos_cid[best_pc_cid]:
            direct_texts_by_pos_cid[best_pc_cid].append(ts)

    # Topological indoor-core vs outdoor-courtyard disambiguation for odd nesting depth (`depth % 2 == 1`):
    #   1) Explicit courtyard/outdoor label (`中庭`/`天井`/`采光井`/`内院`/`室外`/`COURTYARD`/`ATRIUM`) -> outdoor;
    #   2) Explicit indoor label -> indoor;
    #   3) Unlabeled odd-depth face: indoor core room if partitioned into >= 2 sibling faces sharing an internal wall
    #      OR connected via a doorway (`DOOR` / healed doorway) along its boundary; outdoor courtyard ONLY when it is
    #      a single isolated closed hole loop without internal partitions or doorway connectivity.
    pos_cid_set: set[int] = {pc["cycle_id"] for pc in pos_cycles}
    door_cell_w = 2400.0
    door_grid: dict[tuple[int, int], list[tuple[float, float, float]]] = {}
    for dx_p, dy_p, dw_p in door_pts:
        door_grid.setdefault((int(math.floor(dx_p / door_cell_w)), int(math.floor(dy_p / door_cell_w))), []).append(
            (dx_p, dy_p, dw_p)
        )

    def _cycle_has_doorway_connection(cyc_hes: Sequence[tuple[int, int]]) -> bool:
        if not door_grid:
            return False
        for u_h, v_h in cyc_hes:
            x0_h, y0_h = verts[u_h]
            x1_h, y1_h = verts[v_h]
            gx0_d = int(math.floor((min(x0_h, x1_h) - 1800.0) / door_cell_w))
            gy0_d = int(math.floor((min(y0_h, y1_h) - 1800.0) / door_cell_w))
            gx1_d = int(math.floor((max(x0_h, x1_h) + 1800.0) / door_cell_w))
            gy1_d = int(math.floor((max(y0_h, y1_h) + 1800.0) / door_cell_w))
            for gxd in range(gx0_d, gx1_d + 1):
                for gyd in range(gy0_d, gy1_d + 1):
                    for dx_p, dy_p, dw_p in door_grid.get((gxd, gyd), ()):
                        d_seg, _, _, _ = _point_to_segment_dist_and_proj(dx_p, dy_p, x0_h, y0_h, x1_h, y1_h)
                        if d_seg <= min(750.0, max(450.0, 0.55 * dw_p)):
                            return True
        return False

    outdoor_pos_ids: set[int] = set()
    for pc in pos_cycles:
        pc_cid = pc["cycle_id"]
        depth = pos_nesting_depth.get(pc_cid, 0)
        txts_here = direct_texts_by_pos_cid.get(pc_cid, [])
        has_outdoor_lbl = any(_OUTDOOR_COURTYARD_TEXT_RE.search(t) for t in txts_here)
        has_indoor_lbl = bool(txts_here) and not has_outdoor_lbl
        if has_outdoor_lbl:
            outdoor_pos_ids.add(pc_cid)
        elif depth % 2 == 1 and not has_indoor_lbl:
            has_partition_sibling = any(
                (twin_cid := he_to_cycle.get((v_he, u_he))) is not None
                and twin_cid != pc_cid
                and twin_cid in pos_cid_set
                and pos_nesting_depth.get(twin_cid, -1) == depth
                for u_he, v_he in pc["half_edges"]
            )
            if not has_partition_sibling and not _cycle_has_doorway_connection(pc["half_edges"]):
                outdoor_pos_ids.add(pc_cid)

    # Any CW hole cycle whose immediate parent `pos_cycle` is an outdoor courtyard (e.g. outer boundary of a depth-2 pavilion!)
    # also exposes its bordering indoor room walls to outdoor air!
    outdoor_neg_ids: set[int] = set(unbounded_neg_ids) | {
        neg_id for neg_id, par_pos_id in hole_parent_pos_id.items() if par_pos_id in outdoor_pos_ids
    }

    # Track source walls bordering the unbounded exterior or an open-air interior courtyard
    exterior_wall_indices: set[int] = set()
    for he, cid in he_to_cycle.items():
        if cid in outdoor_neg_ids or cid in outdoor_pos_ids:
            u, v = he
            ek = (u, v) if u < v else (v, u)
            exterior_wall_indices.update(edge_sources.get(ek, ()))

    # 6. Filter valid minimal interior rooms (`net_area_m2 >= min_room_area_m2`), excluding outdoor courtyards
    room_records: list[dict[str, Any]] = []
    pos_cycle_to_room_idx: dict[int, int] = {}
    for pc in pos_cycles:
        if pc["cycle_id"] in outdoor_pos_ids:
            continue
        holes_pc = holes_by_pos.get(pc["cycle_id"])
        hole_area_sum = sum(hc["abs_area"] for hc in holes_pc) if holes_pc else 0.0
        net_area_mm2 = max(0.0, pc["signed_area"] - hole_area_sum)
        area_m2 = net_area_mm2 / 1e6
        if area_m2 < min_room_area_m2:
            continue
        raw_p = pc["raw_pts"]
        bx0_p, by0_p, bx1_p, by1_p = pc["bbox"]
        if (
            not holes_pc
            and 4 <= len(raw_p) <= 12
            and abs(pc["signed_area"] - (bx1_p - bx0_p) * (by1_p - by0_p)) <= 1.0
            and all(
                abs(px - bx0_p) <= 1e-2
                or abs(px - bx1_p) <= 1e-2
                or abs(py - by0_p) <= 1e-2
                or abs(py - by1_p) <= 1e-2
                for px, py in raw_p
            )
        ):
            clean_pts = [(bx0_p, by0_p), (bx1_p, by0_p), (bx1_p, by1_p), (bx0_p, by1_p)]
            cx_r = 0.5 * (bx0_p + bx1_p)
            cy_r = 0.5 * (by0_p + by1_p)
            perim_mm = 2.0 * ((bx1_p - bx0_p) + (by1_p - by0_p))
            bbox_out = [round(bx0_p, 3), round(by0_p, 3), round(bx1_p, 3), round(by1_p, 3)]
        else:
            clean_pts = _clean_polygon_vertices(raw_p, dedup_tol_mm=1.0)
            if len(clean_pts) < 3:
                clean_pts = list(raw_p)
            _, cx_r, cy_r = _polygon_area_and_centroid(clean_pts)
            perim_mm = sum(
                math.hypot(clean_pts[(k + 1) % len(clean_pts)][0] - clean_pts[k][0], clean_pts[(k + 1) % len(clean_pts)][1] - clean_pts[k][1])
                for k in range(len(clean_pts))
            )
            if holes_pc:
                for hc in holes_pc:
                    h_pts = _clean_polygon_vertices(hc["raw_pts"], dedup_tol_mm=1.0)
                    perim_mm += sum(
                        math.hypot(h_pts[(k + 1) % len(h_pts)][0] - h_pts[k][0], h_pts[(k + 1) % len(h_pts)][1] - h_pts[k][1])
                        for k in range(len(h_pts))
                    )
            xs = [p[0] for p in clean_pts]
            ys = [p[1] for p in clean_pts]
            bbox_out = [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)]
        room_records.append(
            {
                "cycle_id": pc["cycle_id"],
                "half_edges": pc["half_edges"],
                "hole_cycles": holes_pc if holes_pc else [],
                "raw_pts": raw_p,
                "clean_pts": clean_pts,
                "area_m2": area_m2,
                "perimeter_m": perim_mm / 1000.0,
                "cx": cx_r,
                "cy": cy_r,
                "bbox_mm": bbox_out,
            }
        )

    if not room_records:
        return ([], exterior_wall_indices)

    # Sort deterministically by `(round(cy, -2), round(cx, -2))`
    room_records.sort(key=lambda r: (round(r["cy"], -2), round(r["cx"], -2), round(r["cy"], 1), round(r["cx"], 1)))
    for r_idx, rec in enumerate(room_records):
        pos_cycle_to_room_idx[rec["cycle_id"]] = r_idx

    # 7. Match interior `TEXT`/`MTEXT` labels to the smallest-area containing room polygon
    used_room_ids: set[str] = set()
    for idx, rec in enumerate(room_records):
        texts = direct_texts_by_pos_cid.get(rec["cycle_id"], ())
        rec["room_id"], rec["room_name"] = _room_identity(texts, idx, used_room_ids)

    # 8. Compute exact `exterior_wall_length_m`, `exterior_orientations`, and symmetric `adjacent_rooms` via twin half-edges
    adj_sets: dict[int, set[int]] = {idx: set() for idx in range(len(room_records))}
    ext_len_by_idx: dict[int, float] = {idx: 0.0 for idx in range(len(room_records))}
    ext_dirs_by_idx: dict[int, set[str]] = {idx: set() for idx in range(len(room_records))}

    for idx, rec in enumerate(room_records):
        all_room_hes = list(rec["half_edges"])
        for hc in rec["hole_cycles"]:
            all_room_hes.extend(hc["half_edges"])

        for u, v in all_room_hes:
            twin = (v, u)
            twin_cid = he_to_cycle.get(twin)
            x0, y0 = verts[u]
            x1, y1 = verts[v]
            dx, dy = x1 - x0, y1 - y0
            seg_len = math.hypot(dx, dy)
            if seg_len <= 1e-6:
                continue

            if twin_cid is None or twin_cid in outdoor_neg_ids or twin_cid in outdoor_pos_ids:
                ext_len_by_idx[idx] += seg_len / 1000.0
                # For CCW interior room boundary `u -> v`, outward normal is `(+dy, -dx) / seg_len`
                nx, ny = dy / seg_len, -dx / seg_len
                if abs(ny) >= abs(nx):
                    card = "north" if ny >= 0.0 else "south"
                else:
                    card = "east" if nx >= 0.0 else "west"
                ext_dirs_by_idx[idx].add(card)
            elif twin_cid in pos_cycle_to_room_idx:
                other_idx = pos_cycle_to_room_idx[twin_cid]
                if other_idx != idx:
                    adj_sets[idx].add(other_idx)
                    adj_sets[other_idx].add(idx)

    card_order = ("north", "south", "east", "west")
    rooms_out: list[dict[str, Any]] = []
    for idx, rec in enumerate(room_records):
        adj_ids = sorted(room_records[nb_i]["room_id"] for nb_i in adj_sets[idx])
        ext_orients = [d for d in card_order if d in ext_dirs_by_idx[idx]]
        rooms_out.append(
            {
                "room_id": rec["room_id"],
                "room_name": rec["room_name"],
                "polygon_mm": [[round(px, 3), round(py, 3)] for px, py in rec["clean_pts"]],
                "centroid_mm": [round(rec["cx"], 3), round(rec["cy"], 3)],
                "bbox_mm": rec["bbox_mm"],
                "area_m2": round(rec["area_m2"], 4),
                "perimeter_m": round(rec["perimeter_m"], 4),
                "exterior_wall_length_m": round(ext_len_by_idx[idx], 4),
                "exterior_orientations": ext_orients,
                "adjacent_rooms": adj_ids,
            }
        )

    return (rooms_out, exterior_wall_indices)


def build_tianzheng_bim_graph(
    dxf_or_proxy_result: str | Path | Drawing | Mapping[str, Any],
    *,
    axis_snap_tol_mm: float = 350.0,
    wall_gap_heal_mm: float = 350.0,
    min_room_area_m2: float = 1.0,
) -> dict[str, Any]:
    """Build a unified `cad-bim-semantic-graph/v1` semantic BIM graph from a Tianzheng/CAD plan or decoded proxy dict."""
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        return _build_tianzheng_bim_graph_impl(
            dxf_or_proxy_result,
            axis_snap_tol_mm=axis_snap_tol_mm,
            wall_gap_heal_mm=wall_gap_heal_mm,
            min_room_area_m2=min_room_area_m2,
        )
    finally:
        if gc_was_enabled:
            gc.enable()


def _build_tianzheng_bim_graph_impl(
    dxf_or_proxy_result: str | Path | Drawing | Mapping[str, Any],
    *,
    axis_snap_tol_mm: float = 350.0,
    wall_gap_heal_mm: float = 350.0,
    min_room_area_m2: float = 1.0,
) -> dict[str, Any]:
    def _decode_proxies_if_present(d: Drawing) -> Mapping[str, Any]:
        if not any(ent.DXFTYPE == "ACAD_PROXY_ENTITY" for ent in d.entitydb.values()):
            return {"axes": (), "walls": (), "columns": (), "openings": (), "texts": ()}
        return inspect_and_decode_tianzheng(d)

    if isinstance(dxf_or_proxy_result, Mapping):
        proxy_res: Mapping[str, Any] = dxf_or_proxy_result
        doc: Drawing | None = None
    elif isinstance(dxf_or_proxy_result, Drawing):
        doc = dxf_or_proxy_result
        proxy_res = _decode_proxies_if_present(doc)
    elif isinstance(dxf_or_proxy_result, (str, Path)):
        src_p = Path(dxf_or_proxy_result).expanduser().resolve(strict=True)
        if src_p.suffix.lower() == ".dwg":
            from cad_skill_core.cad_drivers.native_ops import convert_dwg_to_dxf_verified

            with tempfile.TemporaryDirectory(prefix="tz-bim-") as tmp_d:
                conv = convert_dwg_to_dxf_verified(src_p, Path(tmp_d), output_stem="converted", allow_dxf_passthrough=True)
                if conv.get("status") != "succeeded":
                    raise ValueError(str(conv.get("message_zh") or "DWG conversion failed"))
                doc = ezdxf.readfile(Path(str(conv["dxf_path"])))
        else:
            doc = ezdxf.readfile(src_p)
        proxy_res = _decode_proxies_if_present(doc)
    else:
        raise TypeError(f"Unsupported input type for build_tianzheng_bim_graph: {type(dxf_or_proxy_result)!r}")

    # 1. Normalize proxy-decoded axes, walls, columns, openings, and texts
    raw_axes: list[dict[str, Any]] = []
    for a in proxy_res.get("axes", ()):
        if isinstance(a, Mapping):
            raw_axes.append(dict(a))
        else:
            raw_axes.append(
                {
                    "handle": str(a.handle),
                    "layer": str(a.layer),
                    "x1": float(a.x1),
                    "y1": float(a.y1),
                    "x2": float(a.x2),
                    "y2": float(a.y2),
                    "axis_id": str(a.axis_id),
                    "label": str(a.label),
                    "orientation": str(a.orientation),
                }
            )

    raw_walls: list[dict[str, Any]] = []
    for w in proxy_res.get("walls", ()):
        if isinstance(w, Mapping):
            raw_walls.append(
                {
                    "handle": str(w.get("handle", "")),
                    "x1": float(w["x1"]),
                    "y1": float(w["y1"]),
                    "x2": float(w["x2"]),
                    "y2": float(w["y2"]),
                    "half_thickness_mm": float(w.get("half_thickness_mm", _DEFAULT_WALL_HALF_THICKNESS_MM)),
                    "source": str(w.get("source", "proxy")),
                }
            )
        else:
            raw_walls.append(
                {
                    "handle": str(w.handle),
                    "x1": float(w.x1),
                    "y1": float(w.y1),
                    "x2": float(w.x2),
                    "y2": float(w.y2),
                    "half_thickness_mm": float(w.half_thickness_mm),
                    "source": "proxy",
                }
            )

    raw_cols: list[dict[str, Any]] = []
    seen_col_handles: set[str] = set()
    for c in proxy_res.get("columns", ()):
        if isinstance(c, Mapping):
            ch = str(c.get("handle", ""))
            cx, cy = float(c["x"]), float(c["y"])
            sz = float(c.get("size_mm", 500.0) or 500.0)
            w_c = float(c["width_mm"]) if c.get("width_mm") is not None else sz
            d_c = (
                float(c["depth_mm"])
                if c.get("depth_mm") is not None
                else (float(c["height_mm"]) if c.get("height_mm") is not None else sz)
            )
            sh = str(c.get("shape", "rect"))
            rot = float(c.get("rotation_deg", 0.0) or 0.0)
        else:
            ch = str(c.handle)
            cx, cy = float(c.x), float(c.y)
            w_c = float(c.width_mm) if c.width_mm is not None else float(c.size_mm)
            d_c = float(c.height_mm) if c.height_mm is not None else float(c.size_mm)
            sh = str(c.shape)
            rot = float(c.rotation_deg)
        if ch:
            seen_col_handles.add(ch.upper())
        raw_cols.append(
            {
                "handle": ch,
                "x": cx,
                "y": cy,
                "width_mm": w_c,
                "depth_mm": d_c,
                "shape": sh,
                "rotation_deg": rot,
            }
        )

    opening_pts: list[tuple[float, float, float]] = []
    door_pts: list[tuple[float, float, float]] = []
    window_pts: list[tuple[float, float, float]] = []
    glazing_segs: list[tuple[float, float, float, float]] = []
    text_labels: list[tuple[float, float, str, str]] = []
    if doc is not None:
        nat_axes, nat_walls, nat_cols, nat_openings, nat_texts = _extract_native_geometry(
            doc,
            proxy_res,
            door_pts_out=door_pts,
            window_pts_out=window_pts,
            glazing_segs_out=glazing_segs,
        )
        raw_axes.extend(nat_axes)
        raw_walls.extend(nat_walls)
        for nc in nat_cols:
            nh = str(nc.get("handle", "")).upper()
            if nh and nh in seen_col_handles:
                continue
            if any(math.hypot(nc["x"] - ec["x"], nc["y"] - ec["y"]) <= 20.0 for ec in raw_cols):
                continue
            if nh:
                seen_col_handles.add(nh)
            raw_cols.append(nc)
        opening_pts.extend(nat_openings)
        text_labels.extend(nat_texts)
    else:
        for op in proxy_res.get("openings", ()):
            if isinstance(op, Mapping):
                ox_p, oy_p, ow_p = float(op["x"]), float(op["y"]), float(op.get("width_mm", 1000.0))
            else:
                ox_p, oy_p, ow_p = float(op.x), float(op.y), float(op.width_mm)
            opening_pts.append((ox_p, oy_p, ow_p))
            if _is_proxy_window_opening(op):
                window_pts.append((ox_p, oy_p, ow_p))
            else:
                door_pts.append((ox_p, oy_p, ow_p))
        for txt in proxy_res.get("texts", ()):
            if isinstance(txt, Mapping):
                text_labels.append((float(txt["x"]), float(txt["y"]), str(txt["text"]), str(txt.get("layer", ""))))
            else:
                text_labels.append((float(txt.x), float(txt.y), str(txt.text), str(txt.layer)))

    # 2. Normalize grid axes & intersections, then snap columns unambiguously
    axes_norm, grid_nodes, wall_pass_count = _normalize_axes_and_grid_nodes(
        raw_axes,
        raw_walls if raw_cols else (),
    )
    if raw_cols:
        wall_junctions = _compute_wall_corner_junctions(raw_walls)
        columns_out = _snap_columns_to_grid(
            raw_cols,
            axes_norm,
            grid_nodes,
            wall_pass_count,
            wall_junctions,
            axis_snap_tol_mm=axis_snap_tol_mm,
        )
    else:
        columns_out = []

    # 3. Heal wall graph & extract exact minimal-face interior rooms
    grid = None if columns_out else _planarize_axis_grid(
        raw_walls, opening_pts, wall_gap_heal_mm, text_labels, min_room_area_m2
    )
    if grid is not None:
        healed_walls, rooms_out, ext_wall_idxs = grid
    else:
        healed_doorways: list[tuple[float, float, float]] = []
        healed_walls = _heal_wall_centerlines(
            raw_walls,
            columns_out,
            opening_pts,
            wall_gap_heal_mm=wall_gap_heal_mm,
            healed_doorways_out=healed_doorways,
            door_pts_in=door_pts,
            window_pts_in=window_pts,
            glazing_segs_in=glazing_segs,
        )
        rooms_out, ext_wall_idxs = _extract_rooms_via_planar_half_edges(
            healed_walls,
            text_labels,
            min_room_area_m2=min_room_area_m2,
            door_pts=[*door_pts, *healed_doorways],
        )

    walls_out: list[dict[str, Any]] = []
    for idx_w, hw in enumerate(healed_walls):
        w_len = math.hypot(hw["x2"] - hw["x1"], hw["y2"] - hw["y1"])
        walls_out.append(
            {
                "wall_id": f"W{idx_w + 1:02d}",
                "handle": hw["handle"],
                "x1": round(hw["x1"], 3),
                "y1": round(hw["y1"], 3),
                "x2": round(hw["x2"], 3),
                "y2": round(hw["y2"], 3),
                "length_mm": round(w_len, 3),
                "thickness_mm": round(2.0 * hw["half_thickness_mm"], 2),
                "half_thickness_mm": round(hw["half_thickness_mm"], 2),
                "is_exterior": idx_w in ext_wall_idxs,
                "source": hw["source"],
            }
        )

    snapped_col_count = sum(1 for c in columns_out if c["snap_mode"] != "unsnapped")
    total_area = round(sum(r["area_m2"] for r in rooms_out), 4)

    return {
        "schema": BIM_GRAPH_SCHEMA,
        "schema_version": BIM_GRAPH_SCHEMA,
        "axes": axes_out if (axes_out := axes_norm) is not None else [],
        "grid_nodes": grid_nodes,
        "walls": walls_out,
        "columns": columns_out,
        "rooms": rooms_out,
        "summary": {
            "axis_count": len(axes_norm),
            "grid_node_count": len(grid_nodes),
            "wall_count": len(walls_out),
            "column_count": len(columns_out),
            "snapped_column_count": snapped_col_count,
            "room_count": len(rooms_out),
            "total_room_area_m2": total_area,
        },
    }


__all__ = [
    "BIM_GRAPH_SCHEMA",
    "build_tianzheng_bim_graph",
]
